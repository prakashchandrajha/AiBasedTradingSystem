"""
Independent AI Paper Trading Ledger
Calculates exact Indian F&O statutory friction:
- 0.15% STT on option sell turnover
- NSE exchange turnover fees
- SEBI turnover charges
- Stamp duty
- Brokerage & 18% GST
Logs all trades in ai/ai_paper_trades.db (100% separate from the old desk/).
"""
from __future__ import annotations

import datetime
from decimal import Decimal as D, ROUND_HALF_UP
import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional


DB_PATH = Path(__file__).resolve().parents[2] / "execution" / "ai_paper_trades.db"

# The agent-facing journal. `00_START_HERE.md` and `session_context.journal_path` both
# point an agent at ai-docs/journal/YYYY-MM-DD.md, so every decision written to the SQLite
# ledger also leaves one readable line there. Gitignored: it is session state, not source.
JOURNAL_DIR = Path(__file__).resolve().parents[2] / "ai-docs" / "journal"
JOURNAL_REASON_MAX_CHARS = 120

# Statutory & Broker Rate Schedule (Effective 1 April 2026 post-budget Indian derivatives schedule)
RATES_FO_SCHEDULE = {
    "stt_sell": D("0.0015"),
    "nse_txn": D("0.0003553"),
    "stamp_buy": D("0.00003"),
    "sebi": D("0.000001"),
    "brokerage": D("20.00"),
    "gst": D("0.18"),
}


class AIPaperLedger:
    def __init__(self, db_path: Path = DB_PATH):
        self.db_path = db_path
        self._init_db()

    def _get_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self) -> None:
        if str(self.db_path) != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._get_conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ai_paper_trades (
                    trade_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    entry_timestamp TEXT NOT NULL,
                    exit_timestamp TEXT,
                    underlying TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    direction TEXT NOT NULL,         -- BUY_CE or BUY_PE
                    entry_price REAL NOT NULL,
                    stop_loss REAL NOT NULL,
                    target REAL NOT NULL,
                    lots INTEGER NOT NULL,
                    quantity INTEGER NOT NULL,
                    status TEXT NOT NULL,            -- OPEN, CLOSED
                    exit_price REAL,
                    gross_pnl REAL,
                    statutory_friction REAL,
                    net_pnl REAL,
                    exit_reason TEXT,
                    thesis TEXT,
                    source_tag TEXT DEFAULT 'REPLAY' -- REPLAY, SHADOW, LIVE
                )
                """
            )
            cols = [c[1] for c in conn.execute("PRAGMA table_info(ai_paper_trades)").fetchall()]
            if "source_tag" not in cols:
                conn.execute("ALTER TABLE ai_paper_trades ADD COLUMN source_tag TEXT DEFAULT 'REPLAY'")
            if "spot_stop_loss" not in cols:
                conn.execute("ALTER TABLE ai_paper_trades ADD COLUMN spot_stop_loss REAL")
            if "short_contract" not in cols:
                conn.execute("ALTER TABLE ai_paper_trades ADD COLUMN short_contract TEXT")
            if "short_entry_price" not in cols:
                conn.execute("ALTER TABLE ai_paper_trades ADD COLUMN short_entry_price REAL")
            if "short_exit_price" not in cols:
                conn.execute("ALTER TABLE ai_paper_trades ADD COLUMN short_exit_price REAL")
            if "entry_friction" not in cols:
                conn.execute("ALTER TABLE ai_paper_trades ADD COLUMN entry_friction REAL")
            if "mfe_pct" not in cols:
                conn.execute("ALTER TABLE ai_paper_trades ADD COLUMN mfe_pct REAL")
            if "mae_pct" not in cols:
                conn.execute("ALTER TABLE ai_paper_trades ADD COLUMN mae_pct REAL")
            if "max_mark_seen" not in cols:
                conn.execute("ALTER TABLE ai_paper_trades ADD COLUMN max_mark_seen REAL")
            if "min_mark_seen" not in cols:
                conn.execute("ALTER TABLE ai_paper_trades ADD COLUMN min_mark_seen REAL")
            if "entry_context_json" not in cols:
                conn.execute("ALTER TABLE ai_paper_trades ADD COLUMN entry_context_json TEXT")
            if "exchange_sl_order_id" not in cols:
                conn.execute("ALTER TABLE ai_paper_trades ADD COLUMN exchange_sl_order_id TEXT")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ai_cio_decisions (
                    decision_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp_ist TEXT NOT NULL,
                    action TEXT NOT NULL,         -- ENTER, STAND_ASIDE, TRAIL_SL, PARTIAL_BOOK, BOOK_PROFIT, EXIT
                    trade_id INTEGER,
                    underlying TEXT,
                    contract TEXT,
                    regime TEXT,
                    reasoning TEXT NOT NULL,
                    context_json TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ai_order_fees (
                    order_fee_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    trade_id INTEGER,
                    order_side TEXT NOT NULL,         -- BUY or SELL
                    price REAL NOT NULL,
                    quantity INTEGER NOT NULL,
                    turnover REAL NOT NULL,
                    brokerage REAL NOT NULL,
                    stt REAL NOT NULL,
                    stamp_duty REAL NOT NULL,
                    exchange_fee REAL NOT NULL,
                    sebi_fee REAL NOT NULL,
                    gst REAL NOT NULL,
                    total_friction REAL NOT NULL,
                    timestamp TEXT NOT NULL
                )
                """
            )
            conn.commit()

    @staticmethod
    def compute_order_fees(
        side: str,
        quantity: int,
        price: float,
        rates: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, float]:
        """Calculates precise Indian NSE NFO fees for a single executed order leg with half-up rounding."""
        r = rates or RATES_FO_SCHEDULE
        t = D(str(quantity)) * D(str(price))
        txn = t * r["nse_txn"]
        sebi = t * r["sebi"]
        side_u = side.upper()
        # STT on sell orders rounded to nearest whole rupee per executed order leg
        stt = (t * r["stt_sell"]).quantize(D("1"), rounding=ROUND_HALF_UP) if side_u.startswith("SELL") else D("0.00")
        stamp = t * r["stamp_buy"] if side_u.startswith("BUY") else D("0.00")
        brokerage = r["brokerage"]
        gst = r["gst"] * (brokerage + txn + sebi)
        total = brokerage + stt + stamp + txn + sebi + gst
        return {
            "turnover": float(t.quantize(D("0.01"), rounding=ROUND_HALF_UP)),
            "brokerage": float(brokerage.quantize(D("0.01"), rounding=ROUND_HALF_UP)),
            "stt": float(stt.quantize(D("0.01"), rounding=ROUND_HALF_UP)),
            "stamp_duty": float(stamp.quantize(D("0.01"), rounding=ROUND_HALF_UP)),
            "exchange_fee": float(txn.quantize(D("0.01"), rounding=ROUND_HALF_UP)),
            "sebi_fee": float(sebi.quantize(D("0.0001"), rounding=ROUND_HALF_UP)),
            "gst": float(gst.quantize(D("0.01"), rounding=ROUND_HALF_UP)),
            "total_friction": float(total.quantize(D("0.01"), rounding=ROUND_HALF_UP)),
        }

    @staticmethod
    def _compute_statutory_fees(
        buy_turnover: float,
        sell_turnover: float,
        order_count: int = 2,
    ) -> float:
        """Single source of truth for Indian NSE NFO option fees & taxes (Brokerage + Statutory)."""
        t_buy = D(str(max(0.0, buy_turnover)))
        t_sell = D(str(max(0.0, sell_turnover)))
        total_turnover = t_buy + t_sell
        r = RATES_FO_SCHEDULE

        # STT on sell turnover, rounded to nearest whole rupee per executed sell leg
        stt = (t_sell * r["stt_sell"]).quantize(D("1"), rounding=ROUND_HALF_UP)
        exch_turnover_fee = total_turnover * r["nse_txn"]
        stamp_duty = t_buy * r["stamp_buy"]
        sebi_fee = total_turnover * r["sebi"]
        brokerage = r["brokerage"] * D(str(max(1, order_count)))
        gst = r["gst"] * (brokerage + exch_turnover_fee + sebi_fee)
        total = stt + exch_turnover_fee + stamp_duty + sebi_fee + brokerage + gst
        return float(total.quantize(D("0.01"), rounding=ROUND_HALF_UP))

    @staticmethod
    def calculate_indian_friction(
        entry_price: float,
        exit_price: float,
        quantity: int,
        direction: str = "BUY",
    ) -> float:
        """Calculates exact Indian F&O Option round-trip transaction charges (2 orders)."""
        if quantity <= 0:
            return 0.0

        buy_price = max(0.0, entry_price if direction.startswith("BUY") else exit_price)
        sell_price = max(0.0, exit_price if direction.startswith("BUY") else entry_price)
        return AIPaperLedger._compute_statutory_fees(
            buy_turnover=buy_price * quantity,
            sell_turnover=sell_price * quantity,
            order_count=2,
        )

    @staticmethod
    def calculate_vertical_spread_friction(
        long_entry: float,
        long_exit: float,
        short_entry: float,
        short_exit: float,
        quantity: int,
    ) -> float:
        """
        Calculates exact 4-order statutory friction for a vertical debit spread:
        - Buy Long entry + Buy Short exit -> Stamp duty applies to both buy turnovers.
        - Sell Short entry + Sell Long exit -> 0.15% STT applies to BOTH sell turnovers.
        - 4 orders x ₹20 = ₹80 brokerage + 18% GST + NSE turnover on full 4-leg value.
        """
        if quantity <= 0:
            return 0.0
        buy_turnover = (max(0.0, long_entry) + max(0.0, short_exit)) * quantity
        sell_turnover = (max(0.0, short_entry) + max(0.0, long_exit)) * quantity
        return AIPaperLedger._compute_statutory_fees(
            buy_turnover=buy_turnover,
            sell_turnover=sell_turnover,
            order_count=4,
        )

    def open_trade(
        self,
        underlying: str,
        symbol: str,
        direction: str,
        entry_price: float,
        stop_loss: float,
        target: float,
        lots: int,
        lot_size: int = 25,
        thesis: str = "",
        source_tag: str = "SHADOW",
        spot_stop_loss: Optional[float] = None,
        short_contract: Optional[str] = None,
        short_entry_price: Optional[float] = None,
        entry_ts: Optional[str] = None,
        exchange_sl_order_id: Optional[str] = None,
    ) -> int:
        quantity = lots * lot_size
        # Replays and pinned-clock tests must stamp the session clock, not the
        # machine clock: the streak/cooldown arithmetic reads these timestamps.
        now_iso = entry_ts or datetime.datetime.now(datetime.timezone.utc).isoformat()

        # Compute exact entry leg friction (for debit spreads, entry_price stores net debit = long - short)
        long_entry_px = (
            float(entry_price) + float(short_entry_price)
            if (short_contract and short_entry_price is not None)
            else float(entry_price)
        )
        entry_fees = self.compute_order_fees("BUY", quantity, long_entry_px)
        entry_friction = entry_fees["total_friction"]
        if short_contract and short_entry_price is not None:
            short_entry_fees = self.compute_order_fees("SELL", quantity, short_entry_price)
            entry_friction = round(entry_friction + short_entry_fees["total_friction"], 2)

        with self._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO ai_paper_trades (
                    entry_timestamp, underlying, symbol, direction, entry_price,
                    stop_loss, target, lots, quantity, status, thesis, source_tag,
                    spot_stop_loss, short_contract, short_entry_price, entry_friction,
                    exchange_sl_order_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now_iso,
                    underlying,
                    symbol,
                    direction,
                    entry_price,
                    stop_loss,
                    target,
                    lots,
                    quantity,
                    thesis,
                    source_tag,
                    spot_stop_loss,
                    short_contract,
                    short_entry_price,
                    entry_friction,
                    exchange_sl_order_id,
                ),
            )
            conn.commit()
            return cursor.lastrowid

    def update_exchange_sl_order_id(
        self,
        trade_id: int,
        exchange_sl_order_id: Optional[str],
    ) -> bool:
        """Persists or clears the broker resting SL-L order ID for crash-safe modification/cancellation."""
        with self._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE ai_paper_trades SET exchange_sl_order_id = ? WHERE trade_id = ? AND status = 'OPEN'",
                (str(exchange_sl_order_id) if exchange_sl_order_id else None, int(trade_id)),
            )
            conn.commit()
            return cursor.rowcount > 0

    def update_stop_loss(
        self,
        trade_id: int,
        new_stop_loss: Optional[float] = None,
        new_spot_stop_loss: Optional[float] = None,
    ) -> bool:
        """Trails or tightens stop loss (option price and/or spot price) for an open trade."""
        updates = []
        params = []
        if new_stop_loss is not None:
            updates.append("stop_loss = ?")
            params.append(round(float(new_stop_loss), 2))
        if new_spot_stop_loss is not None:
            updates.append("spot_stop_loss = ?")
            params.append(round(float(new_spot_stop_loss), 2))
        if not updates:
            return False
        params.append(trade_id)
        sql = f"UPDATE ai_paper_trades SET {', '.join(updates)} WHERE trade_id = ? AND status = 'OPEN'"
        with self._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute(sql, tuple(params))
            conn.commit()
            return cursor.rowcount > 0

    def update_trade_excursion(
        self,
        trade_id: int,
        mark: float,
        entry_price: float,
        prev_max: Optional[float] = None,
        prev_min: Optional[float] = None,
    ) -> bool:
        """Records running max/min mark and MFE/MAE% on an open trade when a new extreme is observed."""
        if mark <= 0 or entry_price <= 0:
            return False
        cur_max = float(prev_max) if prev_max is not None else float(entry_price)
        cur_min = float(prev_min) if prev_min is not None else float(entry_price)
        new_max = max(cur_max, float(mark))
        new_min = min(cur_min, float(mark))
        if prev_max is not None and prev_min is not None and new_max <= cur_max and new_min >= cur_min:
            return False
        mfe_pct = round(((new_max - entry_price) / max(0.05, entry_price)) * 100.0, 2)
        mae_pct = round(((new_min - entry_price) / max(0.05, entry_price)) * 100.0, 2)
        with self._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                UPDATE ai_paper_trades
                SET max_mark_seen = ?, min_mark_seen = ?, mfe_pct = ?, mae_pct = ?
                WHERE trade_id = ? AND status = 'OPEN'
                """,
                (round(new_max, 2), round(new_min, 2), mfe_pct, mae_pct, trade_id),
            )
            conn.commit()
            return cursor.rowcount > 0

    def set_entry_context(self, trade_id: int, context: Dict[str, Any]) -> bool:
        """Persists compact quantitative entry-state vector for out-of-sample post-trade analysis."""
        try:
            payload = json.dumps(context or {}, ensure_ascii=False, default=str)
        except Exception:
            return False
        with self._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE ai_paper_trades SET entry_context_json = ? WHERE trade_id = ?",
                (payload, trade_id),
            )
            conn.commit()
            return cursor.rowcount > 0

    def detach_short_leg(
        self,
        trade_id: int,
        new_entry_price: float,
        new_stop_loss: Optional[float] = None,
        actual_short_exit_price: Optional[float] = None,
    ) -> bool:
        """Converts an open spread row to single-leg long after short hedge leg was bought back separately."""
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with self._get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.cursor()
            row = cursor.execute(
                "SELECT * FROM ai_paper_trades WHERE trade_id = ? AND status = 'OPEN'", (trade_id,)
            ).fetchone()
            if not row:
                conn.rollback()
                return False
            row_dict = dict(row)
            short_contract = row_dict.get("short_contract")
            qty = int(row_dict.get("quantity") or 0)
            short_entry = float(row_dict.get("short_entry_price") or 0.0)
            long_only_entry_fric = (
                self.compute_order_fees("BUY", qty, float(new_entry_price))["total_friction"]
                if qty > 0 and float(new_entry_price) > 0
                else 0.0
            )
            if actual_short_exit_price is not None and short_contract and qty > 0:
                short_ex = float(actual_short_exit_price)
                gross_short = round((short_entry - short_ex) * qty, 2)
                short_entry_fee = self.compute_order_fees("SELL", qty, short_entry)["total_friction"] if short_entry > 0 else 0.0
                short_exit_fee = self.compute_order_fees("BUY", qty, short_ex)["total_friction"] if short_ex > 0 else 0.0
                short_fric = round(short_entry_fee + short_exit_fee, 2)
                net_short = round(gross_short - short_fric, 2)
                cursor.execute(
                    """
                    INSERT INTO ai_paper_trades (
                        entry_timestamp, exit_timestamp, underlying, symbol, direction,
                        entry_price, stop_loss, target, lots, quantity, status,
                        exit_price, gross_pnl, statutory_friction, net_pnl, exit_reason,
                        thesis, source_tag, short_contract, short_entry_price, short_exit_price, entry_friction
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CLOSED', ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
                    """,
                    (
                        row_dict["entry_timestamp"],
                        now_iso,
                        row_dict["underlying"],
                        str(short_contract),
                        row_dict["direction"],
                        short_entry,
                        0.0,
                        0.0,
                        int(row_dict.get("lots") or 1),
                        qty,
                        round(short_ex, 2),
                        gross_short,
                        short_fric,
                        net_short,
                        "SHORT_LEG_DETACHED_EXIT",
                        row_dict.get("thesis") or "",
                        row_dict.get("source_tag") or "MCP_AI_MASTER",
                        short_entry,
                        round(short_ex, 2),
                        round(short_entry_fee, 2),
                    ),
                )
            if new_stop_loss is not None:
                cursor.execute(
                    """
                    UPDATE ai_paper_trades
                    SET short_contract = NULL, short_entry_price = NULL, entry_price = ?, stop_loss = ?, entry_friction = ?
                    WHERE trade_id = ? AND status = 'OPEN'
                    """,
                    (new_entry_price, new_stop_loss, long_only_entry_fric, trade_id),
                )
            else:
                cursor.execute(
                    """
                    UPDATE ai_paper_trades
                    SET short_contract = NULL, short_entry_price = NULL, entry_price = ?, entry_friction = ?
                    WHERE trade_id = ? AND status = 'OPEN'
                    """,
                    (new_entry_price, long_only_entry_fric, trade_id),
                )
            ok = cursor.rowcount > 0
            conn.commit()
            return ok

    @classmethod
    def estimate_open_trade_net_pnl(
        cls,
        trade: Dict[str, Any],
        exit_price: float,
        short_exit_price: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Single source of truth for gross PnL, exact Indian F&O charges, and net PnL at a given exit mark."""
        entry_price = float(trade["entry_price"])
        quantity = int(trade["quantity"])
        direction = str(trade.get("direction") or "BUY")
        short_contract = trade.get("short_contract")
        short_entry = float(trade.get("short_entry_price") or 0.0)
        raw_entry_fric = trade.get("entry_friction")
        has_entry_fric = raw_entry_fric is not None

        gross_pnl = round((float(exit_price) - entry_price) * quantity, 2)
        recorded_short_exit: Optional[float] = None
        if short_contract:
            short_ex = float(short_exit_price) if short_exit_price is not None else short_entry
            long_entry = entry_price + short_entry
            long_exit = float(exit_price) + short_ex
            if has_entry_fric:
                exit_long = cls.compute_order_fees("SELL", quantity, long_exit)["total_friction"]
                exit_short = cls.compute_order_fees("BUY", quantity, short_ex)["total_friction"]
                friction = round(exit_long + exit_short + float(raw_entry_fric), 2)
            else:
                friction = cls.calculate_vertical_spread_friction(
                    long_entry=long_entry,
                    long_exit=long_exit,
                    short_entry=short_entry,
                    short_exit=short_ex,
                    quantity=quantity,
                )
            recorded_short_exit = round(short_ex, 2)
        else:
            exit_fees = cls.compute_order_fees("SELL", quantity, float(exit_price))
            if has_entry_fric:
                friction = round(exit_fees["total_friction"] + float(raw_entry_fric), 2)
            else:
                friction = cls.calculate_indian_friction(entry_price, float(exit_price), quantity, direction)

        net_pnl = round(gross_pnl - friction, 2)
        return {
            "gross_pnl": gross_pnl,
            "friction": friction,
            "net_pnl": net_pnl,
            "short_exit_price": recorded_short_exit,
        }

    def _close_trade_on_cursor(
        self,
        cursor: sqlite3.Cursor,
        row: sqlite3.Row,
        exit_price: float,
        exit_reason: str,
        *,
        short_exit_price: Optional[float] = None,
        now_iso: str,
    ) -> Dict[str, Any]:
        row_dict = dict(row)
        trade_id = int(row_dict["trade_id"])
        entry_price = float(row_dict["entry_price"])
        short_contract = row_dict.get("short_contract")
        calc = self.estimate_open_trade_net_pnl(
            row_dict, float(exit_price), short_exit_price=short_exit_price
        )
        gross_pnl = calc["gross_pnl"]
        friction = calc["friction"]
        net_pnl = calc["net_pnl"]
        recorded_short_exit = calc["short_exit_price"]

        cursor.execute(
            """
            UPDATE ai_paper_trades
            SET exit_timestamp = ?, exit_price = ?, gross_pnl = ?,
                statutory_friction = ?, net_pnl = ?, exit_reason = ?, status = 'CLOSED',
                short_exit_price = ?
            WHERE trade_id = ? AND status = 'OPEN'
            """,
            (now_iso, exit_price, gross_pnl, friction, net_pnl, exit_reason, recorded_short_exit, trade_id),
        )
        if cursor.rowcount <= 0:
            return {}
        return {
            "trade_id": trade_id,
            "symbol": row_dict["symbol"],
            "short_contract": short_contract,
            "entry_price": entry_price,
            "exit_price": exit_price,
            "short_exit_price": recorded_short_exit,
            "gross_pnl": gross_pnl,
            "friction": friction,
            "net_pnl": net_pnl,
            "exit_reason": exit_reason,
        }

    def close_trade(
        self,
        trade_id: int,
        exit_price: float,
        exit_reason: str,
        short_exit_price: Optional[float] = None,
        exit_ts: Optional[str] = None,
    ) -> Dict:
        now_iso = exit_ts or datetime.datetime.now(datetime.timezone.utc).isoformat()

        with self._get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM ai_paper_trades WHERE trade_id = ? AND status = 'OPEN'", (trade_id,))
            row = cursor.fetchone()
            if not row:
                conn.rollback()
                return {}
            res = self._close_trade_on_cursor(
                cursor,
                row,
                exit_price,
                exit_reason,
                short_exit_price=short_exit_price,
                now_iso=now_iso,
            )
            if not res:
                conn.rollback()
                return {}
            conn.commit()
            return res

    def get_open_trades(self, underlying: Optional[str] = None) -> List[Dict]:
        with self._get_conn() as conn:
            cursor = conn.cursor()
            if underlying:
                cursor.execute("SELECT * FROM ai_paper_trades WHERE status = 'OPEN' AND underlying = ?", (underlying,))
            else:
                cursor.execute("SELECT * FROM ai_paper_trades WHERE status = 'OPEN'")
            return [dict(r) for r in cursor.fetchall()]

    def get_all_trades(self) -> List[Dict]:
        with self._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM ai_paper_trades ORDER BY trade_id DESC")
            return [dict(r) for r in cursor.fetchall()]

    def get_summary(self) -> Dict:
        with self._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT 
                    COUNT(*) as total_trades,
                    SUM(CASE WHEN net_pnl > 0 THEN 1 ELSE 0 END) as wins,
                    SUM(CASE WHEN net_pnl <= 0 AND status = 'CLOSED' THEN 1 ELSE 0 END) as losses,
                    ROUND(SUM(gross_pnl), 2) as total_gross_pnl,
                    ROUND(SUM(statutory_friction), 2) as total_friction,
                    ROUND(SUM(net_pnl), 2) as total_net_pnl
                FROM ai_paper_trades
                WHERE status = 'CLOSED'
                """
            )
            row = cursor.fetchone()
            if not row or row["total_trades"] == 0:
                return {
                    "total_trades": 0,
                    "wins": 0,
                    "losses": 0,
                    "win_rate": 0.0,
                    "net_pnl": 0.0,
                }

            total = row["total_trades"]
            wins = row["wins"] or 0
            win_rate = round((wins / total) * 100, 1) if total > 0 else 0.0

            return {
                "total_trades": total,
                "wins": wins,
                "losses": row["losses"] or 0,
                "win_rate": win_rate,
                "gross_pnl": row["total_gross_pnl"] or 0.0,
                "total_friction": row["total_friction"] or 0.0,
                "net_pnl": row["total_net_pnl"] or 0.0,
            }

    def get_today_pnl(
        self,
        date_str: Optional[str] = None,
        source_tag: Optional[str] = None,
        source_prefix: Optional[str] = None,
    ) -> float:
        """Calculates total net realized PnL for today's trading session in IST (attributed by exit time)."""
        from zoneinfo import ZoneInfo
        ist = ZoneInfo("Asia/Kolkata")
        target_date = date_str or datetime.datetime.now(ist).strftime("%Y-%m-%d")

        with self._get_conn() as conn:
            cursor = conn.cursor()
            if source_tag:
                cursor.execute(
                    "SELECT COALESCE(exit_timestamp, entry_timestamp) AS ref_ts, net_pnl FROM ai_paper_trades WHERE status = 'CLOSED' AND source_tag = ?",
                    (source_tag,),
                )
            elif source_prefix:
                cursor.execute(
                    "SELECT COALESCE(exit_timestamp, entry_timestamp) AS ref_ts, net_pnl FROM ai_paper_trades WHERE status = 'CLOSED' AND source_tag LIKE ?",
                    (f"{source_prefix}%",),
                )
            else:
                cursor.execute(
                    "SELECT COALESCE(exit_timestamp, entry_timestamp) AS ref_ts, net_pnl FROM ai_paper_trades WHERE status = 'CLOSED'"
                )
            total = 0.0
            for row in cursor.fetchall():
                try:
                    dt = datetime.datetime.fromisoformat(row["ref_ts"])
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=datetime.timezone.utc)
                    if dt.astimezone(ist).strftime("%Y-%m-%d") == target_date:
                        total += float(row["net_pnl"] or 0.0)
                except Exception:
                    continue
            return round(total, 2)

    @staticmethod
    def _parse_utc_dt(ts_str: Optional[str]) -> datetime.datetime:
        if not ts_str:
            return datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
        try:
            parsed = datetime.datetime.fromisoformat(str(ts_str))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=datetime.timezone.utc)
            return parsed.astimezone(datetime.timezone.utc)
        except Exception:
            return datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)

    def get_recent_consecutive_losses(
        self,
        limit: int = 5,
        source_tag: Optional[str] = None,
        source_prefix: Optional[str] = None,
    ) -> int:
        """Returns the number of consecutive losses in the most recent closed trades (ordered chronologically)."""
        with self._get_conn() as conn:
            cursor = conn.cursor()
            if source_tag:
                cursor.execute(
                    """
                    SELECT trade_id, entry_timestamp, exit_timestamp, net_pnl FROM ai_paper_trades
                    WHERE status = 'CLOSED' AND source_tag = ?
                    """,
                    (source_tag,),
                )
            elif source_prefix:
                cursor.execute(
                    """
                    SELECT trade_id, entry_timestamp, exit_timestamp, net_pnl FROM ai_paper_trades
                    WHERE status = 'CLOSED' AND source_tag LIKE ?
                    """,
                    (f"{source_prefix}%",),
                )
            else:
                cursor.execute(
                    """
                    SELECT trade_id, entry_timestamp, exit_timestamp, net_pnl FROM ai_paper_trades
                    WHERE status = 'CLOSED'
                    """
                )
            rows = list(cursor.fetchall())
            rows.sort(
                key=lambda r: (
                    self._parse_utc_dt(r["exit_timestamp"] or r["entry_timestamp"]),
                    int(r["trade_id"] or 0),
                ),
                reverse=True,
            )
            consecutive = 0
            for r in rows[: max(0, int(limit))]:
                if float(r["net_pnl"] or 0.0) <= 0:
                    consecutive += 1
                else:
                    break
            return consecutive

    def get_today_loss_streak(
        self,
        date_str: Optional[str] = None,
        now_dt: Optional[datetime.datetime] = None,
        cooldown_minutes: float = 30.0,
        source_prefix: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Returns today's trailing consecutive loss count and 30-min cooldown telemetry in IST."""
        from zoneinfo import ZoneInfo

        ist = ZoneInfo("Asia/Kolkata")
        ref_dt = now_dt.astimezone(ist) if (now_dt and now_dt.tzinfo) else (now_dt.replace(tzinfo=ist) if now_dt else datetime.datetime.now(ist))
        target_date = date_str or ref_dt.strftime("%Y-%m-%d")

        with self._get_conn() as conn:
            if source_prefix:
                rows = conn.execute(
                    """
                    SELECT trade_id, entry_timestamp, exit_timestamp, net_pnl FROM ai_paper_trades
                    WHERE status = 'CLOSED' AND source_tag LIKE ?
                    """,
                    (f"{source_prefix}%",),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT trade_id, entry_timestamp, exit_timestamp, net_pnl FROM ai_paper_trades
                    WHERE status = 'CLOSED'
                    """
                ).fetchall()

        ordered = sorted(
            rows,
            key=lambda r: (
                self._parse_utc_dt(r["exit_timestamp"] or r["entry_timestamp"]),
                int(r["trade_id"] or 0),
            ),
            reverse=True,
        )
        consecutive = 0
        last_loss_exit: Optional[datetime.datetime] = None
        for r in ordered:
            try:
                ref_ts_str = str(r["exit_timestamp"] or r["entry_timestamp"])
                ref_ts = self._parse_utc_dt(ref_ts_str)
                if ref_ts == datetime.datetime.min.replace(tzinfo=datetime.timezone.utc):
                    continue
                if ref_ts.astimezone(ist).strftime("%Y-%m-%d") != target_date:
                    continue
            except Exception:
                continue

            if float(r["net_pnl"] or 0.0) <= 0.0:
                consecutive += 1
                if last_loss_exit is None and r["exit_timestamp"]:
                    try:
                        last_loss_exit = self._parse_utc_dt(str(r["exit_timestamp"])).astimezone(ist)
                    except Exception:
                        last_loss_exit = None
            else:
                break

        mins_since: Optional[float] = None
        if last_loss_exit is not None:
            mins_since = round(max(0.0, (ref_dt - last_loss_exit).total_seconds() / 60.0), 1)
        cooldown_active = bool(consecutive >= 2 and mins_since is not None and mins_since < float(cooldown_minutes))
        return {
            "consecutive_losses": consecutive,
            "last_loss_exit_ist": last_loss_exit.isoformat() if last_loss_exit else None,
            "minutes_since_last_loss": mins_since,
            "cooldown_active": cooldown_active,
        }

    def void_synthetic_open_trades(self) -> int:
        """
        Marks any open non-live synthetic trades (e.g. legacy *_CURRENT_* dummy runs)
        as VOIDED so they do not block real LIVE_KITE position slots or contaminate PnL.
        """
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with self._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                UPDATE ai_paper_trades
                SET status = 'VOIDED',
                    exit_timestamp = ?,
                    exit_price = entry_price,
                    gross_pnl = 0.0,
                    statutory_friction = 0.0,
                    net_pnl = 0.0,
                    exit_reason = 'VOIDED_SYNTHETIC_NO_LIVE_FEED'
                WHERE status = 'OPEN' AND (source_tag NOT LIKE 'LIVE_%' OR symbol LIKE '%_CURRENT_%')
                """,
                (now_iso,),
            )
            count = cursor.rowcount
            conn.commit()
            return count

    def partial_close_trade(
        self,
        trade_id: int,
        exit_lots: int,
        exit_price: float,
        exit_reason: str = "PARTIAL_PROFIT_BOOK_CIO",
        short_exit_price: Optional[float] = None,
        exit_ts: Optional[str] = None,
    ) -> Dict:
        """
        Books profit/loss on `exit_lots` while leaving remaining runner lots OPEN.
        If `exit_lots >= open_lots`, performs full close.
        """
        now_iso = exit_ts or datetime.datetime.now(datetime.timezone.utc).isoformat()
        with self._get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.cursor()
            row = cursor.execute(
                "SELECT * FROM ai_paper_trades WHERE trade_id = ? AND status = 'OPEN'",
                (trade_id,),
            ).fetchone()
            if not row:
                return {}

            open_lots = int(row["lots"])
            open_qty = int(row["quantity"])
            if exit_lots <= 0 or open_lots <= 0:
                return {}
            if exit_lots >= open_lots:
                res = self._close_trade_on_cursor(
                    cursor,
                    row,
                    exit_price,
                    exit_reason,
                    short_exit_price=short_exit_price,
                    now_iso=now_iso,
                )
                if not res:
                    conn.rollback()
                    return {}
                conn.commit()
                return res

            lot_size = max(1, open_qty // open_lots)
            close_qty = exit_lots * lot_size
            rem_lots = open_lots - exit_lots
            rem_qty = open_qty - close_qty
            entry_price = float(row["entry_price"])
            direction = row["direction"]
            row_keys = set(row.keys())
            short_contract = row["short_contract"] if "short_contract" in row_keys else None
            short_entry = float(row["short_entry_price"] or 0.0) if "short_entry_price" in row_keys else 0.0
            spot_sl = row["spot_stop_loss"] if "spot_stop_loss" in row_keys else None

            gross_pnl = round((exit_price - entry_price) * close_qty, 2)
            recorded_short_exit = None
            alloc_fraction = exit_lots / open_lots
            has_entry_fric = ("entry_friction" in row_keys and row["entry_friction"] is not None)
            if short_contract:
                short_ex = float(short_exit_price) if short_exit_price is not None else short_entry
                if has_entry_fric:
                    stored_entry_fric = float(row["entry_friction"])
                else:
                    stored_entry_fric = round(
                        self.compute_order_fees("BUY", open_qty, entry_price + short_entry)["total_friction"]
                        + self.compute_order_fees("SELL", open_qty, short_entry)["total_friction"],
                        2,
                    )
                exit_fees_total = round(
                    self.compute_order_fees("SELL", close_qty, exit_price + short_ex)["total_friction"]
                    + self.compute_order_fees("BUY", close_qty, short_ex)["total_friction"],
                    2,
                )
                recorded_short_exit = round(short_ex, 2)
            else:
                # Single-leg option partial close: 1 SELL order
                stored_entry_fric = (
                    float(row["entry_friction"])
                    if has_entry_fric
                    else self.compute_order_fees("BUY", open_qty, entry_price)["total_friction"]
                )
                exit_fees_total = self.compute_order_fees("SELL", close_qty, exit_price)["total_friction"]

            alloc_entry_fric = round(stored_entry_fric * alloc_fraction, 2)
            rem_entry_fric = round(stored_entry_fric - alloc_entry_fric, 2)
            friction = round(exit_fees_total + alloc_entry_fric, 2)
            net_pnl = round(gross_pnl - friction, 2)

            # Reduce active open runner size in place
            if rem_entry_fric is not None and "entry_friction" in row_keys:
                cursor.execute(
                    "UPDATE ai_paper_trades SET lots = ?, quantity = ?, entry_friction = ? WHERE trade_id = ? AND status = 'OPEN'",
                    (rem_lots, rem_qty, rem_entry_fric, trade_id),
                )
            else:
                cursor.execute(
                    "UPDATE ai_paper_trades SET lots = ?, quantity = ? WHERE trade_id = ? AND status = 'OPEN'",
                    (rem_lots, rem_qty, trade_id),
                )
            if cursor.rowcount <= 0:
                conn.rollback()
                return {}
            # Record closed booked leg separately for exact accounting
            cursor.execute(
                """
                INSERT INTO ai_paper_trades (
                    entry_timestamp, exit_timestamp, underlying, symbol, direction,
                    entry_price, stop_loss, target, lots, quantity, status,
                    exit_price, gross_pnl, statutory_friction, net_pnl, exit_reason,
                    thesis, source_tag, spot_stop_loss, short_contract, short_entry_price, short_exit_price,
                    entry_friction
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CLOSED', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["entry_timestamp"],
                    now_iso,
                    row["underlying"],
                    row["symbol"],
                    direction,
                    entry_price,
                    row["stop_loss"],
                    row["target"],
                    exit_lots,
                    close_qty,
                    exit_price,
                    gross_pnl,
                    friction,
                    net_pnl,
                    exit_reason,
                    row["thesis"],
                    row["source_tag"],
                    spot_sl,
                    short_contract,
                    short_entry if short_contract else None,
                    recorded_short_exit,
                    alloc_entry_fric,
                ),
            )
            booked_id = cursor.lastrowid
            conn.commit()

            return {
                "trade_id": trade_id,
                "booked_trade_id": booked_id,
                "symbol": row["symbol"],
                "short_contract": short_contract,
                "closed_lots": exit_lots,
                "remaining_lots": rem_lots,
                "entry_price": entry_price,
                "exit_price": exit_price,
                "short_exit_price": recorded_short_exit,
                "gross_pnl": gross_pnl,
                "friction": friction,
                "net_pnl": net_pnl,
                "exit_reason": exit_reason,
            }

    def log_cio_decision(
        self,
        action: str,
        reasoning: str,
        trade_id: Optional[int] = None,
        underlying: Optional[str] = None,
        contract: Optional[str] = None,
        regime: Optional[str] = None,
        context: Optional[Dict] = None,
    ) -> int:
        """Persists explicit AI CIO decisions (`ENTER`, `STAND_ASIDE`, `TRAIL_SL`, `PARTIAL_BOOK`, `BOOK_PROFIT`, `EXIT`)."""
        from zoneinfo import ZoneInfo
        import json
        ts_ist = datetime.datetime.now(ZoneInfo("Asia/Kolkata")).isoformat()
        decision_context = dict(context or {})
        with self._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO ai_cio_decisions (
                    timestamp_ist, action, trade_id, underlying, contract, regime, reasoning, context_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts_ist,
                    action.upper(),
                    trade_id,
                    underlying,
                    contract,
                    regime,
                    reasoning,
                    json.dumps(decision_context),
                ),
            )
            conn.commit()
            decision_id = cursor.lastrowid
        self._append_journal_line(
            action=action,
            underlying=underlying,
            reasoning=reasoning,
            context=decision_context,
            trade_id=trade_id,
            ts_ist=ts_ist,
        )
        return decision_id

    def _append_journal_line(
        self,
        action: str,
        underlying: Optional[str],
        reasoning: str,
        context: Dict[str, Any],
        trade_id: Optional[int],
        ts_ist: str,
    ) -> None:
        """Appends `HH:MM | ACTION | symbol | reason code or thesis first line | trade_id`.

        The SQLite journal is not the file an agent is told to read, so a decision that only
        reached SQLite left the handover path empty. A write failure propagates: a decision
        that claims to be journaled but is not is worse than a failed log call.
        """
        stamp = str(ts_ist)[:16].replace("T", " ")
        day, hhmm = stamp.split(" ", 1)
        code = str(context.get("reason_code") or "").strip()
        reason = code
        if not reason:
            for line in str(reasoning or "").splitlines():
                if line.strip():
                    reason = line.strip()
                    break
        reason = (reason or "-")[:JOURNAL_REASON_MAX_CHARS]
        symbol = str(underlying or "").upper().strip() or "-"
        row = (
            f"{hhmm} | {str(action or '').upper()} | {symbol} | {reason} | "
            f"{trade_id if trade_id is not None else '-'}\n"
        )
        JOURNAL_DIR.mkdir(parents=True, exist_ok=True)
        path = JOURNAL_DIR / f"{day}.md"
        if not path.exists():
            path.write_text(
                f"# Journal {day}\n\n"
                "HH:MM | ACTION | symbol | reason code or thesis first line | trade_id\n\n",
                encoding="utf-8",
            )
        with open(path, "a", encoding="utf-8") as f:
            f.write(row)

    def get_recent_cio_decisions(self, limit: int = 15) -> List[Dict]:
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM ai_cio_decisions ORDER BY decision_id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
