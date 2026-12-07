"""Idempotent, non-destructive migrations for the SCALPING ledger.

Two classes of drift are repaired here, and both are real in this repository:

1. **Schema drift.**
   The live ``database/smart_trading.db`` predates the Cover Order model and was already
   hand-patched once: ``catastrophe_id``, ``catastrophe_sl`` and ``stranded`` sit at the
   *end* of the physical column order, which is what an ad-hoc ``ALTER TABLE`` leaves
   behind. On such a database ``CREATE TABLE IF NOT EXISTS`` is a silent no-op, so new
   columns must be added explicitly or the next write fails at runtime.

2. **Timeline drift.**
   ``paper_trades`` accumulated three timestamp dialects across two timezones (see
   :mod:`src.core.clock`). Every stored instant is rewritten once into the canonical UTC
   form, so string comparison becomes chronologically correct and no reader has to guess
   a zone again.

Nothing in this module ever drops a table or deletes a row. The paper ledger is the
operator's only record of fills, and losing it to a convenience shortcut is not a
trade-off worth making.
"""
from __future__ import annotations

import logging
logger = logging.getLogger(__name__)


import sqlite3
from typing import Iterable, Sequence

from src.core.clock import DB_TS_FORMAT, parse_db_timestamp, to_ist

#: Columns added to ``paper_trades`` by the Cover Order refactor.
#: ``(name, sql_type_declaration)`` -- declarations must be constant-defaulted, which is
#: the only kind SQLite accepts in ``ADD COLUMN``.
COVER_ORDER_COLUMNS: tuple[tuple[str, str], ...] = (
    ("trade_tag", "TEXT"),
    ("trading_date", "TEXT"),
    ("product_type", "TEXT"),
    ("variety", "TEXT"),
    ("order_id", "TEXT"),
    ("sl_order_id", "TEXT"),
    ("sl_trigger", "REAL"),
    ("atr", "REAL"),
    ("anchor_price", "REAL"),
    ("requested_qty", "INTEGER"),
    ("filled_qty", "INTEGER"),
    ("fill_status", "TEXT"),
    ("exit_reason", "TEXT"),
    ("trail_high_water", "REAL"),
    # Candidate executable risk reserved at entry.  NULL means legacy rows do
    # not carry enough evidence for aggregate-risk admission and must fail closed.
    ("risk_amount", "REAL"),
    ("max_hold_seconds", "INTEGER"),
    ("expiry_regime", "TEXT"),
    ("halt_events", "INTEGER DEFAULT 0"),
    ("modify_count", "INTEGER DEFAULT 0"),
    ("t1_exit_qty", "INTEGER DEFAULT 0"),
    ("pending_exit_qty", "INTEGER"),
)

#: Every timestamp-bearing column in ``paper_trades``.
TRADE_TIMESTAMP_COLUMNS: tuple[str, ...] = (
    "entry_timestamp",
    "exit_timestamp",
)


def existing_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """Names of the columns physically present in *table*."""
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def add_missing_columns(
    conn: sqlite3.Connection,
    table: str,
    columns: Sequence[tuple[str, str]],
) -> list[str]:
    """``ADD COLUMN`` every declaration not already present. Returns what was added.

    Table and column names are module constants, never user input, so the interpolation
    below cannot be reached by an attacker.
    """
    present = existing_columns(conn, table)
    added: list[str] = []
    for name, declaration in columns:
        if name in present:
            continue
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
        added.append(name)
    return added


def normalize_timestamps(
    conn: sqlite3.Connection,
    table: str,
    columns: Iterable[str],
) -> tuple[int, list[str]]:
    """Rewrite every stored instant in *table* into canonical UTC.

    Returns ``(rows_rewritten, warnings)``. A value that cannot be parsed is reported and
    left exactly as it was found -- a migration that destroys unreadable data is worse
    than one that reports it.
    """
    columns = list(columns)
    if not columns:
        return 0, []

    rewritten = 0
    warnings: list[str] = []
    selection = ", ".join(columns)
    rows = conn.execute(f"SELECT rowid, {selection} FROM {table}").fetchall()

    for row in rows:
        rowid, values = row[0], row[1:]
        assignments: list[str] = []
        params: list[object] = []

        for column, raw in zip(columns, values):
            if raw is None:
                continue
            try:
                canonical = parse_db_timestamp(raw).strftime(DB_TS_FORMAT)
            except (ValueError, TypeError) as exc:
                warnings.append(f"{table}.{column} rowid={rowid}: unparseable {raw!r} ({exc})")
                continue
            if canonical != raw:
                assignments.append(f"{column}=?")
                params.append(canonical)

        if assignments:
            params.append(rowid)
            conn.execute(f"UPDATE {table} SET {', '.join(assignments)} WHERE rowid=?", params)
            rewritten += 1

    return rewritten, warnings


def backfill_cover_order_columns(conn: sqlite3.Connection) -> int:
    """Populate the Cover Order columns on rows written before the refactor.

    Legacy rows genuinely were bare MIS entries, so ``product_type='MIS'`` is the honest
    label, not a fudge -- and it is what re-arms the naked-position alarm for exactly
    those trades. A pre-existing catastrophe leg is relocated rather than duplicated,
    because in the CO model there is only ever one protective leg.

    ``atr`` is deliberately **not** backfilled. The only value recoverable from a legacy
    row is ``abs(target - entry) / 2.5``, and ``target`` was tick-rounded before it was
    stored -- reconstructing ATR from it is the precise corruption this refactor exists
    to remove. A NULL ATR makes the trailing logic refuse to ratchet, which is the
    correct fail-closed outcome for a trade whose ATR is genuinely unknown.
    """
    cols = existing_columns(conn, "paper_trades")
    cat_id_expr = "catastrophe_id" if "catastrophe_id" in cols else "NULL"
    cat_sl_expr = "catastrophe_sl" if "catastrophe_sl" in cols else "NULL"
    cursor = conn.execute(
        f"""
        UPDATE paper_trades
           SET sl_order_id   = COALESCE(sl_order_id, {cat_id_expr}),
               sl_trigger    = COALESCE(sl_trigger, {cat_sl_expr}),
               product_type  = COALESCE(product_type, 'MIS'),
               anchor_price  = COALESCE(anchor_price, entry_price),
               requested_qty = COALESCE(requested_qty, quantity),
               filled_qty    = COALESCE(filled_qty, quantity),
               fill_status   = COALESCE(fill_status, 'LEGACY')
         WHERE sl_order_id IS NULL
            OR sl_trigger IS NULL
            OR product_type IS NULL
            OR anchor_price IS NULL
            OR requested_qty IS NULL
            OR filled_qty IS NULL
            OR fill_status IS NULL
        """
    )
    return cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0


def backfill_trading_date(conn: sqlite3.Connection, table: str = "paper_trades") -> int:
    """Populate trading_date for rows where trading_date is NULL.

    Parses entry_timestamp (stored in UTC) and converts to IST calendar date (YYYY-MM-DD),
    which is the canonical NSE session date.
    """
    present = existing_columns(conn, table)
    if "trading_date" not in present or "entry_timestamp" not in present:
        return 0

    rows = conn.execute(
        f"SELECT rowid, entry_timestamp FROM {table} WHERE trading_date IS NULL AND entry_timestamp IS NOT NULL"
    ).fetchall()
    updated = 0
    for rowid, ts in rows:
        try:
            moment = parse_db_timestamp(ts)
            date_str = to_ist(moment).date().isoformat()
            conn.execute(f"UPDATE {table} SET trading_date = ? WHERE rowid = ?", (date_str, rowid))
            updated += 1
        except Exception as exc:
            logger.debug("Suppressed %s in fallback: %s", type(exc).__name__, exc)
            continue
    return updated
