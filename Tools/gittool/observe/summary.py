"""Runtime Witness Aggregation and Epistemic Observation Contracts for GitTool v4/v5.

Implements Section 4.1 and Section 4.3 of GT-UPGRADE-EPISTEMIC-1:
- WorkloadSpec defining bounded, isolated execution contracts.
- RuntimeWitness encapsulating call frequencies, latencies, branches, exceptions, and side effects.
- Formal transition statuses: COMPLETE, PARTIAL (dropped events / overflow), FAILED, and STALE.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Literal, NamedTuple, Optional, Sequence

from gittool.epistemic.model import (
    ProofRef,
    TreeOID,
    canonical_digest,
    canonical_dumps,
)


OBSERVER_SCHEMA_V: str = "2.0"
WitnessStatus = Literal["COMPLETE", "PARTIAL", "FAILED", "STALE"]


class WorkloadSpec(NamedTuple):
    """Execution policy specification for observing runtime evidence."""

    command: tuple[str, ...]
    cwd: str
    env_digest: str
    timeout_s: float
    max_events: int
    sample_rate: float
    target_symbols: tuple[str, ...]
    allow_network: bool = False
    allow_subprocess: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "command": list(self.command),
            "cwd": self.cwd,
            "env_digest": self.env_digest,
            "timeout_s": self.timeout_s,
            "max_events": self.max_events,
            "sample_rate": self.sample_rate,
            "target_symbols": list(self.target_symbols),
            "allow_network": self.allow_network,
            "allow_subprocess": self.allow_subprocess,
        }

    def compute_digest(self) -> str:
        return canonical_digest(self.to_dict())


@dataclass(frozen=True)
class CallWitness:
    """Record of observed function/method invocation transition p -> q."""

    caller: str
    callee: str
    callsite: str
    count: int
    latency: dict[str, Any]
    exception_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "caller": self.caller,
            "callee": self.callee,
            "callsite": self.callsite,
            "count": self.count,
            "latency": self.latency,
            "exception_count": self.exception_count,
        }


@dataclass(frozen=True)
class BranchWitness:
    """Record of observed branch condition execution."""

    branch_id: str
    taken_count: int
    unexplored_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "branch_id": self.branch_id,
            "taken_count": self.taken_count,
            "unexplored_count": self.unexplored_count,
        }


@dataclass(frozen=True)
class ExceptionWitness:
    """Record of observed runtime exception propagation path."""

    exception_class: str
    count: int
    propagation_path: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "exception_class": self.exception_class,
            "count": self.count,
            "propagation_path": list(self.propagation_path),
        }


@dataclass(frozen=True)
class EffectWitness:
    """Record of observed environmental interaction (I/O, network, process)."""

    effect_type: str
    count: int
    resource_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "effect_type": self.effect_type,
            "count": self.count,
            "resource_digest": self.resource_digest,
        }


@dataclass(frozen=True)
class CoverageWitness:
    """Record of executed code line coverage for a symbol."""

    symbol_qualname: str
    lines_covered: int
    total_lines: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol_qualname": self.symbol_qualname,
            "lines_covered": self.lines_covered,
            "total_lines": self.total_lines,
        }


@dataclass(frozen=True)
class RuntimeWitness:
    """Comprehensive runtime evidence record bound to immutable tree T."""

    run_id: str
    tree: TreeOID
    python_build: str
    observer_schema: str
    workload_digest: str
    event_count: int
    dropped_events: int
    calls: tuple[CallWitness, ...]
    branches: tuple[BranchWitness, ...]
    exceptions: tuple[ExceptionWitness, ...]
    side_effects: tuple[EffectWitness, ...]
    coverage: tuple[CoverageWitness, ...]
    status: WitnessStatus
    proof: Optional[ProofRef]

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "tree": str(self.tree),
            "python_build": self.python_build,
            "observer_schema": self.observer_schema,
            "workload_digest": self.workload_digest,
            "event_count": self.event_count,
            "dropped_events": self.dropped_events,
            "calls": [c.to_dict() for c in self.calls],
            "branches": [b.to_dict() for b in self.branches],
            "exceptions": [e.to_dict() for e in self.exceptions],
            "side_effects": [s.to_dict() for s in self.side_effects],
            "coverage": [cov.to_dict() for cov in self.coverage],
            "status": self.status,
            "proof": self.proof.to_dict() if self.proof else None,
        }

    def compute_digest(self) -> str:
        data = self.to_dict()
        data_no_proof = {k: v for k, v in data.items() if k != "proof"}
        return canonical_digest(data_no_proof)
