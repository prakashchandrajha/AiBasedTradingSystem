"""Universal typed envelope contract for GitTool v3.

Every GitTool output (CLI stdout and MCP structuredContent) conforms to this schema:
{
  "schema": "gittool.verify/1",
  "schema_minor": 0,
  "ok": false,
  "verdict": "fail",
  "session": "s_8f3a",
  "tree_hash": "9c1e...",
  "data": {},
  "next": [{"cmd": "gittool explain --error E_GATE_API", "why": "api_compat failed on 2 symbols"}],
  "warnings": [],
  "error": null,
  "budget": {"used": 412, "limit": 800, "degraded": false},
  "elapsed_ms": 930
}
"""
from __future__ import annotations

import json
from typing import Any, Generic, Literal, Sequence, TypeVar
from pydantic import BaseModel, ConfigDict, Field

from gittool.schema.errors import ErrorClass, ErrorCode, get_error_def

T = TypeVar("T")

Verdict = Literal[
    "pass",
    "fail",
    "partial",
    "skipped",
    "needs_human",
    "trusted_deterministic_only",
    "trusted",
]


class NextStep(BaseModel):
    """Guaranteed legal follow-up action eliminating agent guesswork."""
    model_config = ConfigDict(extra="ignore")

    cmd: str = Field(description="Exact CLI command string for the agent to execute")
    why: str = Field(description="Deterministic reason why this transition is recommended")


class BudgetReport(BaseModel):
    """Token budget accounting across named tiers (T0-T3)."""
    model_config = ConfigDict(extra="ignore")

    used: int = Field(default=0, description="Estimated or exact tokens consumed in this response")
    limit: int = Field(default=800, description="Allocated token ceiling")
    degraded: bool = Field(default=False, description="True if payload was pruned or handles returned")


class ErrorBody(BaseModel):
    """Single standard error container across CLI and MCP."""
    model_config = ConfigDict(extra="ignore")

    code: str = Field(description="Unique error enum string (e.g. E_GATE_API)")
    error_class: ErrorClass = Field(description="Classification: user | state | env | gate | internal")
    message: str = Field(description="Human and agent-readable summary of the failure")
    retryable: bool = Field(default=False, description="Whether immediate retry without tree change could succeed")
    hint: str = Field(default="", description="Prescriptive guidance to resolve the error")
    next: list[NextStep] = Field(default_factory=list, description="Targeted recovery commands")


class Envelope(BaseModel, Generic[T]):
    """Cross-cutting universal envelope wrapping every GitTool v3 response."""
    model_config = ConfigDict(
        populate_by_name=True,
        extra="ignore",
        arbitrary_types_allowed=True,
    )

    schema_id: str = Field(alias="schema", description="Namespaced schema id: gittool.<cmd>/<major>")
    schema_minor: int = Field(default=0, description="Additive schema minor version")
    ok: bool = Field(description="True if command succeeded without hard error or gate failure")
    verdict: Verdict = Field(description="Evaluation verdict: pass | fail | partial | skipped | trusted...")
    session: str | None = Field(default=None, description="Active session ID (prefixed s_) or None")
    tree_hash: str | None = Field(default=None, description="Current working tree OID")
    data: T = Field(description="Command-specific structured payload")
    next: list[NextStep] = Field(default_factory=list, description="Legal follow-up transitions with rationale")
    warnings: list[str] = Field(default_factory=list, description="Non-fatal diagnostic warnings")
    error: ErrorBody | None = Field(default=None, description="Populated on failure or partial states")
    budget: BudgetReport | None = Field(default=None, description="Token consumption metrics")
    elapsed_ms: int = Field(default=0, description="Wall-clock execution duration in milliseconds")

    def to_json(self, compact: bool = True) -> str:
        """Serializes envelope to canonical JSON.
        
        Compact mode omits defaults and nulls to maximize token economy.
        """
        data_dict = self.model_dump(
            by_alias=True,
            exclude_none=compact,
        )
        if compact:
            if not self.warnings:
                data_dict.pop("warnings", None)
            if not self.next:
                data_dict.pop("next", None)
        return json.dumps(data_dict, sort_keys=True, separators=(",", ":"), default=str)

    @classmethod
    def success(
        cls,
        schema_id: str,
        data: T,
        verdict: Verdict = "pass",
        session: str | None = None,
        tree_hash: str | None = None,
        next_steps: Sequence[NextStep | dict[str, str]] | None = None,
        warnings: Sequence[str] | None = None,
        budget: BudgetReport | dict[str, Any] | None = None,
        elapsed_ms: int = 0,
    ) -> "Envelope[T]":
        parsed_next: list[NextStep] = []
        if next_steps:
            for n in next_steps:
                if isinstance(n, dict):
                    parsed_next.append(NextStep(cmd=n["cmd"], why=n["why"]))
                else:
                    parsed_next.append(n)

        parsed_budget: BudgetReport | None = None
        if isinstance(budget, dict):
            parsed_budget = BudgetReport(**budget)
        elif isinstance(budget, BudgetReport):
            parsed_budget = budget

        return cls(
            schema=schema_id,
            schema_minor=0,
            ok=(verdict in ("pass", "trusted", "trusted_deterministic_only")),
            verdict=verdict,
            session=session,
            tree_hash=tree_hash,
            data=data,
            next=parsed_next,
            warnings=list(warnings or []),
            error=None,
            budget=parsed_budget,
            elapsed_ms=elapsed_ms,
        )

    @classmethod
    def failure(
        cls,
        schema_id: str,
        code: str | ErrorCode,
        message: str | None = None,
        error_class: ErrorClass | None = None,
        hint: str | None = None,
        data: T | None = None,
        session: str | None = None,
        tree_hash: str | None = None,
        next_steps: Sequence[NextStep | dict[str, str]] | None = None,
        warnings: Sequence[str] | None = None,
        elapsed_ms: int = 0,
    ) -> "Envelope[T]":
        edef = get_error_def(code)
        err_msg = message or edef.description
        err_hint = hint or edef.hint
        err_class = error_class or edef.error_class

        parsed_next: list[NextStep] = []
        if next_steps:
            for n in next_steps:
                if isinstance(n, dict):
                    parsed_next.append(NextStep(cmd=n["cmd"], why=n["why"]))
                else:
                    parsed_next.append(n)
        elif edef.default_next_cmd:
            parsed_next.append(NextStep(cmd=edef.default_next_cmd, why=edef.hint))

        err_body = ErrorBody(
            code=edef.code,
            error_class=err_class,
            message=err_msg,
            retryable=edef.retryable,
            hint=err_hint,
            next=parsed_next,
        )

        return cls(
            schema=schema_id,
            schema_minor=0,
            ok=False,
            verdict="fail",
            session=session,
            tree_hash=tree_hash,
            data=(data if data is not None else {}),  # type: ignore[arg-type]
            next=parsed_next,
            warnings=list(warnings or []),
            error=err_body,
            budget=None,
            elapsed_ms=elapsed_ms,
        )
