"""Merkle-chained append-only event ledger and DAG compaction engine (.gittool/events.jsonl)."""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import asdict, dataclass
from typing import Any, Dict, Generator, List, Optional, Tuple

SCHEMA_VERSION = 4
GENESIS_PREV_HASH = "0" * 64

COMPACTION_PINNED_FOREVER = "PINNED_FOREVER"
COMPACTION_FOLDABLE_DELTA = "FOLDABLE_DELTA"
COMPACTION_EPHEMERAL = "EPHEMERAL"


@dataclass
class LedgerEvent:
    schema_v: int
    seq_no: int
    event_id: str
    prev_event_hash: str
    commit_sha: str
    parent_shas: List[str]
    timestamp_ns: int
    event_type: str
    symbol_lineage_id: str
    qualified_name: str
    witness_state: str
    regressed_count: int
    exception_debt_delta: Dict[str, int]
    certificate_snapshot: Dict[str, Any]
    compaction_tier: str
    ed25519_sig: str = ""

    def to_canonical_json(self) -> str:
        """Serializes to deterministic single-line JSON with sorted keys."""
        data = asdict(self)
        return json.dumps(data, separators=(",", ":"), sort_keys=True)

    def compute_hash(self) -> str:
        """Computes BLAKE2b hash of the canonical JSON representation."""
        return hashlib.blake2b(self.to_canonical_json().encode("utf-8")).hexdigest()


class EventLedger:
    """Manages reading, appending, and verifying .gittool/events.jsonl."""

    def __init__(self, ledger_path: str = ".gittool/events.jsonl") -> None:
        self.ledger_path = os.path.abspath(ledger_path)
        os.makedirs(os.path.dirname(self.ledger_path), exist_ok=True)

    def get_latest_state(self) -> Tuple[int, str]:
        """Returns (latest_seq_no, latest_event_hash). Returns (0, GENESIS_PREV_HASH) if empty."""
        if not os.path.exists(self.ledger_path) or os.path.getsize(self.ledger_path) == 0:
            return 0, GENESIS_PREV_HASH

        last_line = ""
        with open(self.ledger_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    last_line = line

        if not last_line:
            return 0, GENESIS_PREV_HASH

        data = json.loads(last_line)
        seq_no = int(data.get("seq_no", 0))
        last_hash = hashlib.blake2b(last_line.encode("utf-8")).hexdigest()
        return seq_no, last_hash

    def append_event(
        self,
        event_type: str,
        commit_sha: str,
        parent_shas: List[str],
        symbol_lineage_id: str,
        qualified_name: str,
        witness_state: str,
        regressed_count: int,
        exception_debt_delta: Dict[str, int],
        certificate_snapshot: Dict[str, Any],
        compaction_tier: str = COMPACTION_PINNED_FOREVER,
        ed25519_sig: str = "",
    ) -> LedgerEvent:
        """Appends a new cryptographically chained event record to the ledger."""
        latest_seq_no, prev_hash = self.get_latest_state()
        seq_no = latest_seq_no + 1
        timestamp_ns = time.time_ns()

        event_id = hashlib.blake2b(
            f"{seq_no}:{prev_hash}:{commit_sha}:{symbol_lineage_id}".encode("utf-8")
        ).hexdigest()[:32]

        event = LedgerEvent(
            schema_v=SCHEMA_VERSION,
            seq_no=seq_no,
            event_id=event_id,
            prev_event_hash=prev_hash,
            commit_sha=commit_sha,
            parent_shas=parent_shas,
            timestamp_ns=timestamp_ns,
            event_type=event_type,
            symbol_lineage_id=symbol_lineage_id,
            qualified_name=qualified_name,
            witness_state=witness_state,
            regressed_count=regressed_count,
            exception_debt_delta=exception_debt_delta,
            certificate_snapshot=certificate_snapshot,
            compaction_tier=compaction_tier,
            ed25519_sig=ed25519_sig,
        )

        canonical_json = event.to_canonical_json()
        with open(self.ledger_path, "a", encoding="utf-8") as f:
            f.write(canonical_json + "\n")

        return event

    def read_events(
        self,
        from_byte_offset: int = 0,
    ) -> Generator[Tuple[LedgerEvent, int], None, None]:
        """Streams events starting from a specific byte offset. Yields (LedgerEvent, next_offset)."""
        if not os.path.exists(self.ledger_path):
            return

        with open(self.ledger_path, "r", encoding="utf-8") as f:
            if from_byte_offset > 0:
                f.seek(from_byte_offset)

            while True:
                line = f.readline()
                if not line:
                    break
                curr_offset = f.tell()
                clean_line = line.strip()
                if not clean_line or not clean_line.startswith("{"):
                    continue

                try:
                    raw_data = json.loads(clean_line)
                    event = LedgerEvent(**raw_data)
                    yield event, curr_offset
                except Exception:
                    continue

    def verify_integrity(self) -> Tuple[bool, Optional[str]]:
        """Verifies the unbroken Merkle hash chain across the entire ledger."""
        expected_prev = GENESIS_PREV_HASH
        last_event_hash = GENESIS_PREV_HASH

        for event, _ in self.read_events(0):
            if event.prev_event_hash != expected_prev:
                return False, f"Broken chain at seq_no={event.seq_no}: expected {expected_prev}, got {event.prev_event_hash}"
            expected_prev = hashlib.blake2b(event.to_canonical_json().encode("utf-8")).hexdigest()

        return True, None
