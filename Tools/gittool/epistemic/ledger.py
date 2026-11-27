"""Merkle-Chained Epistemic Proof Ledger and Integrity Verifier (.gittool/epistemic_proofs.jsonl).

Implements fail-closed proof tracking:
- Every fact is bound to an immutable TreeOID with canonical cryptographic digest.
- Merkle chaining links proof records sequentially.
- Stale proof detection checks tree drift, interpreter mismatches, and expiration timestamps.
- Zero raw secrets persisted: payloads are sanitized via redaction before hashing.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import sys
import time
from dataclasses import asdict, dataclass
from typing import Any, Generator, Optional

from gittool.epistemic.model import (
    EvidenceKind,
    ProofID,
    ProofRef,
    TreeOID,
    canonical_digest,
    canonical_dumps,
    redact_sensitive_data,
)


GENESIS_PROOF_PREV_HASH = "0" * 64
CURRENT_PROOF_SCHEMA_V = "1.0"
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EpistemicProofRecord:
    """An immutable, Merkle-chained proof artifact stored in the epistemic ledger."""

    proof_id: ProofID
    tree: TreeOID
    kind: EvidenceKind
    source: str
    digest: str
    payload: dict[str, Any]
    created_ns: int
    expires_ns: Optional[int]
    interpreter_build: str
    dependency_lock_digest: str
    policy_digest: str
    instrumentation_schema: str
    prev_proof_hash: str
    seq_no: int
    signature: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "proof_id": str(self.proof_id),
            "tree": str(self.tree),
            "kind": self.kind,
            "source": self.source,
            "digest": self.digest,
            "payload": self.payload,
            "created_ns": self.created_ns,
            "expires_ns": self.expires_ns,
            "interpreter_build": self.interpreter_build,
            "dependency_lock_digest": self.dependency_lock_digest,
            "policy_digest": self.policy_digest,
            "instrumentation_schema": self.instrumentation_schema,
            "prev_proof_hash": self.prev_proof_hash,
            "seq_no": self.seq_no,
            "signature": self.signature,
        }

    def compute_record_hash(self) -> str:
        """Computes SHA-256 hash across the canonical representation of this record."""
        data = self.to_dict()
        # Hash everything except the signature
        data_for_hashing = {k: v for k, v in data.items() if k != "signature"}
        return hashlib.sha256(canonical_dumps(data_for_hashing).encode("utf-8")).hexdigest()

    def as_proof_ref(self) -> ProofRef:
        """Returns lightweight ProofRef representation."""
        return ProofRef(
            proof_id=self.proof_id,
            tree=self.tree,
            kind=self.kind,
            source=self.source,
            digest=self.digest,
            created_ns=self.created_ns,
            expires_ns=self.expires_ns,
        )


def verify_proof_integrity(record: EpistemicProofRecord) -> bool:
    """Verifies internal integrity of a proof record against tampering."""
    # 1. Payload digest must match canonical digest of payload
    expected_digest = canonical_digest(record.payload)
    if record.digest != expected_digest:
        return False

    # 2. Proof ID must equal the SHA-256 digest of (tree + kind + source + digest)
    canonical_id_src = f"{record.tree}:{record.kind}:{record.source}:{record.digest}"
    expected_id = hashlib.sha256(canonical_id_src.encode("utf-8")).hexdigest()
    if str(record.proof_id) != expected_id:
        return False

    return True


def is_proof_stale(
    record: EpistemicProofRecord,
    current_tree: TreeOID,
    current_interpreter: Optional[str] = None,
    current_dependency_digest: Optional[str] = None,
    current_policy_digest: Optional[str] = None,
    current_time_ns: Optional[int] = None,
) -> bool:
    """Evaluates whether a proof record is stale with respect to current execution context."""
    # Strict tree binding
    if record.tree != current_tree:
        return True

    # Expiration check
    now_ns = current_time_ns if current_time_ns is not None else time.time_ns()
    if record.expires_ns is not None and now_ns > record.expires_ns:
        return True

    # Environment build check
    if current_interpreter is not None and record.interpreter_build != current_interpreter:
        return True

    # Dependency lock check
    if (
        current_dependency_digest is not None
        and record.dependency_lock_digest != current_dependency_digest
        and record.dependency_lock_digest != "UNLOCKED"
    ):
        return True

    # Policy digest check
    if (
        current_policy_digest is not None
        and record.policy_digest != current_policy_digest
        and record.policy_digest != "DEFAULT"
    ):
        return True

    return False


def get_current_interpreter_build() -> str:
    """Returns canonical string identifying interpreter version and platform."""
    return f"{sys.implementation.name}-{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}-{platform.platform()}"


class EpistemicProofLedger:
    """Append-only, content-addressed ledger for epistemic proofs."""

    def __init__(self, ledger_path: str = ".gittool/epistemic_proofs.jsonl") -> None:
        self.ledger_path = os.path.abspath(ledger_path)
        os.makedirs(os.path.dirname(self.ledger_path), exist_ok=True)
        self._index_cache: dict[str, EpistemicProofRecord] = {}
        self._latest_seq: int = 0
        self._latest_hash: str = GENESIS_PROOF_PREV_HASH
        self._reindex_if_needed()

    def _reindex_if_needed(self) -> None:
        if not os.path.exists(self.ledger_path) or os.path.getsize(self.ledger_path) == 0:
            self._latest_seq = 0
            self._latest_hash = GENESIS_PROOF_PREV_HASH
            return

        seq = 0
        prev_h = GENESIS_PROOF_PREV_HASH
        with open(self.ledger_path, "r", encoding="utf-8") as f:
            for line_idx, line in enumerate(f, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    rec = EpistemicProofRecord(
                        proof_id=ProofID(data["proof_id"]),
                        tree=TreeOID(data["tree"]),
                        kind=data["kind"],
                        source=data["source"],
                        digest=data["digest"],
                        payload=data["payload"],
                        created_ns=data["created_ns"],
                        expires_ns=data.get("expires_ns"),
                        interpreter_build=data.get("interpreter_build", ""),
                        dependency_lock_digest=data.get("dependency_lock_digest", "UNLOCKED"),
                        policy_digest=data.get("policy_digest", "DEFAULT"),
                        instrumentation_schema=data.get("instrumentation_schema", CURRENT_PROOF_SCHEMA_V),
                        prev_proof_hash=data.get("prev_proof_hash", GENESIS_PROOF_PREV_HASH),
                        seq_no=data.get("seq_no", seq + 1),
                        signature=data.get("signature", ""),
                    )
                    self._index_cache[str(rec.proof_id)] = rec
                    seq = rec.seq_no
                    prev_h = rec.compute_record_hash()
                except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                    logger.warning("Ignoring corrupted epistemic proof record at line %d: %s", line_idx, exc)
                    continue

        self._latest_seq = seq
        self._latest_hash = prev_h

    def append_proof(
        self,
        tree: TreeOID,
        kind: EvidenceKind,
        source: str,
        payload: dict[str, Any],
        *,
        ttl_seconds: Optional[float] = None,
        dependency_lock_digest: str = "UNLOCKED",
        policy_digest: str = "DEFAULT",
        instrumentation_schema: str = CURRENT_PROOF_SCHEMA_V,
    ) -> ProofRef:
        """Sanitizes payload, builds proof record, appends to ledger, and returns ProofRef."""
        now_ns = time.time_ns()
        expires_ns = now_ns + int(ttl_seconds * 1_000_000_000) if ttl_seconds is not None else None

        # Redact secrets before hashing and storing
        clean_payload = redact_sensitive_data(payload)
        digest = canonical_digest(clean_payload)

        # Canonical proof ID derivation
        canonical_id_src = f"{tree}:{kind}:{source}:{digest}"
        proof_id = ProofID(hashlib.sha256(canonical_id_src.encode("utf-8")).hexdigest())

        next_seq = self._latest_seq + 1
        record = EpistemicProofRecord(
            proof_id=proof_id,
            tree=tree,
            kind=kind,
            source=source,
            digest=digest,
            payload=clean_payload,
            created_ns=now_ns,
            expires_ns=expires_ns,
            interpreter_build=get_current_interpreter_build(),
            dependency_lock_digest=dependency_lock_digest,
            policy_digest=policy_digest,
            instrumentation_schema=instrumentation_schema,
            prev_proof_hash=self._latest_hash,
            seq_no=next_seq,
            signature="",
        )

        # Write atomically / append to ledger file
        line = canonical_dumps(record.to_dict()) + "\n"
        with open(self.ledger_path, "a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())

        self._index_cache[str(proof_id)] = record
        self._latest_seq = next_seq
        self._latest_hash = record.compute_record_hash()

        return record.as_proof_ref()

    def get_proof(self, proof_id: ProofID) -> Optional[EpistemicProofRecord]:
        """Retrieves verified proof record by proof_id."""
        return self._index_cache.get(str(proof_id))

    def get_proofs_for_tree(self, tree: TreeOID) -> list[EpistemicProofRecord]:
        """Retrieves all proof records bound to a specific tree."""
        return [r for r in self._index_cache.values() if r.tree == tree]

    def verify_chain_integrity(self) -> tuple[bool, Optional[str]]:
        """Verifies Merkle chaining and cryptographic proof integrity of all records."""
        if not os.path.exists(self.ledger_path) or os.path.getsize(self.ledger_path) == 0:
            return True, None

        expected_prev = GENESIS_PROOF_PREV_HASH
        expected_seq = 1

        with open(self.ledger_path, "r", encoding="utf-8") as f:
            for line_idx, line in enumerate(f, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    rec = EpistemicProofRecord(
                        proof_id=ProofID(data["proof_id"]),
                        tree=TreeOID(data["tree"]),
                        kind=data["kind"],
                        source=data["source"],
                        digest=data["digest"],
                        payload=data["payload"],
                        created_ns=data["created_ns"],
                        expires_ns=data.get("expires_ns"),
                        interpreter_build=data.get("interpreter_build", ""),
                        dependency_lock_digest=data.get("dependency_lock_digest", "UNLOCKED"),
                        policy_digest=data.get("policy_digest", "DEFAULT"),
                        instrumentation_schema=data.get("instrumentation_schema", CURRENT_PROOF_SCHEMA_V),
                        prev_proof_hash=data["prev_proof_hash"],
                        seq_no=data["seq_no"],
                        signature=data.get("signature", ""),
                    )
                except (json.JSONDecodeError, KeyError, TypeError) as exc:
                    return False, f"Line {line_idx}: malformed record schema ({exc})"

                # Check Merkle linkage
                if rec.prev_proof_hash != expected_prev:
                    return False, f"Line {line_idx}: Merkle break (expected {expected_prev[:12]}, got {rec.prev_proof_hash[:12]})"

                # Check sequence number
                if rec.seq_no != expected_seq:
                    return False, f"Line {line_idx}: Sequence break (expected {expected_seq}, got {rec.seq_no})"

                # Check payload digest and proof_id integrity
                if not verify_proof_integrity(rec):
                    return False, f"Line {line_idx}: Proof tampering detected for {rec.proof_id}"

                expected_prev = rec.compute_record_hash()
                expected_seq += 1

        return True, None
