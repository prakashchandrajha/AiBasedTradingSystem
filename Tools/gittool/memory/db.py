"""Disposable SQLite WAL read-projection and FTS5 search index (.gittool/cache.db)."""

from __future__ import annotations

import os
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

from gittool.memory.ledger import EventLedger, LedgerEvent


class ChronicleCacheDB:
    """Disposable, high-performance SQLite WAL read cache for gittool memory."""

    def __init__(self, db_path: str = ".gittool/cache.db") -> None:
        self.db_path = os.path.abspath(db_path)
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.db_path, timeout=10.0)
        con.execute("PRAGMA journal_mode=WAL;")
        con.execute("PRAGMA busy_timeout=5000;")
        con.execute("PRAGMA synchronous=NORMAL;")
        con.execute("PRAGMA foreign_keys=ON;")
        con.row_factory = sqlite3.Row
        return con

    def _init_db(self) -> None:
        with self._get_connection() as con:
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS chronicle_watermark (
                    id INTEGER PRIMARY KEY,
                    last_commit_sha TEXT NOT NULL,
                    last_event_id TEXT NOT NULL,
                    byte_offset INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS symbols (
                    symbol_lineage_id TEXT PRIMARY KEY,
                    qualified_name TEXT NOT NULL,
                    ast_hash TEXT,
                    regressed_count INTEGER DEFAULT 0,
                    witness_state TEXT DEFAULT 'PROBATION',
                    latest_commit_sha TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS certificates (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol_lineage_id TEXT NOT NULL,
                    commit_sha TEXT NOT NULL,
                    mu_X REAL,
                    sigma_X2 REAL,
                    psi_star REAL,
                    q_crit REAL,
                    omega_star REAL,
                    max_ulp REAL,
                    created_at INTEGER NOT NULL,
                    FOREIGN KEY(symbol_lineage_id) REFERENCES symbols(symbol_lineage_id)
                );
                """
            )
            # FTS5 search table with '_' as token character for qualified symbol names
            con.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS symbol_fts USING fts5(
                    qualified_name,
                    symbol_lineage_id UNINDEXED,
                    witness_state UNINDEXED,
                    tokenize="unicode61 tokenchars '_'"
                );
                """
            )
            # Ensure watermark row exists
            con.execute(
                """
                INSERT OR IGNORE INTO chronicle_watermark (id, last_commit_sha, last_event_id, byte_offset, updated_at)
                VALUES (1, '', '', 0, 0);
                """
            )
            con.commit()

    def get_watermark(self) -> Tuple[str, str, int]:
        """Returns (last_commit_sha, last_event_id, byte_offset)."""
        with self._get_connection() as con:
            row = con.execute(
                "SELECT last_commit_sha, last_event_id, byte_offset FROM chronicle_watermark WHERE id = 1;"
            ).fetchone()
            if row:
                return row["last_commit_sha"], row["last_event_id"], row["byte_offset"]
            return "", "", 0

    def sync_from_ledger(self, ledger: EventLedger) -> int:
        """Fast-forwards unindexed tail of .gittool/events.jsonl into cache.db under BEGIN IMMEDIATE."""
        last_commit_sha, last_event_id, byte_offset = self.get_watermark()
        ingested_count = 0

        with self._get_connection() as con:
            con.execute("BEGIN IMMEDIATE;")
            curr_commit = last_commit_sha
            curr_event_id = last_event_id
            curr_offset = byte_offset

            for event, next_offset in ledger.read_events(byte_offset):
                now = int(time.time())
                # Upsert symbol metadata
                con.execute(
                    """
                    INSERT INTO symbols (symbol_lineage_id, qualified_name, regressed_count, witness_state, latest_commit_sha, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(symbol_lineage_id) DO UPDATE SET
                        qualified_name = excluded.qualified_name,
                        regressed_count = excluded.regressed_count,
                        witness_state = excluded.witness_state,
                        latest_commit_sha = excluded.latest_commit_sha,
                        updated_at = excluded.updated_at;
                    """,
                    (
                        event.symbol_lineage_id,
                        event.qualified_name,
                        event.regressed_count,
                        event.witness_state,
                        event.commit_sha,
                        now,
                    ),
                )

                # Insert certificate snapshot if present
                cert = event.certificate_snapshot
                if cert:
                    con.execute(
                        """
                        INSERT INTO certificates (symbol_lineage_id, commit_sha, mu_X, sigma_X2, psi_star, q_crit, omega_star, max_ulp, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            event.symbol_lineage_id,
                            event.commit_sha,
                            cert.get("mu_X"),
                            cert.get("sigma_X2"),
                            cert.get("psi_star"),
                            cert.get("q_crit"),
                            cert.get("omega_star"),
                            cert.get("max_ulp_vs_mpmath50", 0.0),
                            event.timestamp_ns,
                        ),
                    )

                # Update FTS5 search index
                con.execute(
                    "DELETE FROM symbol_fts WHERE symbol_lineage_id = ?;",
                    (event.symbol_lineage_id,),
                )
                con.execute(
                    """
                    INSERT INTO symbol_fts (qualified_name, symbol_lineage_id, witness_state)
                    VALUES (?, ?, ?);
                    """,
                    (event.qualified_name, event.symbol_lineage_id, event.witness_state),
                )

                curr_commit = event.commit_sha
                curr_event_id = event.event_id
                curr_offset = next_offset
                ingested_count += 1

            con.execute(
                """
                UPDATE chronicle_watermark
                SET last_commit_sha = ?, last_event_id = ?, byte_offset = ?, updated_at = ?
                WHERE id = 1;
                """,
                (curr_commit, curr_event_id, curr_offset, int(time.time())),
            )
            con.commit()

        return ingested_count

    def search_symbols(self, query: str, limit: int = 20) -> List[Dict[str, Any]]:
        """Queries symbol_fts index with FTS5 query syntax."""
        with self._get_connection() as con:
            rows = con.execute(
                """
                SELECT qualified_name, symbol_lineage_id, witness_state
                FROM symbol_fts
                WHERE symbol_fts MATCH ?
                LIMIT ?;
                """,
                (query, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_symbol(self, symbol_lineage_id: str) -> Optional[Dict[str, Any]]:
        """Retrieves symbol by symbol_lineage_id."""
        with self._get_connection() as con:
            row = con.execute(
                "SELECT * FROM symbols WHERE symbol_lineage_id = ?;",
                (symbol_lineage_id,),
            ).fetchone()
            return dict(row) if row else None
