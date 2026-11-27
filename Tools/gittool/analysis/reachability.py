"""Deterministic Evidence Graph Closure and Blast Radius Engine for GitTool v4/v5.

Implements Milestone M3 of GT-UPGRADE-EPISTEMIC-1:
- Directed adjacency operators A+ (callees/effects) and A- (callers/importers).
- Exact second-order blast radius B_2(M) with deterministic work queue ordered by (distance, edge_kind, source, target).
- Full transitive closure B* with predecessor edge tracking.
- Interface contract delta verification across reached symbols.
- Strict unknown cut set U computation: non-empty U halts verification with fail-closed rejection.
"""

from __future__ import annotations

import heapq
import logging
import time
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Dict, List, Literal, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

from gittool.analysis.grounding import Edge
from gittool.epistemic.model import (
    Fact,
    ProofID,
    ProofRef,
    SymbolID,
    TreeOID,
    canonical_digest,
    canonical_dumps,
)

logger = logging.getLogger(__name__)


class BlastReport(NamedTuple):
    """Complete, proof-carrying closure and blast radius verification artifact."""

    tree: TreeOID
    modified: tuple[SymbolID, ...]
    second_order: tuple[SymbolID, ...]
    transitive_count: int
    interface_breaks: tuple[Fact, ...]
    runtime_hotspots: tuple[Fact, ...]
    unknown_cut: tuple[Fact, ...]
    conflicts: tuple[Fact, ...]
    complete: bool
    proof: ProofRef

    def to_dict(self) -> dict[str, Any]:
        return {
            "tree": str(self.tree),
            "modified": [str(s) for s in self.modified],
            "second_order": [str(s) for s in self.second_order],
            "transitive_count": self.transitive_count,
            "interface_breaks": [f.to_dict() for f in self.interface_breaks],
            "runtime_hotspots": [f.to_dict() for f in self.runtime_hotspots],
            "unknown_cut": [f.to_dict() for f in self.unknown_cut],
            "conflicts": [f.to_dict() for f in self.conflicts],
            "complete": self.complete,
            "proof": self.proof.to_dict(),
        }


class ReachabilityEngine:
    """Fixed-point graph reachability and second-order closure analyzer."""

    def __init__(
        self,
        edges: Sequence[Edge],
        symbols: Optional[Mapping[SymbolID, Any]] = None,
    ) -> None:
        self.edges = list(edges)
        self.symbols = dict(symbols) if symbols else {}

        # Adjacency indexes
        # A+: source -> [(target, kind, edge)] (outgoing: callees, dataflow, effects)
        self._fwd_adj: dict[str, list[tuple[str, str, Edge]]] = defaultdict(list)
        # A-: target -> [(source, kind, edge)] (incoming: callers, consumers)
        self._rev_adj: dict[str, list[tuple[str, str, Edge]]] = defaultdict(list)

        for e in self.edges:
            s_str = str(e.source)
            t_str = str(e.target)
            self._fwd_adj[s_str].append((t_str, e.kind, e))
            self._rev_adj[t_str].append((s_str, e.kind, e))

    def compute_blast_radius(
        self,
        modified: Sequence[SymbolID],
        tree: TreeOID,
        baseline_symbols: Optional[Mapping[SymbolID, Any]] = None,
    ) -> BlastReport:
        """Computes B_2(M), full transitive closure B*, interface breaks, and unknown cut U."""
        mod_set: set[str] = {str(m) for m in modified}
        visited_dist: dict[str, int] = {}
        predecessor_edges: dict[str, Edge] = {}

        # Deterministic min-heap queue: (distance, edge_kind, source, target, edge_obj)
        # Seed distance 0
        queue: list[tuple[int, str, str, str, Optional[Edge]]] = []
        for m in sorted(mod_set):
            visited_dist[m] = 0
            heapq.heappush(queue, (0, "MODIFIED", m, m, None))

        while queue:
            dist, kind, src, curr, parent_edge = heapq.heappop(queue)

            if parent_edge is not None and curr not in predecessor_edges:
                predecessor_edges[curr] = parent_edge

            next_dist = dist + 1

            # Traverse A+ (callees/effects)
            for nxt, e_kind, edge in sorted(self._fwd_adj.get(curr, []), key=lambda x: (x[1], x[0])):
                if nxt not in visited_dist or next_dist < visited_dist[nxt]:
                    visited_dist[nxt] = next_dist
                    heapq.heappush(queue, (next_dist, e_kind, curr, nxt, edge))

            # Traverse A- (callers/importers)
            for prev, e_kind, edge in sorted(self._rev_adj.get(curr, []), key=lambda x: (x[1], x[0])):
                if prev not in visited_dist or next_dist < visited_dist[prev]:
                    visited_dist[prev] = next_dist
                    heapq.heappush(queue, (next_dist, e_kind, curr, prev, edge))

        # Extract B_2 (symbols reached within distance <= 2)
        b2_symbols: list[SymbolID] = [
            SymbolID(s) for s, d in sorted(visited_dist.items()) if d <= 2 and not s.startswith("unknown:")
        ]
        all_reached: set[str] = set(visited_dist.keys())
        transitive_count = len([s for s in all_reached if not s.startswith("unknown:")])

        # Interface contract breaks across reached symbols
        interface_breaks: list[Fact] = []
        if baseline_symbols:
            for s_str in sorted(all_reached):
                sym_id = SymbolID(s_str)
                cand_sym = self.symbols.get(sym_id)
                base_sym = baseline_symbols.get(sym_id)
                if cand_sym and base_sym:
                    # Compare signatures
                    c_sig = getattr(cand_sym, "signature", None)
                    b_sig = getattr(base_sym, "signature", None)
                    if c_sig != b_sig:
                        proof_ref = ProofRef(
                            proof_id=ProofID(f"proof-break-{s_str[:12]}"),
                            tree=tree,
                            kind="AST",
                            source=s_str,
                            digest=canonical_digest({"cand": str(c_sig), "base": str(b_sig)}),
                            created_ns=time.time_ns(),
                            expires_ns=None,
                        )
                        interface_breaks.append(
                            Fact(
                                subject=sym_id,
                                predicate="INTERFACE_BREAK",
                                value={
                                    "symbol": s_str,
                                    "baseline_signature": str(b_sig),
                                    "candidate_signature": str(c_sig),
                                },
                                status="PROVEN",
                                proofs=(proof_ref,),
                                scope="symbol",
                                completeness="COMPLETE",
                            )
                        )

        # Build Unknown Cut Set U
        unknown_cut: list[Fact] = []
        conflicts: list[Fact] = []

        for e in self.edges:
            s_str = str(e.source)
            t_str = str(e.target)

            # Check if edge touches the reached transitive closure
            if s_str in all_reached or t_str in all_reached:
                if e.status == "CONFLICT":
                    proof_ref = ProofRef(
                        proof_id=ProofID(f"proof-conf-{s_str[:6]}-{t_str[:6]}"),
                        tree=tree,
                        kind="AST",
                        source=f"{s_str}->{t_str}",
                        digest=canonical_digest(e.to_dict()),
                        created_ns=time.time_ns(),
                        expires_ns=None,
                    )
                    conflicts.append(
                        Fact(
                            subject=e.source,
                            predicate="CONFLICT",
                            value={"source": s_str, "target": t_str, "kind": e.kind},
                            status="CONFLICT",
                            proofs=(proof_ref,),
                            scope="symbol",
                            completeness="COMPLETE",
                        )
                    )
                elif e.status == "UNKNOWN" or t_str.startswith("unknown:"):
                    proof_ref = ProofRef(
                        proof_id=ProofID(f"proof-unk-{s_str[:6]}-{t_str[:6]}"),
                        tree=tree,
                        kind="AST",
                        source=f"{s_str}->{t_str}",
                        digest=canonical_digest(e.to_dict()),
                        created_ns=time.time_ns(),
                        expires_ns=None,
                    )
                    unknown_cut.append(
                        Fact(
                            subject=e.source,
                            predicate="UNKNOWN_CUT",
                            value={
                                "source": s_str,
                                "target": t_str,
                                "kind": e.kind,
                                "callsites": list(e.callsites),
                            },
                            status="UNKNOWN",
                            proofs=(proof_ref,),
                            scope="symbol",
                            completeness="PARTIAL",
                        )
                    )

        # Completeness invariant: U == empty and conflicts == empty
        is_complete = (len(unknown_cut) == 0) and (len(conflicts) == 0)

        report_payload = {
            "tree": str(tree),
            "modified": [str(m) for m in modified],
            "second_order": [str(s) for s in b2_symbols],
            "transitive_count": transitive_count,
            "interface_breaks_count": len(interface_breaks),
            "unknown_cut_count": len(unknown_cut),
            "conflicts_count": len(conflicts),
            "complete": is_complete,
        }
        report_digest = canonical_digest(report_payload)

        proof = ProofRef(
            proof_id=ProofID(f"proof-blast-{report_digest[:16]}"),
            tree=tree,
            kind="AST",
            source="reachability_engine",
            digest=report_digest,
            created_ns=time.time_ns(),
            expires_ns=None,
        )

        return BlastReport(
            tree=tree,
            modified=tuple(modified),
            second_order=tuple(b2_symbols),
            transitive_count=transitive_count,
            interface_breaks=tuple(interface_breaks),
            runtime_hotspots=(),
            unknown_cut=tuple(unknown_cut),
            conflicts=tuple(conflicts),
            complete=is_complete,
            proof=proof,
        )
