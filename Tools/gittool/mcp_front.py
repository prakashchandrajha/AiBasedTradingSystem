"""MCP front-end — exposes gittool engine as MCP tools.

Tools: begin, edit_ack, inspect_symbol, review, verify_start, verify_result,
guard, status, checkpoint, close, abort, request_override
"""
from __future__ import annotations
import json
from typing import Any, Literal, Protocol

from pydantic import BaseModel

from gittool.report import project_health, project_inspection, project_verification

try:                                               # mcp >= 2
    from mcp.server.mcpserver import MCPServer as _Server, Context
    from mcp.server.mcpserver.exceptions import ToolError
except ModuleNotFoundError:                        # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server, Context
    from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations


# ── Response models ──

class BrokenCaller(BaseModel):
    caller: str; file: str; line: int
    reason: Literal["ARITY", "UNKNOWN_KWARG", "REMOVED_SYMBOL", "RETURN_SHAPE"]
    witness: str
    target: str = ""
    confidence: str = "exact"
    prescription: str = ""


class Divergence(BaseModel):
    function: str; field: str; kind: Literal["NUMERIC", "STRUCTURAL", "EXCEPTION"]
    max_ulp: int; critical: bool; input_index: int
    input_args: Any = None
    baseline: Any = None
    candidate: Any = None
    prescription: str = ""


class MathIntegrity(BaseModel):
    verdict: Literal["PASS", "FAIL", "UNVERIFIED"]
    changed_line_coverage: float
    diverging: list[Divergence] = []
    unverified_reasons: list[str] = []


class Latency(BaseModel):
    verdict: Literal["PASS", "FAIL", "INCONCLUSIVE", "UNVERIFIED"]
    mode: Literal["wall", "instructions"]
    ratio_ci95: tuple[float, float] | None = None
    scaling_slope_delta: float | None = None
    top_regressions: list[dict] = []


class VerifyReport(BaseModel):
    schema_version: Literal["gt.verify/3"] = "gt.verify/3"
    state: str
    tree_hash: str
    enforcement: Literal["enforced", "advisory"]
    evidence_level: str
    trust: dict[str, Any]
    new_test_failures: list[str]
    broken_callers: list[BrokenCaller]
    math_integrity: MathIntegrity
    latency: Latency
    advisories_suppressed: int
    next_actions: list[str]
    import_smoke: dict | None = None
    conventions: dict | None = None
    smells: dict | None = None
    api_compat: dict | None = None
    static_errors: list[dict] | None = None
    diff: dict | None = None
    impact: dict | None = None
    diagnostics: list[dict] | None = None
    intent_evaluation: dict | None = None
    culprit_files: list[str] | None = None


class SymbolInspection(BaseModel):
    state: str
    tree_hash: str
    module: str
    qualname: str
    definition: dict
    incoming_callers: list[dict]
    outgoing_calls: list[dict]
    blind_spots: list[dict]
    blind_spot_ratio: float
    project_blind_spot_ratio: float
    blind_spot_warning: str | None = None



class Started(BaseModel):
    run_id: str
    state: str


class StatusReport(BaseModel):
    state: str
    tree_hash: str | None = None
    h0: str | None = None
    baseline_label: str | None = None
    intent: str | None = None
    allowed: list[str] = []
    verify_budget_remaining: int | None = None
    enforcement: str = "advisory"


class SessionStarted(BaseModel):
    state: str
    tree_hash: str
    h0: str
    intent: str
    allowed: list[str]
    verify_budget_remaining: int
    baseline_label: str = "S0"
    enforcement: str = "advisory"


# ── Engine protocol ──

class Engine(Protocol):
    async def call(self, name: str, **kw) -> dict: ...


def _err(code: str, **extra) -> ToolError:
    return ToolError(json.dumps({"code": code, **extra}, sort_keys=True))


def build_server(engine: Engine) -> _Server:
    mcp = _Server("git-tool")

    async def _engine(name: str, **kw) -> dict:
        try:
            r = await engine.call(name, **kw)
        except ConnectionError as e:
            raise _err("ENGINE_UNREACHABLE", detail=str(e))
        if r.get("error"):
            raise _err(r["error"]["code"], **{k: v for k, v in r["error"].items() if k != "code"})
        return r

    # ── Session lifecycle ──

    @mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
    async def begin(intent: str = "refactor", targets: str = "{}", intent_contract: str = "{}") -> SessionStarted:
        """Start a new edit session. intent='refactor', 'new_feature', or 'algo_evolve'.
        targets is a JSON dict mapping module names to lists of qualnames to track.
        intent_contract is an optional JSON dict specifying allowed_divergence and target_symbols.
        Example: '{"src.math.trading_calcy": ["calculate_total_charges"]}'"""
        import json as _json
        t = _json.loads(targets) if isinstance(targets, str) else targets
        c = _json.loads(intent_contract) if isinstance(intent_contract, str) else intent_contract
        r = await _engine("begin", intent=intent, targets=t, intent_contract=c)
        return SessionStarted(**r)

    @mcp.tool(annotations=ToolAnnotations(idempotentHint=True))
    async def edit_ack() -> StatusReport:
        """Acknowledge that edits have been made. Transitions from BEGUN or VERIFIED to EDITING."""
        r = await _engine("edit_ack")
        return StatusReport(**r)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def inspect_symbol(
        module: str,
        qualname: str,
        detail: Literal["summary", "full"] = "summary",
        limit: int = 3,
    ) -> dict:
        """Inspect one current-project symbol before editing it.

        Returns its AST signature/location, incoming callers, outgoing project
        calls, and unresolved dynamic blind spots.  Summary mode bounds the
        lists for low-token clients; pass limit to lower or raise the bounded
        sample size, or pass detail='full' for every edge.  This never imports
        the target project; use it from BEGUN or EDITING before writing code.
        """
        r = await _engine("inspect_symbol", module=module, qualname=qualname)
        return project_inspection(r, detail=detail, limit=limit)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def review() -> dict:
        """Transition to REVIEWED. Returns whether the tree changed from baseline."""
        return await _engine("review")

    @mcp.tool(annotations=ToolAnnotations(idempotentHint=True))
    async def verify_start(expected_state_hash: str = "") -> Started:
        """Start verification of the current tree. Returns a run_id."""
        return Started(**await _engine("verify_start", expected_state_hash=expected_state_hash))

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def verify_result(
        run_id: str = "",
        detail: Literal["summary", "full"] = "summary",
        limit: int = 3,
    ) -> dict:
        """Run verification and return a compact report by default.

        Pass detail='full' when the complete engine diagnostics are needed.
        Summary mode retains safety verdicts, counts, top failures, tree hash,
        evidence, trust, and next actions without changing engine behavior.
        Use limit to lower or raise the bounded summary sample size; full
        detail remains complete regardless of limit.
        """
        r = await _engine("verify_result", run_id=run_id)
        rep = r.get("report", r)
        return project_verification(rep, detail=detail, limit=limit)

    @mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
    async def checkpoint(label: str) -> dict:
        """Promote a VERIFIED candidate to the new rollback baseline.

        The session returns to EDITING.  A later abort restores this checkpoint,
        preserving the verified work instead of reverting the whole session to
        its original S0 baseline.
        """
        return await _engine("checkpoint", label=label)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def status() -> StatusReport:
        """Get the current session state, tree hash, and allowed transitions."""
        r = await _engine("status")
        return StatusReport(**r)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def guard() -> dict:
        """Evaluate whether the current session meets the configured minimum trust policy."""
        return await _engine("guard")

    @mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
    async def close(expected_hash: str = "") -> dict:
        """Close a VERIFIED session. Fails if tree was modified after verification."""
        return await _engine("close", expected_hash=expected_hash)

    @mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
    async def abort(expected_state_hash: str = "") -> dict:
        """Roll back to the sealed snapshot. Always legal before close."""
        return await _engine("abort", expected_state_hash=expected_state_hash)

    @mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
    async def request_override(claim: str = "{}", scope: str = "{}") -> dict:
        """Request a human override for a FAILED verification. Only from FAILED state."""
        import json as _json
        c = _json.loads(claim) if isinstance(claim, str) else claim
        s = _json.loads(scope) if isinstance(scope, str) else scope
        return await _engine("request_override", claim=c, scope=s)

    @mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
    async def revert_files(paths: list[str]) -> dict:
        """Surgically restore specific files from baseline snapshot without wiping other work."""
        return await _engine("revert_files", paths=paths)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def audit_health(
        root: str = "",
        detail: Literal["summary", "full"] = "summary",
        limit: int = 3,
    ) -> dict:
        """Audit project health with a bounded summary by default.

        Summary mode preserves totals, tier counts, worst/bad samples, and
        environment-gap counts.  Pass detail='full' for the complete engine
        response; limit controls bounded summary samples.
        """
        r = await _engine("audit_health", root=root)
        return project_health(r, detail=detail, limit=limit)

    @mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
    async def synthesize_probe(module: str, qualname: str) -> dict:
        """Synthesize an autonomous executable runtime probe for an untested function."""
        return await _engine("synthesize_probe", module=module, qualname=qualname)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def audit_symbolic_paths(module: str, qualname: str) -> dict:
        """Algebraically analyze all execution paths and branching complexity without test scripts."""
        return await _engine("audit_symbolic_paths", module=module, qualname=qualname)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def diff_symbolic_paths(module: str, qualname: str) -> dict:
        """Algebraically diff execution paths between baseline snapshot and candidate code."""
        return await _engine("diff_symbolic_paths", module=module, qualname=qualname)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def audit_mutants(module: str, qualname: str, max_mutants: int = 5) -> dict:
        """Generate AST mutations of target function to prove verification gates catch real faults."""
        return await _engine("audit_mutants", module=module, qualname=qualname, max_mutants=max_mutants)

    # ── GitTool v3 P0: explain, doctor, resume, schema ──
    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def explain(
        target: str | None = None,
        error_code: str | None = None,
        budget: int = 300,
    ) -> dict:
        """Explain an error code, symbol, or session in plain text with structured data.

        Pass `error_code` (e.g. 'E_GATE_API') for deterministic error guidance.
        Pass `target` for a symbol or session explanation. Use `budget` to cap
        response size (default 300 tokens).
        """
        from gittool.explain import handle_explain
        # handle_explain prints; we need the data directly instead.
        # Replicate the logic inline for MCP structured output.
        from gittool.schema.commands import ExplainData
        from gittool.schema.errors import ErrorCode, get_error_def

        if error_code:
            from gittool.explain import explain_error
            data, next_steps = explain_error(error_code, budget=budget)
        elif target and (target.startswith("E_") or target in ErrorCode.__members__):
            from gittool.explain import explain_error
            data, next_steps = explain_error(target, budget=budget)
        elif target in ("--session", "session", None):
            from gittool.explain import explain_session
            data, next_steps = explain_session(engine, budget=budget)
        else:
            data = ExplainData(
                target=target or "unknown",
                kind="symbol",
                what_changed=[],
                why={"source": "none", "text": "Target inspection"},
                blast_radius={},
                risk="low",
                plain=f"Target {target} inspection recorded.",
            )
            next_steps = [{"cmd": f"gittool context {target}", "why": "inspect symbol contract"}]

        return {
            "target": data.target,
            "kind": data.kind,
            "what_changed": data.what_changed,
            "why": data.why,
            "blast_radius": data.blast_radius,
            "risk": data.risk,
            "plain": data.plain,
            "next_steps": next_steps,
            "budget_used": len(data.plain.split()),
            "budget_limit": budget,
        }

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def doctor() -> dict:
        """Inspect environment, active language drivers, and toolchain capabilities.

        Returns git version, loaded drivers, active gates, and repo state.
        Use this when troubleshooting environment errors.
        """
        from gittool.doctor import inspect_environment
        doc_data = inspect_environment(getattr(engine, "project", None))
        return doc_data.model_dump()

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def resume(takeover: bool = False) -> dict:
        """Resume a persisted session after a crash or CLI restart.

        Detects working-tree drift against the last recorded tree hash.
        Set takeover=true to force resume even if files were modified
        without edit_ack.
        """
        return await _engine("resume", takeover=takeover)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def schema(cmd_name: str | None = None) -> dict:
        """Emit JSON Schema for a command envelope, or all commands if cmd_name omitted.

        Use this to discover the exact output shape of any gittool command
        before calling it from an MCP client.
        """
        from gittool.registry import generate_json_schema
        return generate_json_schema(cmd_name)

    # ── GitTool v4 MCP Tools ──

    @mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
    async def tx_begin(backend: str = "worktree", sparse: list[str] | None = None, sandbox: bool = False) -> dict:
        """Initialize isolated shadow workspace and anchor base commit snapshot."""
        import os
        from gittool.core.tx import TxManager
        root = getattr(engine, "project", os.getcwd())
        tx_mgr = TxManager(repo_root=root)
        info = tx_mgr.begin(backend=backend, sparse=sparse, sandbox=sandbox)
        return {
            "tx_id": info.tx_id,
            "base_commit": info.base_commit,
            "base_tree": info.base_tree,
            "shadow_worktree": info.shadow_worktree,
            "status": info.status,
        }

    @mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
    async def tx_checkpoint(label: str, tx_id: str = "") -> dict:
        """Create an incremental checkpoint in the shadow transaction."""
        import os
        from gittool.core.tx import TxManager
        root = getattr(engine, "project", os.getcwd())
        tx_mgr = TxManager(repo_root=root)
        target_tx = tx_id or tx_mgr._read_active_tx()
        if not target_tx:
            raise _err("E_NO_ACTIVE_TX", detail="No active transaction found")
        cp_commit = tx_mgr.checkpoint(target_tx, label=label)
        return {"tx_id": target_tx, "checkpoint_commit": cp_commit, "label": label}

    @mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
    async def tx_rollback(to_target: str = "base", tx_id: str = "") -> dict:
        """Roll back shadow worktree to a previous checkpoint or baseline snapshot."""
        import os
        from gittool.core.tx import TxManager
        root = getattr(engine, "project", os.getcwd())
        tx_mgr = TxManager(repo_root=root)
        target_tx = tx_id or tx_mgr._read_active_tx()
        if not target_tx:
            raise _err("E_NO_ACTIVE_TX", detail="No active transaction found")
        commit = tx_mgr.rollback(target_tx, to_target=to_target)
        return {"tx_id": target_tx, "target": to_target, "commit": commit}

    @mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
    async def tx_commit(mode: str = "worktree", message: str = "", tx_id: str = "") -> dict:
        """Atomically reconcile concurrent developer edits via in-DB 3-way merge and apply patch."""
        import os
        from gittool.core.tx import TxManager
        root = getattr(engine, "project", os.getcwd())
        tx_mgr = TxManager(repo_root=root)
        target_tx = tx_id or tx_mgr._read_active_tx()
        if not target_tx:
            raise _err("E_NO_ACTIVE_TX", detail="No active transaction found")
        return tx_mgr.commit(target_tx, mode=mode, message=message or None)

    @mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
    async def tx_recover(tx_id: str = "") -> dict:
        """Recover interrupted transaction from WAL."""
        import os
        from gittool.core.tx import TxManager
        root = getattr(engine, "project", os.getcwd())
        tx_mgr = TxManager(repo_root=root)
        target_tx = tx_id or tx_mgr._read_active_tx()
        if not target_tx:
            raise _err("E_NO_ACTIVE_TX", detail="No active transaction found")
        return tx_mgr.recover(target_tx)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def context_slice(symbol: str, budget: int = 800) -> dict:
        """Extract Symbolic Interface Contract (SIC v1) strictly under 800 tokens."""
        import os
        from dataclasses import asdict
        from gittool.core.codegraph import CodeGraph
        from gittool.core.slicer import Slicer
        root = getattr(engine, "project", os.getcwd())
        cg = CodeGraph(repo_root=root)
        sym_info = cg.get_symbol(symbol)
        if not sym_info:
            raise _err("E_NOT_FOUND", detail=f"Symbol '{symbol}' not found")
        slicer = Slicer(budget=budget)
        callers = [asdict(c) for c in cg.get_callers(symbol)]
        callees = [asdict(c) for c in cg.get_callees(symbol)]
        sic = slicer.build_symbolic_contract(sym_info, callers=callers, callees=callees)
        return {"sic_v1": sic, "symbol": symbol, "ok": True}

    @mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
    async def apply_node(file_path: str, symbol: str, code: str, expect_body_hash: str = "", mode: str = "replace") -> dict:
        """Surgically splice replacement code into target AST node with structural frame check."""
        import os
        from gittool.core.patcher import apply_node_surgical
        root = getattr(engine, "project", os.getcwd())
        target_f = os.path.join(root, file_path) if not os.path.isabs(file_path) else file_path
        return apply_node_surgical(
            file_path=target_f,
            symbol=symbol,
            new_code=code,
            expect_body_hash=expect_body_hash or None,
            mode=mode,
        )

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def trace_command(command: list[str], record: bool = False, shrink: bool = False, budget: int = 500) -> dict:
        """Run command under deterministic post-mortem tracer and 8-layer redactor, returning Crash Receipt."""
        import os
        from gittool.core.tracer import TraceRunner, CrashReceipt
        root = getattr(engine, "project", os.getcwd())
        runner = TraceRunner(repo_root=root)
        code, res = runner.run_trace(command=command, record=record, shrink=shrink, budget=budget)
        if isinstance(res, CrashReceipt):
            return {"code": code, "receipt": res.render(budget), "fp": res.fp, "repro": res.repro}
        return {"code": code, "output": res}

    @mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
    async def remember_note(text: str, record_type: str = "forbidden", nodes: list[str] | None = None, severity: int = 2) -> dict:
        """Record hyperedge note into Git Notes (refs/notes/agent-memory) and SQLite FTS5."""
        import os
        from gittool.core.memory import MemoryEngine
        root = getattr(engine, "project", os.getcwd())
        engine_mem = MemoryEngine(repo_root=root)
        rec = engine_mem.remember(text=text, record_type=record_type, nodes=nodes, severity=severity)
        return {"id": rec.rec_id, "type": rec.record_type, "text": rec.text, "nodes": rec.nodes}

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def recall_topic(topic: str, budget: int = 300, page: int = 1) -> dict:
        """Query knowledge hypergraph with BM25 recency decay and prompt-injection fencing."""
        import os
        from gittool.core.memory import MemoryEngine
        root = getattr(engine, "project", os.getcwd())
        engine_mem = MemoryEngine(repo_root=root)
        records, text_out = engine_mem.recall(topic=topic, budget=budget, page=page)
        return {"topic": topic, "rendered": text_out, "count": len(records)}

    return mcp
