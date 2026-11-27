"""Fail-Closed Epistemic Evidence Seal Gate for GitTool v4/v5.

Implements Milestone M3 of GT-UPGRADE-EPISTEMIC-1:
- Evaluates closure completeness, unknown cut set U, and graph conflicts.
- Enforces strict SAFE_TO_SHIP conditions:
  * Zero unknown edges across reached closure (U == empty).
  * Zero conflicting facts.
  * Zero dropped events in runtime witnesses (no partial traces).
  * Tree freshness: no stale reads or post-execution tree drift.
  * Epistemic ledger Merkle chain integrity verified.
"""

from __future__ import annotations

import logging
import time
from typing import Any, List, Literal, NamedTuple, Optional, Sequence

from gittool.analysis.reachability import BlastReport
from gittool.epistemic.ledger import EpistemicProofLedger
from gittool.epistemic.model import (
    ProofID,
    ProofRef,
    TreeOID,
    canonical_digest,
    canonical_dumps,
)
from gittool.observe.summary import RuntimeWitness

logger = logging.getLogger(__name__)

SealDecision = Literal["SEAL_APPROVED", "REJECTED"]


class EvidenceVerdict(NamedTuple):
    """Immutable verdict produced by the evidence seal gate."""

    decision: SealDecision
    reasons: tuple[str, ...]
    unknown_cut_count: int
    conflict_count: int
    stale_proof_count: int
    unproven_fact_count: int
    proof: ProofRef

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "reasons": list(self.reasons),
            "unknown_cut_count": self.unknown_cut_count,
            "conflict_count": self.conflict_count,
            "stale_proof_count": self.stale_proof_count,
            "unproven_fact_count": self.unproven_fact_count,
            "proof": self.proof.to_dict(),
        }


class EvidenceSealGate:
    """Fail-closed gate certifying that all candidate changes satisfy epistemic closure."""

    def __init__(self, ledger: Optional[EpistemicProofLedger] = None) -> None:
        self.ledger = ledger

    def evaluate_seal(
        self,
        blast_report: BlastReport,
        runtime_witness: Optional[RuntimeWitness] = None,
        require_runtime: bool = True,
    ) -> EvidenceVerdict:
        """Evaluates whether candidate modifications are cryptographically safe to ship."""
        reasons: list[str] = []
        unknown_cut_count = len(blast_report.unknown_cut)
        conflict_count = len(blast_report.conflicts)
        stale_proof_count = 0
        unproven_count = 0

        # Gate 1: Unknown Cut Set completeness
        if unknown_cut_count > 0:
            reasons.append(
                f"REJECTED: Non-empty unknown cut set U ({unknown_cut_count} ungrounded dynamic/native boundaries)"
            )

        # Gate 2: Graph conflicts
        if conflict_count > 0:
            reasons.append(
                f"REJECTED: Contradictory evidence detected ({conflict_count} conflicting facts)"
            )

        # Gate 3: Interface contract breaks
        if blast_report.interface_breaks:
            reasons.append(
                f"REJECTED: Unchecked interface breaks ({len(blast_report.interface_breaks)} broken signatures)"
            )

        # Gate 4: Runtime causal witness verification
        if require_runtime:
            if runtime_witness is None:
                reasons.append("REJECTED: Missing required runtime witness for candidate tree")
            else:
                if runtime_witness.status == "PARTIAL" or runtime_witness.dropped_events > 0:
                    reasons.append(
                        f"REJECTED: Incomplete runtime trace (status={runtime_witness.status}, dropped={runtime_witness.dropped_events})"
                    )
                elif runtime_witness.status == "STALE":
                    stale_proof_count += 1
                    reasons.append("REJECTED: Stale runtime witness; tree mutated during trace")
                elif runtime_witness.status == "FAILED":
                    reasons.append("REJECTED: Runtime witness execution failed")

                # Verify tree match between blast report and witness
                if str(runtime_witness.tree) != str(blast_report.tree):
                    stale_proof_count += 1
                    reasons.append(
                        f"REJECTED: Witness tree ({runtime_witness.tree}) does not match blast tree ({blast_report.tree})"
                    )

        # Gate 5: Epistemic ledger integrity
        if self.ledger is not None:
            chain_ok, chain_err = self.ledger.verify_chain_integrity()
            if not chain_ok:
                reasons.append(f"REJECTED: Epistemic proof ledger integrity check failed: {chain_err}")

        decision: SealDecision = "SEAL_APPROVED" if len(reasons) == 0 else "REJECTED"

        verdict_data = {
            "tree": str(blast_report.tree),
            "decision": decision,
            "reasons": reasons,
            "unknown_cut_count": unknown_cut_count,
            "conflict_count": conflict_count,
            "stale_proof_count": stale_proof_count,
            "unproven_count": unproven_count,
        }
        verdict_digest = canonical_digest(verdict_data)

        proof = ProofRef(
            proof_id=ProofID(f"proof-gate-{verdict_digest[:16]}"),
            tree=blast_report.tree,
            kind="POLICY",
            source="evidence_seal_gate",
            digest=verdict_digest,
            created_ns=time.time_ns(),
            expires_ns=None,
        )

        return EvidenceVerdict(
            decision=decision,
            reasons=tuple(reasons),
            unknown_cut_count=unknown_cut_count,
            conflict_count=conflict_count,
            stale_proof_count=stale_proof_count,
            unproven_fact_count=unproven_count,
            proof=proof,
        )
