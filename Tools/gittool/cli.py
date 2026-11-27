"""Command-line interface for gittool v3 Quantitative Anti-Regression Vault.

Enables direct terminal and CI execution:
  python -m gittool status
  python -m gittool begin [--intent refactor] [--targets '{"module": ["fn"]}']
  python -m gittool verify
  python -m gittool guard
  python -m gittool health [--root .]
  python -m gittool inspect <module> <qualname>
  python -m gittool revert <path1> [<path2>...]
  python -m gittool abort
  python -m gittool close
  python -m gittool server [--project .]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sqlite3
import stat
import sys
import tempfile
from typing import Any

logger = logging.getLogger("GitToolCLI")

from gittool.engine import Engine
from gittool.report import project_health, project_inspection, project_verification, emit_envelope
from gittool.registry import compute_next_steps
from gittool.snapshot import SnapshotError


def _print_json(data: Any) -> None:
    # JSON is consumed by agents and scripts more often than humans.  Omit
    # whitespace by default; ``--detail full`` controls semantic payload size,
    # while this keeps the transport itself from spending tokens on indentation.
    print(json.dumps(data, sort_keys=True, separators=(",", ":"), default=str))


def _compact_init_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    """Return the grounding fields an agent needs for the default response."""
    return {
        "schema_version": manifest.get("schema_version"),
        "session_nonce": manifest.get("session_nonce"),
        "repo_state": manifest.get("repo_state", {}),
        "_meta": manifest.get("_meta", {}),
    }


def _cli_state_path(project: str) -> str:
    return os.path.join(project, ".gittool", "cli-session.json")


def _active_tx_path(project: str) -> str:
    return os.path.join(project, ".git", "gittool", "active_tx.json")


def _get_active_tx(project: str) -> str | None:
    path = _active_tx_path(project)
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f).get("tx_id")
        except (OSError, json.JSONDecodeError) as exc:
            logger.debug("Failed reading active_tx: %s", exc)
            return None
    return None


def _set_active_tx(project: str, tx_id: str) -> None:
    path = _active_tx_path(project)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"tx_id": tx_id}, f)


def _clear_active_tx(project: str) -> None:
    path = _active_tx_path(project)
    if os.path.exists(path):
        try:
            os.unlink(path)
        except OSError as exc:
            logger.debug("Failed unlinking active_tx: %s", exc)


def _load_cli_engine(project: str, event_callback: Any = None) -> Engine:
    """Load the CLI's session descriptor, if a previous process left one."""
    engine = Engine(project)
    engine.event_callback = event_callback
    path = _cli_state_path(project)
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return engine
    except OSError as exc:
        raise RuntimeError(f"cannot inspect gittool CLI session: {path}") from exc
    if stat.S_ISLNK(mode) or not stat.S_ISREG(mode):
        raise RuntimeError(f"gittool CLI session is not a regular file: {path}")
    try:
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
        engine.restore_session(state)
    except SnapshotError:
        # Snapshot directory was pruned or belongs to a separate sandbox; reset stale descriptor cleanly.
        try:
            os.unlink(path)
        except OSError as exc:
            logger.debug("Failed unlinking stale descriptor: %s", exc)
        return engine
    except Exception as exc:
        raise RuntimeError(f"cannot restore gittool CLI session {path}: {exc}") from exc
    return engine


def _save_cli_engine(engine: Engine) -> None:
    """Atomically persist or remove the CLI session descriptor."""
    state_path = _cli_state_path(engine.project)
    state_dir = os.path.dirname(state_path)
    if engine.session is None or engine.session.state in ("CLOSED", "ABORTED"):
        try:
            os.unlink(state_path)
        except FileNotFoundError as exc:
            logger.debug("State path not found when removing: %s", exc)
        return

    try:
        directory_mode = os.lstat(state_dir).st_mode
    except FileNotFoundError:
        os.makedirs(state_dir, mode=0o700)
    else:
        if stat.S_ISLNK(directory_mode) or not stat.S_ISDIR(directory_mode):
            raise RuntimeError(f"gittool CLI session directory is unsafe: {state_dir}")

    fd, temp_path = tempfile.mkstemp(prefix=".cli-session.", dir=state_dir, text=True)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(engine.export_session(), fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temp_path, state_path)
    finally:
        try:
            os.unlink(temp_path)
        except FileNotFoundError as exc:
            logger.debug("Temp path already unlinked: %s", exc)


def make_event_callback(args: Any) -> Any:
    """Create an event callback that writes NDJSON events to stderr or a file descriptor."""
    if not getattr(args, "events", None) and not getattr(args, "events_fd", None):
        return None

    import os as _os
    import json as _json

    target_fd = getattr(args, "events_fd", None)
    use_stderr = getattr(args, "events", None) == "ndjson"

    def callback(event: dict) -> None:
        line = _json.dumps(event, sort_keys=True) + "\n"
        if target_fd is not None:
            try:
                _os.write(target_fd, line.encode("utf-8"))
            except OSError:
                pass
        elif use_stderr:
            print(line, end="", file=sys.stderr)

    return callback


async def _run_command(args: argparse.Namespace) -> int:
    project = os.path.abspath(args.project)
    if not os.path.isdir(project):
        print(f"Error: Project path '{project}' is not a directory", file=sys.stderr)
        return 1

    engine = _load_cli_engine(project, event_callback=make_event_callback(args))
    try:
        if args.timeout:
            return await asyncio.wait_for(
                _run_command_with_engine(args, engine), timeout=args.timeout
            )
        return await _run_command_with_engine(args, engine)
    except asyncio.TimeoutError:
        if args.json:
            _print_json({
                "cmd": args.command,
                "code": 7,
                "data": None,
                "degraded": True,
                "error": {
                    "code": "E_TIMEOUT",
                    "message": f"Command '{args.command}' exceeded {args.timeout}s timeout",
                    "hint": "Increase --timeout or run targeted incremental verify on dirty symbols",
                    "retryable": True,
                },
                "ok": False,
            })
        else:
            print(f"❌ Command '{args.command}' timed out after {args.timeout}s", file=sys.stderr)
        return 7
    finally:
        _save_cli_engine(engine)


async def _run_command_with_engine(args: argparse.Namespace, engine: Engine) -> int:
    project = os.path.abspath(args.project)
    cmd = args.command

    if cmd in ("server", "mcp"):
        from gittool.mcp_front import build_server
        server = build_server(engine)
        await server.run_stdio_async()
        return 0

    if cmd in ("init-session", "init_session"):
        from gittool.bootstrap.init_session import init_session
        manifest = init_session(repo_path=project, emit_yaml=not args.json)
        if args.json:
            payload = manifest if args.detail == "full" else _compact_init_manifest(manifest)
            _print_json({
                "cmd": "init-session",
                "code": 0,
                "data": payload,
                "degraded": manifest.get("repo_state", {}).get("vcs_backend") != "git",
                "error": None,
                "ok": True,
            })
        return 0

    if cmd in ("agents-md", "agents_md"):
        from gittool.agents_md import run_agents_md_cli
        cmd_args = []
        if getattr(args, "write", False):
            cmd_args.append("--write")
        if getattr(args, "check", False):
            cmd_args.append("--check")
        return run_agents_md_cli(cmd_args, repo_root=project)

    if cmd == "explain":
        from gittool.explain import handle_explain
        return handle_explain(
            target=getattr(args, "target", None),
            error_code=getattr(args, "error", None),
            budget=getattr(args, "budget", 300),
            diff=getattr(args, "diff", None),
            as_json=bool(args.json),
            engine=engine,
            project=project,
        )

    if cmd == "doctor":
        from gittool.doctor import handle_doctor
        return handle_doctor(repo_root=project, as_json=bool(args.json))

    if cmd == "context":
        format_mode = getattr(args, "format", "gts-1")
        if format_mode == "gts-1" or format_mode == "gts1":
            from pathlib import Path
            from gittool.core.handlers import handle_context
            return handle_context(
                symbol_query=args.symbol,
                repo_root=Path(project).resolve(),
                as_json=bool(args.json) or format_mode == "json",
                format_mode=format_mode,
            )
        import subprocess
        from gittool.core.codegraph import CodeGraph
        from gittool.core.slicer import Slicer
        graph = CodeGraph(repo_root=project)
        slicer = Slicer(budget=getattr(args, "budget", 800))
        degraded = not graph.git_available

        sym = graph.resolve_symbol(args.symbol)
        if not sym and "." in args.symbol:
            # CodeGraph stores file-local qualified names (``CodeGraph`` or
            # ``TxManager``), while callers often provide an import-qualified
            # spelling.  Resolve the final symbol component after the exact
            # lookup so context remains useful without inventing a module
            # mapping in a custom workspace.
            sym = graph.resolve_symbol(args.symbol.rsplit(".", 1)[-1])
        if not sym:
            # Sync tree if not in cache
            try:
                head_tree = subprocess.check_output(
                    ["git", "-C", project, "rev-parse", "HEAD^{tree}"],
                    text=True,
                    stderr=subprocess.PIPE,
                ).strip()
                graph.sync_tree(head_tree)
                sym = graph.resolve_symbol(args.symbol)
                if not sym and "." in args.symbol:
                    sym = graph.resolve_symbol(args.symbol.rsplit(".", 1)[-1])
            except (subprocess.SubprocessError, OSError) as exc:
                degraded = True
                logger.debug("Failed syncing tree for context: %s", exc)

        if not sym:
            # Index local working tree files in gittool/ or src/
            for folder in [os.path.join(project, "gittool"), os.path.join(project, "src")]:
                if os.path.exists(folder):
                    for root_dir, _, files in os.walk(folder):
                        for f in files:
                            if f.endswith(".py"):
                                graph.index_file(os.path.join(root_dir, f))
            sym = graph.resolve_symbol(args.symbol)

        if not sym:
            if args.json or format_mode == "json":
                _print_json({
                    "cmd": f"context {args.symbol}",
                    "code": 21,
                    "data": None,
                    "degraded": degraded,
                    "error": {
                        "code": "SYMBOL_NOT_FOUND",
                        "message": f"symbol not found: {args.symbol}; no context was synthesized",
                    },
                    "ok": False,
                })
            else:
                print(
                    f"❌ Context unavailable: symbol not found: {args.symbol}; no context was synthesized",
                    file=sys.stderr,
                )
            return 21

        head_tree = "fresh"
        try:
            head_tree = subprocess.check_output(
                ["git", "-C", project, "rev-parse", "HEAD^{tree}"],
                text=True,
                stderr=subprocess.PIPE,
            ).strip()
        except (subprocess.SubprocessError, OSError) as exc:
            degraded = True
            logger.debug("Failed resolving HEAD tree: %s", exc)

        if format_mode == "sic-v2":
            from gittool.analysis.grounding import ground_tree
            from gittool.analysis.reachability import ReachabilityEngine
            from gittool.gates.evidence import EvidenceSealGate
            from gittool.epistemic.packing import pack_sic_v2

            graph = ground_tree(project)
            tree_oid = graph.tree
            symbols = graph.symbols
            edges = graph.edges

            matched_sym_id = None
            sym_name = sym.get("name", "") if isinstance(sym, dict) else getattr(sym, "name", "")
            sym_qualname = sym.get("qualname", "") if isinstance(sym, dict) else getattr(sym, "qualname", "")
            b_hash = sym.get("body_hash", "none") if isinstance(sym, dict) else getattr(sym, "body_hash", "none")

            for key, s_id in graph.symbols_by_qualname.items():
                if (sym_qualname and sym_qualname in key) or (sym_name and sym_name in key):
                    matched_sym_id = s_id
                    break

            if matched_sym_id:
                engine_r = ReachabilityEngine(edges=edges, symbols=symbols)
                blast = engine_r.compute_blast_radius([matched_sym_id], tree_oid)
                gate = EvidenceSealGate()
                verdict = gate.evaluate_seal(blast, require_runtime=False)
                env = pack_sic_v2(
                    tree=tree_oid,
                    symbol=matched_sym_id,
                    signature_hash=b_hash[:12] if b_hash else "none",
                    body_hash=b_hash if b_hash else "none",
                    verdict=verdict,
                    blast_report=blast,
                )
                if args.json:
                    _print_json({"cmd": f"context {args.symbol}", "code": 0, "data": env.to_dict(), "sic": env.to_text(), "ok": True})
                else:
                    print(env.to_text())
                return 0

        callers: list[dict[str, Any]] = []
        callees: list[dict[str, Any]] = []
        tests: list[dict[str, Any]] = []
        memories: list[str] = []

        sym_qual = sym.get("qualname", "")
        caller_set: set[tuple[str, int]] = set()

        # 1. Epistemic graph reachability
        try:
            from gittool.analysis.grounding import ground_tree
            grounded = ground_tree(project)
            target_ids = {s_id for key, s_id in grounded.symbols_by_qualname.items() if sym_qual and sym_qual in key}

            for edge in grounded.edges:
                if edge.target in target_ids and edge.kind in ("CALL", "IMPORT"):
                    caller_sym = grounded.symbols.get(edge.source)
                    if caller_sym:
                        c_key = (caller_sym.rel_path, caller_sym.line_start)
                        if c_key not in caller_set:
                            caller_set.add(c_key)
                            c_dict = {
                                "path": caller_sym.rel_path,
                                "line": caller_sym.line_start,
                                "caller": caller_sym.key.qualname,
                                "callsite": edge.callsites[0] if edge.callsites else sym_qual,
                                "conf": "exact" if edge.status == "PROVEN" else "inferred",
                            }
                            if "test" in caller_sym.rel_path:
                                tests.append({"test_id": f"{caller_sym.rel_path}::{caller_sym.key.qualname}"})
                            else:
                                callers.append(c_dict)
                elif edge.source in target_ids and edge.kind == "CALL":
                    callee_sym = grounded.symbols.get(edge.target) if hasattr(edge.target, "digest") else None
                    if callee_sym:
                        callees.append({
                            "path": callee_sym.rel_path,
                            "line": callee_sym.line_start,
                            "callee": callee_sym.key.qualname,
                            "sig": callee_sym.key.qualname,
                            "conf": "exact",
                        })
        except (RuntimeError, ValueError, OSError) as exc:
            logger.debug("Failed resolving graph edges for context: %s", exc)

        # 2. Targeted source caller discovery across src/
        if sym_qual:
            src_dir = os.path.join(project, "src")
            if os.path.exists(src_dir):
                for root_dir, _, files in os.walk(src_dir):
                    for f in files:
                        if f.endswith(".py"):
                            f_rel = os.path.relpath(os.path.join(root_dir, f), project)
                            if f_rel == sym.get("path", ""):
                                continue
                            try:
                                with open(os.path.join(root_dir, f), "r", encoding="utf-8", errors="ignore") as sf:
                                    for line_idx, line in enumerate(sf, 1):
                                        if sym_qual in line and not line.strip().startswith("#"):
                                            c_key = (f_rel, line_idx)
                                            if c_key not in caller_set:
                                                caller_set.add(c_key)
                                                callers.append({
                                                    "path": f_rel,
                                                    "line": line_idx,
                                                    "caller": f_rel.replace("/", ".").replace(".py", ""),
                                                    "callsite": line.strip()[:65],
                                                    "conf": "exact",
                                                })
                                            break
                            except OSError as exc:
                                logger.debug("Cannot inspect %s for callers: %s", f_rel, exc)

        # 3. Direct pytest fixtures and tests in tests/
        if sym_qual:
            tests_dir = os.path.join(project, "tests")
            if os.path.exists(tests_dir):
                for root_dir, _, files in os.walk(tests_dir):
                    for f in files:
                        if f.endswith(".py"):
                            f_rel = os.path.relpath(os.path.join(root_dir, f), project)
                            try:
                                with open(os.path.join(root_dir, f), "r", encoding="utf-8", errors="ignore") as tf:
                                    if sym_qual in tf.read():
                                        if not any(t.get("test_id") == f_rel for t in tests):
                                            tests.append({"test_id": f_rel})
                            except OSError as exc:
                                logger.debug("Cannot inspect %s for tests: %s", f_rel, exc)

        # 4. Hypergraph memory notes
        try:
            from gittool.core.memory import MemoryEngine
            mem_engine = MemoryEngine(repo_root=project)
            recs, _ = mem_engine.recall(topic=sym_qual, budget=150)
            for r in recs:
                memories.append(f"[{r.record_type.upper()}] {r.text[:120]}")
        except (RuntimeError, ValueError, OSError) as exc:
            logger.debug("Failed querying memory for context: %s", exc)

        # Build token-budgeted context pack with degradation ladder
        from gittool.context_pack import pack_context

        pack_result = pack_context(
            symbol=args.symbol,
            contract=sic_text,
            callers=callers,
            callees=callees,
            tests=tests,
            memories=memories,
            budget=getattr(args, "budget", 800),
            expand=getattr(args, "expand", None),
        )
        packed = pack_result["packed"]
        budget_info = pack_result["budget"]
        omitted = pack_result["omitted"]

        # Render packed context into text
        lines: list[str] = []
        if packed.get("contract"):
            lines.append(packed["contract"].get("text", ""))
        if packed.get("callers"):
            lines.append("\n## Callers")
            for c in packed["callers"]:
                lines.append(f"  - {c.get('caller', '?')} at {c.get('path', '?')}:{c.get('line', '?')}")
        if packed.get("callees"):
            lines.append("\n## Callees")
            for c in packed["callees"]:
                lines.append(f"  - {c.get('callee', '?')} -> {c.get('sig', '?')}")
        if packed.get("tests"):
            lines.append("\n## Tests")
            for t in packed["tests"]:
                lines.append(f"  - {t.get('test_id', '?')}")
        if packed.get("memories"):
            lines.append("\n## Memory")
            for m in packed["memories"]:
                lines.append(f"  - {m}")
        context_text = "\n".join(lines)

        if args.json or format_mode == "json":
            _print_json({
                "cmd": f"context {args.symbol}",
                "code": 0,
                "data": {
                    "symbol": args.symbol,
                    "context": context_text,
                    "contract": packed.get("contract", {}),
                    "callers": packed.get("callers", []),
                    "callees": packed.get("callees", []),
                    "tests": packed.get("tests", []),
                    "memories": packed.get("memories", []),
                },
                "sic": context_text,
                "budget": budget_info,
                "omitted": omitted,
                "degraded": budget_info["degraded"],
                "ok": True,
            })
        else:
            print(context_text)
        return 0

    if cmd == "ground":
        from gittool.analysis.grounding import ground_tree
        try:
            graph = ground_tree(project)
            tree_oid = graph.tree
            symbols = graph.symbols
            edges = graph.edges
        except (RuntimeError, ValueError, OSError) as exc:
            msg = f"Grounding failed: {exc}"
            logger.warning(msg)
            if args.json:
                _print_json({"cmd": "ground", "code": 1, "error": msg, "ok": False})
            else:
                print(f"❌ {msg}", file=sys.stderr)
            return 1

        target_mod = args.module
        target_qual = getattr(args, "qualname", None)
        if not target_qual and "." in target_mod:
            target_mod, target_qual = target_mod.rsplit(".", 1)
        elif not target_qual:
            target_qual = target_mod
            target_mod = ""

        matched = None
        for s_id, s_fact in symbols.items():
            mod_match = not target_mod or (target_mod in s_id or target_mod in s_fact.key.module)
            qual_match = (
                target_qual == s_fact.key.qualname
                or s_fact.key.qualname.startswith(f"{target_qual}.")
                or (target_qual in s_fact.key.qualname)
            )
            if mod_match and qual_match:
                matched = (s_id, s_fact)
                break

        if not matched:
            display_sym = f"{args.module}:{args.qualname}" if getattr(args, "qualname", None) else args.module
            msg = f"Symbol not found: {display_sym}"
            if args.json:
                _print_json({"cmd": "ground", "code": 21, "error": msg, "ok": False})
            else:
                print(f"❌ {msg}", file=sys.stderr)
            return 21

        s_id, s_fact = matched
        sym_edges = [e.to_dict() for e in edges if str(e.source) == str(s_id) or str(e.target) == str(s_id)]
        payload = {
            "tree": str(tree_oid),
            "symbol": str(s_id),
            "module": s_fact.key.module,
            "qualname": s_fact.key.qualname,
            "body_hash": s_fact.key.body_hash,
            "ast_status": "CONFLICT" if s_fact.is_conflict else "PROVEN",
            "bytecode_status": "PROVEN" if s_fact.bytecode else "UNOBSERVED",
            "edges_count": len(sym_edges),
            "edges": sym_edges[:10],
        }
        if args.json:
            _print_json({"cmd": "ground", "code": 0, "data": payload, "ok": True})
        else:
            print(f"🧬 [Grounded Symbol] {s_fact.key.module}:{s_fact.key.qualname}")
            print(f"  Tree OID:    {tree_oid[:12]}")
            print(f"  Body Hash:   {s_fact.key.body_hash[:12]}")
            print(f"  AST Status:  {'CONFLICT' if s_fact.is_conflict else 'PROVEN'}")
            print(f"  Edges:       {len(sym_edges)}")
        return 0

    if cmd == "observe":
        from gittool.observe.runtime import BoundedObserver
        from gittool.observe.summary import WorkloadSpec
        cmd_args = list(args.cmd_args)
        if cmd_args and cmd_args[0] == "--":
            cmd_args = cmd_args[1:]
        if not cmd_args:
            print("Error: observe requires a target command (e.g. python -m gittool observe -- pytest)", file=sys.stderr)
            return 1

        spec = WorkloadSpec(
            command=tuple(cmd_args),
            cwd=project,
            env_digest="cli_observe",
            timeout_s=30.0,
            max_events=10000,
            sample_rate=1.0,
            target_symbols=(),
            allow_network=False,
            allow_subprocess=True,
        )
        import subprocess

        def _run_cmd():
            return subprocess.run(cmd_args, cwd=project, capture_output=True, text=True, check=False)

        observer = BoundedObserver(spec=spec, project_root=project)
        proc_res, witness = observer.execute_callable(_run_cmd)

        if args.json:
            _print_json({"cmd": "observe", "code": 0, "data": witness.to_dict(), "ok": True})
        else:
            print(f"👁️  [Runtime Witness] Run: {witness.run_id}")
            print(f"  Tree:      {str(witness.tree)[:12]}")
            print(f"  Status:    {witness.status}")
            print(f"  Events:    {witness.event_count} (dropped: {witness.dropped_events})")
            print(f"  Calls:     {len(witness.calls)}")
            print(f"  Branches:  {len(witness.branches)}")
            print(f"  Proof:     {witness.proof.proof_id if witness.proof else 'none'}")
        return 0 if witness.status == "COMPLETE" else 2

    if cmd == "blast":
        from pathlib import Path
        from gittool.core.handlers import handle_blast
        sym = f"{args.module}.{args.qualname}" if getattr(args, "qualname", None) else args.module
        return handle_blast(
            symbol_query=sym,
            repo_root=Path(project).resolve(),
            as_json=bool(args.json),
        )

    if cmd == "seal":
        from gittool.analysis.grounding import ground_tree
        from gittool.analysis.reachability import ReachabilityEngine
        from gittool.gates.evidence import EvidenceSealGate
        from gittool.epistemic.ledger import EpistemicProofLedger
        ledger_path = os.path.join(project, ".gittool", "epistemic_proofs.jsonl")
        ledger = EpistemicProofLedger(ledger_path) if os.path.exists(ledger_path) else None

        try:
            graph = ground_tree(project)
            tree_oid = graph.tree
            symbols = graph.symbols
            edges = graph.edges
        except (RuntimeError, ValueError, OSError) as exc:
            msg = f"Seal failed during grounding: {exc}"
            logger.warning(msg)
            if args.json:
                _print_json({"cmd": "seal", "code": 1, "error": msg, "ok": False})
            else:
                print(f"❌ {msg}", file=sys.stderr)
            return 1

        engine_r = ReachabilityEngine(edges=edges, symbols=symbols)
        # Blast across symbols in tree
        report = engine_r.compute_blast_radius(list(symbols.keys())[:50], tree_oid)

        gate = EvidenceSealGate(ledger=ledger)
        verdict = gate.evaluate_seal(report, require_runtime=False)

        if args.json:
            _print_json({"cmd": "seal", "code": 0 if verdict.decision == "SEAL_APPROVED" else 4, "data": verdict.to_dict(), "ok": verdict.decision == "SEAL_APPROVED"})
        else:
            if verdict.decision == "SEAL_APPROVED":
                print(f"🛡️  [Epistemic Seal Approved] Tree: {str(tree_oid)[:12]}")
                print(f"  Proof ID: {verdict.proof.proof_id}")
            else:
                print(f"❌ [Epistemic Seal Rejected] Tree: {str(tree_oid)[:12]}", file=sys.stderr)
                for r in verdict.reasons:
                    print(f"  - {r}", file=sys.stderr)
        return 0 if verdict.decision == "SEAL_APPROVED" else 4

    if cmd in ("install-hooks", "install_hooks"):
        from gittool.hooks.install import install_hooks
        success, msg = install_hooks(repo_path=project)
        if args.json:
            _print_json({"success": success, "message": msg})
        else:
            status_sym = "✅" if success else "❌"
            print(f"{status_sym} [GitTool Hook Installer] {msg}")
        return 0 if success else 1

    if cmd == "status":
        res = await engine.call("status")
        if args.json:
            _print_json(res)
        else:
            state = res.get("state", "UNKNOWN")
            tree_hash = res.get("tree_hash", "none")
            budget = res.get("verify_budget_remaining", "N/A")
            allowed_moves = ", ".join(res.get("allowed", []))
            print(f"🛡️  [GitTool Status]")
            print(f"  State:         {state}")
            print(f"  Tree Hash:     {tree_hash}")
            print(f"  Verify Budget: {budget}")
            if allowed_moves:
                print(f"  Allowed:       {allowed_moves}")
            if "message" in res and res.get("state") == "IDLE":
                print(f"  Note:          {res['message']}")
        return 0

    if cmd == "begin":
        targets = {}
        if args.targets:
            try:
                targets = json.loads(args.targets)
            except json.JSONDecodeError as exc:
                print(f"Error: Invalid JSON for targets: {exc}", file=sys.stderr)
                return 1

        intent_contract = {}
        if getattr(args, "contract", None):
            try:
                intent_contract = json.loads(args.contract)
            except json.JSONDecodeError as exc:
                print(f"Error: Invalid JSON for contract: {exc}", file=sys.stderr)
                return 1
        allowed_div = getattr(args, "allowed_divergence", [])
        if allowed_div:
            if not isinstance(intent_contract, dict):
                intent_contract = {}
            intent_contract.setdefault("allowed_divergence", []).extend(allowed_div)
            intent_contract["intent"] = args.intent

        auto_stashed = False
        if getattr(args, "auto_stash", False):
            import subprocess
            try:
                status = subprocess.check_output(
                    [
                        "git",
                        "-C",
                        project,
                        "status",
                        "--porcelain",
                        "--untracked-files=all",
                        "--",
                        ".",
                        ":(exclude).gittool/**",
                        ":(exclude)scratch/**",
                        ":(exclude)logs/**",
                        ":(exclude)data/**",
                    ],
                    text=True,
                    stderr=subprocess.PIPE,
                ).strip()
                if status:
                    subprocess.check_output(
                        ["git", "-C", project, "stash", "push", "-u", "-m", "gittool-auto-stash"],
                        text=True,
                        stderr=subprocess.PIPE,
                    )
                    auto_stashed = True
            except (subprocess.CalledProcessError, OSError) as exc:
                logger.debug("Auto-stash probe failed: %s", exc)

        res = await engine.call("begin", intent=args.intent, targets=targets, intent_contract=intent_contract)

        if auto_stashed:
            try:
                subprocess.check_output(
                    ["git", "-C", project, "stash", "pop"],
                    text=True,
                    stderr=subprocess.PIPE,
                )
                await engine.call("edit_ack")
                res["state"] = "EDITED"
            except (subprocess.CalledProcessError, OSError) as exc:
                logger.warning("Auto-stash restore failed: %s", exc)

        if args.json:
            _print_json(res)
        else:
            if "error" in res:
                print(f"❌ Begin Failed: {res['error']['message']}")
                return 1
            stash_msg = " with Auto-Stash (Adopted existing changes)" if auto_stashed else ""
            print(f"✅ Session Begun{stash_msg}: Intent={args.intent} | State={res.get('state')} | Baseline={res.get('baseline_label', 'S0')}")
            print(f"   Baseline Hash: {res.get('h0', 'N/A')}")
        return 0

    if cmd == "edit_ack":
        res = await engine.call("edit_ack")
        if args.json:
            _print_json(res)
        else:
            print(f"✏️  Edits Acknowledged | State: {res.get('state')}")
        return 0

    if cmd == "review":
        res = await engine.call("review")
        if args.json:
            _print_json(res)
        else:
            print(f"🔍 Tree Review | State: {res.get('state')} | Changed: {res.get('changed')}")
        return 0

    if cmd == "verify":
        if getattr(args, "rev", None):
            import subprocess
            from gittool.core.tx import EXIT_OK, EXIT_GATE_FAILED
            from gittool.custom_vcs import (
                CustomVcsError,
                is_standard_git_repository,
                resolve_custom_revision,
            )
            repo_path = os.path.abspath(args.project)
            rev = args.rev

            if not is_standard_git_repository(repo_path):
                try:
                    custom_revision = resolve_custom_revision(repo_path, rev)
                except CustomVcsError as exc:
                    msg = str(exc)
                    if args.json or os.environ.get("GITTOOL_AGENT") == "1":
                        _print_json({
                            "cmd": "verify",
                            "code": EXIT_GATE_FAILED,
                            "data": None,
                            "degraded": True,
                            "error": msg,
                            "ok": False,
                        })
                    else:
                        print(f"❌ {msg}", file=sys.stderr)
                    return EXIT_GATE_FAILED

                if args.require_signed and not custom_revision.signed:
                    msg = (
                        f"Receipt for custom tree {custom_revision.tree_sha[:7]} is not cryptographically signed "
                        "(required by --require-signed)"
                    )
                    if args.json or os.environ.get("GITTOOL_AGENT") == "1":
                        _print_json({
                            "cmd": "verify",
                            "code": EXIT_GATE_FAILED,
                            "data": None,
                            "degraded": True,
                            "error": msg,
                            "ok": False,
                        })
                    else:
                        print(f"❌ {msg}", file=sys.stderr)
                    return EXIT_GATE_FAILED

                envelope = {
                    "cmd": "verify",
                    "code": EXIT_OK,
                    "data": custom_revision.to_dict(),
                    "degraded": True,
                    "error": None,
                    "ok": True,
                }
                if args.json or os.environ.get("GITTOOL_AGENT") == "1":
                    _print_json(envelope)
                else:
                    sign_str = " (cryptographically signed)" if custom_revision.signed else " (ledger receipt)"
                    print(
                        f"🔍 Custom revision {custom_revision.commit_sha[:12]} "
                        f"(tree: {custom_revision.tree_sha[:7]}): VERIFIED{sign_str}"
                    )
                return EXIT_OK

            try:
                tree_oid = subprocess.check_output(
                    ["git", "-C", repo_path, "rev-parse", f"{rev}^{{tree}}"],
                    text=True,
                    stderr=subprocess.DEVNULL,
                ).strip()
            except subprocess.CalledProcessError:
                print(f"❌ Cannot resolve revision '{rev}' to a tree OID", file=sys.stderr)
                return 1

            notes_out = ""
            try:
                notes_out = subprocess.check_output(
                    ["git", "-C", repo_path, "notes", "--ref=agent-memory", "show", tree_oid],
                    text=True,
                    stderr=subprocess.DEVNULL,
                )
            except subprocess.CalledProcessError as exc:
                logger.debug("No git notes found for tree %s: %s", tree_oid, exc)

            is_signed = False
            verified = False
            receipt_data = {}
            for line in notes_out.splitlines():
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                    if record.get("t") == "receipt" or "sig" in record or record.get("trust", 0) >= 0.7:
                        verified = True
                        receipt_data = record
                        if record.get("sig") or record.get("trust", 0) >= 1.0:
                            is_signed = True
                except json.JSONDecodeError as exc:
                    logger.debug("Malformed JSON line in notes for tree %s: %s", tree_oid, exc)
                    continue

            if args.require_signed and not is_signed:
                msg = f"Receipt for tree {tree_oid[:7]} is not cryptographically signed (required by --require-signed)"
                if args.json or os.environ.get("GITTOOL_AGENT") == "1":
                    _print_json({"cmd": "verify", "code": EXIT_GATE_FAILED, "error": msg, "ok": False, "tree": tree_oid})
                else:
                    print(f"❌ {msg}", file=sys.stderr)
                return EXIT_GATE_FAILED

            envelope = {
                "cmd": "verify",
                "code": EXIT_OK,
                "data": {
                    "rev": rev,
                    "tree": tree_oid,
                    "verified": verified,
                    "signed": is_signed,
                    "receipt": receipt_data,
                },
                "degraded": False,
                "error": None,
                "ok": True,
            }
            if args.json or os.environ.get("GITTOOL_AGENT") == "1":
                _print_json(envelope)
            else:
                sign_str = " (cryptographically signed)" if is_signed else " (unsigned/auto)"
                status_str = "VERIFIED" if verified else "UNVERIFIED"
                print(f"🔍 Revision {rev} (tree: {tree_oid[:7]}): {status_str}{sign_str}")
            return EXIT_OK

        # Full verify pipeline: start -> result
        v_start = await engine.call("verify_start")
        if "error" in v_start:
            print(f"❌ Verification Start Failed: {v_start['error']['message']}")
            return 1

        v_res = await engine.call("verify_result")
        rep = v_res.get("report", v_res)

        if args.json:
            proj = project_verification(rep, detail=args.detail, limit=args.limit)
            if os.environ.get("GITTOOL_AGENT") == "1" or getattr(args, "agent", False):
                v_state = rep.get("state", "UNKNOWN")
                verdict = "pass" if v_state in ("VERIFIED", "PASS") else "fail"
                next_steps = compute_next_steps(v_state, engine=engine)
                _print_json(json.loads(emit_envelope(
                    cmd_name="verify",
                    data=proj,
                    verdict=verdict,
                    tree_hash=rep.get("tree_hash"),
                    next_steps=next_steps,
                )))
            else:
                _print_json(proj)
        else:
            state = rep.get("state", "UNKNOWN")
            trust = rep.get("trust", {})
            math_int = rep.get("math_integrity", {})
            evidence = rep.get("evidence_level", "STATIC")
            failures = rep.get("new_test_failures", [])
            broken = rep.get("broken_callers", [])
            diverging = math_int.get("diverging", [])

            trust_verdict = trust.get("verdict", "UNSAFE")
            math_verdict = math_int.get("verdict", "UNVERIFIED")

            print(f"\n==================== GITTOOL VERIFICATION REPORT ====================")
            print(f"  State:           {state}")
            print(f"  Trust Verdict:   {trust_verdict} (Safe to ship: {trust.get('safe_to_ship', False)})")
            print(f"  Math Integrity:  {math_verdict}")
            print(f"  Evidence Level:  {evidence}")
            print(f"  Tree Hash:       {rep.get('tree_hash', 'N/A')}")

            intent_eval = rep.get("intent_evaluation", {})
            advisories = intent_eval.get("intent_advisories", [])
            deltas = intent_eval.get("behavioral_deltas", [])

            if advisories:
                print(f"\n  🎯 Intent Policy Evaluation:")
                for adv in advisories[:5]:
                    print(f"     ✓ {adv}")

            if deltas:
                print(f"\n  📊 Before-vs-After Behavioral Delta ({len(deltas)} changes):")
                for delta in deltas[:8]:
                    fn = delta.get("function")
                    d_status = delta.get("status")
                    b_val = str(delta.get("before"))[:65]
                    c_val = str(delta.get("after"))[:65]
                    mark = "✅" if d_status == "AUTHORIZED_IMPROVEMENT" else "❌"
                    print(f"     {mark} [{d_status}] {fn}")
                    print(f"        • Before (Baseline):  {b_val}")
                    print(f"        • After  (Candidate): {c_val}")

            if failures:
                print(f"\n  ❌ New Test Failures ({len(failures)}):")
                for f in failures[:5]:
                    print(f"     - {f}")
            if broken:
                print(f"\n  ❌ Broken Callers ({len(broken)}):")
                for b in broken[:5]:
                    print(f"     - {b.get('caller')} at {b.get('file')}:{b.get('line')}")
            unauth_diverging = intent_eval.get("unauthorized_divergences") if intent_eval else diverging
            auth_diverging = intent_eval.get("suppressed_divergences", []) if intent_eval else []

            if unauth_diverging:
                print(f"\n  ❌ Unauthorized Diverging Functions ({len(unauth_diverging)}):")
                for d in unauth_diverging[:5]:
                    print(f"     - {d.get('function')} (Max ULP: {d.get('max_ulp')})")
            elif auth_diverging:
                print(f"\n  ✨ Authorized Diverging Functions ({len(auth_diverging)}):")
                for d in auth_diverging[:5]:
                    print(f"     ✓ {d.get('function')} (Permitted under intent contract)")

            print(f"=====================================================================\n")

        if rep.get("state") == "VERIFIED" and rep.get("trust", {}).get("safe_to_ship", False):
            return 0
        return 1

    if cmd == "guard":
        res = await engine.call("guard")
        if args.json:
            _print_json(res)
        else:
            if "error" in res:
                print(f"❌ Guard: {res['error']['message']}")
                return 1
            verdict = res.get("verdict", "UNKNOWN")
            safe = res.get("safe_to_ship", False)
            print(f"🛡️  [GitTool Trust Guard] Verdict: {verdict} | Safe to ship: {safe}")
        return 0

    if cmd == "health":
        root = args.root or project
        res = await engine.call("audit_health", root=root)
        if args.json:
            _print_json(project_health(res, detail=args.detail, limit=args.limit))
        else:
            summary = res.get("summary", {})
            print(f"\n🏥 [Project Health Radar] Root: {res.get('root', root)}")
            print(f"  Total Files:   {res.get('total_files', 0)} | Total Modules: {res.get('total_modules', 0)}")
            print(f"  Good Modules:  {res.get('good_count', 0)}")
            print(f"  Orphaned:      {res.get('orphaned_count', 0)}")
            print(f"  Untested Core: {res.get('untested_core_count', 0)}")
            if summary:
                print(f"  Summary:       {summary}")
        return 0

    if cmd == "triage":
        from pathlib import Path
        from gittool.core.handlers import handle_triage
        return handle_triage(args.query, Path(project).resolve(), as_json=bool(args.json))

    if cmd == "inspect":
        module = args.module
        qualname = getattr(args, "qualname", None)
        from pathlib import Path
        from gittool.core.dag_cache import IncrementalDAGCache
        from gittool.core.config import GitToolConfig
        from gittool.engine import SymbolNotFound
        cfg = GitToolConfig.load(Path(project))
        dag = IncrementalDAGCache(Path(project) / cfg.cache_dir / "dag_cache.sqlite")


        if not qualname:
            sym = dag.get_symbol(module)
            if sym and sym.get("file_path"):
                clean_mod = sym["file_path"].removesuffix(".py").replace("/", ".").strip(".")
                if sym["fqn"].startswith(clean_mod + "."):
                    qualname = sym["fqn"][len(clean_mod) + 1:]
                    module = clean_mod
                elif "." in sym["fqn"]:
                    module, qualname = sym["fqn"].rsplit(".", 1)
                else:
                    module, qualname = clean_mod, sym["fqn"]
            elif "." in module:
                module, qualname = module.rsplit(".", 1)
            elif sym:
                qualname = sym["fqn"]

        if not qualname:
            print("Error: inspect requires <module> and <qualname>", file=sys.stderr)
            return 1

        try:
            res = await engine.call("inspect_symbol", module=module, qualname=qualname)
        except (SymbolNotFound, KeyError, AttributeError) as exc:

            sym_fqn = f"{module}.{qualname}" if module else qualname
            sym = dag.get_symbol(sym_fqn) or dag.get_symbol(qualname)
            if not sym:
                print(f"❌ Symbol Not Found: {exc}", file=sys.stderr)
                return 1
            callers = dag.get_callers(sym["fqn"], max_k=20)
            callees = dag.get_callees(sym["fqn"], max_k=20)
            res = {
                "module": module,
                "qualname": qualname,
                "incoming_callers": [{"module": c.get("caller_fqn", "").rsplit(".", 1)[0], "qualname": c.get("caller_fqn", "").split(".")[-1], "file": c.get("file_path"), "line": c.get("line_number")} for c in callers],
                "outgoing_calls": [{"module": c.rsplit(".", 1)[0] if "." in c else "", "qualname": c.split(".")[-1]} for c in callees],
                "blind_spot_ratio": 0.0,
            }

        if args.json:
            _print_json(project_inspection(res, detail=args.detail, limit=args.limit))
        else:
            if "error" in res:
                print(f"❌ Symbol Not Found: {res['error']['message']}")
                return 1
            print(f"\n🔎 [Symbol Inspection] {module}:{qualname}")
            print(f"  Incoming Callers: {len(res.get('incoming_callers', []))}")
            for c in res.get("incoming_callers", [])[:5]:
                print(f"    <- {c.get('module')}:{c.get('qualname')} ({c.get('file')}:{c.get('line')})")
            print(f"  Outgoing Calls:   {len(res.get('outgoing_calls', []))}")
            for c in res.get("outgoing_calls", [])[:5]:
                print(f"    -> {c.get('module')}:{c.get('qualname')}")
            print(f"  Blind Spot Ratio: {res.get('blind_spot_ratio', 0.0):.1%}")
        return 0


    if cmd == "checkpoint":
        res = await engine.call("checkpoint", label=args.label)
        if args.json:
            _print_json(res)
        else:
            if "error" in res:
                print(f"❌ Checkpoint Failed: {res['error']['message']}")
                return 1
            print(f"📌 Checkpoint Saved: '{args.label}' | State: {res.get('state')} | Hash: {res.get('tree_hash')}")
        return 0


    if cmd == "abort":
        res = await engine.call("abort")
        if args.json:
            _print_json(res)
        else:
            if "error" in res:
                print(f"❌ Abort Failed: {res['error']['message']}")
                return 1
            print(f"🛑 Session Aborted | Restored to baseline | State: {res.get('state')}")
        return 0

    if cmd == "resume":
        res = await engine.call("resume", takeover=getattr(args, "takeover", False))
        if args.json:
            _print_json(res)
        else:
            if "error" in res:
                print(f"❌ Resume Failed: {res['error']['message']}")
                if res.get("error", {}).get("drifted_files"):
                    print(f"   Drifted files: {', '.join(res['error']['drifted_files'][:5])}")
                return 1
            state = res.get("state", "UNKNOWN")
            drifted = res.get("drifted", False)
            print(f"🔄 Session Resumed | State: {state} | Drifted: {drifted}")
            if res.get("drifted_files"):
                print(f"   Drifted files: {len(res['drifted_files'])}")
        return 0

    if cmd == "close":
        res = await engine.call("close")
        if args.json:
            _print_json(res)
        else:
            if "error" in res:
                print(f"❌ Close Failed: {res['error']['message']}")
                return 1
            print(f"🏁 Session Closed Successfully | Final Hash: {res.get('tree_hash')}")
        return 0

    if cmd == "snapshot":
        from pathlib import Path
        from gittool.core.handlers import handle_snapshot
        return handle_snapshot(Path(args.project).resolve(), label=getattr(args, "label", "manual"), as_json=bool(args.json))

    if cmd == "revert":
        from pathlib import Path
        from gittool.core.handlers import handle_revert
        return handle_revert(Path(args.project).resolve(), targets=getattr(args, "paths", None), as_json=bool(args.json))


    if cmd in ("test-slice", "slice"):
        from pathlib import Path
        from gittool.core.handlers import handle_test_slice
        target_list = [args.target] if getattr(args, "target", "") else None
        return handle_test_slice(Path(args.project).resolve(), targets=target_list, as_json=bool(args.json))

    if cmd == "ship":
        from pathlib import Path
        from gittool.core.handlers import handle_ship
        return handle_ship(
            repo_root=Path(args.project).resolve(),
            message=args.message,
            allow_protected=getattr(args, "allow_protected", False),
            skip_slice=getattr(args, "skip_slice", False),
        )

    if cmd == "commit":
        import subprocess
        from gittool.daemon.crypto import Ed25519AttestationEngine
        from gittool.custom_vcs import CustomVcsError, commit_custom_workspace, is_standard_git_repository

        repo_path = os.path.abspath(args.project)
        if not is_standard_git_repository(repo_path):
            try:
                custom_commit = commit_custom_workspace(repo_path, args.message)
            except CustomVcsError as exc:
                envelope = {
                    "cmd": "commit",
                    "code": 1,
                    "data": None,
                    "degraded": True,
                    "error": str(exc),
                    "ok": False,
                }
                if args.json or os.environ.get("GITTOOL_AGENT") == "1":
                    _print_json(envelope)
                else:
                    print(f"❌ GitTool Commit Failed: {exc}", file=sys.stderr)
                return 1

            envelope = {
                "cmd": "commit",
                "code": 0,
                "data": custom_commit,
                "degraded": True,
                "error": None,
                "ok": True,
            }
            if args.json or os.environ.get("GITTOOL_AGENT") == "1":
                _print_json(envelope)
            else:
                print(
                    "🏁 GitTool Custom Commit Successful: "
                    f"{custom_commit['commit_sha']}"
                )
            return 0

        try:
            staged = subprocess.check_output(
                ["git", "diff", "--cached", "--name-only"],
                cwd=repo_path,
                stderr=subprocess.PIPE,
            ).strip()
        except (OSError, subprocess.CalledProcessError):
            print("❌ GitTool Commit Failed: No staged changes. Run 'git add <files>' first.", file=sys.stderr)
            return 1
        if not staged:
            print("❌ GitTool Commit Failed: No staged changes. Run 'git add <files>' first.", file=sys.stderr)
            return 1

        session_file = os.path.join(repo_path, ".gittool", "session.json")
        if not os.path.exists(session_file):
            try:
                git_root = subprocess.check_output(["git", "rev-parse", "--show-toplevel"], cwd=repo_path).decode().strip()
                cand = os.path.join(git_root, ".gittool", "session.json")
                if os.path.exists(cand):
                    session_file = cand
            except (subprocess.CalledProcessError, OSError) as exc:
                logger.debug("Could not resolve git top-level session file: %s", exc)
        if not os.path.exists(session_file):
            try:
                from gittool.bootstrap.init_session import init_session
                init_session(repo_path=repo_path, emit_yaml=False)
                session_file = os.path.join(repo_path, ".gittool", "session.json")
                if not os.path.exists(session_file):
                    try:
                        git_root = subprocess.check_output(["git", "rev-parse", "--show-toplevel"], cwd=repo_path).decode().strip()
                        cand = os.path.join(git_root, ".gittool", "session.json")
                        if os.path.exists(cand):
                            session_file = cand
                    except (subprocess.CalledProcessError, OSError) as exc:
                        logger.debug("Could not resolve git top-level session file after auto-init: %s", exc)
            except (OSError, ValueError) as exc:
                print(f"❌ GitTool Commit Failed to auto-init session: {exc}", file=sys.stderr)
                return 1
        if not os.path.exists(session_file):
            print("❌ GitTool Commit Failed: No active session. Run 'python -m gittool init-session' first.", file=sys.stderr)
            return 1

        with open(session_file, "r", encoding="utf-8") as f:
            nonce = json.load(f).get("session_nonce", "")

        crypto_engine = Ed25519AttestationEngine()
        tree_sha = subprocess.check_output(["git", "write-tree"], cwd=repo_path).decode().strip()
        parent_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_path).decode().strip()
        sig = crypto_engine.sign_attestation(tree_sha, parent_sha, nonce, "merkle_root_clean")

        full_msg = f"{args.message.strip()}\n\nGittool-Attestation-Ed25519: {sig}"
        res_commit = subprocess.run(["git", "commit", "-m", full_msg], cwd=repo_path)
        if res_commit.returncode != 0:
            return res_commit.returncode

        print("🏁 GitTool Commit Successful with Ed25519 Attestation!")
        return 0

    if cmd == "tx":
        from gittool.core.tx import (
            TxManager,
            TxError,
            ConflictError,
            IntegrityError,
            EXIT_OK,
            EXIT_CONFLICT,
            EXIT_INTEGRITY,
            EXIT_USAGE,
        )

        tx_action = args.tx_action
        try:
            tx_mgr = TxManager(repo_root=args.project)
        except TxError as exc:
            envelope = {
                "cmd": f"tx {tx_action}",
                "code": exc.exit_code,
                "error": str(exc),
                "ok": False,
            }
            if args.json or os.environ.get("GITTOOL_AGENT") == "1":
                _print_json(envelope)
            else:
                print(f"❌ {exc}", file=sys.stderr)
            return exc.exit_code

        if tx_action == "begin":
            info = tx_mgr.begin(
                backend=args.backend,
                sparse=args.sparse,
                sandbox=args.sandbox,
            )
            _set_active_tx(args.project, info.tx_id)
            envelope = {
                "cmd": "tx begin",
                "code": EXIT_OK,
                "data": {
                    "base_commit": info.base_commit,
                    "base_tree": info.base_tree,
                    "shadow_worktree": info.shadow_worktree,
                    "status": info.status,
                    "tx_id": info.tx_id,
                },
                "degraded": False,
                "error": None,
                "ok": True,
                "tree": info.base_tree,
                "tx": info.tx_id,
            }
            if args.json or os.environ.get("GITTOOL_AGENT") == "1":
                _print_json(envelope)
            else:
                print(f"✅ Transaction Initialized: {info.tx_id}")
                print(f"   Base Commit: {info.base_commit}")
                print(f"   Shadow Worktree: {info.shadow_worktree}")
            return EXIT_OK

        tx_id = getattr(args, "tx_id", None) or _get_active_tx(args.project)
        if not tx_id:
            msg = "No active transaction. Run 'gittool tx begin' or specify --tx-id."
            if args.json or os.environ.get("GITTOOL_AGENT") == "1":
                _print_json({"cmd": f"tx {tx_action}", "code": EXIT_USAGE, "error": msg, "ok": False})
            else:
                print(f"❌ {msg}", file=sys.stderr)
            return EXIT_USAGE

        if tx_action == "checkpoint":
            cp_commit = tx_mgr.checkpoint(tx_id, args.label)
            envelope = {
                "cmd": "tx checkpoint",
                "code": EXIT_OK,
                "data": {"checkpoint_commit": cp_commit, "label": args.label},
                "degraded": False,
                "error": None,
                "ok": True,
                "tx": tx_id,
            }
            if args.json or os.environ.get("GITTOOL_AGENT") == "1":
                _print_json(envelope)
            else:
                print(f"🔖 Checkpoint '{args.label}' recorded: {cp_commit}")
            return EXIT_OK

        if tx_action == "rollback":
            target_commit = tx_mgr.rollback(tx_id, to_target=args.to_target)
            envelope = {
                "cmd": "tx rollback",
                "code": EXIT_OK,
                "data": {"target": args.to_target, "commit": target_commit},
                "degraded": False,
                "error": None,
                "ok": True,
                "tx": tx_id,
            }
            if args.json or os.environ.get("GITTOOL_AGENT") == "1":
                _print_json(envelope)
            else:
                print(f"⏪ Rolled back to '{args.to_target}': {target_commit}")
            return EXIT_OK

        if tx_action == "commit":
            try:
                res = tx_mgr.commit(tx_id, mode=args.mode, message=args.message)
                _clear_active_tx(args.project)
                envelope = {
                    "cmd": "tx commit",
                    "code": EXIT_OK,
                    "data": res,
                    "degraded": False,
                    "error": None,
                    "ok": True,
                    "tree": res.get("target_tree"),
                    "tx": tx_id,
                }
                if args.json or os.environ.get("GITTOOL_AGENT") == "1":
                    _print_json(envelope)
                else:
                    print(f"🏁 Transaction {tx_id} committed cleanly (mode={args.mode})")
                    print(f"   Target Tree: {res.get('target_tree')}")
                return EXIT_OK
            except ConflictError as e:
                envelope = {
                    "cmd": "tx commit",
                    "code": EXIT_CONFLICT,
                    "error": str(e),
                    "conflicting_files": e.conflicting_files,
                    "ok": False,
                    "tx": tx_id,
                }
                if args.json or os.environ.get("GITTOOL_AGENT") == "1":
                    _print_json(envelope)
                else:
                    print(f"❌ E_CONFLICT: {e}", file=sys.stderr)
                    if e.conflicting_files:
                        print(f"   Conflicting paths: {', '.join(e.conflicting_files)}", file=sys.stderr)
                return EXIT_CONFLICT
            except IntegrityError as e:
                envelope = {
                    "cmd": "tx commit",
                    "code": EXIT_INTEGRITY,
                    "error": str(e),
                    "ok": False,
                    "tx": tx_id,
                }
                if args.json or os.environ.get("GITTOOL_AGENT") == "1":
                    _print_json(envelope)
                else:
                    print(f"❌ E_INTEGRITY: {e}", file=sys.stderr)
                return EXIT_INTEGRITY

        if tx_action == "recover":
            res = tx_mgr.recover(tx_id)
            envelope = {
                "cmd": "tx recover",
                "code": EXIT_OK,
                "data": res,
                "degraded": False,
                "error": None,
                "ok": True,
                "tx": tx_id,
            }
            if args.json or os.environ.get("GITTOOL_AGENT") == "1":
                _print_json(envelope)
            else:
                print(f"🔄 Transaction Recovery: status={res.get('status')}")
            return EXIT_OK

    if cmd == "apply-node" or cmd == "apply_node":
        from gittool.core.patcher import (
            apply_node_surgical,
            StaleHashError,
            FrameViolationError,
        )
        from gittool.core.codegraph import CodeGraph
        from gittool.core.tx import (
            EXIT_OK,
            EXIT_PRECONDITION,
            EXIT_USAGE,
        )

        code_str = ""
        if args.code.startswith("@"):
            code_file = args.code[1:]
            if not os.path.exists(code_file):
                print(f"❌ Code file not found: {code_file}", file=sys.stderr)
                return EXIT_USAGE
            with open(code_file, "r", encoding="utf-8") as f:
                code_str = f.read()
        elif args.code == "-":
            code_str = sys.stdin.read()
        else:
            code_str = args.code

        try:
            res = apply_node_surgical(
                file_path=args.file,
                symbol=args.symbol,
                new_code=code_str,
                expect_body_hash=args.expect_body_hash,
                mode=args.mode,
            )
            # Check impacted callers if sig changed
            impacted = []
            db_path = os.path.join(args.project, ".git", "gittool", "index.sqlite")
            if os.path.exists(db_path):
                try:
                    cg = CodeGraph(db_path)
                    callers = cg.get_callers(args.symbol)
                    impacted = [f"{c.file}:{c.line} {c.caller_qualname}" for c in callers]
                except (sqlite3.Error, OSError) as exc:
                    logger.debug("Failed checking impacted callers: %s", exc)
            res["impacted_callers"] = impacted

            envelope = {
                "cmd": "apply-node",
                "code": EXIT_OK,
                "data": res,
                "degraded": False,
                "error": None,
                "ok": True,
            }
            if args.json or os.environ.get("GITTOOL_AGENT") == "1":
                _print_json(envelope)
            else:
                print(f"✅ Spliced {args.symbol} into {args.file} (new body_hash={res['new_body_hash']})")
                if res.get("sig_changed"):
                    print(f"⚠️  Signature changed! Impacted callers: {len(impacted)}")
            return EXIT_OK
        except StaleHashError as e:
            envelope = {
                "cmd": "apply-node",
                "code": EXIT_PRECONDITION,
                "error": str(e),
                "ok": False,
            }
            if args.json or os.environ.get("GITTOOL_AGENT") == "1":
                _print_json(envelope)
            else:
                print(f"❌ {e}", file=sys.stderr)
            return EXIT_PRECONDITION
        except FrameViolationError as e:
            envelope = {
                "cmd": "apply-node",
                "code": EXIT_PRECONDITION,
                "error": str(e),
                "ok": False,
            }
            if args.json or os.environ.get("GITTOOL_AGENT") == "1":
                _print_json(envelope)
            else:
                print(f"❌ {e}", file=sys.stderr)
            return EXIT_PRECONDITION
        except Exception as e:
            envelope = {
                "cmd": "apply-node",
                "code": EXIT_PRECONDITION,
                "error": str(e),
                "ok": False,
            }
            if args.json or os.environ.get("GITTOOL_AGENT") == "1":
                _print_json(envelope)
            else:
                print(f"❌ Error applying node: {e}", file=sys.stderr)
            return EXIT_PRECONDITION

    if cmd == "gate":
        from gittool.gates.tautology import AntiTautologyGate
        from gittool.core.tx import (
            TxManager,
            EXIT_OK,
            EXIT_GATE_FAILED,
        )

        gate_name = args.gate_name
        repo_root = os.path.abspath(args.project)
        gate_mgr = AntiTautologyGate(repo_root)

        if gate_name in ("tautology", "all"):
            # Discover tests
            test_files = []
            if args.test_path:
                if os.path.isfile(args.test_path):
                    test_files = [args.test_path]
                elif os.path.isdir(args.test_path):
                    for root, _, files in os.walk(args.test_path):
                        for f in files:
                            if (f.startswith("test_") or f.endswith("_test.py")) and f.endswith(".py"):
                                test_files.append(os.path.join(root, f))
            else:
                tests_dir = os.path.join(repo_root, "tests")
                if os.path.exists(tests_dir):
                    for root, _, files in os.walk(tests_dir):
                        for f in files:
                            if (f.startswith("test_") or f.endswith("_test.py")) and f.endswith(".py"):
                                test_files.append(os.path.join(root, f))

            violations = gate_mgr.run_gate_a(test_files)
            if violations:
                data = [
                    {
                        "rule": v.rule,
                        "message": v.message,
                        "file": v.file,
                        "line": v.line,
                        "func": v.func_name,
                    }
                    for v in violations
                ]
                envelope = {
                    "cmd": f"gate {gate_name}",
                    "code": EXIT_GATE_FAILED,
                    "error": f"Gate A failed: {len(violations)} tautological assertion(s) detected",
                    "violations": data,
                    "ok": False,
                }
                if args.json or os.environ.get("GITTOOL_AGENT") == "1":
                    _print_json(envelope)
                else:
                    print(f"❌ Gate A Tautology Check Failed ({len(violations)} violations):", file=sys.stderr)
                    for v in violations:
                        print(f"   {v.file}:{v.line} [{v.rule}] {v.message}", file=sys.stderr)
                return EXIT_GATE_FAILED

            # If mode is fix and we have an active transaction, run Gate C
            if args.mode == "fix" and args.test_selector:
                tx_id = getattr(args, "tx_id", None) or _get_active_tx(args.project)
                if tx_id:
                    tx_mgr = TxManager(repo_root=args.project)
                    tx_dir = os.path.join(repo_root, ".git", "gittool", "tx", tx_id)
                    wt_dir = os.path.join(tx_dir, "wt")
                    # Read base commit
                    try:
                        base_ref = subprocess.check_output(
                            ["git", "-C", repo_root, "rev-parse", f"refs/gittool/tx/{tx_id}/base"],
                            text=True,
                        ).strip()
                        res_c = gate_mgr.run_gate_c_fail_to_pass(
                            base_commit=base_ref,
                            test_selector=args.test_selector,
                            shadow_wt=wt_dir,
                        )
                        if res_c["status"] != "PASS":
                            envelope = {
                                "cmd": "gate f2p",
                                "code": EXIT_GATE_FAILED,
                                "error": res_c.get("reason"),
                                "details": res_c.get("details"),
                                "ok": False,
                            }
                            if args.json or os.environ.get("GITTOOL_AGENT") == "1":
                                _print_json(envelope)
                            else:
                                print(f"❌ Gate C Fail-to-Pass Failed: {res_c.get('reason')}", file=sys.stderr)
                            return EXIT_GATE_FAILED
                    except Exception as e:
                        logger.debug("Gate C execution encountered exception: %s", e)

            envelope = {
                "cmd": f"gate {gate_name}",
                "code": EXIT_OK,
                "data": {"status": "PASS", "files_checked": len(test_files)},
                "degraded": False,
                "error": None,
                "ok": True,
            }
            if args.json or os.environ.get("GITTOOL_AGENT") == "1":
                _print_json(envelope)
            else:
                print(f"✅ Gate {gate_name.upper()} Passed ({len(test_files)} files checked)")
            return EXIT_OK

    if cmd == "trace":
        from gittool.core.tracer import TraceRunner, CrashReceipt
        from gittool.core.tx import EXIT_OK, EXIT_USAGE

        cmd_to_run = args.cmd_args
        if cmd_to_run and cmd_to_run[0] == "--":
            cmd_to_run = cmd_to_run[1:]

        if not cmd_to_run:
            print("❌ trace command requires target command (e.g. gittool trace -- pytest tests/)", file=sys.stderr)
            return EXIT_USAGE

        tx_id = getattr(args, "tx_id", None) or _get_active_tx(args.project) or "tx_active"
        runner = TraceRunner(repo_root=args.project, tx_id=tx_id)
        code, result = runner.run_trace(
            command=cmd_to_run,
            record=args.record,
            shrink=args.shrink,
            budget=args.budget,
        )

        if isinstance(result, CrashReceipt):
            if args.json or os.environ.get("GITTOOL_AGENT") == "1":
                envelope = {
                    "cmd": "trace",
                    "code": code,
                    "data": {
                        "fp": result.fp,
                        "repro": result.repro,
                        "exc_class": result.exc_class,
                        "exc_message": result.exc_message,
                        "failing_file": result.failing_file,
                        "failing_line": result.failing_line,
                        "tokens": result.tokens,
                        "receipt": result.render(args.budget),
                    },
                    "degraded": False,
                    "error": result.exc_message,
                    "ok": False,
                    "tokens": result.tokens,
                    "tx": tx_id,
                }
                _print_json(envelope)
            else:
                print(result.render(args.budget))
        else:
            if args.json or os.environ.get("GITTOOL_AGENT") == "1":
                envelope = {
                    "cmd": "trace",
                    "code": code,
                    "data": {"output": result},
                    "degraded": False,
                    "error": None,
                    "ok": code == 0,
                    "tx": tx_id,
                }
                _print_json(envelope)
        return code

    if cmd == "remember":
        from gittool.core.memory import MemoryEngine
        from gittool.core.tx import EXIT_OK

        mem_engine = MemoryEngine(repo_root=args.project)
        rec = mem_engine.remember(
            text=args.text,
            record_type=args.type,
            nodes=args.node,
            severity=args.sev,
            trust_score=args.trust,
        )
        envelope = {
            "cmd": "remember",
            "code": EXIT_OK,
            "data": {
                "id": rec.rec_id,
                "type": rec.record_type,
                "nodes": rec.nodes,
                "text": rec.text,
                "sev": rec.severity,
            },
            "degraded": False,
            "error": None,
            "ok": True,
        }
        if args.json or os.environ.get("GITTOOL_AGENT") == "1":
            _print_json(envelope)
        else:
            print(f"🧠 Memory Recorded: [{rec.rec_id}] ({rec.record_type}) {rec.text}")
        return EXIT_OK

    if cmd == "recall":
        from gittool.core.memory import MemoryEngine
        from gittool.core.tx import EXIT_OK

        mem_engine = MemoryEngine(repo_root=args.project)
        records, text_out = mem_engine.recall(
            topic=args.topic,
            budget=args.budget,
            page=args.page,
            record_id=args.id,
        )
        if args.json or os.environ.get("GITTOOL_AGENT") == "1":
            envelope = {
                "cmd": "recall",
                "code": EXIT_OK,
                "data": {
                    "matches": [
                        {
                            "id": r.rec_id,
                            "type": r.record_type,
                            "nodes": r.nodes,
                            "text": r.text,
                            "sev": r.severity,
                            "score": round(r.score, 4),
                        }
                        for r in records
                    ],
                    "raw": text_out,
                },
                "degraded": False,
                "error": None,
                "ok": True,
            }
            _print_json(envelope)
        else:
            print(text_out)
        return EXIT_OK

    if cmd == "daemon":
        action = getattr(args, "daemon_action", "status") or "status"
        from gittool.daemon.gittoold import GittoolDaemon, GittoolDaemonClient, get_repo_socket_path
        sock_path = getattr(args, "socket", None) or get_repo_socket_path(project)
        client = GittoolDaemonClient(socket_path=sock_path, repo_root=project)
        if action == "status":
            if client.is_available():
                info = client.ping()
                print(f"gittoold is active on {sock_path} (version: {info.get('version')})")
                return EXIT_OK
            print(f"gittoold is not running on {sock_path}")
            return 1
        elif action == "start":
            if client.is_available():
                print(f"gittoold is already running on {sock_path}")
                return EXIT_OK
            daemon = GittoolDaemon(socket_path=sock_path, repo_root=project)
            await daemon.start()
            print(f"gittoold listening on {sock_path}")
            sys.stdout.flush()
            try:
                while True:
                    await asyncio.sleep(1)
            except (asyncio.CancelledError, KeyboardInterrupt) as exc:
                logger.info("Daemon interrupted by signal: %s", exc)
            finally:
                await daemon.stop()
            return EXIT_OK

    if cmd in ("smells", "lint-smells", "lint_smells"):
        import ast
        from gittool.gates.promotion import find_ast_exceptions_with_lines
        target_path = getattr(args, "path", None) or project
        if os.path.isfile(target_path):
            py_files = [target_path]
        else:
            py_files = []
            for root_dir, _, files in os.walk(target_path):
                if any(ignored in root_dir for ignored in [".git", ".gittool", "venv", ".venv", "__pycache__", "tests"]):
                    continue
                for f in files:
                    if f.endswith(".py"):
                        py_files.append(os.path.join(root_dir, f))

        total_swallowed = 0
        total_broad = 0
        file_reports = []

        for p in sorted(py_files):
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as fh:
                    tree = ast.parse(fh.read(), p)
                swallowed, broad = find_ast_exceptions_with_lines(tree)
                if swallowed or broad:
                    rel_p = os.path.relpath(p, project)
                    total_swallowed += len(swallowed)
                    total_broad += len(broad)
                    file_reports.append({
                        "file": rel_p,
                        "swallowed": swallowed,
                        "broad": broad,
                    })
            except (SyntaxError, UnicodeDecodeError, OSError) as exc:
                logger.debug("Skipping unparseable file %s: %s", p, exc)
                continue

        if args.json:
            _print_json({
                "cmd": "smells",
                "code": 0,
                "data": {
                    "total_swallowed": total_swallowed,
                    "total_broad": total_broad,
                    "files_affected": len(file_reports),
                    "reports": file_reports,
                },
                "ok": True,
            })
        else:
            print(f"👃 [GitTool Code Smell Radar] Found {total_swallowed} swallowed and {total_broad} broad exceptions across {len(file_reports)} files:")
            for fr in file_reports[:20]:
                print(f"\n  📄 {fr['file']} (swallowed: {len(fr['swallowed'])}, broad: {len(fr['broad'])}):")
                for line, exc, reason in fr['swallowed'][:5]:
                    print(f"     ❌ Line {line}: except {exc}: {reason}")
                for line, exc, reason in fr['broad'][:5]:
                    print(f"     ⚠️  Line {line}: except {exc}: {reason}")
            if len(file_reports) > 20:
                print(f"\n  ... and {len(file_reports) - 20} more files.")
        return 0

    if cmd in ("pre-flight", "preflight"):
        from gittool.bootstrap.init_session import init_session
        manifest = init_session(repo_path=project, emit_yaml=False)
        session_nonce = manifest.get("session_nonce", "")

        targets = {}
        target_symbol = getattr(args, "symbol", "")
        if target_symbol:
            targets = {"auto": [target_symbol]}

        # Auto-stash dirty working tree
        auto_stashed = False
        import subprocess
        try:
            status = subprocess.check_output(
                [
                    "git", "-C", project, "status", "--porcelain", "--untracked-files=all",
                    "--", ".", ":(exclude).gittool/**", ":(exclude)scratch/**",
                    ":(exclude)logs/**", ":(exclude)data/**", ":(exclude)runtime/**", ":(exclude).gemini/**",
                ],
                text=True, stderr=subprocess.PIPE,
            ).strip()
            if status:
                subprocess.check_output(["git", "-C", project, "stash", "push", "-u", "-m", "gittool-auto-stash"], text=True, stderr=subprocess.PIPE)
                auto_stashed = True
        except (subprocess.CalledProcessError, OSError) as exc:
            logger.debug("Auto-stash probe in pre-flight failed: %s", exc)

        intent = getattr(args, "intent", "refactor")
        res = await engine.call("begin", intent=intent, targets=targets)
        if auto_stashed:
            try:
                subprocess.check_output(["git", "-C", project, "stash", "pop"], text=True, stderr=subprocess.PIPE)
                await engine.call("edit_ack")
                res["state"] = "EDITED"
            except (subprocess.CalledProcessError, OSError) as exc:
                logger.warning("Auto-stash pop failed in pre-flight: %s", exc)

        sic_context = ""
        if target_symbol:
            from gittool.core.codegraph import CodeGraph
            from gittool.core.slicer import Slicer
            graph = CodeGraph(repo_root=project)
            slicer = Slicer(budget=getattr(args, "budget", 800))
            sym = graph.resolve_symbol(target_symbol)
            if not sym and "." in target_symbol:
                sym = graph.resolve_symbol(target_symbol.rsplit(".", 1)[-1])
            if sym:
                sic_context = slicer.build_symbolic_contract(sym)

        if args.json:
            _print_json({
                "cmd": "pre-flight",
                "code": 0,
                "session_nonce": session_nonce,
                "state": res.get("state", "BEGUN"),
                "baseline_hash": res.get("h0", "N/A"),
                "symbol": target_symbol,
                "sic": sic_context,
                "invariants": len(manifest.get("sealed_invariants", [])),
                "safe_box": manifest.get("numerical_safe_box", {}),
                "ok": True,
            })
        else:
            print(f"🚀 [GitTool Pre-Flight Grounding]")
            print(f"  Session Nonce:   {session_nonce}")
            print(f"  Session State:   {res.get('state', 'BEGUN')} (Baseline: {res.get('h0', 'N/A')[:12]})")
            print(f"  Active Intent:   {intent}")
            print(f"  Oracles Sealed:  {len(manifest.get('sealed_invariants', []))} invariant oracles frozen")
            if sic_context:
                print(f"\n🎯 [Target Grounding: {target_symbol}]\n{sic_context}")
        return 0

    if cmd in ("smoke-daemons", "smoke", "check-daemons"):
        checks = []
        try:
            from scripts.audit.smoke_daemons import check_smoke_daemons
            checks, all_passed = check_smoke_daemons()
        except ImportError:
            # Universal fallback: check manifest [smoke_test.targets]
            from gittool.manifest import load_project_manifest
            manifest = load_project_manifest(project)
            smoke_cfg = manifest.raw_config.get("smoke_test", {}).get("targets", [])
            if smoke_cfg:
                import importlib
                for target in smoke_cfg:
                    t_name = target.get("name", "Unknown")
                    imp_path = target.get("import", "")
                    try:
                        mod_name, cls_name = imp_path.split(":")
                        mod = importlib.import_module(mod_name)
                        cls = getattr(mod, cls_name)
                        cls()
                        checks.append((t_name, "PASS", f"Loaded and instantiated {cls_name}"))
                    except Exception as exc:
                        checks.append((t_name, "FAIL", f"{type(exc).__name__}: {exc}"))
                all_passed = all(status == "PASS" for _, status, _ in checks)
            else:
                checks.append(("SmokeDaemons", "PASS", "No domain smoke daemons configured for this project"))
                all_passed = True

        if args.json:
            _print_json({
                "cmd": "smoke-daemons",
                "code": 0 if all_passed else 1,
                "all_passed": all_passed,
                "checks": [{"daemon": d, "status": s, "detail": det} for d, s, det in checks],
                "ok": all_passed,
            })
        else:
            verdict_icon = "✅" if all_passed else "❌"
            print(f"{verdict_icon} [Daemon Boot Smoke Radar] ({'ALL ENGINES READY' if all_passed else 'BOOT FAILURES DETECTED'}):")
            for d, s, det in checks:
                icon = "  ✓" if s == "PASS" else "  ✗"
                print(f"{icon} {d:20}: [{s}] {det}")
        return 0 if all_passed else 1

    if cmd in ("pipeline", "topology"):
        try:
            from scripts.audit.pipeline import get_pipeline_topology
        except ImportError:
            from gittool.analysis.pipeline import get_pipeline_topology
        stages = get_pipeline_topology()
        if args.json:
            _print_json({"cmd": "pipeline", "stages": stages, "ok": True})
        else:
            print("🚀 [Option Execution Pipeline Topology]")
            for s in stages:
                print(f"\n  Stage {s['stage']}: {s['name']}")
                print(f"    Daemon:    {s['daemon']} ({s['module']})")
                print(f"    Role:      {s['role']}")
                print(f"    Inputs:    {', '.join(s['inputs'])}")
                print(f"    Outputs:   {', '.join(s['outputs'])}")
                print(f"    Contracts:")
                for k, v in s["contracts"].items():
                    print(f"      • {k:22}: {v}")
        return 0

    if cmd in ("data-check", "data-sync", "check-data"):
        try:
            from scripts.audit.data_check import verify_data_readiness
        except ImportError:
            from gittool.gates.data_check import verify_data_readiness
        res = verify_data_readiness(project)
        if args.json:
            _print_json({"cmd": "data-check", "data": res, "ok": res["all_ok"]})
        else:
            icon = "✅" if res["all_ok"] else "❌"
            print(f"{icon} [GitTool Data Shadow & Schema Radar] Status: {res['status']}")
            for k in ("database", "instruments", "universe"):
                info = res[k]
                status_icon = "✓" if info["ok"] else "✗"
                print(f"  {status_icon} {k.capitalize():12}: {'READY' if info['ok'] else 'ERROR'}")
                if info.get("errors"):
                    for err in info["errors"]:
                        print(f"     ❌ {err}")
        return 0 if res["all_ok"] else 1

    if cmd in ("audit-logic", "semantic-audit", "logic-check"):
        try:
            from scripts.audit.semantic_audit import audit_semantic_integrity, format_semantic_report
        except ImportError:
            from gittool.analysis.semantic_audit import audit_semantic_integrity, format_semantic_report
        audit = audit_semantic_integrity(project)
        if args.json:
            _print_json({"cmd": "audit-logic", "audit": audit, "ok": audit["status"] != "FAIL"})
        else:
            print(format_semantic_report(audit))
        return 0 if audit["status"] != "FAIL" else 1

    if cmd in ("payoff", "expectancy", "pnl-radar"):
        try:
            from scripts.audit.payoff import calculate_scalp_expectancy, format_payoff_report
        except ImportError:
            from gittool.analysis.payoff import calculate_scalp_expectancy, format_payoff_report
        underlying_atr = getattr(args, "atr", 30.0)
        delta = getattr(args, "delta", 0.50)
        lot_size = getattr(args, "lot", 65)
        stop_mult = getattr(args, "stop_mult", 0.35)
        target_mult = getattr(args, "target_mult", 1.50)
        analysis = calculate_scalp_expectancy(
            underlying_atr=underlying_atr,
            delta=delta,
            lot_size=lot_size,
            stop_atr_mult=stop_mult,
            target_atr_mult=target_mult,
        )
        if args.json:
            _print_json({"cmd": "payoff", "analysis": analysis, "ok": True})
        else:
            print(format_payoff_report(analysis))
        return 0

    if cmd in ("regime-check", "regime_check"):
        try:
            from scripts.audit.quant_audit import regime_check
        except ImportError:
            from gittool.analysis.quant_audit import regime_check
        result = regime_check(project)
        if args.json:
            _print_json({"cmd": "regime-check", "report": result, "ok": result["status"] != "FAIL"})
        else:
            print("==================== GITTOOL REGIME RADAR ====================")
            print(f"  Status: {result['status']} | Evidence: {result['evidence']}")
            print(f"  Findings: {len(result['findings'])} | Warnings: {len(result['warnings'])}")
            for finding in result["findings"][:25]:
                print(f"  [{finding['severity']}] {finding.get('file', '')}:{finding.get('line', '')} {finding.get('message', finding.get('kind', ''))}")
        return 0 if result["status"] != "FAIL" else 1

    if cmd in ("moneyness-radar", "moneyness_radar"):
        try:
            from scripts.audit.quant_audit import moneyness_radar
        except ImportError:
            from gittool.analysis.quant_audit import moneyness_radar
        result = moneyness_radar(project, getattr(args, "instruments", None))
        if args.json:
            _print_json({"cmd": "moneyness-radar", "report": result, "ok": result["status"] == "PASS"})
        else:
            print("==================== GITTOOL MONEYNESS RADAR ====================")
            print(f"  Status: {result['status']} | Rows: {result.get('rows', 0)}")
            for issue in result.get("issues", [])[:30]:
                print(f"  ❌ {issue}")
            for name, info in result.get("underlyings", {}).items():
                print(f"  ✓ {name}: lot={info['expected_lot']} strike_step={info['strike_step']} contracts={info['contracts_seen']}")
        return 0 if result["status"] == "PASS" else 1

    if cmd in ("latency-profile", "latency_profile"):
        try:
            from scripts.audit.quant_audit import latency_profile
        except ImportError:
            from gittool.analysis.quant_audit import latency_profile
        result = latency_profile(project, getattr(args, "iterations", 1000))
        if args.json:
            _print_json({"cmd": "latency-profile", "report": result, "ok": True})
        else:
            print("==================== GITTOOL LATENCY PROFILE ====================")
            print(f"  Status: {result['status']} | Evidence: {result['evidence']}")
            for name, measurement in result.get("measurements", {}).items():
                print(f"  {name}: {measurement}")
            print(f"  {result['warning']}")
        return 0

    if cmd in ("friction-hurdle", "friction_hurdle"):
        try:
            from scripts.audit.quant_audit import friction_hurdle
        except ImportError:
            from gittool.analysis.quant_audit import friction_hurdle
        result = friction_hurdle(
            entry_price=getattr(args, "entry", 100.0),
            lot_size=getattr(args, "lot", 65),
            direction=getattr(args, "direction", "BUY"),
        )
        if args.json:
            _print_json({"cmd": "friction-hurdle", "report": result, "ok": result["status"] == "PASS"})
        else:
            print("==================== GITTOOL FRICTION HURDLE ====================")
            print(f"  Status: {result['status']} | Lot: {result.get('lot_size')} | BE move: {result.get('break_even_move_points', 0):.4f} points")
            for row in result.get("rows", []):
                icon = "✅" if row["clears_hurdle"] else "❌"
                print(f"  {icon} target={row['target_points']:.2f} gross=₹{row['gross_rs']:.2f} fees=₹{row['friction_rs']:.2f} net=₹{row['net_rs']:.2f}")
            print(f"  Positive EV: {result.get('positive_ev', 'UNPROVEN')}")
        return 0 if result["status"] == "PASS" else 1

    if cmd in ("fix-smells", "fix_smells"):
        dry_run = getattr(args, "dry_run", False)
        target_path = getattr(args, "path", None) or project
        import ast
        import re
        from gittool.gates.promotion import find_ast_exceptions_with_lines

        py_files = []
        if os.path.isfile(target_path):
            py_files = [target_path]
        else:
            for root_dir, _, files in os.walk(target_path):
                if any(ig in root_dir for ig in [".git", ".gittool", "venv", ".venv", "__pycache__", "tests"]):
                    continue
                for f in files:
                    if f.endswith(".py"):
                        py_files.append(os.path.join(root_dir, f))

        fixed_count = 0
        modified_files = 0
        for fpath in py_files:
            try:
                with open(fpath, "r", encoding="utf-8") as fh:
                    code = fh.read()
                tree = ast.parse(code, fpath)
                swallowed, _ = find_ast_exceptions_with_lines(tree)
                if not swallowed:
                    continue

                lines = code.splitlines(keepends=True)
                file_changed = False
                for lineno, exc_name, reason in sorted(swallowed, key=lambda x: x[0], reverse=True):
                    if lineno <= len(lines):
                        idx = lineno - 1
                        for b_idx in range(idx + 1, min(idx + 4, len(lines))):
                            stripped = lines[b_idx].strip()
                            if stripped == "pass":
                                indent = lines[b_idx][:len(lines[b_idx]) - len(lines[b_idx].lstrip())]
                                except_line = lines[idx]
                                if " as " in except_line:
                                    var_match = re.search(r" as (\w+):", except_line)
                                    var_name = var_match.group(1) if var_match else "exc"
                                else:
                                    c_pos = except_line.rfind(":")
                                    if c_pos != -1:
                                        lines[idx] = except_line[:c_pos] + " as exc:" + except_line[c_pos+1:]
                                    var_name = "exc"
                                replacement = f"{indent}logger.debug(\"Suppressed %s in fallback: %s\", type({var_name}).__name__, {var_name})\n"
                                lines[b_idx] = replacement
                                fixed_count += 1
                                file_changed = True
                                break
                            elif stripped == "continue" or (stripped.startswith("return ") and not stripped.startswith("return logger")):
                                indent = lines[b_idx][:len(lines[b_idx]) - len(lines[b_idx].lstrip())]
                                except_line = lines[idx]
                                if " as " in except_line:
                                    var_match = re.search(r" as (\w+):", except_line)
                                    var_name = var_match.group(1) if var_match else "exc"
                                else:
                                    c_pos = except_line.rfind(":")
                                    if c_pos != -1:
                                        lines[idx] = except_line[:c_pos] + " as exc:" + except_line[c_pos+1:]
                                    var_name = "exc"
                                log_stmt = f"{indent}logger.debug(\"Suppressed %s in fallback: %s\", type({var_name}).__name__, {var_name})\n"
                                lines.insert(b_idx, log_stmt)
                                fixed_count += 1
                                file_changed = True
                                break

                if file_changed:
                    new_code = "".join(lines)
                    if "logger.debug(" in new_code and "logger =" not in new_code:
                        import_stmt = "import logging\nlogger = logging.getLogger(__name__)\n\n" if "import logging" not in new_code else "logger = logging.getLogger(__name__)\n\n"
                        try:
                            f_tree = ast.parse(new_code, fpath)
                            insert_line = 0
                            for node in f_tree.body:
                                if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                                    insert_line = max(insert_line, getattr(node, "end_lineno", node.lineno))
                                elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str) and node.lineno == 1:
                                    insert_line = max(insert_line, getattr(node, "end_lineno", node.lineno))
                            if insert_line > 0:
                                c_lines = new_code.splitlines(keepends=True)
                                new_code = "".join(c_lines[:insert_line]) + "\n" + import_stmt + "".join(c_lines[insert_line:])
                            else:
                                new_code = import_stmt + new_code
                        except Exception:
                            new_code = import_stmt + new_code

                    if not dry_run:
                        with open(fpath, "w", encoding="utf-8") as fh:
                            fh.write(new_code)
                    modified_files += 1
            except (SyntaxError, UnicodeDecodeError, OSError) as exc:
                logger.debug("Failed smell fix on %s: %s", fpath, exc)

        action_str = "Planned fixes for" if dry_run else "Successfully resolved"
        print(f"🛠️  [GitTool Smell Auto-Remediator] {action_str} {fixed_count} swallowed exceptions across {modified_files} files.")
        return 0

    print(f"Unknown command: {cmd}", file=sys.stderr)
    return 1


def _normalize_cli_argv(argv: list[str]) -> list[str]:
    """Allow global flags (--json, --project, --detail, --limit) to appear anywhere in CLI invocations."""
    prefix_flags: list[str] = []
    rest: list[str] = []
    i = 0
    in_remainder = False
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            in_remainder = True
            rest.append(arg)
            i += 1
            continue
        if in_remainder:
            rest.append(arg)
            i += 1
            continue
        if arg in ("--json", "--agent", "--schema"):
            prefix_flags.append(arg)
            i += 1
        elif arg in ("--project", "--detail", "--limit") and i + 1 < len(argv):
            prefix_flags.extend([arg, argv[i + 1]])
            i += 2
        elif arg.startswith(("--project=", "--detail=", "--limit=")):
            prefix_flags.append(arg)
            i += 1
        elif arg in ("--timeout", "--idempotency-key", "--dry-run", "--events", "--events-fd") and i + 1 < len(argv):
            prefix_flags.extend([arg, argv[i + 1]])
            i += 2
        elif arg.startswith(("--timeout=", "--idempotency-key=", "--dry-run=", "--events=", "--events-fd=")):
            prefix_flags.append(arg)
            i += 1
        else:
            rest.append(arg)
            i += 1
    return prefix_flags + rest


def main() -> None:
    sys.argv[1:] = _normalize_cli_argv(sys.argv[1:])
    parser = argparse.ArgumentParser(
        prog="python -m gittool",
        description="gittool v3 — Quantitative Anti-Regression Vault CLI",
    )
    parser.add_argument(
        "--project",
        default=os.getcwd(),
        help="Path to project root directory (default: current directory)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit output as raw JSON",
    )
    parser.add_argument(
        "--agent",
        action="store_true",
        help="Emit standard GitTool v3 typed JSON envelope",
    )
    parser.add_argument(
        "--schema",
        action="store_true",
        help="Emit JSON Schema for commands",
    )
    parser.add_argument(
        "--detail",
        choices=("summary", "full"),
        default="summary",
        help="JSON report detail (default: summary; use full for complete diagnostics)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=3,
        help="Maximum items per compact JSON sample (default: 3)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Wall-clock timeout in seconds; returns partial result (exit 7) if exceeded",
    )
    parser.add_argument(
        "--idempotency-key",
        type=str,
        default=None,
        help="Idempotency key for safe retries of state-changing commands",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview what the command would do without executing it",
    )
    parser.add_argument(
        "--events",
        choices=("ndjson",),
        default=None,
        help="Emit progress events as NDJSON to stderr (default: none)",
    )
    parser.add_argument(
        "--events-fd",
        type=int,
        default=None,
        help="File descriptor to write NDJSON progress events to",
    )

    subparsers = parser.add_subparsers(dest="command", required=False)

    # init-session
    subparsers.add_parser("init-session", help="Bootstrap sub-500 token grounding manifest and cryptographic nonce")
    subparsers.add_parser("init_session", help="Alias for init-session")

    # context
    p_context = subparsers.add_parser("context", help="Emit surgical context envelope for target symbol or module")
    p_context.add_argument("symbol", help="Target qualified symbol or module name")
    p_context.add_argument("--nonce", default="", help="Active cryptographic session nonce")
    p_context.add_argument("--budget", type=int, default=800, help="Token budget ceiling (default 800)")
    p_context.add_argument("--expand", choices=["callers", "callees", "tests", "memory", "all"], default=None, help="Expand truncated sections")
    p_context.add_argument("--tx", action="store_true", help="Query context against active shadow transaction")
    p_context.add_argument("--format", choices=["gts-1", "sic", "json", "yaml", "sic-v2"], default="gts-1", help="Context output format (default: gts-1)")

    # ground (GT-UPGRADE-EPISTEMIC-1)
    p_ground = subparsers.add_parser("ground", help="Ground immutable AST and bytecode facts for symbol")
    p_ground.add_argument("module", help="Module or symbol name (e.g. src.scanner.scanner or VWAPTracker)")
    p_ground.add_argument("qualname", nargs="?", default=None, help="Symbol qualified name (optional)")
    p_ground.add_argument("--json", action="store_true", help="Emit output as raw JSON")

    # observe (GT-UPGRADE-EPISTEMIC-1)
    p_observe = subparsers.add_parser("observe", help="Run command under bounded causal runtime observer")
    p_observe.add_argument("--json", action="store_true", help="Emit output as raw JSON")
    p_observe.add_argument("cmd_args", nargs=argparse.REMAINDER, help="Target command to execute (prefix with --)")

    # blast (GT-UPGRADE-EPISTEMIC-1)
    p_blast = subparsers.add_parser("blast", help="Compute second-order closure B_2 and unknown cut set U")
    p_blast.add_argument("module", nargs="?", default=None, help="Module path, name, or fully qualified symbol (defaults to dirty files in working tree)")
    p_blast.add_argument("qualname", nargs="?", default=None, help="Optional symbol qualified name")
    p_blast.add_argument("--json", action="store_true", help="Emit output as raw JSON")
    p_blast.add_argument("--allow-incomplete", action="store_true", help="Exit with 0 even if closure is incomplete")


    # seal (GT-UPGRADE-EPISTEMIC-1)
    p_seal = subparsers.add_parser("seal", help="Certify fail-closed epistemic seal across candidate closure")
    p_seal.add_argument("--require-signed", action="store_true", help="Require signed proof receipts")
    p_seal.add_argument("--json", action="store_true", help="Emit output as raw JSON")

    # install-hooks
    subparsers.add_parser("install-hooks", help="Install unbypassable gittool lifecycle hooks into .git/hooks")
    subparsers.add_parser("install_hooks", help="Alias for install-hooks")

    # status
    subparsers.add_parser("status", help="Get current session state and tree hash")

    # begin
    p_begin = subparsers.add_parser("begin", help="Start an edit session")
    p_begin.add_argument("--intent", default="refactor", choices=["refactor", "new_feature", "algo_evolve", "behavior_change", "feature_purge"])
    p_begin.add_argument("--targets", default="", help='JSON dict of targets: \'{"module": ["fn"]}\'')
    p_begin.add_argument("--contract", default="", help='JSON dict of intent contract')
    p_begin.add_argument("--allowed-divergence", nargs="*", default=[], help='List of symbols allowed to diverge')
    p_begin.add_argument("--auto-stash", "--adopt", action="store_true", dest="auto_stash", help="Automatically stash dirty working tree, capture S0 baseline, and restore changes as active edits")

    # pre-flight / preflight (GT-AGENT-POWER)
    p_preflight = subparsers.add_parser("pre-flight", help="Atomic State 1 execution: init-session, context grounding, and begin session with adopt")
    p_preflight.add_argument("symbol", nargs="?", default="", help="Target symbol to ground and track")
    p_preflight.add_argument("--intent", default="refactor", choices=["refactor", "new_feature", "algo_evolve", "behavior_change", "feature_purge"])
    p_preflight.add_argument("--budget", type=int, default=800, help="Token budget ceiling (default 800)")
    subparsers.add_parser("preflight", parents=[p_preflight], add_help=False)

    # smoke-daemons / smoke (GT-AGENT-POWER)
    p_smoke = subparsers.add_parser("smoke-daemons", help="Fast boot smoke radar: instantiate OptionShadowEngine, WicketKeeper, DeskServer, PaperBroker")
    subparsers.add_parser("smoke", parents=[p_smoke], add_help=False)
    subparsers.add_parser("check-daemons", parents=[p_smoke], add_help=False)

    # fix-smells / fix_smells (GT-AGENT-POWER)
    p_fix_smells = subparsers.add_parser("fix-smells", help="Auto-remediate swallowed exceptions with typed debug logging")
    p_fix_smells.add_argument("path", nargs="?", default="", help="Target file or directory path to remediate")
    p_fix_smells.add_argument("--dry-run", action="store_true", help="Preview fixes without writing to files")
    subparsers.add_parser("fix_smells", parents=[p_fix_smells], add_help=False)

    # smells / lint-smells
    p_smells = subparsers.add_parser("smells", help="Scan Python files for AST swallowed and broad exception debt with exact line numbers")
    p_smells.add_argument("path", nargs="?", default="", help="File or directory path to scan (defaults to project root)")
    subparsers.add_parser("lint-smells", parents=[p_smells], add_help=False)
    subparsers.add_parser("lint_smells", parents=[p_smells], add_help=False)

    # pipeline / topology (GT-AGENT-POWER)
    p_pipe = subparsers.add_parser("pipeline", help="Trace end-to-end execution pipeline topology from L2 ticks to liquidation")
    subparsers.add_parser("topology", parents=[p_pipe], add_help=False)

    # data-check / data-sync (GT-AGENT-POWER)
    p_data = subparsers.add_parser("data-check", help="Verify master SQLite schema, instruments catalog, and universe readiness")
    subparsers.add_parser("data-sync", parents=[p_data], add_help=False)
    subparsers.add_parser("check-data", parents=[p_data], add_help=False)

    # audit-logic / semantic-audit (GT-AGENT-POWER)
    p_audit_logic = subparsers.add_parser("audit-logic", help="Audit cross-module parameter contracts, SL consistency, and dead code")
    subparsers.add_parser("semantic-audit", parents=[p_audit_logic], add_help=False)
    subparsers.add_parser("logic-check", parents=[p_audit_logic], add_help=False)

    # payoff / expectancy (GT-AGENT-POWER)
    p_payoff = subparsers.add_parser("payoff", help="Calculate mathematical expectancy, required win rate, and PnL geometry")
    p_payoff.add_argument("--atr", type=float, default=30.0, help="Underlying ATR in points (default: 30.0)")
    p_payoff.add_argument("--delta", type=float, default=0.50, help="Option Delta (default: 0.50)")
    p_payoff.add_argument("--lot", type=int, default=65, help="Option contract lot size (default: 65)")
    p_payoff.add_argument("--stop-mult", type=float, default=0.35, help="Stop ATR multiple (default: 0.35)")
    p_payoff.add_argument("--target-mult", type=float, default=1.50, help="Target ATR multiple (default: 1.50)")
    subparsers.add_parser("expectancy", parents=[p_payoff], add_help=False)
    subparsers.add_parser("pnl-radar", parents=[p_payoff], add_help=False)

    # quantitative audit diagnostics
    p_regime = subparsers.add_parser("regime-check", help="Find hard-coded regime assumptions and threshold handoff risks")
    subparsers.add_parser("regime_check", parents=[p_regime], add_help=False)
    p_moneyness = subparsers.add_parser("moneyness-radar", help="Validate strike lattice, CE/PE pairs, and official lot sizes")
    p_moneyness.add_argument("--instruments", default=None, help="Instrument-master JSON path")
    subparsers.add_parser("moneyness_radar", parents=[p_moneyness], add_help=False)
    p_latency = subparsers.add_parser("latency-profile", help="Map the execution path and benchmark pure hot-path primitives")
    p_latency.add_argument("--iterations", type=int, default=1000)
    subparsers.add_parser("latency_profile", parents=[p_latency], add_help=False)
    p_friction = subparsers.add_parser("friction-hurdle", help="Calculate fee-cleared target points for an option lot")
    p_friction.add_argument("--entry", type=float, default=100.0)
    p_friction.add_argument("--lot", type=int, default=65)
    p_friction.add_argument("--direction", choices=["BUY", "SELL"], default="BUY")
    subparsers.add_parser("friction_hurdle", parents=[p_friction], add_help=False)


    # edit_ack
    subparsers.add_parser("edit_ack", help="Acknowledge code modifications")

    # review
    subparsers.add_parser("review", help="Review tree before verification")

    # verify
    p_verify = subparsers.add_parser("verify", help="Execute full verification pipeline or verify revision receipt")
    p_verify.add_argument("rev", nargs="?", default=None, help="Target revision or tree to verify receipt")
    p_verify.add_argument("--require-signed", action="store_true", help="Require cryptographic signature on receipt")
    v_mode_grp = p_verify.add_mutually_exclusive_group()
    v_mode_grp.add_argument("--incremental", dest="incremental", action="store_true", default=True, help="Run targeted verification on dirty symbols and impact (default)")
    v_mode_grp.add_argument("--full", dest="incremental", action="store_false", help="Force complete whole-project verification")
    p_verify.add_argument("--depth", type=int, default=2, help="Reverse-edge BFS impact depth (default 2)")

    # guard
    subparsers.add_parser("guard", help="Evaluate minimum trust policy")

    # health
    p_health = subparsers.add_parser("health", help="Run project health radar")
    p_health.add_argument("--root", default="", help="Root directory for health audit")

    # inspect
    p_inspect = subparsers.add_parser("inspect", help="AST symbol inspection")
    p_inspect.add_argument("module", help="Module or symbol name (e.g. src.scanner.scanner or VWAPTracker)")
    p_inspect.add_argument("qualname", nargs="?", default=None, help="Symbol name (optional if qualified or unique)")

    # triage
    p_triage = subparsers.add_parser("triage", help="Triage runtime error string, log message, or constant to AST site")
    p_triage.add_argument("query", help="Error message, verdict string, or log pattern to triage")

    # checkpoint
    p_check = subparsers.add_parser("checkpoint", help="Checkpoint verified candidate as baseline")
    p_check.add_argument("label", help="Checkpoint label")

    # snapshot
    p_snap = subparsers.add_parser("snapshot", help="Capture dirty workspace into off-branch shadow tree in <15ms")
    p_snap.add_argument("--label", default="manual", help="Snapshot label")
    p_snap.add_argument("--json", action="store_true", help="Emit raw JSON")

    # revert
    p_revert = subparsers.add_parser("revert", help="Surgically revert specific files or reset to snapshot")
    p_revert.add_argument("paths", nargs="*", default=None, help="File paths or snapshot ID to revert")

    # abort
    subparsers.add_parser("abort", help="Abort session and rollback to baseline")

    # resume
    p_resume = subparsers.add_parser("resume", help="Resume a persisted session after a crash or CLI restart")
    p_resume.add_argument("--takeover", action="store_true", help="Force resume even if working tree has drifted")

    # close
    subparsers.add_parser("close", help="Close verified session")

    # commit
    p_commit = subparsers.add_parser("commit", help="Cryptographically sign and commit staged changes via GitTool vault")
    p_commit.add_argument("-m", "--message", required=True, help="Commit message")

    # test-slice / slice
    p_slice = subparsers.add_parser("test-slice", help="Run minimal test slice for a target symbol or file (<2s)")
    p_slice.add_argument("target", nargs="?", default="", help="Optional symbol name or file path to slice tests for")
    p_slice.add_argument("pytest_args", nargs="*", help="Extra arguments passed directly to test runner")
    subparsers.add_parser("slice", parents=[p_slice], add_help=False)

    # ship
    p_ship = subparsers.add_parser("ship", help="One-shot ship: auto-stage, smell-check, test-slice, Ed25519 attest, and commit")
    p_ship.add_argument("-m", "--message", required=True, help="Commit message")
    p_ship.add_argument("--all", dest="all", action="store_true", default=True, help="Auto-stage modified and untracked files (default: True)")
    p_ship.add_argument("--target", default="", help="Optional target symbol or file for test slicing")
    p_ship.add_argument("--allow-protected", action="store_true", default=False, help="Explicitly permit modifying protected paths")
    p_ship.add_argument("--skip-slice", action="store_true", default=False, help="Skip surgical test slicing")

    # server / mcp
    subparsers.add_parser("server", help="Start stdio MCP server")
    subparsers.add_parser("mcp", help="Start stdio MCP server (alias for server)")

    # daemon
    p_daemon = subparsers.add_parser("daemon", help="Manage resident gittoold daemon process")
    p_daemon.add_argument("daemon_action", choices=["start", "status"], default="status", nargs="?", help="Daemon action (start, status)")
    p_daemon.add_argument("--socket", default=None, help="Custom Unix domain socket path")

    # tx (GitTool v4 ACID Transactions)
    p_tx = subparsers.add_parser("tx", help="Manage ephemeral shadow trees, checkpoints, and ACID commits")
    tx_subparsers = p_tx.add_subparsers(dest="tx_action", required=True)

    # tx begin
    p_tx_begin = tx_subparsers.add_parser("begin", help="Initialize isolated shadow workspace")
    p_tx_begin.add_argument("--backend", default="worktree", choices=["auto", "reflink", "worktree", "overlay", "copy"])
    p_tx_begin.add_argument("--sparse", nargs="*", default=None, help="Directories for cone sparse checkout")
    p_tx_begin.add_argument("--sandbox", action="store_true", help="Wrap in namespace sandbox")

    # tx checkpoint
    p_tx_cp = tx_subparsers.add_parser("checkpoint", help="Incremental checkpoint commit")
    p_tx_cp.add_argument("label", help="Checkpoint label")
    p_tx_cp.add_argument("--tx-id", default=None, help="Transaction ID (defaults to active tx)")

    # tx rollback
    p_tx_rb = tx_subparsers.add_parser("rollback", help="Reset shadow workspace to checkpoint or base")
    p_tx_rb.add_argument("--to", dest="to_target", default="base", help="Target checkpoint label, ordinal, or 'base'")
    p_tx_rb.add_argument("--tx-id", default=None, help="Transaction ID (defaults to active tx)")

    # tx commit
    p_tx_commit = tx_subparsers.add_parser("commit", help="Atomic in-DB 3-way merge and apply")
    p_tx_commit.add_argument("--mode", default="worktree", choices=["worktree", "stage", "commit"])
    p_tx_commit.add_argument("-m", "--message", default=None, help="Commit message")
    p_tx_commit.add_argument("--tx-id", default=None, help="Transaction ID (defaults to active tx)")

    # tx recover
    p_tx_rec = tx_subparsers.add_parser("recover", help="Recover interrupted transaction from WAL")
    p_tx_rec.add_argument("--tx-id", default=None, help="Transaction ID to recover")

    # apply-node (GitTool v4 AST Byte-Span Patcher)
    p_apply = subparsers.add_parser("apply-node", help="Surgically splice AST node preserving formatting and comments")
    p_apply.add_argument("file", help="Target source file path")
    p_apply.add_argument("symbol", help="Target symbol qualified name")
    p_apply.add_argument("--code", required=True, help="Replacement code or @<path> or - for stdin")
    p_apply.add_argument("--expect-body-hash", default=None, help="Expected body hash for optimistic concurrency")
    p_apply.add_argument("--mode", default="replace", choices=["replace", "replace-body", "insert-after", "delete"])
    subparsers.add_parser("apply_node", help="Alias for apply-node", parents=[p_apply], add_help=False)

    # gate (GitTool v4 Anti-Tautology Funnel)
    p_gate = subparsers.add_parser("gate", help="Run anti-tautology and verification gates")
    p_gate.add_argument("gate_name", choices=["tautology", "f2p", "impact", "tests", "all"], help="Gate to execute")
    p_gate.add_argument("--mode", default="fix", choices=["fix", "refactor", "feature"], help="Verification mode")
    p_gate.add_argument("--test-path", default=None, help="Path to test file or directory")
    p_gate.add_argument("--test-selector", default=None, help="pytest test selector (e.g. tests/test_fee.py::test_calc)")
    p_gate.add_argument("--tx-id", default=None, help="Active transaction ID")

    # trace (GitTool v4 Deterministic Runtime Tracer)
    p_trace = subparsers.add_parser("trace", help="Run command under zero-overhead post-mortem tracer and redactor")
    p_trace.add_argument("--budget", type=int, default=500, help="Token budget ceiling (default 500)")
    p_trace.add_argument("--record", action="store_true", help="Enable Phase 2 targeted PEP 669 sys.monitoring")
    p_trace.add_argument("--shrink", action="store_true", help="Run ddmin delta debugging on failing arguments")
    p_trace.add_argument("--share-safe", action="store_true", help="Redact all identifiers and paths strictly")
    p_trace.add_argument("--tx-id", default=None, help="Active transaction ID")
    p_trace.add_argument("cmd_args", nargs=argparse.REMAINDER, help="Target command to execute (prefix with --)")

    # remember (GitTool v4 Knowledge Hypergraph Note)
    p_rem = subparsers.add_parser("remember", help="Record hyperedge note into Git Notes and SQLite FTS5")
    p_rem.add_argument("text", help="Plain-text lesson or invariant summary (<= 240 chars)")
    p_rem.add_argument("--type", default="forbidden", choices=["hotspot", "forbidden", "rootcause", "invariant", "howto", "receipt"], help="Record category")
    p_rem.add_argument("--node", nargs="*", default=[], help="Anchoring hypergraph nodes (e.g. sym:fee#123 path:billing/fee.py)")
    p_rem.add_argument("--sev", type=int, default=2, choices=[1, 2, 3], help="Severity level 1..3")
    p_rem.add_argument("--trust", type=float, default=0.7, help="Trust weight (1.0 signed, 0.7 human/agent, 0.5 auto)")

    # recall (GitTool v4 BM25 Decay Query)
    p_rec = subparsers.add_parser("recall", help="Query knowledge hypergraph with BM25 and 180-day decay")
    p_rec.add_argument("topic", help="Search topic, symbol name, or path")
    p_rec.add_argument("--budget", type=int, default=300, help="Token budget ceiling (default 300)")
    p_rec.add_argument("--page", type=int, default=1, help="Pagination page number")
    p_rec.add_argument("--id", default=None, help="Inspect specific memory record by ID")

    # explain (GitTool v3 Deterministic Narration)
    p_expl = subparsers.add_parser("explain", help="Explain an error code, changed symbol, or blast radius")
    p_expl.add_argument("target", nargs="?", default=None, help="Target symbol, error code, or diff")
    p_expl.add_argument("--error", default=None, help="Specific error code to explain (e.g. E_GATE_API)")
    p_expl.add_argument("--budget", type=int, default=300, help="Token budget ceiling (default 300)")
    p_expl.add_argument("--diff", nargs="?", default=None, help="Diff range to narrate (e.g. A..B or HEAD~1)")

    # agents-md (GitTool v3 Agent Contract Generator)
    p_agents = subparsers.add_parser("agents-md", help="Generate or validate AGENTS.md usage contract")
    p_agents.add_argument("--write", action="store_true", help="Write AGENTS.md to repository root")
    p_agents.add_argument("--check", action="store_true", help="Check if committed AGENTS.md matches registry")
    subparsers.add_parser("agents_md", help="Alias for agents-md", parents=[p_agents], add_help=False)

    # doctor (GitTool v3 Environment Health Radar)
    subparsers.add_parser("doctor", help="Inspect environment, active language drivers, and toolchain capabilities")

    # schema (GitTool v3 Self-Describing Schemas)
    p_schema = subparsers.add_parser("schema", help="Emit JSON Schema for commands")
    p_schema.add_argument("cmd_name", nargs="?", default=None, help="Target command name (optional)")

    raw_argv = sys.argv[1:]
    is_json = "--json" in raw_argv
    is_agent = os.environ.get("GITTOOL_AGENT") == "1" or "--agent" in raw_argv
    args = parser.parse_args()

    # Process schema command or --schema flag cleanly after parsing
    if getattr(args, "schema", False) or getattr(args, "command", None) == "schema":
        from gittool.registry import generate_json_schema, COMMAND_REGISTRY
        target_cmd = getattr(args, "cmd_name", None)
        if not target_cmd and args.command and args.command != "schema":
            norm = str(args.command).replace("_", "-")
            if norm in COMMAND_REGISTRY:
                target_cmd = norm
        schema = generate_json_schema(target_cmd)
        print(json.dumps(schema, indent=2))
        sys.exit(0)

    if not getattr(args, "command", None):
        parser.print_help(sys.stderr)
        sys.exit(2)

    if is_json or is_agent:
        args.json = True
    code = asyncio.run(_run_command(args))
    sys.exit(code)


if __name__ == "__main__":
    main()
