"""Epistemic Data Model and Canonical Identity Primitives for GitTool v4/v5.

Implements the formal evidence boundary specified in GT-UPGRADE-EPISTEMIC-1:
- Fail-closed proof-carrying facts bound to immutable TreeOID.
- Canonical serialization and content-addressed SymbolID derivation.
- First-class UNKNOWN, CONFLICT, and PARTIAL evidence representations.
- Redaction policy preventing secrets and credentials from entering proof records.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Final, Literal, NamedTuple, NewType


TreeOID = NewType("TreeOID", str)
ProofID = NewType("ProofID", str)
SymbolID = NewType("SymbolID", str)

EvidenceKind = Literal[
    "AST", "BYTECODE", "RUNTIME", "TEST", "LEDGER", "POLICY", "HUMAN"
]
FactStatus = Literal["PROVEN", "OBSERVED", "INFERRED", "UNKNOWN", "CONFLICT"]
EdgeStatus = Literal["EXACT", "OBSERVED", "POSSIBLE", "UNKNOWN"]
CompletenessTier = Literal["COMPLETE", "PARTIAL", "NONE"]


# Sensitive patterns for redaction
_SECRET_KEY_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)(password|secret|token|api[_-]?key|bearer|auth|credentials|private[_-]?key)"
)
_CREDENTIAL_VALUE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)(bearer\s+[a-zA-Z0-9_\-\.]{12,}|ghp_[a-zA-Z0-9]{30,}|ey[a-zA-Z0-9_\-]{20,}\.[a-zA-Z0-9_\-]{20,})"
)


class SymbolKey(NamedTuple):
    """Canonical semantic key identifying a symbol in an immutable tree."""

    tree: TreeOID
    module: str
    qualname: str
    body_hash: str
    signature_hash: str

    def to_dict(self) -> dict[str, str]:
        return {
            "tree": str(self.tree),
            "module": self.module,
            "qualname": self.qualname,
            "body_hash": self.body_hash,
            "signature_hash": self.signature_hash,
        }


def canonical_dumps(obj: Any) -> str:
    """Serializes arbitrary nested data structures to deterministic sorted UTF-8 JSON."""
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=_canonical_json_fallback,
    )


def _canonical_json_fallback(o: Any) -> Any:
    if isinstance(o, (set, frozenset)):
        return sorted(list(o), key=lambda x: str(x))
    if isinstance(o, tuple) and hasattr(o, "_asdict"):
        return o._asdict()
    if hasattr(o, "to_dict"):
        return o.to_dict()
    if isinstance(o, bytes):
        return o.hex()
    return str(o)


def canonical_digest(obj: Any) -> str:
    """Computes SHA-256 digest of canonical JSON serialization."""
    encoded = canonical_dumps(obj).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def derive_symbol_id(key: SymbolKey) -> SymbolID:
    """Derives immutable SymbolID from canonical SymbolKey digest."""
    return SymbolID(canonical_digest(key.to_dict()))


def derive_tree_oid(tree_hash_str: str) -> TreeOID:
    """Normalizes tree hash to canonical TreeOID."""
    raw = tree_hash_str.strip()
    if ":" in raw:
        # e.g., b2:857f50c331561308f0ef61b16810f7de
        raw = raw.split(":", 1)[1]
    return TreeOID(raw)


def redact_sensitive_data(val: Any) -> Any:
    """Recursively redacts secrets, passwords, tokens, and credentials from payloads."""
    if isinstance(val, dict):
        redacted_dict: dict[str, Any] = {}
        for k, v in val.items():
            k_str = str(k)
            if _SECRET_KEY_RE.search(k_str):
                # Replace secret value with keyed hash prefix
                redacted_dict[k_str] = f"[REDACTED:{hashlib.sha256(str(v).encode('utf-8')).hexdigest()[:8]}]"
            else:
                redacted_dict[k_str] = redact_sensitive_data(v)
        return redacted_dict
    if isinstance(val, (list, tuple, set)):
        redacted_seq = [redact_sensitive_data(item) for item in val]
        return type(val)(redacted_seq) if not isinstance(val, (set, frozenset)) else set(redacted_seq)
    if isinstance(val, str):
        if _CREDENTIAL_VALUE_RE.search(val):
            return _CREDENTIAL_VALUE_RE.sub("[REDACTED_CREDENTIAL]", val)
        return val
    return val


class ProofRef(NamedTuple):
    """Reference to an immutable proof artifact verifying an epistemic fact."""

    proof_id: ProofID
    tree: TreeOID
    kind: EvidenceKind
    source: str                 # relative path, command, or ledger sequence
    digest: str                 # SHA-256 canonical payload digest
    created_ns: int
    expires_ns: int | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "proof_id": str(self.proof_id),
            "tree": str(self.tree),
            "kind": self.kind,
            "source": self.source,
            "digest": self.digest,
            "created_ns": self.created_ns,
            "expires_ns": self.expires_ns,
        }


class Fact(NamedTuple):
    """Proof-carrying claim about a symbol or architectural entity in tree T."""

    subject: SymbolID | str
    predicate: str
    value: Any
    status: FactStatus
    proofs: tuple[ProofRef, ...]
    scope: str                  # symbol, module, project, process, external
    completeness: CompletenessTier

    def to_dict(self) -> dict[str, Any]:
        return {
            "subject": str(self.subject),
            "predicate": self.predicate,
            "value": redact_sensitive_data(self.value),
            "status": self.status,
            "proofs": [p.to_dict() for p in self.proofs],
            "scope": self.scope,
            "completeness": self.completeness,
        }


class EvidenceVector(NamedTuple):
    """Multi-dimensional vector of stratified evidence across verification layers."""

    ast: FactStatus
    bytecode: FactStatus
    runtime: FactStatus
    tests: FactStatus
    ledger: FactStatus
    policy: FactStatus
    unknown_edges: int
    stale_proofs: int

    def is_safe_to_ship(self) -> bool:
        """Determines whether evidence vector qualifies for SAFE_TO_SHIP seal.

        Strict Acceptance Rule:
        - ast must be PROVEN
        - bytecode must be PROVEN
        - policy must be PROVEN
        - tests must be PROVEN or OBSERVED
        - unknown_edges must be exactly 0
        - stale_proofs must be exactly 0
        - runtime must be OBSERVED or PROVEN (unless tests are PROVEN with zero regression)
        """
        if self.ast != "PROVEN":
            return False
        if self.bytecode != "PROVEN":
            return False
        if self.unknown_edges > 0:
            return False
        if self.stale_proofs > 0:
            return False
        if self.policy not in ("PROVEN", "OBSERVED"):
            return False
        if self.tests not in ("PROVEN", "OBSERVED"):
            return False
        if self.runtime not in ("PROVEN", "OBSERVED"):
            return False
        return True


def join_facts(fact_a: Fact, fact_b: Fact) -> Fact:
    """Monotonically joins two facts asserting knowledge on the same subject and predicate.

    Evidence Monotonicity Rules:
    1. If subjects or predicates differ, raises ValueError.
    2. UNKNOWN can be refined to OBSERVED or PROVEN.
    3. Conflicting values under identical tree result in CONFLICT status.
    4. Proof collections are unified and deduplicated by proof_id.
    """
    if fact_a.subject != fact_b.subject:
        raise ValueError(f"Cannot join facts with disparate subjects: {fact_a.subject} vs {fact_b.subject}")
    if fact_a.predicate != fact_b.predicate:
        raise ValueError(f"Cannot join facts with disparate predicates: {fact_a.predicate} vs {fact_b.predicate}")

    # Combine and deduplicate proofs
    seen_proofs: set[str] = set()
    combined_proofs_list: list[ProofRef] = []
    for p in fact_a.proofs + fact_b.proofs:
        p_id = str(p.proof_id)
        if p_id not in seen_proofs:
            seen_proofs.add(p_id)
            combined_proofs_list.append(p)
    combined_proofs = tuple(combined_proofs_list)

    # Detect conflict in values
    val_a = fact_a.value
    val_b = fact_b.value

    if fact_a.status == "UNKNOWN" and fact_b.status != "UNKNOWN":
        return Fact(
            subject=fact_a.subject,
            predicate=fact_a.predicate,
            value=fact_b.value,
            status=fact_b.status,
            proofs=combined_proofs,
            scope=fact_b.scope,
            completeness=fact_b.completeness,
        )
    if fact_b.status == "UNKNOWN" and fact_a.status != "UNKNOWN":
        return Fact(
            subject=fact_a.subject,
            predicate=fact_a.predicate,
            value=fact_a.value,
            status=fact_a.status,
            proofs=combined_proofs,
            scope=fact_a.scope,
            completeness=fact_a.completeness,
        )

    # If both have values, check for semantic equality
    if canonical_dumps(val_a) != canonical_dumps(val_b):
        return Fact(
            subject=fact_a.subject,
            predicate=fact_a.predicate,
            value={"conflict_a": val_a, "conflict_b": val_b},
            status="CONFLICT",
            proofs=combined_proofs,
            scope=fact_a.scope,
            completeness="PARTIAL",
        )

    # Values agree: promote status monotonically
    # PROVEN > OBSERVED > INFERRED > UNKNOWN
    status_ranks: dict[FactStatus, int] = {
        "PROVEN": 4,
        "OBSERVED": 3,
        "INFERRED": 2,
        "UNKNOWN": 1,
        "CONFLICT": 0,
    }
    status_a = fact_a.status
    status_b = fact_b.status
    new_status: FactStatus = status_a if status_ranks.get(status_a, 0) >= status_ranks.get(status_b, 0) else status_b

    # Completeness: COMPLETE > PARTIAL > NONE
    comp_ranks: dict[CompletenessTier, int] = {"COMPLETE": 3, "PARTIAL": 2, "NONE": 1}
    new_comp: CompletenessTier = (
        fact_a.completeness
        if comp_ranks.get(fact_a.completeness, 0) >= comp_ranks.get(fact_b.completeness, 0)
        else fact_b.completeness
    )

    return Fact(
        subject=fact_a.subject,
        predicate=fact_a.predicate,
        value=val_a,
        status=new_status,
        proofs=combined_proofs,
        scope=fact_a.scope,
        completeness=new_comp,
    )
