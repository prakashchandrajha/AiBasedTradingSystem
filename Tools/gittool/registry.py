"""Unified Command Registry for GitTool v3.

Acts as the single source of truth for:
1. AGENTS.md usage contracts
2. JSON Schema generation via `gittool --schema`
3. Dynamic MCP tool schemas in `mcp_front.py`
4. State-machine precondition assertions
5. CLI documentation and doctor introspection
"""
from __future__ import annotations

from typing import Any, Type
from pydantic import BaseModel

from gittool.schema.commands import (
    AbortData,
    BeginData,
    CloseData,
    ContextData,
    DoctorData,
    EditAckData,
    ExplainData,
    ReviewData,
    StatusData,
    VerifyData,
)
from gittool.schema.envelope import Envelope, NextStep
from gittool.state import allowed


class CommandSpec:
    def __init__(
        self,
        name: str,
        summary: str,
        when_to_use: str,
        state_preconditions: list[str],
        output_model: Type[BaseModel],
        exit_codes: dict[int, str],
        input_params: list[str] | None = None,
        read_only: bool = False,
        idempotent: bool = False,
        destructive: bool = False,
    ):
        self.name = name
        self.summary = summary
        self.when_to_use = when_to_use
        self.state_preconditions = state_preconditions
        self.output_model = output_model
        self.exit_codes = exit_codes
        self.input_params = input_params or []
        self.read_only = read_only
        self.idempotent = idempotent
        self.destructive = destructive


# Canonical standard exit codes across all commands
STANDARD_EXIT_CODES = {
    0: "Success (verification passed / operation complete)",
    1: "Gate failure (code change is unsafe or broken)",
    2: "Usage error (invalid arguments or syntax)",
    3: "Illegal state transition or stale session",
    4: "Environment error (git or driver missing)",
    5: "Internal engine error",
    7: "Partial result (budget or timeout exceeded)",
}


COMMAND_REGISTRY: dict[str, CommandSpec] = {
    "begin": CommandSpec(
        name="begin",
        summary="Initialize an isolated, attested editing session",
        when_to_use="Call before editing any files to establish a clean base snapshot",
        state_preconditions=["UNINITIALIZED", "CLOSED", "ABORTED"],
        output_model=BeginData,
        input_params=["intent", "targets", "intent_contract"],
        exit_codes={0: "Session opened", 2: "Missing intent", 3: "Session already open"},
        destructive=False,
    ),
    "edit-ack": CommandSpec(
        name="edit-ack",
        summary="Acknowledge file modifications and capture new working tree snapshot",
        when_to_use="Call immediately after editing files, before running review or verify",
        state_preconditions=["BEGUN", "EDITING", "FAILED", "REVIEWED"],
        output_model=EditAckData,
        input_params=[],
        exit_codes={0: "Edits recorded", 3: "No open session"},
        idempotent=True,
    ),
    "review": CommandSpec(
        name="review",
        summary="Generate blast radius and compute semantic change deltas",
        when_to_use="Call after edit-ack to evaluate impact before running expensive verification gates",
        state_preconditions=["EDITING", "REVIEWED"],
        output_model=ReviewData,
        input_params=[],
        exit_codes={0: "Review ready", 3: "Not in editing state"},
        read_only=True,
    ),
    "verify": CommandSpec(
        name="verify",
        summary="Execute deterministic verification gates on touched symbols and impacted callers",
        when_to_use="Call after review. If it passes (exit 0), you are safe to close/commit",
        state_preconditions=["REVIEWED", "EDITING", "VERIFYING", "OVERRIDE_GRANTED"],
        output_model=VerifyData,
        input_params=["incremental", "full", "depth"],
        exit_codes={0: "All gates pass", 1: "Gate failure", 7: "Partial timeout"},
        read_only=True,
    ),
    "close": CommandSpec(
        name="close",
        summary="Seal cryptographic evidence and generate an attested Git commit",
        when_to_use="Call only after a clean 'verify' pass on the current working tree",
        state_preconditions=["VERIFIED"],
        output_model=CloseData,
        input_params=["expected_hash"],
        exit_codes={0: "Session sealed and committed", 3: "Not verified"},
        destructive=False,
    ),
    "abort": CommandSpec(
        name="abort",
        summary="Discard session modifications and restore tree to base snapshot",
        when_to_use="Call when an edit experiment fails and you need to reset cleanly",
        state_preconditions=["BEGUN", "EDITING", "REVIEWED", "VERIFYING", "FAILED"],
        output_model=AbortData,
        input_params=["expected_state_hash"],
        exit_codes={0: "Session discarded", 3: "No open session"},
        destructive=True,
    ),
    "context": CommandSpec(
        name="context",
        summary="Extract bounded SIC v2 symbolic contract and caller/callee slice for a symbol",
        when_to_use="Call before editing a symbol to understand its contract and invariants within budget",
        state_preconditions=["*"],
        output_model=ContextData,
        input_params=["symbol", "budget", "expand", "tx", "format"],
        exit_codes={0: "Context sliced", 2: "Unknown symbol"},
        read_only=True,
    ),
    "explain": CommandSpec(
        name="explain",
        summary="Explain an error code, changed symbol, or blast radius in plain text",
        when_to_use="Call when a gate fails or error occurs to receive prescriptive fix instructions",
        state_preconditions=["*"],
        output_model=ExplainData,
        input_params=["target", "error_code", "budget", "diff"],
        exit_codes={0: "Explanation emitted", 2: "Unknown target"},
        read_only=True,
    ),
    "doctor": CommandSpec(
        name="doctor",
        summary="Inspect environment, active language drivers, and toolchain capabilities",
        when_to_use="Call when troubleshooting environment errors or checking active gates",
        state_preconditions=["*"],
        output_model=DoctorData,
        input_params=[],
        exit_codes={0: "Health report ready"},
        read_only=True,
    ),
    "status": CommandSpec(
        name="status",
        summary="Inspect active session state, base tree hash, and legal next transitions",
        when_to_use="Call at any time to verify current session position in the state machine",
        state_preconditions=["*"],
        output_model=StatusData,
        input_params=[],
        exit_codes={0: "Status returned"},
        read_only=True,
    ),
    "resume": CommandSpec(
        name="resume",
        summary="Resume a persisted session after a crash or CLI restart",
        when_to_use="Call to resume a session after the CLI process has ended",
        state_preconditions=["*"],
        output_model=StatusData,
        input_params=["takeover"],
        exit_codes={0: "Session resumed", 1: "Drift detected", 3: "No session"},
        read_only=True,
    ),
    "schema": CommandSpec(
        name="schema",
        summary="Emit JSON Schema for commands",
        when_to_use="Call to discover the exact output shape of any gittool command",
        state_preconditions=["*"],
        output_model=DoctorData,
        input_params=["cmd_name"],
        exit_codes={0: "Schema emitted"},
        read_only=True,
    ),
    "agents-md": CommandSpec(
        name="agents-md",
        summary="Generate or validate AGENTS.md usage contract",
        when_to_use="Call to generate or check the agent usage contract",
        state_preconditions=["*"],
        output_model=DoctorData,
        input_params=["write", "check"],
        exit_codes={0: "AGENTS.md generated/checked", 1: "AGENTS.md out of date"},
        read_only=True,
    ),
}


def get_command_spec(name: str) -> CommandSpec | None:
    norm_name = name.replace("_", "-")
    return COMMAND_REGISTRY.get(norm_name) or COMMAND_REGISTRY.get(name)


_TOOL_TO_CLI = {
    "edit_ack": "gittool edit-ack",
    "review": "gittool review",
    "verify_start": "gittool verify --incremental",
    "verify_result": "gittool verify --incremental",
    "close": "gittool close",
    "checkpoint": "gittool checkpoint",
    "abort": "gittool abort",
    "request_override": "gittool request-override",
    "inspect_symbol": "gittool inspect",
    "status": "gittool status",
}


def compute_next_steps(state: str, engine: Any = None) -> list[dict[str, str]]:
    """Return legal next transitions for a state machine state, each with a reason.

    Reasons are derived from the static state machine plus runtime precondition
    checks against the engine (if provided) so an agent never guesses what to run
    next and never gets pointed at a command that will fail.
    """
    tools = allowed(state)
    steps: list[dict[str, str]] = []
    for tool in tools:
        cli_cmd = _TOOL_TO_CLI.get(tool, f"gittool {tool}")
        reason = _transition_reason(tool, state, engine)
        # Skip commands that runtime preconditions block
        if engine is not None and _is_blocked_runtime(tool, state, engine):
            continue
        steps.append({"cmd": cli_cmd, "why": reason})
    return steps


def _transition_reason(tool: str, state: str, engine: Any = None) -> str:
    base_reasons = {
        "edit_ack": "record file changes and capture a new snapshot before review",
        "review": "compute blast radius and semantic deltas before verification",
        "verify_start": "begin deterministic verification gates on changed symbols",
        "verify_result": "complete verification and produce trust verdict",
        "close": "seal evidence and create an attested commit (only after VERIFIED)",
        "checkpoint": "promote verified candidate as the new rollback baseline",
        "abort": "discard session changes and restore tree to baseline",
        "request_override": "request human approval to bypass a failed gate",
        "inspect_symbol": "examine symbol contract, callers, and blind spots",
        "status": "sync session state and legal transitions",
    }
    reason = base_reasons.get(tool, f"proceed from {state} state")

    # Append runtime precondition notes when engine context is available
    if engine is not None:
        try:
            sess = getattr(engine, "session", None)
            if sess is not None:
                h0 = getattr(sess, "h0", None)
                current = getattr(sess, "current_hash", None)
                if h0 and callable(current):
                    try:
                        cur = current()
                        if cur != h0:
                            reason += "; tree has uncommitted changes"
                    except Exception:
                        pass
                last_report = getattr(sess, "last_report", None)
                if last_report and tool == "close":
                    scope = last_report.get("scope", {})
                    if not scope.get("sound", True):
                        reason += "; scope unsound — fix gates first"
        except Exception:
            pass
    return reason


def _is_blocked_runtime(tool: str, state: str, engine: Any) -> bool:
    """Return True if a state-legal transition is blocked by runtime conditions."""
    try:
        sess = getattr(engine, "session", None)
        if sess is None:
            return False

        # close requires VERIFIED state with sound scope
        if tool == "close" and state == "VERIFIED":
            last_report = getattr(sess, "last_report", None)
            if last_report:
                scope = last_report.get("scope", {})
                if not scope.get("sound", True):
                    return True

        # verify_start requires a session in a reviewable state
        if tool == "verify_start" and state in ("BEGUN", "EDITING", "REVIEWED", "FAILED", "VERIFIED"):
            # Check if tree is grounded
            h0 = getattr(sess, "h0", None)
            if not h0:
                return True

        return False
    except Exception:
        return False


def generate_json_schema(cmd_name: str | None = None) -> dict[str, Any]:
    """Generates JSON Schema for a specific command envelope or all commands."""
    if cmd_name:
        spec = get_command_spec(cmd_name)
        if not spec:
            raise ValueError(f"Unknown command: {cmd_name}")
        schema_model = Envelope[spec.output_model]
        return schema_model.model_json_schema()

    # Emit all command schemas
    all_schemas: dict[str, Any] = {}
    for name, spec in COMMAND_REGISTRY.items():
        schema_model = Envelope[spec.output_model]
        all_schemas[name] = schema_model.model_json_schema()
    return all_schemas


def generate_agents_md() -> str:
    """Generates the authoritative AGENTS.md usage contract from the command registry."""
    lines: list[str] = [
        "# gittool: Autonomous AI Usage Contract (Generated - Do Not Edit)",
        "",
        "## 1. Core State Loop",
        "```",
        "begin -> edit -> edit-ack -> review -> verify -> close",
        "                                           │",
        "                                           └──(fail)──> explain / abort",
        "```",
        "",
        "## 2. Decision Table",
        "| Situation | Command | Rationale |",
        "| :--- | :--- | :--- |",
    ]
    for name, spec in COMMAND_REGISTRY.items():
        lines.append(f"| {spec.when_to_use} | `gittool {name}` | {spec.summary} |")

    lines.extend([
        "",
        "## 3. Exit Codes",
        "| Exit Code | Meaning | Agent Action |",
        "| :--- | :--- | :--- |",
        "| **0** | Pass / Success | Proceed to next state indicated in `next[0]` |",
        "| **1** | Gate Failure | Inspect `next` array; do NOT retry blindly |",
        "| **2** | Usage Error | Check syntax via `gittool <cmd> --help` |",
        "| **3** | Illegal State | Run `gittool status` to sync with FSM |",
        "| **4** | Env Error | Run `gittool doctor` to check toolchains |",
        "| **5** | Internal Error | Review stderr logs and report crash |",
        "| **7** | Partial Result | Timeout or token ceiling hit; narrow scope |",
        "",
        "## 4. Hard Invariants for AI Pair Programmers",
        "1. **Never edit outside an open session**: Always run `gittool begin --intent ...` first.",
        "2. **Always ack edits before review**: Run `gittool edit-ack` right after modifying files.",
        "3. **Never claim code is safe without a verified envelope**: `close` is only legal when the latest verify pass tree_hash equals current tree.",
        "4. **On failure, run `next[0].cmd`**: Never retry blindly without fixing the diagnosed issue.",
        "",
    ])
    return "\n".join(lines)


def generate_mcp_tools() -> dict[str, dict[str, Any]]:
    """Generate MCP tool definitions from the command registry.

    Returns a dict mapping tool name to its MCP tool definition:
    {
        "name": str,
        "description": str,
        "inputSchema": dict,  # JSON Schema Draft 2020-12
        "outputSchema": dict,  # JSON Schema Draft 2020-12
        "annotations": {...},
    }
    """
    from gittool.schema.envelope import Envelope

    tools: dict[str, dict[str, Any]] = {}
    for name, spec in COMMAND_REGISTRY.items():
        mcp_name = name.replace("-", "_")
        schema_model = Envelope[spec.output_model]
        output_schema = schema_model.model_json_schema()

        # Build input schema from input_params
        input_properties: dict[str, Any] = {}
        for param in spec.input_params:
            input_properties[param] = {"type": "string", "description": f"Parameter: {param}"}

        input_schema = {
            "type": "object",
            "properties": input_properties,
            "required": [p for p in spec.input_params if p not in ("budget", "depth", "expand", "format")],
        }

        annotations: dict[str, Any] = {}
        if spec.read_only:
            annotations["readOnlyHint"] = True
        if spec.destructive:
            annotations["destructiveHint"] = True
        if spec.idempotent:
            annotations["idempotentHint"] = True

        tools[mcp_name] = {
            "name": mcp_name,
            "description": spec.when_to_use,
            "inputSchema": input_schema,
            "outputSchema": output_schema,
            "annotations": annotations,
            "exit_codes": spec.exit_codes,
            "state_preconditions": spec.state_preconditions,
        }
    return tools


def generate_mcp_tools_json() -> str:
    """Generate MCP tools as a JSON string for embedding in mcp_front.py."""
    import json as _json
    return _json.dumps(generate_mcp_tools(), indent=2)
