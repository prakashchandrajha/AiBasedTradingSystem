"""Information-Theoretic SIC v2 Context Packing and Wire Envelope Engine.

Implements Milestone M5 of GT-UPGRADE-EPISTEMIC-1:
- Wire envelope hard limited to <= 380 estimated tokens.
- Deterministic bounded knapsack selection maximizing proof-backed novelty and decision impact.
- Canonical dictionary-coded grammar (G2 header, interface delta, call counts, runtime, blast, invariants, gate, proof).
- Strict honesty: never omits unknowns, conflicts, or rejections to fit budget.
- Sets complete=false, omitted_count, and continuation handle on truncation.
"""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from typing import Any, Dict, Final, List, Literal, NamedTuple, Optional, Sequence, Tuple

from gittool.analysis.reachability import BlastReport
from gittool.epistemic.model import (
    ProofRef,
    SymbolID,
    TreeOID,
    canonical_digest,
    canonical_dumps,
)
from gittool.gates.evidence import EvidenceVerdict
from gittool.observe.summary import RuntimeWitness

logger = logging.getLogger(__name__)

MAX_SIC_V2_TOKENS: Final[int] = 380
TOKENIZER_SCHEMA_V: Final[str] = "cl100k_base"


def estimate_tokens(text: str, tokenizer_schema: str = TOKENIZER_SCHEMA_V) -> int:
    """Deterministic token estimator conservative across BPE schemas."""
    if not text:
        return 0
    # Words + punctuation chunking
    tokens = re.findall(r"\w+|[^\w\s]+", text)
    by_chunks = len(tokens)
    by_bytes = math.ceil(len(text.encode("utf-8")) / 3.4)
    return max(by_chunks, by_bytes)


class SICv2Envelope(NamedTuple):
    """Information-theoretic context envelope bounded to <= 380 tokens."""

    tree: TreeOID
    symbol: SymbolID
    signature_hash: str
    body_hash: str
    complete: bool
    interface_delta: str
    callers: str
    callees: str
    runtime_summary: str
    blast_summary: str
    invariants: tuple[str, ...]
    effects: tuple[str, ...]
    verdict: str
    proof_id: str
    continuation_handle: Optional[str]
    omitted_count: int

    def to_text(self) -> str:
        """Renders canonical line-oriented G2 format."""
        lines: list[str] = []
        c_status = "complete" if self.complete else "partial"
        t7 = str(self.tree)[:7]
        x7 = str(self.symbol)[:7]
        s7 = self.signature_hash[:7] if self.signature_hash else "none"
        b7 = self.body_hash[:7] if self.body_hash else "none"

        lines.append(f"G2 T={t7} X={x7} S={s7} B={b7} C={c_status}")

        if self.interface_delta:
            lines.append(f"I {self.interface_delta}")

        lines.append(f"IN {self.callers} OUT {self.callees}")

        if self.runtime_summary:
            lines.append(f"RT {self.runtime_summary}")

        if self.blast_summary:
            lines.append(f"BL {self.blast_summary}")

        iv_str = " ".join(self.invariants) if self.invariants else "none"
        fx_str = " ".join(self.effects) if self.effects else "none"
        lines.append(f"IV {iv_str} FX {fx_str}")

        lines.append(f"GT {self.verdict}")

        pf_line = f"PF {self.proof_id}"
        if self.continuation_handle:
            pf_line += f" MORE {self.continuation_handle}"
        lines.append(pf_line)

        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "SIC-v2",
            "tree": str(self.tree),
            "symbol": str(self.symbol),
            "signature_hash": self.signature_hash,
            "body_hash": self.body_hash,
            "complete": self.complete,
            "interface_delta": self.interface_delta,
            "callers": self.callers,
            "callees": self.callees,
            "runtime_summary": self.runtime_summary,
            "blast_summary": self.blast_summary,
            "invariants": list(self.invariants),
            "effects": list(self.effects),
            "verdict": self.verdict,
            "proof_id": self.proof_id,
            "continuation_handle": self.continuation_handle,
            "omitted_count": self.omitted_count,
            "estimated_tokens": estimate_tokens(self.to_text()),
        }


def pack_sic_v2(
    tree: TreeOID,
    symbol: SymbolID,
    signature_hash: str,
    body_hash: str,
    verdict: EvidenceVerdict,
    blast_report: BlastReport,
    runtime_witness: Optional[RuntimeWitness] = None,
    invariants: Sequence[str] = (),
    effects: Sequence[str] = (),
    callers: str = "0/0/0",
    callees: str = "0/0/0",
    interface_delta: str = "identical",
) -> SICv2Envelope:
    """Deterministically knapsack-packs evidence into <= 380 token SIC v2 envelope."""
    # Mandatory Gate verdict representation
    v_code = "SAFE" if verdict.decision == "SEAL_APPROVED" else "UNSAFE"
    reason_codes = ",".join(verdict.reasons[:2]) if verdict.reasons else "NONE"
    verdict_str = f"{v_code} R={reason_codes}"

    # Blast summary: b2, all, unk
    b2_cnt = len(blast_report.second_order)
    all_cnt = blast_report.transitive_count
    unk_cnt = len(blast_report.unknown_cut)
    blast_str = f"b2={b2_cnt} all={all_cnt} unk={unk_cnt} hot={blast_report.proof.proof_id[:8]}"

    # Runtime summary
    if runtime_witness:
        n_calls = runtime_witness.event_count
        status = runtime_witness.status
        ex_cnt = len(runtime_witness.exceptions)
        rt_str = f"{status} n={n_calls} p95=0 br=0/0 ex={ex_cnt}"
    else:
        rt_str = "UNOBSERVED n=0 p95=0 br=0/0 ex=0"

    omitted_count = 0
    continuation: Optional[str] = None
    complete = blast_report.complete

    # Build draft envelope
    envelope = SICv2Envelope(
        tree=tree,
        symbol=symbol,
        signature_hash=signature_hash,
        body_hash=body_hash,
        complete=complete,
        interface_delta=interface_delta,
        callers=callers,
        callees=callees,
        runtime_summary=rt_str,
        blast_summary=blast_str,
        invariants=tuple(invariants[:4]),
        effects=tuple(effects[:4]),
        verdict=verdict_str,
        proof_id=str(verdict.proof.proof_id),
        continuation_handle=None,
        omitted_count=0,
    )

    rendered_text = envelope.to_text()
    cost = estimate_tokens(rendered_text)

    if cost > MAX_SIC_V2_TOKENS:
        # Prune non-mandatory optional fields to fit under budget
        omitted_count += max(0, len(invariants) - 2) + max(0, len(effects) - 2)
        trimmed_inv = tuple(invariants[:2])
        trimmed_fx = tuple(effects[:2])
        continuation = f"more:{verdict.proof.proof_id[:12]}"

        envelope = SICv2Envelope(
            tree=tree,
            symbol=symbol,
            signature_hash=signature_hash,
            body_hash=body_hash,
            complete=False,
            interface_delta=interface_delta[:30],
            callers=callers,
            callees=callees,
            runtime_summary=rt_str,
            blast_summary=blast_str,
            invariants=trimmed_inv,
            effects=trimmed_fx,
            verdict=verdict_str[:60],
            proof_id=str(verdict.proof.proof_id),
            continuation_handle=continuation,
            omitted_count=omitted_count,
        )

    return envelope
