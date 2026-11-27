"""Pydantic data models for every command's structured payload in GitTool v3."""
from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field


class BeginData(BaseModel):
    model_config = ConfigDict(extra="ignore")

    session_id: str = Field(description="Unique prefixed session identifier: s_<hash>")
    base_tree_hash: str = Field(description="Git tree OID at the moment session opened")
    intent: str = Field(description="Stated purpose of the modification session")
    targets: dict[str, list[str]] = Field(default_factory=dict, description="Optional target modules/symbols")
    created_at: str = Field(description="UTC ISO timestamp of session creation")


class EditAckData(BaseModel):
    model_config = ConfigDict(extra="ignore")

    session_id: str = Field(description="Active session ID")
    modified_files: list[str] = Field(default_factory=list, description="Repo-relative paths touched")
    dirty_symbols: list[str] = Field(default_factory=list, description="Symbols with modified signatures or bodies")
    tree_hash: str = Field(description="New working tree OID after modifications")


class ReviewData(BaseModel):
    model_config = ConfigDict(extra="ignore")

    session_id: str = Field(description="Active session ID")
    changed_symbols_count: int = Field(default=0)
    blast_radius: dict[str, Any] = Field(default_factory=dict, description="Direct callers, callees, and impacted tests")
    intent_alignment: Literal["aligned", "partial", "misaligned", "unclear"] = Field(default="aligned")
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    risks: list[dict[str, Any]] = Field(default_factory=list)


class GateResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    gate: str
    verdict: Literal["pass", "fail", "skipped", "inconclusive"]
    elapsed_ms: int = 0
    details: dict[str, Any] = Field(default_factory=dict)


class ScopeReport(BaseModel):
    model_config = ConfigDict(extra="ignore")

    mode: Literal["incremental", "full"] = Field(default="incremental")
    dirty_symbols: list[str] = Field(default_factory=list)
    impacted_symbols: list[str] = Field(default_factory=list)
    impact_depth: int = Field(default=2)
    cache_hit_ratio: float = Field(default=0.0)
    sound: bool = Field(default=True)
    fallback_reason: str | None = None


class VerifyData(BaseModel):
    model_config = ConfigDict(extra="ignore")

    session_id: str = Field(description="Active session ID")
    tree_hash: str = Field(description="Verified working tree OID")
    gates: dict[str, GateResult] = Field(default_factory=dict)
    scope: ScopeReport = Field(default_factory=ScopeReport)
    sound: bool = Field(default=True, description="True if verification is mathematically sound without skipped critical gates")


class CloseData(BaseModel):
    model_config = ConfigDict(extra="ignore")

    session_id: str = Field(description="Closed session ID")
    commit_oid: str = Field(description="Attested Git commit OID")
    seal_hash: str = Field(description="Cryptographic evidence seal hash")
    attested_by: str = Field(description="Key ID or agent identity certifying the close")


class AbortData(BaseModel):
    model_config = ConfigDict(extra="ignore")

    session_id: str = Field(description="Aborted session ID")
    restored_tree_hash: str = Field(description="Tree OID restored to base snapshot")
    cleaned_up: bool = Field(default=True)


class ContextData(BaseModel):
    model_config = ConfigDict(extra="ignore")

    symbol: str = Field(description="Symbol identifier: sym:<id>")
    contract: dict[str, Any] = Field(default_factory=dict, description="SIC v2 contract (signature, pre/post, invariants)")
    callers: list[str] = Field(default_factory=list, description="Direct callers")
    callees: list[str] = Field(default_factory=list, description="Direct callees")
    tests: list[str] = Field(default_factory=list, description="Covering test selectors")
    omitted: list[dict[str, Any]] = Field(default_factory=list, description="Sections pruned to respect token ceiling")


class ExplainData(BaseModel):
    model_config = ConfigDict(extra="ignore")

    target: str = Field(description="Symbol, diff, or error code explained")
    kind: Literal["symbol", "diff", "session", "error"]
    what_changed: list[dict[str, Any]] = Field(default_factory=list)
    why: dict[str, Any] = Field(default_factory=dict, description="Provenance: intent | commit | memory | none")
    blast_radius: dict[str, Any] = Field(default_factory=dict)
    risk: str = Field(default="low")
    plain: str = Field(description="Human and agent-readable plain text explanation")


class DoctorData(BaseModel):
    model_config = ConfigDict(extra="ignore")

    gittool_version: str = Field(default="3.0.0")
    python_version: str
    git_version: str
    project_root: str
    project_type: str = "python"
    loaded_drivers: list[str] = Field(default_factory=list)
    active_gates: list[str] = Field(default_factory=list)
    repo_state: dict[str, Any] = Field(default_factory=dict)


class StatusData(BaseModel):
    model_config = ConfigDict(extra="ignore")

    session_id: str | None = None
    state: str = Field(default="UNINITIALIZED")
    legal_transitions: list[str] = Field(default_factory=list)
    base_tree_hash: str | None = None
    current_tree_hash: str | None = None
    drifted: bool = Field(default=False)
    drifted_files: list[str] = Field(default_factory=list)
