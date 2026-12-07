#!/usr/bin/env python3
"""Small fail-closed runtime supervisor for pure scalping mode."""
from __future__ import annotations
import argparse
import json
import logging
import os
import socket
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator

logger = logging.getLogger(__name__)

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
PROJECT_ROOT = ROOT_DIR.parent
RUNTIME_DIR = ROOT_DIR / "runtime"
LOG_DIR = ROOT_DIR / "logs"
STARTUP_GRACE_SECONDS = 0.25
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

@dataclass(frozen=True)
class ProcessSpec:
    name: str
    relative_script: str
    pid_file: str
    log_file: str
    args: tuple[str, ...] = ()

    @property
    def script(self) -> Path:
        return (ROOT_DIR / self.relative_script).resolve()
    @property
    def pid_path(self) -> Path:
        return RUNTIME_DIR / self.pid_file
    @property
    def log_path(self) -> Path:
        return LOG_DIR / self.log_file
    @property
    def command(self) -> list[str]:
        return [sys.executable, "-u", str(self.script), *self.args]

PROCESSES: dict[str, ProcessSpec] = {
    "desk_server": ProcessSpec("desk_server", "src/core/desk_server.py", "desk_server.pid", "deskserver.log"),
    "ticker_daemon": ProcessSpec("ticker_daemon", "src/broker/ticker_daemon.py", "ticker_daemon_sup.pid", "tickerdaemon.log"),
    "reactor": ProcessSpec("reactor", "src/execution/reactor.py", "reactor.pid", "reactor.log"),
    "wicket_keeper": ProcessSpec("wicket_keeper", "src/execution/wicket_keeper.py", "wicket_keeper_sup.pid", "wicketkeeper.log"),
    "smart_trading_desk": ProcessSpec("smart_trading_desk", "src/scalping/scalping_desk.py", "smart_trading_desk.pid", "smart_trading_desk.log"),
    "data_recorder": ProcessSpec("data_recorder", "src/scalping/data_recorder.py", "data_recorder.pid", "datarecorder.log"),
    "frontend": ProcessSpec("frontend", "src/core/start_frontend.py", "frontend.pid", "frontend.log"),
}

class ProcessDiscoveryError(RuntimeError):
    """Raised when managed-process identity cannot be inspected safely."""

def _read_pid(spec: ProcessSpec) -> int | None:
    try:
        value = spec.pid_path.read_text(encoding="ascii").strip()
        pid = int(value)
        return pid if pid > 0 else None
    except FileNotFoundError as error:
        logger.debug("PID file is absent for %s: %s", spec.name, error)
        return None
    except ValueError as error:
        logger.debug("Unable to read PID file for %s: %s", spec.name, error)
        return None
    except UnicodeError as error:
        logger.debug("PID file is not ASCII for %s: %s", spec.name, error)
        return None
    except OSError as error:
        logger.error("Unable to inspect PID file for %s: %s", spec.name, error)
        raise ProcessDiscoveryError(f"PID file inspection failed for {spec.name}: {error}") from error

def _cmdline_args(pid: int) -> list[str] | None:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        return [arg.decode("utf-8", errors="replace") for arg in raw.split(b"\0") if arg]
    except FileNotFoundError as error:
        logger.debug("Unable to read command line for PID %s: %s", pid, error)
        return None
    except PermissionError as error:
        logger.debug("Permission denied reading command line for PID %s: %s", pid, error)
        return None
    except OSError as error:
        logger.error("Unable to inspect command line for PID %s: %s", pid, error)
        raise ProcessDiscoveryError(f"command line inspection failed for PID {pid}: {error}") from error

def _process_cwd(pid: int) -> Path | None:
    try:
        return Path(os.readlink(f"/proc/{pid}/cwd"))
    except FileNotFoundError as error:
        logger.debug("Unable to read cwd for PID %s: %s", pid, error)
        return None
    except PermissionError as error:
        logger.debug("Permission denied reading cwd for PID %s: %s", pid, error)
        return None
    except OSError as error:
        logger.error("Unable to inspect cwd for PID %s: %s", pid, error)
        raise ProcessDiscoveryError(f"cwd inspection failed for PID {pid}: {error}") from error

def _resolve_script_argument(argument: str, pid: int) -> Path | None:
    candidate = Path(argument)
    if not candidate.is_absolute():
        cwd = _process_cwd(pid)
        if cwd is None:
            # A real /proc entry with an unreadable cwd cannot be identified
            # safely.  The ROOT_DIR fallback is only for synthetic PIDs used
            # by unit tests.
            try:
                process_exists = Path(f"/proc/{pid}").exists()
            except PermissionError as error:
                logger.debug("Permission denied checking existence for PID %s: %s", pid, error)
                return None
            except OSError as error:
                logger.error("Unable to inspect process entry for PID %s: %s", pid, error)
                raise ProcessDiscoveryError(f"process entry inspection failed for PID {pid}: {error}") from error
            if process_exists:
                logger.debug("Unable to resolve relative script argument for live PID %s", pid)
                return None
            cwd = ROOT_DIR
        candidate = cwd / candidate
    try:
        return candidate.resolve(strict=False)
    except (OSError, RuntimeError) as error:
        logger.error("Unable to resolve process script argument %r for PID %s: %s", argument, pid, error)
        raise ProcessDiscoveryError(f"script argument resolution failed for PID {pid}: {error}") from error

def _has_expected_identity(spec: ProcessSpec, pid: int) -> bool:
    argv = _cmdline_args(pid)
    if not argv: return False
    try:
        expected_script = spec.script.resolve(strict=False)
        try:
            expected_script.relative_to(ROOT_DIR.resolve(strict=False))
        except ValueError:
            expected_script.relative_to(PROJECT_ROOT.resolve(strict=False))
    except (OSError, RuntimeError, ValueError) as error:
        logger.error("Unable to resolve managed script identity for %s: %s", spec.name, error)
        raise ProcessDiscoveryError(f"identity resolution failed for {spec.name}: {error}") from error
    return any(
        _resolve_script_argument(argument, pid) == expected_script
        for argument in argv
    )

def _proc_pids() -> Iterator[int]:
    try:
        entries = Path("/proc").iterdir()
    except OSError as error:
        logger.error("Unable to enumerate /proc for managed-process discovery: %s", error)
        raise ProcessDiscoveryError(f"/proc enumeration failed: {error}") from error
    try:
        for entry in entries:
            if entry.name.isdecimal():
                yield int(entry.name)
            else:
                logger.debug("Ignoring non-PID /proc entry %s", entry.name)
    except OSError as error:
        logger.error("Managed-process discovery interrupted while reading /proc: %s", error)
        raise ProcessDiscoveryError(f"/proc iteration failed: {error}") from error

def _discover_managed_pids(spec: ProcessSpec) -> tuple[int, ...]:
    matches = [pid for pid in _proc_pids() if _has_expected_identity(spec, pid)]
    return tuple(sorted(matches))

def _orphan_detail(pids: tuple[int, ...]) -> str:
    if len(pids) == 1:
        return f"ORPHAN_PID_{pids[0]}"
    return "ORPHAN_PIDS_" + ",".join(str(pid) for pid in pids)

def _duplicate_detail(pids: tuple[int, ...]) -> str:
    return "DUPLICATE_PIDS_" + ",".join(str(pid) for pid in pids)

def process_state(spec: ProcessSpec) -> tuple[bool, str]:
    try:
        pid = _read_pid(spec)
        pid_matches = pid is not None and _has_expected_identity(spec, pid)
        managed_pids = _discover_managed_pids(spec)
    except ProcessDiscoveryError as error:
        logger.error("Managed-process state unavailable for %s: %s", spec.name, error)
        return False, f"PROCESS_DISCOVERY_FAILED: {error}"
    if pid_matches:
        if managed_pids and (pid not in managed_pids or len(managed_pids) > 1):
            return False, _duplicate_detail(managed_pids)
        return True, f"PID_{pid}"
    if managed_pids:
        detail = _orphan_detail(managed_pids)
        if pid is None:
            return False, detail
        return False, f"PID_{pid}_NOT_EXPECTED ({detail})"
    if pid is None:
        return False, "PID_FILE_MISSING"
    return False, f"PID_{pid}_NOT_EXPECTED"

def _startup_exit_code(process: subprocess.Popen[bytes]) -> int | None:
    """Return a real child exit code, treating test doubles as alive."""
    poll = getattr(process, "poll", None)
    if poll is None:
        return None
    exit_code = poll()
    return exit_code if isinstance(exit_code, int) else None

def _wait_for_startup(process: subprocess.Popen[bytes]) -> int | None:
    exit_code = _startup_exit_code(process)
    if exit_code is not None or STARTUP_GRACE_SECONDS <= 0:
        return exit_code
    time.sleep(STARTUP_GRACE_SECONDS)
    return _startup_exit_code(process)

def _cleanup_failed_start(process: subprocess.Popen[bytes] | None) -> str | None:
    if process is None:
        return None
    try:
        exit_code = _startup_exit_code(process)
    except (AttributeError, OSError, TypeError) as error:
        return f"startup child liveness check failed: {error}"
    if exit_code is not None:
        return None
    try:
        process.terminate()
    except (AttributeError, OSError) as error:
        return f"startup child terminate failed: {error}"

    try:
        process.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except (AttributeError, OSError) as error:
            return f"startup child kill failed after terminate timeout: {error}"
        return "startup child required SIGKILL after terminate timeout"
    except (AttributeError, OSError) as error:
        return f"startup child wait failed: {error}"
    return None

def status() -> bool:
    ready = True
    print("=== Scalping Engine Readiness ===")
    for name, spec in PROCESSES.items():
        ok, detail = process_state(spec)
        mark = "OK" if ok else "NOT_READY"
        print(f"  {mark:9} {name:<24} {detail}")
        ready = ready and ok
    print("=== Desk readiness: READY ===" if ready else "=== Desk readiness: NOT READY (fail closed) ===")
    return ready

def start(names: Iterable[str]) -> bool:
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    # Inspect every requested process before starting any of them.  This is
    # deliberately separate from the PID-file check: a daemon can outlive
    # its PID file, and starting another copy would make the child fail on
    # its singleton lock or port bind.
    plan: list[tuple[str, ProcessSpec, str, str]] = []
    blocked = False
    for name in names:
        spec = PROCESSES[name]
        try:
            pid = _read_pid(spec)
            managed_pids = _discover_managed_pids(spec)
        except ProcessDiscoveryError as error:
            logger.error("Refusing start for %s because process discovery failed: %s", name, error)
            plan.append((name, spec, "blocked", f"PROCESS_DISCOVERY_FAILED: {error}"))
            blocked = True
            continue
        if pid is not None and pid in managed_pids:
            if len(managed_pids) > 1:
                plan.append((name, spec, "blocked", _duplicate_detail(managed_pids)))
                blocked = True
            else:
                plan.append((name, spec, "running", f"PID_{pid}"))
        elif managed_pids:
            detail = _orphan_detail(managed_pids)
            if pid is not None:
                detail = f"PID_{pid}_NOT_EXPECTED ({detail})"
            plan.append((name, spec, "blocked", detail))
            blocked = True
        else:
            plan.append((name, spec, "start", ""))

    if blocked:
        for name, _spec, action, detail in plan:
            if action == "running":
                print(f"  RUNNING   {name:<24} {detail}")
            elif action == "blocked":
                print(f"  REFUSED   {name:<24} {detail}")
        return False

    started = True
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ") + f"-supervisor-{os.getpid()}"
    child_env = os.environ.copy()
    child_env["SMART_TRADING_RUN_ID"] = run_id
    if not os.environ.get("_SMART_TRADING_NO_DOTENV"):
        env_file = ROOT_DIR / ".env"
        if env_file.exists():
            try:
                with env_file.open("r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith("#") and "=" in line:
                            k, v = line.split("=", 1)
                            k = k.strip()
                            if k not in child_env:
                                child_env[k] = v.strip()
            except (OSError, UnicodeDecodeError) as exc:
                logger.debug("Failed reading .env: %s", exc)
    if child_env.get("SMART_TRADING_ALLOW_LUNCH_LULL_OVERRIDE", "0").strip() != "1":
        child_env["LUNCH_LULL_ENABLED"] = "1"
    child_env.setdefault("LUNCH_LULL_START", "11:15")
    child_env.setdefault("LUNCH_LULL_END", "12:00")
    logger.info(
        "[RuntimeHealth] SUPERVISOR_CONFIG mode=%s lunch_lull=%s (%s-%s) run_id=%s",
        child_env.get("TRADING_MODE", "PAPER"),
        child_env.get("LUNCH_LULL_ENABLED"),
        child_env.get("LUNCH_LULL_START"),
        child_env.get("LUNCH_LULL_END"),
        run_id,
    )
    for name, spec, action, detail in plan:
        if action == "running":
            print(f"  RUNNING   {name:<24} {detail}")
            continue
        process: subprocess.Popen[bytes] | None = None
        try:
            spec.pid_path.unlink(missing_ok=True)
            with spec.log_path.open("a", encoding="utf-8") as marker:
                marker.write(
                    f"=== RUN_START run_id={run_id} component={name} "
                    f"launched_at={datetime.now(timezone.utc).isoformat(timespec='milliseconds')} ===\n"
                )
            with spec.log_path.open("ab", buffering=0) as log_handle:
                process = subprocess.Popen(
                    spec.command,
                    cwd=ROOT_DIR,
                    stdout=log_handle,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    env=child_env,
                )
            exit_code = _wait_for_startup(process)
            if exit_code is not None:
                spec.pid_path.unlink(missing_ok=True)
                cleanup_detail = _cleanup_failed_start(process)
                detail = f"child exited during startup (code {exit_code})"
                if cleanup_detail:
                    detail = f"{detail}; {cleanup_detail}"
                print(f"  FAILED    {name:<24} {detail}")
                started = False
                continue

            spec.pid_path.write_text(f"{process.pid}\n", encoding="ascii")

            # Close the small race between the liveness check and recording
            # the PID.  A failed child must never be advertised as STARTED.
            exit_code = _startup_exit_code(process)
            if exit_code is not None:
                spec.pid_path.unlink(missing_ok=True)
                cleanup_detail = _cleanup_failed_start(process)
                detail = f"child exited during startup (code {exit_code})"
                if cleanup_detail:
                    detail = f"{detail}; {cleanup_detail}"
                print(f"  FAILED    {name:<24} {detail}")
                started = False
                continue

            print(f"  STARTED   {name:<24} PID {process.pid}")
        except OSError as error:
            spec.pid_path.unlink(missing_ok=True)
            cleanup_detail = _cleanup_failed_start(process)
            detail = str(error)
            if cleanup_detail:
                detail = f"{detail}; {cleanup_detail}"
            print(f"  FAILED    {name:<24} {detail}")
            started = False
    return started

def _remove_pid_file(spec: ProcessSpec, name: str) -> bool:
    try:
        spec.pid_path.unlink(missing_ok=True)
    except OSError as error:
        print(f"  FAILED    {name:<24} PID file cleanup failed: {error}")
        return False
    return True

def _stop_pid(name: str, pid: int) -> bool:
    try:
        try:
            pgid = os.getpgid(pid)
            os.killpg(pgid, 15) # SIGTERM
        except OSError:
            os.kill(pid, 15)

        # Wait loop (5 seconds)
        start_wait = time.time()
        dead = False
        while time.time() - start_wait < 5.0:
            try:
                os.kill(pid, 0)
                time.sleep(0.1)
            except ProcessLookupError:
                dead = True
                break

        if not dead:
            print(f"  HANG      {name:<24} PID {pid} didn't exit in 5s. Sending SIGKILL.")
            try:
                pgid = os.getpgid(pid)
                os.killpg(pgid, 9) # SIGKILL
            except OSError:
                os.kill(pid, 9)

            # Death confirmation loop
            kill_wait = time.time()
            while time.time() - kill_wait < 2.0:
                try:
                    os.kill(pid, 0)
                    time.sleep(0.1)
                except ProcessLookupError:
                    break

        print(f"  STOPPED   {name:<24} PID {pid}")
        return True
    except ProcessLookupError:
        print(f"  STOPPED   {name:<24} PID {pid} already exited")
        return True
    except OSError as error:
        print(f"  FAILED    {name:<24} PID {pid}: {error}")
        return False

def stop(names: Iterable[str]) -> bool:
    clean = True
    for name in names:
        spec = PROCESSES[name]
        try:
            pid = _read_pid(spec)
            managed_pids = _discover_managed_pids(spec)
            pid_matches = pid is not None and _has_expected_identity(spec, pid)
        except ProcessDiscoveryError as error:
            print(f"  FAILED    {name:<24} process discovery failed: {error}")
            clean = False
            continue

        if managed_pids:
            target_pids = managed_pids
            if pid is None:
                print(f"  ORPHAN    {name:<24} stopping {_orphan_detail(managed_pids)}")
            elif pid not in managed_pids:
                print(
                    f"  STALE     {name:<24} PID {pid} is not managed; "
                    f"stopping {_orphan_detail(managed_pids)}"
                )
            elif len(managed_pids) > 1:
                print(f"  DUPLICATE {name:<24} stopping {_duplicate_detail(managed_pids)}")
        elif pid_matches:
            target_pids = (pid,)
        elif pid is None:
            print(f"  SKIP      {name:<24} no PID")
            continue
        else:
            print(f"  STALE     {name:<24} PID {pid} belongs to a different process. Ignoring.")
            clean = _remove_pid_file(spec, name) and clean
            continue

        stopped = True
        for target_pid in target_pids:
            stopped = _stop_pid(name, target_pid) and stopped
        clean = stopped and clean

        # An orphan's PID file is stale by definition.  Remove it even when
        # orphan termination fails, so the next start still performs a fresh
        # identity scan instead of trusting stale bookkeeping.
        if pid is None or pid not in target_pids or stopped:
            clean = _remove_pid_file(spec, name) and clean
    return clean

def main() -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("status")
    subparsers.add_parser("preflight", help="Check fresh pre-market artifacts without starting processes")
    
    for command in ("start", "stop"):
        p = subparsers.add_parser(command)
        p.add_argument("target", nargs="?", default="all")
        
    args = parser.parse_args()
    
    if args.command == "status":
        return 0 if status() else 1

    if args.command == "preflight":
        from src.core.preflight import check_pre_market_readiness

        report = check_pre_market_readiness(ROOT_DIR)
        print(json.dumps(report.to_dict(), sort_keys=True, indent=2))
        return 0 if report.live_eligible else 1

    from src.core.config import TRADING_MODE as active_trading_mode

    is_live_start = args.command == "start" and (
        args.target == "live"
        or (args.target == "all" and active_trading_mode == "LIVE")
    )
    if is_live_start:
        from src.core.preflight import check_pre_market_readiness
        from src.scanner.options_premarket import prepare_live_artifacts

        prepare_live_artifacts(ROOT_DIR, force=False)
        report = check_pre_market_readiness(ROOT_DIR)
        if not report.live_eligible:
            print("=== Live start blocked by pre-market readiness gate ===")
            for reason in report.reasons:
                print(f"  - {reason}")
            print("  Observation-only mode remains the only permitted mode.")
            return 1
    elif args.command == "start" and args.target == "all" and active_trading_mode == "PAPER":
        from src.scanner.options_premarket import revert_universe_to_observation

        revert_universe_to_observation(ROOT_DIR)

    names = list(PROCESSES.keys()) if args.target == "all" or args.target == "live" else [args.target]
    if args.command == "start":
        return 0 if start(names) else 1
    return 0 if stop(names) else 1

if __name__ == "__main__":
    raise SystemExit(main())
