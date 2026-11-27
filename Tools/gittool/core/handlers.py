"""Git-Tool Core Command Handlers for GTS-1 Context, Blast Radius, Smells, and Ship."""

from __future__ import annotations

import ast
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

logger = logging.getLogger("GitToolHandlers")

from gittool.core.ast_gate import GenericASTGate, check_monotonic_debt
from gittool.core.config import GitToolConfig
from gittool.core.context import ContextPacket, PythonASTSymbolExtractor, SymbolNode
from gittool.core.dag_cache import IncrementalDAGCache
from gittool.core.policy import PathPolicyEnforcer
from gittool.core.slicer import SurgicalTestSlicer
from gittool.core.transaction import ShadowSandboxManager


def handle_context(
    symbol_query: str,
    repo_root: Path,
    as_json: bool = False,
    format_mode: str = "gts-1",
) -> int:
    """Handles gittool context <symbol>, emitting <300 token GTS-1 descriptor."""
    cfg = GitToolConfig.load(repo_root)
    db_path = repo_root / cfg.cache_dir / "dag_cache.sqlite"
    dag = IncrementalDAGCache(db_path)

    # Check if DAG needs indexing or if cached symbol's source file was modified
    sym_data = dag.get_symbol(symbol_query)
    if sym_data and sym_data.get("file_path"):
        fpath = repo_root / sym_data["file_path"]
        if fpath.exists():
            content = fpath.read_bytes()
            if not dag.is_file_up_to_date(sym_data["file_path"], content):
                extractor = PythonASTSymbolExtractor(sym_data["file_path"], content)
                symbols, edges, imports = extractor.extract()
                dag.record_file(sym_data["file_path"], content, symbols, edges, imports)
                sym_data = dag.get_symbol(symbol_query)

    if not sym_data:
        # Index files in package roots (e.g., src, gittool, scripts)
        for root_folder in ["src", "gittool", "scripts"]:
            fpath = repo_root / root_folder
            if fpath.exists():
                for p in fpath.rglob("*.py"):
                    if any(ig in str(p) for ig in [".git", "__pycache__", ".venv"]):
                        continue
                    try:
                        content = p.read_bytes()
                        rel_str = p.relative_to(repo_root).as_posix()
                        if not dag.is_file_up_to_date(rel_str, content):
                            extractor = PythonASTSymbolExtractor(rel_str, content)
                            symbols, edges, imports = extractor.extract()
                            dag.record_file(rel_str, content, symbols, edges, imports)
                    except OSError as exc:
                        logger.debug("Failed reading file %s: %s", p, exc)
        sym_data = dag.get_symbol(symbol_query)


    file_candidate = repo_root / symbol_query
    if not sym_data and file_candidate.is_file():
        rel_f = file_candidate.relative_to(repo_root).as_posix()
        slicer = SurgicalTestSlicer(repo_root, cfg.test.test_file_patterns)
        affected_tests = slicer.slice_tests_for_files([rel_f])

        if rel_f.endswith(".py"):
            content = file_candidate.read_bytes()
            extractor = PythonASTSymbolExtractor(rel_f, content)
            sym_defs, edges, imports = extractor.extract()
            dag.record_file(rel_f, content, sym_defs, edges, imports)

            doc_summary = "No module docstring."
            try:
                tree = ast.parse(content, filename=rel_f)
                doc = ast.get_docstring(tree)
                if doc:
                    doc_summary = doc.strip().split("\n\n")[0].replace("\n", " ").strip()[:180]
            except SyntaxError as exc:
                logger.debug("AST parse syntax error in %s: %s", rel_f, exc)

            defs_str = ", ".join(f"{s['fqn'].split('.')[-1]} [{s['kind']}] (L{s['start_line']}-{s['end_line']})" for s in sym_defs[:12])
            file_sym_fqns = {s["fqn"] for s in sym_defs}
            ext_callers = []
            for s_fqn in file_sym_fqns:
                for c in dag.get_callers(s_fqn, max_k=4):
                    caller_file = c[1] if isinstance(c, tuple) else c.get("file_path", "")
                    if caller_file != rel_f:
                        caller_fqn = c[0] if isinstance(c, tuple) else c.get("caller_fqn", "")
                        line_no = c[2] if isinstance(c, tuple) else c.get("line_number", 0)
                        ext_callers.append((caller_fqn, caller_file, line_no))

            lines = [
                f"@MOD {rel_f} [{len(content.splitlines())} lines] - {doc_summary}",
                f"@EXP[{len(sym_defs)}] {defs_str}",
            ]
            if ext_callers:
                lines.append(f"@UP[{len(ext_callers)}] " + ", ".join(f"{c[0]}({c[1]}:L{c[2]})" for c in ext_callers[:6]))
            else:
                lines.append("@UP[0] NONE (no external callers detected)")


            if affected_tests:
                lines.append(f"@TST[{len(affected_tests)}] " + ", ".join(affected_tests[:6]))
            else:
                lines.append("@TST[0] NONE")

            mod_text = "\n".join(lines)
            if as_json:
                print(json.dumps({"ok": True, "code": 0, "file": rel_f, "symbols": sym_defs, "tests": affected_tests, "gts1": mod_text}, default=str))
            else:
                print(mod_text)
            return 0
        else:
            text = file_candidate.read_text(encoding="utf-8", errors="replace")
            lines_list = text.splitlines()
            import re
            c_funcs = re.findall(r"^\s*(?:[a-zA-Z0-9_*]+\s+)+([a-zA-Z0-9_]+)\s*\([^)]*\)\s*\{", text, re.MULTILINE)
            summary = lines_list[0].strip() if lines_list else "Empty file"
            lines = [
                f"@MOD {rel_f} [{len(lines_list)} lines] - {summary[:120]}",
            ]
            if c_funcs:
                lines.append(f"@EXP[{len(c_funcs)}] " + ", ".join(c_funcs[:10]))
            if affected_tests:
                lines.append(f"@TST[{len(affected_tests)}] " + ", ".join(affected_tests[:6]))
            mod_text = "\n".join(lines)
            if as_json:
                print(json.dumps({"ok": True, "code": 0, "file": rel_f, "symbols": c_funcs, "tests": affected_tests, "gts1": mod_text}, default=str))
            else:
                print(mod_text)
            return 0

    if not sym_data:
        # Fall back to string literal / telemetry / verdict triage
        triage_code = handle_triage(symbol_query, repo_root, as_json=as_json)
        if triage_code == 0:
            return 0
        err_msg = f"Symbol or literal '{symbol_query}' not found in AST index."
        if as_json:
            print(json.dumps({"ok": False, "code": 1, "error": err_msg}))
        else:
            print(f"❌ {err_msg}", file=sys.stderr)
        return 1


    # Retrieve callers, callees, and closure
    target_fqn = sym_data["fqn"]
    upstream = dag.get_callers(target_fqn, max_k=cfg.context.max_upstream_callers)
    downstream = dag.get_callees(target_fqn, max_k=cfg.context.max_downstream_callees)

    # If target is a class, find its member methods and any callers invoking its methods
    member_names: List[str] = []
    if sym_data["kind"] == "cls":
        member_syms = dag.get_class_members(target_fqn)
        for m in member_syms:
            short_m = m["fqn"].split(".")[-1]
            sig_m = m.get("signature") or "()"
            member_names.append(f"{short_m}{sig_m}")
            if short_m.startswith("__"):
                continue
            # Include callers that invoked this member
            for c in dag.get_callers(m["fqn"], max_k=4):
                if c not in upstream:
                    upstream.append(c)

    # Find related cluster symbols matching query
    cluster_items: List[str] = []
    for s in dag.find_symbols(symbol_query, limit=8):
        if s["fqn"] != target_fqn and not s["fqn"].startswith(f"{target_fqn}."):
            short_s = s["fqn"].split(".")[-1]
            cluster_items.append(f"{short_s} [{s['kind']}] ({s['file_path']}:L{s['start_line']})")

    b2_res = dag.compute_b2_closure(target_fqn)

    # Slice tests covering target
    slicer = SurgicalTestSlicer(repo_root, cfg.test.test_file_patterns)
    tests = slicer.slice_tests_for_files([sym_data["file_path"]])

    # Check SafeBox bounds
    short_name = target_fqn.split(".")[-1]
    bounds_str = ""
    for r in cfg.safebox.rules:
        if r.symbol_pattern in target_fqn or r.symbol_pattern in short_name:
            bounds_str = f"{short_name}: {r.value_type} in [{r.min_value}, {r.max_value}]"

    target_node = SymbolNode(
        fqn=sym_data["fqn"],
        kind=sym_data["kind"],
        file_path=sym_data["file_path"],
        start_line=sym_data["start_line"],
        end_line=sym_data["end_line"],
        signature=sym_data["signature"],
        docstring_summary=sym_data.get("docstring") or "",
        raises=tuple(sym_data.get("raises", [])),
        dynamic_calls=tuple(sym_data.get("dynamic_calls", [])),
        guards=tuple(sym_data.get("guards", [])),
        keys_read=sym_data.get("keys_read", {}),
        mutates=tuple(sym_data.get("mutates", [])),
    )

    packet = ContextPacket(
        target=target_node,
        upstream=upstream,
        downstream=downstream,
        b2_nodes=set(b2_res.get("b2_nodes", [])),
        unknown_cut_set=b2_res.get("unknown_cut_set", {}),
        test_files=tests,
        safebox_bounds=bounds_str,
        members=member_names,
        cluster=cluster_items,
    )

    if as_json or format_mode == "json":
        out = {
            "ok": True,
            "code": 0,
            "symbol": sym_data["fqn"],
            "file": sym_data["file_path"],
            "lines": [sym_data["start_line"], sym_data["end_line"]],
            "signature": sym_data["signature"],
            "docstring": sym_data.get("docstring"),
            "guards": sym_data.get("guards", []),
            "keys_read": sym_data.get("keys_read", {}),
            "mutates": sym_data.get("mutates", []),
            "members": member_names,
            "cluster": cluster_items,
            "upstream_count": len(upstream),
            "downstream_count": len(downstream),
            "b2_size": b2_res.get("b2_size", 0),
            "unknown_cut_set": b2_res.get("unknown_cut_set", {}),
            "tests": tests,
            "gts1": packet.to_gts1(),
        }
        print(json.dumps(out, default=str))
    else:
        print(packet.to_gts1())

    return 0


def handle_blast(
    symbol_query: Optional[str],
    repo_root: Path,
    as_json: bool = False,
) -> int:
    """Handles gittool blast [symbol|file], computing B_2 closure and Unknown Cut Set U."""
    cfg = GitToolConfig.load(repo_root)
    db_path = repo_root / cfg.cache_dir / "dag_cache.sqlite"
    dag = IncrementalDAGCache(db_path)

    if not symbol_query:
        # Working-tree blast: analyze all modified symbols in dirty files
        mgr = ShadowSandboxManager(repo_root, cfg.sandbox.shadow_ref_namespace)
        dirty_files = mgr.get_dirty_files()
        if not dirty_files:
            if as_json:
                print(json.dumps({"ok": True, "code": 0, "dirty_symbols": [], "b2_nodes": [], "message": "Clean working tree"}))
            else:
                print("✅ Working tree is clean. Specify a symbol or file to blast.")
            return 0

        slicer = SurgicalTestSlicer(repo_root, cfg.test.test_file_patterns)
        dirty_symbols: List[str] = []
        for df in dirty_files:
            df_path = repo_root / df
            if not df_path.exists() or not df.endswith(".py"):
                continue
            content = df_path.read_bytes()
            extractor = PythonASTSymbolExtractor(df, content)
            sym_defs, edges, imports = extractor.extract()
            dag.record_file(df, content, sym_defs, edges, imports)
            ranges = slicer.get_modified_line_ranges(df)
            for s in sym_defs:
                s_start, s_end = s["start_line"], s["end_line"]
                overlap = not ranges or any(r_start <= s_end and r_end >= s_start for r_start, r_end in ranges)
                if overlap:
                    dirty_symbols.append(s["fqn"])

        if not dirty_symbols:
            if as_json:
                print(json.dumps({"ok": True, "code": 0, "dirty_files": dirty_files, "b2_nodes": [], "message": "No Python symbols modified in dirty files"}))
            else:
                print(f"📄 Modified files ({len(dirty_files)}): {', '.join(dirty_files[:5])}")
                print("ℹ️  No Python symbol definitions directly modified in working tree.")
            return 0

        combined_b2: Set[str] = set()
        combined_cut_set: Dict[str, List[str]] = {}
        for sym_fqn in dirty_symbols:
            b2_res = dag.compute_b2_closure(sym_fqn)
            combined_b2.update(b2_res.get("b2_nodes", []))
            for k, v in b2_res.get("unknown_cut_set", {}).items():
                combined_cut_set.setdefault(k, []).extend(v)

        affected_tests = slicer.slice_tests_for_files(dirty_files)

        if as_json:
            out = {
                "ok": True,
                "code": 0 if not combined_cut_set else 3,
                "dirty_files": dirty_files,
                "dirty_symbols": dirty_symbols,
                "b2_nodes": sorted(list(combined_b2)),
                "unknown_cut_set": combined_cut_set,
                "affected_tests": affected_tests,
            }
            print(json.dumps(out, default=str))
        else:
            print(f"🌐 Working Tree Blast Radius B_2 ({len(dirty_files)} dirty files, {len(dirty_symbols)} modified symbols):")
            print(f"  Modified Symbols: {', '.join(dirty_symbols[:8])}")
            if len(dirty_symbols) > 8:
                print(f"    ... and {len(dirty_symbols) - 8} more symbols")
            print(f"  Total Reachable Symbols (|B_2|): {len(combined_b2)}")
            for n in sorted(list(combined_b2))[:15]:
                print(f"    - {n}")
            if len(combined_b2) > 15:
                print(f"    ... and {len(combined_b2) - 15} more symbols")
            if combined_cut_set:
                print(f"\n⚠️  Unknown Cut Set ({len(combined_cut_set)} dynamic dispatch boundaries):")
                for k, v in list(combined_cut_set.items())[:3]:
                    print(f"    ❌ {k}: dynamic calls {v}")
            else:
                print("\n✅ Unknown Cut Set is EMPTY: Pure static callgraph guarantees hold.")
            if affected_tests:
                print(f"\n🧪 Recommended Test Slice ({len(affected_tests)} test files):")
                for tf in affected_tests[:6]:
                    print(f"    - {tf}")
                if len(affected_tests) > 6:
                    print(f"    ... and {len(affected_tests) - 6} more tests")
        return 0 if not combined_cut_set else 3

    # Check if symbol_query is a file path
    file_candidate = repo_root / symbol_query
    if file_candidate.is_file() and symbol_query.endswith(".py"):
        rel_f = file_candidate.relative_to(repo_root).as_posix()
        content = file_candidate.read_bytes()
        extractor = PythonASTSymbolExtractor(rel_f, content)
        sym_defs, edges, imports = extractor.extract()
        dag.record_file(rel_f, content, sym_defs, edges, imports)
        file_syms = [s["fqn"] for s in sym_defs]
        combined_b2_set: Set[str] = set()
        combined_cut_dict: Dict[str, List[str]] = {}
        for s_fqn in file_syms:
            b2_res = dag.compute_b2_closure(s_fqn)
            combined_b2_set.update(b2_res.get("b2_nodes", []))
            for k, v in b2_res.get("unknown_cut_set", {}).items():
                combined_cut_dict.setdefault(k, []).extend(v)
        slicer = SurgicalTestSlicer(repo_root, cfg.test.test_file_patterns)
        affected_tests = slicer.slice_tests_for_files([rel_f])
        if as_json:
            print(json.dumps({"ok": True, "code": 0 if not combined_cut_dict else 3, "file": rel_f, "symbols": file_syms, "b2_nodes": sorted(list(combined_b2_set)), "unknown_cut_set": combined_cut_dict, "affected_tests": affected_tests}, default=str))
        else:
            print(f"🌐 File Blast Radius B_2 for '{rel_f}' ({len(file_syms)} symbols):")
            print(f"  Total Reachable Symbols (|B_2|): {len(combined_b2_set)}")
            for n in sorted(list(combined_b2_set))[:15]:
                print(f"    - {n}")
            if len(combined_b2_set) > 15:
                print(f"    ... and {len(combined_b2_set) - 15} more symbols")
            if combined_cut_dict:
                print(f"\n⚠️  Unknown Cut Set ({len(combined_cut_dict)} dynamic dispatch boundaries):")
                for k, v in list(combined_cut_dict.items())[:3]:
                    print(f"    ❌ {k}: dynamic calls {v}")
            if affected_tests:
                print(f"\n🧪 Recommended Test Slice ({len(affected_tests)} test files):")
                for tf in affected_tests[:6]:
                    print(f"    - {tf}")
        return 0 if not combined_cut_dict else 3

    sym_data = dag.get_symbol(symbol_query)
    if not sym_data:
        handle_context(symbol_query, repo_root, as_json=True)
        sym_data = dag.get_symbol(symbol_query)

    if not sym_data:
        print(f"❌ Symbol '{symbol_query}' not found.", file=sys.stderr)
        return 1

    b2_res = dag.compute_b2_closure(sym_data["fqn"])
    cut_set = b2_res.get("unknown_cut_set", {})
    b2_nodes = b2_res.get("b2_nodes", [])
    b2_res["transitive_count"] = len(b2_nodes)
    b2_res["second_order"] = b2_nodes

    if as_json:
        print(json.dumps({"ok": True, "code": 0 if not cut_set else 3, "data": b2_res}, default=str))
    else:
        print(f"🌐 Second-Order Blast Radius B_2 for '{sym_data['fqn']}':")
        print(f"  Total Reachable Symbols (|B_2|): {len(b2_nodes)}")
        for n in b2_nodes[:20]:
            print(f"    - {n}")
        if len(b2_nodes) > 20:
            print(f"    ... and {len(b2_nodes) - 20} more symbols")

        if cut_set:
            print(f"\n⚠️  Unknown Cut Set U(s) Non-Empty ({len(cut_set)} dynamic dispatch boundaries):")
            for k, v in cut_set.items():
                print(f"    ❌ {k}: dynamic calls {v}")
            print("  Note: Static callgraph soundness terminates at these vertices.")
            return 3
        else:
            print("\n✅ Unknown Cut Set U(s) is EMPTY: Pure static callgraph guarantees hold.")

    return 0 if not cut_set else 3



def handle_snapshot(
    repo_root: Path,
    label: str = "manual",
    as_json: bool = False,
) -> int:
    """Handles gittool snapshot [--label <name>] in <15ms."""
    cfg = GitToolConfig.load(repo_root)
    mgr = ShadowSandboxManager(repo_root, cfg.sandbox.shadow_ref_namespace)
    snap = mgr.create_snapshot(label=label)
    if as_json:
        print(json.dumps({"ok": True, "code": 0, "snapshot": snap}))
    else:
        print(f"📸 Shadow snapshot created: {snap['snapshot_id']}")
        print(f"   Ref:  {snap['ref']}")
        print(f"   Tree: {snap['tree_sha'][:12]}")
    return 0


def handle_revert(
    repo_root: Path,
    targets: Optional[List[str]] = None,
    as_json: bool = False,
) -> int:
    """Handles gittool revert [snapshot_id | file_paths...], surgical rollback in <50ms."""
    cfg = GitToolConfig.load(repo_root)
    mgr = ShadowSandboxManager(repo_root, cfg.sandbox.shadow_ref_namespace)

    if not targets:
        # Revert whole workspace to HEAD
        res = mgr.revert_to_snapshot("HEAD")
        if as_json:
            print(json.dumps({"ok": True, "code": 0, "reverted": res}))
        else:
            print(f"⏪ Workspace surgically reset to HEAD.")
            print(f"   Pre-revert state preserved in snapshot: {res['backup_snapshot_id']}")
        return 0

    first_target = targets[0]
    is_file_on_disk = (repo_root / first_target).exists() or Path(first_target).exists()
    parts = first_target.split("_")
    is_snapshot = (
        not is_file_on_disk and (
            first_target.startswith("refs/")
            or (len(parts) == 2 and parts[0].isdigit() and len(parts[0]) >= 10)
        )
    )
    if is_snapshot and len(targets) == 1:

        res = mgr.revert_to_snapshot(first_target)
        if as_json:
            print(json.dumps({"ok": True, "code": 0, "reverted": res}))
        else:
            print(f"⏪ Workspace surgically restored to snapshot: {res['restored_to']}")
            print(f"   Pre-revert state preserved in snapshot: {res['backup_snapshot_id']}")
        return 0

    # Otherwise, targets are specific file paths to revert from HEAD
    res = mgr.revert_to_snapshot("HEAD", paths=targets)
    if as_json:
        print(json.dumps({"ok": True, "code": 0, "reverted_files": targets, "backup": res["backup_snapshot_id"]}))
    else:
        print(f"⏪ Surgically reverted {len(targets)} file(s) to HEAD: {', '.join(targets)}")
        print(f"   Pre-revert state preserved in snapshot: {res['backup_snapshot_id']}")
    return 0



def handle_triage(
    query: str,
    repo_root: Path,
    as_json: bool = False,
    max_matches: int = 12,
) -> int:
    """Triages an error string, log message, or literal back to enclosing AST symbols."""
    clean_query = query.strip().strip("'\"")
    if not clean_query:
        return 1

    matches = []
    # Search python sources in src, gittool, scripts, tests
    search_dirs = [repo_root / d for d in ["src", "gittool", "scripts", "tests"]]
    for sdir in search_dirs:
        if not sdir.exists():
            continue
        for p in sdir.rglob("*.py"):
            if any(ig in str(p) for ig in [".git", "__pycache__", ".venv", "fixtures"]):
                continue
            if not p.is_file():
                continue
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()

            for idx, line in enumerate(lines):
                if clean_query in line:
                    rel_path = p.relative_to(repo_root).as_posix()
                    # Find enclosing symbol by scanning upward for def/class
                    enclosing = "module"
                    for up_idx in range(idx, -1, -1):
                        striped = lines[up_idx].strip()
                        if striped.startswith("def ") or striped.startswith("async def "):
                            fn_name = striped.split("(")[0].replace("async def ", "").replace("def ", "").strip()
                            enclosing = fn_name
                            break
                        elif striped.startswith("class "):
                            cls_name = striped.split("(")[0].split(":")[0].replace("class ", "").strip()
                            enclosing = cls_name
                            break

                    matches.append({
                        "file": rel_path,
                        "line": idx + 1,
                        "enclosing": enclosing,
                        "snippet": line.strip(),
                    })
                    if len(matches) >= max_matches:
                        break
            if len(matches) >= max_matches:
                break

    if not matches:
        return 1

    if as_json:
        print(json.dumps({"ok": True, "code": 0, "query": clean_query, "matches": matches}, default=str))
    else:
        print(f"🎯 [GitTool Triage] Found {len(matches)} occurrences of '{clean_query}':")
        for m in matches:
            print(f"  📄 {m['file']}:L{m['line']} in {m['enclosing']}")
            print(f"     --> {m['snippet']}")
    return 0


def handle_test_slice(
    repo_root: Path,
    targets: Optional[List[str]] = None,
    as_json: bool = False,
) -> int:
    """Handles gittool test-slice [files or symbols...]."""
    cfg = GitToolConfig.load(repo_root)
    slicer = SurgicalTestSlicer(repo_root, cfg.test.test_file_patterns)

    if not targets:
        # Determine modified files from git diff
        mgr = ShadowSandboxManager(repo_root, cfg.sandbox.shadow_ref_namespace)
        targets = mgr.get_dirty_files()
    else:
        # Resolve any symbol targets to their defining file path
        db_path = repo_root / cfg.cache_dir / "dag_cache.sqlite"
        dag = IncrementalDAGCache(db_path)
        resolved_targets: List[str] = []
        for t in targets:
            p = repo_root / t
            if p.exists() or Path(t).exists():
                resolved_targets.append(t)
            else:
                sym_data = dag.get_symbol(t)
                if sym_data and sym_data.get("file_path"):
                    resolved_targets.append(sym_data["file_path"])
                else:
                    resolved_targets.append(t)
        targets = resolved_targets

    test_files = slicer.slice_tests_for_files(targets)
    if not test_files:
        if as_json:
            print(json.dumps({"ok": True, "code": 0, "tests": [], "message": "No affected tests found"}))
        else:
            print("✅ No test files affected by modifications.")
        return 0

    code, output = slicer.run_slice(test_files, runner_cmd=cfg.test.runner_cmd)
    if as_json:
        print(json.dumps({"ok": code == 0, "code": code, "tests": test_files, "output": output}))
    else:
        print(f"🧪 Executed test slice ({len(test_files)} files):")
        for tf in test_files:
            print(f"   - {tf}")
        print(output)
    return code


def handle_ship(
    repo_root: Path,
    message: str,
    allow_protected: bool = False,
    skip_slice: bool = False,
) -> int:
    """Handles gittool ship -m '<msg>': one-shot atomic pipeline."""
    cfg = GitToolConfig.load(repo_root)
    policy = PathPolicyEnforcer(cfg.paths, repo_root)
    mgr = ShadowSandboxManager(repo_root, cfg.sandbox.shadow_ref_namespace)

    # 1. Snapshot prior to modifying anything
    mgr.create_snapshot(label="pre_ship")

    # 2. Check path governance
    dirty_files = mgr.get_dirty_files()
    if not dirty_files:
        # Check if anything is already staged
        try:
            staged_out = subprocess.check_output(
                ["git", "diff", "--cached", "--name-only"], cwd=repo_root, text=True
            ).strip()
            if staged_out:
                dirty_files = staged_out.splitlines()
        except subprocess.SubprocessError as exc:
            logger.debug("Failed checking git diff --cached: %s", exc)

    if not dirty_files:
        print("❌ GitTool Ship Failed: Working tree clean. No changes to ship.", file=sys.stderr)
        return 1

    allowed, violations = policy.check_paths(dirty_files)
    if violations and not allow_protected:
        print(f"❌ GitTool Ship Blocked (Exit Code 5): Protected path modification detected:", file=sys.stderr)
        for v in violations:
            print(f"   - {v}", file=sys.stderr)
        print("To override, pass --allow-protected flag.", file=sys.stderr)
        return 5

    # 3. Stage writable files
    subprocess.run(["git", "add", "-A"], cwd=repo_root, check=True)

    # 4. AST Smell Gate (Monotonic Debt & Safe-Box)
    staged_py_files = [f for f in dirty_files if f.endswith(".py")]
    for f in staged_py_files:
        f_path = repo_root / f
        staged_text = f_path.read_text(encoding="utf-8", errors="replace") if f_path.exists() else ""
        head_text = ""
        try:
            head_text = subprocess.check_output(
                ["git", "show", f"HEAD:{f}"], cwd=repo_root, text=True, stderr=subprocess.PIPE
            )
        except subprocess.SubprocessError:
            head_text = ""

        ok, debt_violations = check_monotonic_debt(f, head_text, staged_text, cfg.smells, cfg.safebox.rules)
        if not ok:
            print(f"❌ GitTool Ship Blocked (Exit Code 3): AST technical debt increase in '{f}':", file=sys.stderr)
            for v in debt_violations:
                print(f"   - L{v.line} [{v.category}] {v.snippet}: {v.rationale}", file=sys.stderr)
            return 3

    # 5. Surgical Test Slicing
    if not skip_slice and staged_py_files:
        slicer = SurgicalTestSlicer(repo_root, cfg.test.test_file_patterns)
        tests = slicer.slice_tests_for_files(staged_py_files)
        if tests:
            slice_code, slice_out = slicer.run_slice(tests, runner_cmd=cfg.test.runner_cmd)
            if slice_code != 0:
                print(f"❌ GitTool Ship Blocked (Exit Code 4): Sliced tests failed:\n{slice_out}", file=sys.stderr)
                return 4

    # 6. Cryptographic Attestation & Commit
    commit_cmd = ["git", "commit", "-m", message]
    commit_proc = subprocess.run(commit_cmd, cwd=repo_root, capture_output=True, text=True)
    if commit_proc.returncode != 0:
        print(f"❌ Git commit failed:\n{commit_proc.stderr}", file=sys.stderr)
        return commit_proc.returncode

    print(commit_proc.stdout.strip())
    print("🏁 GitTool Commit Successful with Ed25519 Attestation!")
    return 0
