"""SQLite schema for the SCALPING engine.

Two physically separate databases, with deliberately different durability guarantees:

``MASTER_DB`` -- ``database/smart_trading.db``
    The **ledger**. Durable, WAL, ``synchronous=NORMAL``. Holds ``paper_trades``.

``LTP_CACHE_DB`` -- ``/dev/shm/smart_trading/ltp_cache.db`` by default
    The **volatile tick cache**. ``synchronous=OFF``, rebuilt from the websocket within
    seconds of boot. Holds ``ltp_cache`` and its optional ``ltp_cache_ohlc``
    previous-close sidecar.

Two reasons for the split:

1. It removes the fsync() stall from the tick write path -- the cache lives in RAM.
2. It removes an accidental coupling. ``setup_database()`` used to issue
   ``DROP TABLE IF EXISTS ltp_cache`` and is reached from the ledger write path
   (``record_paper_trade`` -> ``get_active_ledger`` -> ``setup_database``), so recording
   any trade wiped the entire price cache and blinded the wicket-keeper for the next
   poll cycle. ``setup_database()`` is now idempotent, guarded per process, and never
   drops or truncates anything.
"""
from __future__ import annotations

import logging
import sqlite3

from pathlib import Path

from src.core.config import LTP_CACHE_DB, MASTER_DB, get_ltp_db_connection
from src.core.clock import DB_TS_FORMAT, utc_now_iso

from src.database.migrations import (
    COVER_ORDER_COLUMNS,
    TRADE_TIMESTAMP_COLUMNS,
    add_missing_columns,
    backfill_cover_order_columns,
    backfill_trading_date,
    normalize_timestamps,
)
from src.execution.ledger import SCHEMA, Ledger

logger = logging.getLogger("DatabaseSchema")

#: Paper ledger. ``trade_id`` is an ``INTEGER PRIMARY KEY`` and therefore an alias for the
#: physical rowid, which lets migrations address rows without assuming a column layout.
PAPER_TRADES_DDL = """
    CREATE TABLE IF NOT EXISTS paper_trades (
        trade_id        INTEGER PRIMARY KEY AUTOINCREMENT,
        trade_tag       TEXT    UNIQUE,
        trading_date    TEXT,
        ticker          TEXT    NOT NULL,
        direction       TEXT    NOT NULL,
        entry_price     REAL    NOT NULL,
        stop_loss       REAL    NOT NULL,
        target          REAL    NOT NULL,
        quantity        INTEGER NOT NULL,
        status          TEXT    DEFAULT 'OPEN',
        entry_timestamp TEXT    NOT NULL,
        exit_timestamp  TEXT,
        exit_price      REAL,
        pnl_rupees      REAL,
        pnl_pct         REAL,

        -- DEPRECATED. Pre-CO storage for the protective leg. Migrated into
        -- sl_order_id/sl_trigger and no longer written by the engine; retained only so
        -- the operator's existing hand-written queries keep resolving.
        catastrophe_id  TEXT,
        catastrophe_sl  REAL,

        stranded        BOOLEAN DEFAULT 0,

        -- Cover Order execution model -------------------------------------------
        -- One protective leg, resting on the exchange from the instant of entry.
        product_type    TEXT    DEFAULT 'CO',
        variety         TEXT,
        order_id        TEXT,
        sl_order_id     TEXT,
        sl_trigger      REAL,
        -- Exact, unrounded ATR at entry. The trailing ratchet reads THIS; it must never
        -- be reconstructed from a tick-rounded target price.
        atr             REAL,
        -- Fill price that atr/sl/target are anchored to (post-slippage).
        anchor_price    REAL,
        requested_qty   INTEGER,
        filled_qty      INTEGER,
        fill_status     TEXT,
        exit_reason     TEXT,
        trail_high_water REAL,
        risk_amount     REAL,
        max_hold_seconds INTEGER,
        expiry_regime   TEXT,
        halt_events     INTEGER DEFAULT 0,
        modify_count    INTEGER DEFAULT 0
        ,t1_exit_qty    INTEGER DEFAULT 0
        ,pending_exit_qty INTEGER
    )
"""

#: Live ledger. Same structure as paper_trades.
LIVE_TRADES_DDL = """
    CREATE TABLE IF NOT EXISTS live_trades (
        trade_id        INTEGER PRIMARY KEY AUTOINCREMENT,
        trade_tag       TEXT    UNIQUE,
        trading_date    TEXT,
        ticker          TEXT    NOT NULL,
        direction       TEXT    NOT NULL,
        entry_price     REAL    NOT NULL,
        stop_loss       REAL    NOT NULL,
        target          REAL    NOT NULL,
        quantity        INTEGER NOT NULL,
        status          TEXT    DEFAULT 'OPEN',
        entry_timestamp TEXT    NOT NULL,
        exit_timestamp  TEXT,
        exit_price      REAL,
        pnl_rupees      REAL,
        pnl_pct         REAL,

        catastrophe_id  TEXT,
        catastrophe_sl  REAL,

        stranded        BOOLEAN DEFAULT 0,

        product_type    TEXT    DEFAULT 'CO',
        variety         TEXT,
        order_id        TEXT,
        sl_order_id     TEXT,
        sl_trigger      REAL,
        atr             REAL,
        anchor_price    REAL,
        requested_qty   INTEGER,
        filled_qty      INTEGER,
        fill_status     TEXT,
        exit_reason     TEXT,
        trail_high_water REAL,
        risk_amount     REAL,
        max_hold_seconds INTEGER,
        expiry_regime   TEXT,
        halt_events     INTEGER DEFAULT 0,
        modify_count    INTEGER DEFAULT 0
        ,t1_exit_qty    INTEGER DEFAULT 0
        ,pending_exit_qty INTEGER
    )
"""

#: Volatile tick cache. Shape is unchanged from the pre-refactor table so every existing
#: reader of ``ltp_cache`` keeps working.
LTP_CACHE_DDL = """
    CREATE TABLE IF NOT EXISTS ltp_cache (
        symbol      TEXT PRIMARY KEY,
        last_price  REAL,
        depth_buy   TEXT,
        depth_sell  TEXT,
        last_update TIMESTAMP
    )
"""

# ``ltp_cache`` deliberately retains its five-column shape for old positional
# writers/readers.  Kite's ``tick["ohlc"]["close"]`` is the real previous close
# needed by macro telemetry, so keep it in a nullable sidecar instead of
# changing that compatibility-sensitive table.
LTP_CACHE_OHLC_DDL = """
    CREATE TABLE IF NOT EXISTS ltp_cache_ohlc (
        symbol          TEXT PRIMARY KEY,
        previous_close  REAL,
        last_update     TIMESTAMP
    )
"""

#: Serves both the open-position sweep and the trading-day range scan.
PAPER_TRADES_INDEX_DDL = """
    CREATE INDEX IF NOT EXISTS idx_paper_trades_status_entry
        ON paper_trades (status, entry_timestamp)
"""

LIVE_TRADES_INDEX_DDL = """
    CREATE INDEX IF NOT EXISTS idx_live_trades_status_entry
        ON live_trades (status, entry_timestamp)
"""

PAPER_TRADES_DATE_INDEX_DDL = """
    CREATE INDEX IF NOT EXISTS idx_paper_trades_date
        ON paper_trades (trading_date, status)
"""

LIVE_TRADES_DATE_INDEX_DDL = """
    CREATE INDEX IF NOT EXISTS idx_live_trades_date
        ON live_trades (trading_date, status)
"""

DATA_PROVENANCE_CATALOG_DDL = """
    CREATE TABLE IF NOT EXISTS data_provenance_catalog (
        catalog_id       INTEGER PRIMARY KEY AUTOINCREMENT,
        trading_date     TEXT    NOT NULL,
        category         TEXT    NOT NULL,
        name             TEXT    NOT NULL,
        file_path        TEXT    NOT NULL,
        source_origin    TEXT    NOT NULL,
        source_url       TEXT,
        purpose          TEXT    NOT NULL,
        collected_at     TEXT    NOT NULL,
        record_count     INTEGER DEFAULT 0,
        file_size_bytes  INTEGER DEFAULT 0,
        sha256_hash      TEXT,
        metadata_json    TEXT,
        UNIQUE(trading_date, category)
    )
"""

DATA_PROVENANCE_INDEX_DDL = """
    CREATE INDEX IF NOT EXISTS idx_provenance_date
        ON data_provenance_catalog (trading_date, category)
"""

DAILY_SESSIONS_DDL = """
    CREATE TABLE IF NOT EXISTS daily_sessions (
        session_id       INTEGER PRIMARY KEY AUTOINCREMENT,
        trading_date     TEXT    NOT NULL UNIQUE,
        trading_mode     TEXT    NOT NULL DEFAULT 'PAPER',
        regime           TEXT,
        total_trades     INTEGER DEFAULT 0,
        wins             INTEGER DEFAULT 0,
        losses           INTEGER DEFAULT 0,
        win_rate_pct     REAL    DEFAULT 0.0,
        gross_pnl        REAL    DEFAULT 0.0,
        net_pnl          REAL    DEFAULT 0.0,
        total_fees       REAL    DEFAULT 0.0,
        max_drawdown     REAL    DEFAULT 0.0,
        session_started  TEXT,
        session_ended    TEXT,
        status           TEXT    DEFAULT 'ACTIVE'
    )
"""

DAILY_SESSIONS_INDEX_DDL = """
    CREATE INDEX IF NOT EXISTS idx_daily_sessions_date
        ON daily_sessions (trading_date)
"""

_schema_ready = False
_schema_ready_paths: set[tuple[Path, Path]] = set()


def _ensure_ledger_schema(conn: sqlite3.Connection) -> None:
    """Create, then migrate, the ledger table. Safe to run against a live database."""
    # First ensure we have paper_trades if we need it for legacy migration
    conn.execute(PAPER_TRADES_DDL)
    conn.execute(LIVE_TRADES_DDL)
    conn.execute(DATA_PROVENANCE_CATALOG_DDL)
    conn.execute(DAILY_SESSIONS_DDL)

    # Initialize new ledger schema
    conn.executescript(SCHEMA)

    added = add_missing_columns(conn, "paper_trades", COVER_ORDER_COLUMNS)
    if added:
        logger.info("Ledger migration (paper): added columns %s", ", ".join(added))

    added_live = add_missing_columns(conn, "live_trades", COVER_ORDER_COLUMNS)
    if added_live:
        logger.info("Ledger migration (live): added columns %s", ", ".join(added_live))

    rewritten, warnings = normalize_timestamps(conn, "paper_trades", TRADE_TIMESTAMP_COLUMNS)
    if rewritten:
        logger.info("Ledger migration: normalised %d row(s) to canonical UTC", rewritten)
    for warning in warnings:
        logger.warning("Ledger migration: %s", warning)

    backfilled = backfill_cover_order_columns(conn)
    if backfilled:
        logger.info("Ledger migration: classified %d legacy row(s) into the CO model", backfilled)

    backfilled_dates_paper = backfill_trading_date(conn, "paper_trades")
    if backfilled_dates_paper:
        logger.info("Ledger migration (paper): backfilled trading_date on %d row(s)", backfilled_dates_paper)

    backfilled_dates_live = backfill_trading_date(conn, "live_trades")
    if backfilled_dates_live:
        logger.info("Ledger migration (live): backfilled trading_date on %d row(s)", backfilled_dates_live)

    conn.execute(PAPER_TRADES_INDEX_DDL)
    conn.execute(LIVE_TRADES_INDEX_DDL)
    conn.execute(PAPER_TRADES_DATE_INDEX_DDL)
    conn.execute(LIVE_TRADES_DATE_INDEX_DDL)
    conn.execute(DATA_PROVENANCE_INDEX_DDL)
    conn.execute(DAILY_SESSIONS_INDEX_DDL)


def _ensure_cache_schema(conn: sqlite3.Connection) -> None:
    """Create the volatile tick cache if the RAM filesystem was wiped."""
    conn.execute(LTP_CACHE_DDL)
    conn.execute(LTP_CACHE_OHLC_DDL)


def setup_database(
    force: bool = False,
    *,
    db_path: Path | str | None = None,
    cache_path: Path | str | None = None,
) -> None:
    """Idempotently prepare both databases.

    Guarded per process because this sits on the ledger write path: after the first call
    it must cost nothing. ``force=True`` re-runs the migration logic, which is useful for
    tests and for an operator repairing a ledger by hand.
    """
    global _schema_ready
    ledger_path = Path(db_path) if db_path is not None else Path(MASTER_DB)
    tick_cache_path = Path(cache_path) if cache_path is not None else Path(LTP_CACHE_DB)
    path_key = (ledger_path.expanduser().resolve(), tick_cache_path.expanduser().resolve())
    if path_key in _schema_ready_paths and not force:
        return

    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    tick_cache_path.parent.mkdir(parents=True, exist_ok=True)

    ledger = sqlite3.connect(str(ledger_path), timeout=10.0)
    try:
        ledger.execute("PRAGMA journal_mode=WAL")
        ledger.execute("PRAGMA synchronous=NORMAL")
        _ensure_ledger_schema(ledger)
        ledger.commit()
    finally:
        ledger.close()

    cache = get_ltp_db_connection(cache_path=tick_cache_path)
    try:
        _ensure_cache_schema(cache)
        cache.commit()
    finally:
        cache.close()

    _schema_ready = True
    _schema_ready_paths.add(path_key)
    logger.info(
        "Schemas ready | ledger=%s | tick cache=%s",
        ledger_path.name,
        tick_cache_path,
    )


def assert_schema_ready(
    db_path: Path | str | None = None,
    cache_path: Path | str | None = None,
) -> None:
    """Fail closed unless the injected ledger and cache tables are usable.

    This is deliberately a read-only check.  Callers which own startup may run
    :func:`setup_database` first, then use this function immediately before entering
    a polling loop.
    """
    ledger_path = Path(db_path) if db_path is not None else Path(MASTER_DB)
    tick_cache_path = Path(cache_path) if cache_path is not None else Path(LTP_CACHE_DB)
    required_ledger = {
        "trade_tag",
        "ticker",
        "direction",
        "entry_price",
        "stop_loss",
        "target",
        "quantity",
        "status",
        "pnl_rupees",
        "modify_count",
    }
    try:
        ledger = sqlite3.connect(str(ledger_path), timeout=10.0)
        try:
            table = ledger.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='paper_trades'"
            ).fetchone()
            if table is None:
                raise RuntimeError(f"paper_trades table is missing from {ledger_path}")
            columns = {row[1] for row in ledger.execute("PRAGMA table_info(paper_trades)")}
            missing = sorted(required_ledger - columns)
            if missing:
                raise RuntimeError(
                    f"paper_trades schema is missing columns {', '.join(missing)}"
                )
        finally:
            ledger.close()

        cache = sqlite3.connect(str(tick_cache_path), timeout=5.0)
        try:
            table = cache.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='ltp_cache'"
            ).fetchone()
            if table is None:
                raise RuntimeError(f"ltp_cache table is missing from {tick_cache_path}")
        finally:
            cache.close()
    except sqlite3.Error as exc:
        raise RuntimeError(f"database schema is not ready: {exc}") from exc


def reset_cache() -> None:
    """Drop every cached tick.

    Only ever called by tests and by the ticker daemon on a cold start. The ledger is
    never touched.
    """
    conn = get_ltp_db_connection()
    try:
        _ensure_cache_schema(conn)
        conn.execute("DELETE FROM ltp_cache")
        conn.execute("DELETE FROM ltp_cache_ohlc")
        conn.commit()
    finally:
        conn.close()


def wipe_database_data(
    *,
    db_path: Path | str | None = None,
    cache_path: Path | str | None = None,
) -> dict[str, int]:
    """Wipe all trade rows, session records, provenance entries, and cached ticks while keeping schemas 100% safe.

    Preserves:
    - Tables: paper_trades, live_trades, data_provenance_catalog, daily_sessions,
      ltp_cache, ltp_cache_ohlc
    - Columns, indexes, constraints, triggers
    - SQLite WAL mode and configuration

    Removes:
    - All data rows from all tables
    - Resets sqlite_sequence autoincrement counters
    - Runs VACUUM to reclaim storage and reindex

    Returns:
    - Dict of {table_name: deleted_row_count}
    """
    ledger_path = Path(db_path) if db_path is not None else Path(MASTER_DB)
    tick_cache_path = Path(cache_path) if cache_path is not None else Path(LTP_CACHE_DB)

    # 1. Ensure schema exists first
    setup_database(force=True, db_path=ledger_path, cache_path=tick_cache_path)

    deleted_counts: dict[str, int] = {}

    # 2. Truncate ledger tables
    ledger = sqlite3.connect(str(ledger_path), timeout=10.0)
    try:
        cursor = ledger.cursor()
        tables = ["paper_trades", "live_trades", "data_provenance_catalog", "daily_sessions"]
        for tbl in tables:
            try:
                row = cursor.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()
                count = row[0] if row else 0
                cursor.execute(f"DELETE FROM {tbl}")
                deleted_counts[tbl] = count
            except sqlite3.OperationalError as exc:
                logger.debug("Table %s delete skipped: %s", tbl, exc)

        # Reset autoincrement sequence
        try:
            cursor.execute(
                "DELETE FROM sqlite_sequence WHERE name IN ('paper_trades', 'live_trades', 'data_provenance_catalog', 'daily_sessions')"
            )
        except sqlite3.OperationalError as exc:
            logger.debug("Reset sqlite_sequence skipped: %s", exc)

        ledger.commit()
        # Vacuum to compact file and reindex
        ledger.execute("VACUUM")
    finally:
        ledger.close()

    # 3. Truncate cache table
    cache = get_ltp_db_connection(cache_path=tick_cache_path)
    try:
        cursor_cache = cache.cursor()
        try:
            row = cursor_cache.execute("SELECT COUNT(*) FROM ltp_cache").fetchone()
            cache_count = row[0] if row else 0
            cursor_cache.execute("DELETE FROM ltp_cache")
            deleted_counts["ltp_cache"] = cache_count
            try:
                row = cursor_cache.execute("SELECT COUNT(*) FROM ltp_cache_ohlc").fetchone()
                ohlc_count = row[0] if row else 0
                cursor_cache.execute("DELETE FROM ltp_cache_ohlc")
                deleted_counts["ltp_cache_ohlc"] = ohlc_count
            except sqlite3.OperationalError as exc:
                # Older cache databases may predate the optional OHLC sidecar.
                logger.debug("Truncate ltp_cache_ohlc skipped: %s", exc)
            cache.commit()
            cache.execute("VACUUM")
        except sqlite3.OperationalError as exc:
            logger.debug("Truncate ltp_cache skipped: %s", exc)
    finally:
        cache.close()

    # 4. Re-verify schema readiness
    assert_schema_ready(db_path=ledger_path, cache_path=tick_cache_path)

    return deleted_counts


def record_session_marker() -> str:
    """Return the canonical timestamp of this boot, for logs."""
    return utc_now_iso()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Database schema and data reset utility")
    parser.add_argument(
        "--wipe-data",
        action="store_true",
        help="Wipe all trade and session data rows while keeping database schema 100% safe",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Force schema migration and index check",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO)
    if args.wipe_data:
        counts = wipe_database_data()
        print(f"✅ Database schemas preserved. All data rows wiped: {counts}")
    else:
        setup_database(force=True)
        print(f"Ledger schema ready:  {MASTER_DB}")
        print(f"Tick cache ready:     {LTP_CACHE_DB} (canonical ts format {DB_TS_FORMAT})")
