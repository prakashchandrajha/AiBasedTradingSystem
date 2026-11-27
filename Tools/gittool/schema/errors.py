"""Standard error codes, classifications, and descriptions for GitTool v3.

Every GitTool error conforms to a unified shape:
{
    "code": "E_GATE_API",
    "error_class": "gate",
    "message": "Signature or export compatibility broken",
    "retryable": false,
    "hint": "Run gittool explain --error E_GATE_API to see impacted symbols",
    "next": [{"cmd": "gittool explain --error E_GATE_API", "why": "inspect broken callers"}]
}
"""
from __future__ import annotations

from enum import Enum
from typing import Literal, NamedTuple

ErrorClass = Literal["user", "state", "env", "gate", "internal"]


class ErrorDef(NamedTuple):
    code: str
    error_class: ErrorClass
    title: str
    description: str
    hint: str
    retryable: bool
    default_next_cmd: str | None


class ErrorCode(str, Enum):
    E_USAGE = "E_USAGE"
    E_ILLEGAL_STATE = "E_ILLEGAL_STATE"
    E_NO_SESSION = "E_NO_SESSION"
    E_DRIFT_DETECTED = "E_DRIFT_DETECTED"
    E_STALE_SESSION = "E_STALE_SESSION"
    E_GATE_API = "E_GATE_API"
    E_GATE_COVERAGE = "E_GATE_COVERAGE"
    E_GATE_LATENCY = "E_GATE_LATENCY"
    E_GATE_SMELL = "E_GATE_SMELL"
    E_GATE_MATH = "E_GATE_MATH"
    E_GATE_TESTS = "E_GATE_TESTS"
    E_GATE_JUDGE = "E_GATE_JUDGE"
    E_ENV_GIT = "E_ENV_GIT"
    E_ENV_DRIVER = "E_ENV_DRIVER"
    E_ENV_JUDGE = "E_ENV_JUDGE"
    E_BUDGET_EXHAUSTED = "E_BUDGET_EXHAUSTED"
    E_TIMEOUT = "E_TIMEOUT"
    E_INTERNAL = "E_INTERNAL"


ERROR_REGISTRY: dict[ErrorCode, ErrorDef] = {
    ErrorCode.E_USAGE: ErrorDef(
        code=ErrorCode.E_USAGE.value,
        error_class="user",
        title="Invalid Usage",
        description="Invalid command arguments or malformed request payload.",
        hint="Check command syntax with 'gittool <cmd> --help' or 'gittool --schema'.",
        retryable=False,
        default_next_cmd="gittool --help",
    ),
    ErrorCode.E_ILLEGAL_STATE: ErrorDef(
        code=ErrorCode.E_ILLEGAL_STATE.value,
        error_class="state",
        title="Illegal State Transition",
        description="The requested operation is not legal from the current session state.",
        hint="Check 'gittool status' to inspect current session state and legal transitions.",
        retryable=False,
        default_next_cmd="gittool status",
    ),
    ErrorCode.E_NO_SESSION: ErrorDef(
        code=ErrorCode.E_NO_SESSION.value,
        error_class="state",
        title="No Active Session",
        description="No active session found in current workspace.",
        hint="Start a new session with 'gittool begin --intent <intent>'.",
        retryable=False,
        default_next_cmd="gittool begin --intent \"initialize work\"",
    ),
    ErrorCode.E_DRIFT_DETECTED: ErrorDef(
        code=ErrorCode.E_DRIFT_DETECTED.value,
        error_class="state",
        title="Unacknowledged Working Tree Drift",
        description="Files were modified on disk without an edit acknowledgment.",
        hint="Run 'gittool edit-ack' to record touched files and update baseline snapshot.",
        retryable=True,
        default_next_cmd="gittool edit-ack",
    ),
    ErrorCode.E_STALE_SESSION: ErrorDef(
        code=ErrorCode.E_STALE_SESSION.value,
        error_class="state",
        title="Stale or Locked Session",
        description="Session descriptor lease expired or is held by another process.",
        hint="Use 'gittool resume --takeover' if the previous process terminated unexpectedly.",
        retryable=False,
        default_next_cmd="gittool resume",
    ),
    ErrorCode.E_GATE_API: ErrorDef(
        code=ErrorCode.E_GATE_API.value,
        error_class="gate",
        title="API Compatibility Gate Failed",
        description="Public symbol signature, arity, or export contract was violated.",
        hint="Inspect affected call sites with 'gittool explain --error E_GATE_API'.",
        retryable=False,
        default_next_cmd="gittool explain --error E_GATE_API",
    ),
    ErrorCode.E_GATE_COVERAGE: ErrorDef(
        code=ErrorCode.E_GATE_COVERAGE.value,
        error_class="gate",
        title="Test Coverage Gate Failed",
        description="Impacted lines or functions lack executable test coverage.",
        hint="Add test cases covering modified branches or run targeted tests.",
        retryable=False,
        default_next_cmd="gittool verify --incremental",
    ),
    ErrorCode.E_GATE_LATENCY: ErrorDef(
        code=ErrorCode.E_GATE_LATENCY.value,
        error_class="gate",
        title="Performance Regression Gate Failed",
        description="Execution latency ratio or algorithmic scaling slope exceeded threshold.",
        hint="Profile modified functions or revert hot-path regressions.",
        retryable=False,
        default_next_cmd="gittool explain --error E_GATE_LATENCY",
    ),
    ErrorCode.E_GATE_SMELL: ErrorDef(
        code=ErrorCode.E_GATE_SMELL.value,
        error_class="gate",
        title="Code Smell / Monotonic Debt Gate Failed",
        description="New anti-patterns (broad excepts, mutable globals, untyped returns) introduced.",
        hint="Review flagged lines with 'gittool smells <path>' and apply typed exceptions.",
        retryable=False,
        default_next_cmd="gittool smells",
    ),
    ErrorCode.E_GATE_MATH: ErrorDef(
        code=ErrorCode.E_GATE_MATH.value,
        error_class="gate",
        title="Mathematical Integrity Gate Failed",
        description="Numerical divergence (ULP bounds) or financial invariant violated.",
        hint="Check floating-point operations and ensure scale-invariant formulation.",
        retryable=False,
        default_next_cmd="gittool verify",
    ),
    ErrorCode.E_GATE_TESTS: ErrorDef(
        code=ErrorCode.E_GATE_TESTS.value,
        error_class="gate",
        title="Test Suite Execution Failed",
        description="One or more unit, integration, or property tests failed.",
        hint="Inspect failed assertions and fix failing cases before verifying.",
        retryable=False,
        default_next_cmd="pytest -q",
    ),
    ErrorCode.E_GATE_JUDGE: ErrorDef(
        code=ErrorCode.E_GATE_JUDGE.value,
        error_class="gate",
        title="LLM Judge Alignment Failed",
        description="Semantic review identified intent mismatch or grounded high risk.",
        hint="Review judge reasoning in the envelope data and address flagged risks.",
        retryable=False,
        default_next_cmd="gittool review --judge",
    ),
    ErrorCode.E_ENV_GIT: ErrorDef(
        code=ErrorCode.E_ENV_GIT.value,
        error_class="env",
        title="Git Environment Error",
        description="Git binary missing, repository corrupted, or worktree error.",
        hint="Ensure git is installed and current directory is a valid git repository.",
        retryable=False,
        default_next_cmd="git status",
    ),
    ErrorCode.E_ENV_DRIVER: ErrorDef(
        code=ErrorCode.E_ENV_DRIVER.value,
        error_class="env",
        title="Language Driver Unavailable",
        description="Required language toolchain (e.g. tsc, go, cargo, tree-sitter) not installed.",
        hint="Install the language toolchain or disable gates requiring native compilation.",
        retryable=False,
        default_next_cmd="gittool doctor",
    ),
    ErrorCode.E_ENV_JUDGE: ErrorDef(
        code=ErrorCode.E_ENV_JUDGE.value,
        error_class="env",
        title="Judge Provider Unavailable",
        description="LLM judge API provider returned an error or API key is not configured.",
        hint="Configure judge provider credentials or use deterministic gates only.",
        retryable=True,
        default_next_cmd="gittool verify",
    ),
    ErrorCode.E_BUDGET_EXHAUSTED: ErrorDef(
        code=ErrorCode.E_BUDGET_EXHAUSTED.value,
        error_class="user",
        title="Token Budget Exhausted",
        description="Payload size exceeds requested token limit; response degraded.",
        hint="Request specific symbol slice with higher budget or use handle expansion.",
        retryable=False,
        default_next_cmd="gittool context --budget 800",
    ),
    ErrorCode.E_TIMEOUT: ErrorDef(
        code=ErrorCode.E_TIMEOUT.value,
        error_class="user",
        title="Command Execution Timeout",
        description="Verification exceeded wall-clock timeout; partial results emitted.",
        hint="Increase --timeout or run targeted incremental verify on dirty symbols.",
        retryable=True,
        default_next_cmd="gittool verify --incremental",
    ),
    ErrorCode.E_INTERNAL: ErrorDef(
        code=ErrorCode.E_INTERNAL.value,
        error_class="internal",
        title="Internal Engine Error",
        description="An unexpected internal exception occurred in GitTool engine.",
        hint="Inspect stderr logs and report traceback to GitTool maintainers.",
        retryable=False,
        default_next_cmd="gittool doctor",
    ),
}


def get_error_def(code: str | ErrorCode) -> ErrorDef:
    """Retrieve error definition, falling back to E_INTERNAL if unrecognized."""
    if isinstance(code, str):
        try:
            code = ErrorCode(code)
        except ValueError:
            return ErrorDef(
                code=code,
                error_class="internal",
                title=f"Unknown Error ({code})",
                description="Unregistered error code encountered.",
                hint="Inspect stderr diagnostics for details.",
                retryable=False,
                default_next_cmd="gittool doctor",
            )
    return ERROR_REGISTRY.get(code, ERROR_REGISTRY[ErrorCode.E_INTERNAL])
