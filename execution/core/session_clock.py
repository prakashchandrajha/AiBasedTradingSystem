#!/usr/bin/env python3
"""
execution/core/session_clock.py — the session alarm clock (09:16 → 15:35 IST).

WHY THIS EXISTS
---------------
An AI CIO only runs when it is woken. The market does not pause while the chat is
idle, and today's first flow check has to happen at 09:16, not whenever someone
types. This process IS the clock: it waits on this machine for each structural
checkpoint of the NSE session, runs the read-only check the three `ai-docs` files
prescribe, and appends the result to `execution/runtime/session_clock.log`, so the
day is audited whether or not anyone is awake.

WHAT IT RUNS — AND WHAT IT WILL NEVER RUN
----------------------------------------
Runs (read-only / cache refresh):
    09:16  preflight + prep    health, authority, today's premarket
    09:25  radar               quarantine over: post-open flow
    09:30… radar every --scan-every minutes until the cutoff
    cutoff preflight           "ACTION REQUIRED: cancel ARMED triggers"
    flat-5 pulse               "ACTION REQUIRED: book must be flat at EOD"
    flat   pulse               verify flat
    flat+20 eod-review         PnL, friction, hold times, triggers

Never (this process is a clock, not a trader):
    authorize_entry, arm_trigger, manage_position, cancel_trigger, any order.

CHECKPOINTS ARE DERIVED, NOT FITTED
-----------------------------------
The open (09:15), the CIO entry cutoff and the hard EOD flat come from
`TradingPolicy` (`strategy.yaml` + the NSE expiry/CAS calendar). Only the
*structure* is defined here, exactly as `ai-docs/01_pre_market.md` states it:
  * +10 min after the open  = `OPENING_QUARANTINE` ends (entries may begin),
  * every `--scan-every` min = `MORNING_FLOW` / `MIDDAY_LULL` / Europe scans,
  * the cutoff, 5 min before the flat, the flat, then +20 min post-market.
On an expiry day the policy returns the earlier flat and this plan moves with it;
nothing here assumes a weekday or an expiry.

Usage:
    python3 execution/core/session_clock.py --plan
    python3 execution/core/session_clock.py --run [--scan-every 30]
    python3 execution/core/session_clock.py --run --at 09:16 radar
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

EXECUTION_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = EXECUTION_DIR.parent
REPO_ROOT = PROJECT_ROOT.parent
RUNTIME_DIR = EXECUTION_DIR / "runtime"
LOG_PATH = RUNTIME_DIR / "session_clock.log"

for _p in (str(REPO_ROOT), str(PROJECT_ROOT), str(EXECUTION_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:  # pragma: no cover
    IST = None  # type: ignore[assignment]

QUARANTINE_MINUTES = 10      # ai-docs/01: 09:15 → 09:25 OPENING_QUARANTINE
PRE_FLAT_MINUTES = 5         # action-required reminder before the hard flat
POST_MARKET_MINUTES = 20     # ai-docs/01: POST_MARKET_CLOSED


@dataclass(frozen=True)
class Checkpoint:
    """One structural wake-up of the session."""

    hhmm: str
    label: str
    command: Tuple[str, ...] = ()
    action_required: Optional[str] = None

    @property
    def minutes(self) -> int:
        hh, mm = (int(x) for x in self.hhmm.split(":", 1))
        return hh * 60 + mm


def _hhmm(minutes: int) -> str:
    minutes = max(0, min(24 * 60 - 1, int(minutes)))
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _to_minutes(hhmm: Sequence[int]) -> int:
    return int(hhmm[0]) * 60 + int(hhmm[1])


def session_checkpoints(
    open_hhmm: Sequence[int] = (9, 15),
    cutoff_hhmm: Sequence[int] = (14, 40),
    eod_hhmm: Sequence[int] = (15, 15),
    scan_every_min: int = 30,
    quarantine_minutes: int = QUARANTINE_MINUTES,
    include_prep: bool = True,
) -> List[Checkpoint]:
    """Builds today's ordered checkpoints from the policy's own times.

    Pure and deterministic: no clock read, no weekday assumption, no fixed rupee
    or premium threshold. An expiry day simply passes its earlier `eod_hhmm`.
    """
    open_min = _to_minutes(open_hhmm)
    cutoff_min = max(open_min + quarantine_minutes, _to_minutes(cutoff_hhmm))
    eod_min = max(cutoff_min, _to_minutes(eod_hhmm))
    scan_every = max(5, int(scan_every_min))
    quarantine_end = open_min + max(1, int(quarantine_minutes))

    out: List[Checkpoint] = []
    if include_prep:
        # The user's first wake is 09:16: the pre-open auction has ended and the
        # continuous book is one minute old, so the first real premarket view is
        # built here (open + 1 minute), not after the quarantine.
        out.append(
            Checkpoint(
                hhmm=_hhmm(open_min + 1),
                label="PRE_OPEN_CHECK",
                command=("preflight", "prep"),
            )
        )
    out.append(
        Checkpoint(
            hhmm=_hhmm(quarantine_end),
            label="OPENING_QUARANTINE_END",
            command=("radar",),
        )
    )

    scan = quarantine_end + scan_every
    while scan < cutoff_min:
        out.append(Checkpoint(hhmm=_hhmm(scan), label="FLOW_SCAN", command=("radar",)))
        scan += scan_every

    out.append(
        Checkpoint(
            hhmm=_hhmm(cutoff_min),
            label="ENTRY_CUTOFF",
            command=("preflight",),
            action_required="cancel all ARMED triggers (ai-docs/01: entry cutoff)",
        )
    )
    if eod_min - PRE_FLAT_MINUTES > cutoff_min:
        out.append(
            Checkpoint(
                hhmm=_hhmm(eod_min - PRE_FLAT_MINUTES),
                label="PRE_FLAT_CHECK",
                command=("pulse --mark-read",),
                action_required="verify every position is closed before the hard EOD flat",
            )
        )
    out.append(
        Checkpoint(
            hhmm=_hhmm(eod_min),
            label="EOD_FLAT",
            command=("pulse --mark-read",),
            action_required="book must be flat (guardian squares off at this time)",
        )
    )
    out.append(
        Checkpoint(
            hhmm=_hhmm(eod_min + POST_MARKET_MINUTES),
            label="POST_MARKET",
            command=("eod-review",),
        )
    )

    # Stable order by time; keep the first of any duplicate (label, time) pair.
    out.sort(key=lambda c: (c.minutes, c.label))
    deduped: List[Checkpoint] = []
    seen: set = set()
    for cp in out:
        key = (cp.hhmm, cp.label)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(cp)
    return deduped


def _now_ist() -> datetime:
    if IST is None:  # pragma: no cover
        return datetime.now()
    return datetime.now(IST)


def _append_log(line: str) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line.rstrip("\n") + "\n")


def _run_command(parts: str | Sequence[str], timeout_s: float = 240.0) -> Tuple[int, str]:
    import shlex

    words = shlex.split(parts) if isinstance(parts, str) else [str(x) for x in parts]
    cmd = ["bash", str(PROJECT_ROOT / "run_trader.sh"), *words]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        text = (proc.stdout or "") + (proc.stderr or "")
        return proc.returncode, text[-4000:]
    except subprocess.TimeoutExpired:
        return 124, f"TIMEOUT after {timeout_s:.0f}s: {' '.join(cmd)}"
    except Exception as exc:  # pragma: no cover
        return 1, f"ERROR: {exc}"


def run_checkpoint(cp: Checkpoint) -> int:
    """Executes one checkpoint's read-only commands and logs the result."""
    stamp = _now_ist().strftime("%Y-%m-%dT%H:%M:%S%z")
    _append_log(f"=== {cp.hhmm} {cp.label} @ {stamp} ===")
    if cp.action_required:
        _append_log(f"ACTION REQUIRED: {cp.action_required}")
    rc = 0
    for cmd in cp.command:
        code, text = _run_command(cmd)
        rc = rc or code
        _append_log(f"--- {cp.label} {cmd} (exit {code}) ---")
        for line in text.splitlines():
            _append_log("  " + line)
    return rc


def plan_today(policy: Optional[object] = None, scan_every_min: int = 30) -> List[Checkpoint]:
    """Builds today's checkpoints from the live `TradingPolicy` (SSOT)."""
    if policy is None:
        from execution.core.trading_policy import get_trading_policy

        policy = get_trading_policy()
    today = _now_ist().date()
    is_expiry = bool(policy.is_expiry_day(today))  # type: ignore[attr-defined]
    eod = policy.get_eod_square_off(today, is_expiry)  # type: ignore[attr-defined]
    return session_checkpoints(
        open_hhmm=(9, 15),
        cutoff_hhmm=policy.entry_cutoff,  # type: ignore[attr-defined]
        eod_hhmm=eod,
        scan_every_min=scan_every_min,
    )


def _describe(cps: Sequence[Checkpoint]) -> str:
    lines = [f"=== SESSION CLOCK ({_now_ist().strftime('%Y-%m-%d %H:%M IST')}) ==="]
    for cp in cps:
        cmd = " | ".join(cp.command) if cp.command else "log only"
        act = f" | ACTION: {cp.action_required}" if cp.action_required else ""
        lines.append(f"  {cp.hhmm}  {cp.label:<22} {cmd}{act}")
    return "\n".join(lines)


def run_day(scan_every_min: int = 30, dry: bool = False, catch_up_min: int = 15) -> int:
    cps = plan_today(scan_every_min=scan_every_min)
    if dry:
        print(_describe(cps))
        return 0
    _append_log("")
    _append_log(_describe(cps))
    now = _now_ist()
    catch_up_s = max(0, int(catch_up_min)) * 60
    rc = 0
    for cp in cps:
        target = now.replace(hour=cp.minutes // 60, minute=cp.minutes % 60, second=0, microsecond=0)
        wait_s = (target - _now_ist()).total_seconds()
        if wait_s < 0:
            # A restart just after 09:16 must still perform the 09:16 check, not
            # silently skip the first wake of the day; a checkpoint hours old is
            # history and is skipped instead.
            if -wait_s > catch_up_s:
                _append_log(f"SKIP {cp.hhmm} {cp.label}: already past ({-wait_s / 60:.0f}m ago)")
                continue
            _append_log(f"CATCH_UP {cp.hhmm} {cp.label}: running {-wait_s / 60:.0f}m late")
            wait_s = 0
        if wait_s > 0:
            time.sleep(wait_s)
        rc = run_checkpoint(cp) or rc
    return rc


def run_once(at_hhmm: str, command: Sequence[str]) -> int:
    hh, mm = (int(x) for x in at_hhmm.split(":", 1))
    target = _now_ist().replace(hour=hh, minute=mm, second=0, microsecond=0)
    wait_s = (target - _now_ist()).total_seconds()
    if wait_s > 0:
        time.sleep(wait_s)
    return run_checkpoint(Checkpoint(hhmm=_hhmm(hh * 60 + mm), label="ONE_SHOT", command=tuple(command)))


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Session alarm clock (09:16 -> 15:35 IST).")
    ap.add_argument("--plan", action="store_true", help="print today's checkpoints")
    ap.add_argument("--run", action="store_true", help="wait for and execute today's checkpoints")
    ap.add_argument("--scan-every", type=int, default=30, help="minutes between flow scans")
    ap.add_argument("--catch-up", type=int, default=15, help="run a checkpoint missed by up to N minutes")
    ap.add_argument("--at", metavar="HH:MM", help="run one checkpoint at this time")
    ap.add_argument("cmd", nargs="*", help="command(s) for --at, e.g. radar")
    args = ap.parse_args(argv)

    if args.at:
        return run_once(args.at, args.cmd or ("radar",))
    if args.run:
        return run_day(scan_every_min=args.scan_every, catch_up_min=args.catch_up)
    print(_describe(plan_today(scan_every_min=args.scan_every)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
