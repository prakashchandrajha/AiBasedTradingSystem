import datetime
import logging
import math
import sqlite3
import pytz
import time
from numbers import Integral, Real

from typing import Optional
from src.broker.broker_base import BrokerBase
from src.math.trading_calcy import TradingCalcy
from src.core.config import MASTER_DB, get_db_connection, get_ltp_db_connection

logger = logging.getLogger(__name__)

# Module-level constant
IST = pytz.timezone('Asia/Kolkata')

def _clean_depth(raw_levels, *, ascending: bool = False):
    """Return a validated, ordered executable ladder or an empty ladder."""
    if not isinstance(raw_levels, list):
        return []
    cleaned = []
    previous_price = None
    for level in raw_levels:
        if not isinstance(level, dict):
            return []
        price_raw = level.get("price", 0)
        qty_raw = level.get("quantity", 0)
        if isinstance(price_raw, bool) or isinstance(qty_raw, bool):
            return []
        if not isinstance(price_raw, Real) or not isinstance(qty_raw, Real):
            return []
        try:
            price = float(price_raw)
            quantity = float(qty_raw)
        except (TypeError, ValueError, OverflowError):
            return []
        # Zero/zero padding is common in broker depth payloads.  Ignore it;
        # every other non-finite/negative level is malformed.
        if price == 0.0 and quantity == 0.0:
            continue
        if not math.isfinite(price) or not math.isfinite(quantity) or price <= 0.0 or quantity <= 0.0:
            return []
        if previous_price is not None:
            if ascending and price <= previous_price:
                return []
            if not ascending and price >= previous_price:
                return []
        previous_price = price
        cleaned.append((price, quantity))
    return cleaned

def _book_is_sane(best_bid, best_ask):
    return best_bid < best_ask


def _positive_finite_price(value: object) -> float | None:
    try:
        price = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        _ = exc
        return None
    if not math.isfinite(price) or price <= 0:
        return None
    return price


def _validate_depth(ltp: float, depth_buy: list, depth_sell: list, side: str, is_option: bool = False) -> tuple[bool, str]:
    from src.math.trading_calcy import TradingCalcy

    try:
        ltp = float(ltp)
    except (TypeError, ValueError):
        return False, "INVALID_LTP"
    if not math.isfinite(ltp) or ltp <= 0:
        return False, "INVALID_LTP"

    if side not in {"BUY", "SELL"}:
        return False, "INVALID_SIDE"

    bids = _clean_depth(depth_buy, ascending=False)
    asks = _clean_depth(depth_sell, ascending=True)

    if depth_buy and not bids:
        return False, "MALFORMED_BOOK"
    if depth_sell and not asks:
        return False, "MALFORMED_BOOK"

    book = asks if side == "BUY" else bids
    if not book:
        return False, "EMPTY_BOOK"

    if bids and asks:
        if not _book_is_sane(bids[0][0], asks[0][0]):
            return False, f"CROSSED_BOOK (Bid={bids[0][0]}, Ask={asks[0][0]})"

    actionable_quote = book[0][0]
    tick_size = TradingCalcy.get_tick_size(ltp, instrument_type="OPT" if is_option else None)
    if is_option:
        # Options exhibit wider bid-ask spreads than underlying index spots.
        # Allow up to 20 ticks (₹1.00) or 2.5% of premium to prevent rejecting valid fills.
        threshold = max(20 * tick_size, ltp * 0.025)
    else:
        threshold = max(4 * tick_size, ltp * 0.0005)

    if abs(ltp - actionable_quote) > threshold:
        return False, f"INCOHERENT_QUOTE (LTP={ltp}, Quote={actionable_quote}, Thresh={threshold:.2f}, Diff={abs(ltp-actionable_quote):.2f})"

    return True, "OK"


def _depth_rejection_status(reason: str) -> str:
    """Keep historical rejection codes stable while exposing crossed books."""
    if reason.startswith("INCOHERENT_QUOTE"):
        return "REJECTED_INCOHERENT_BOOK"
    if reason.startswith("CROSSED_BOOK"):
        return "REJECTED_CROSSED_BOOK"
    if reason == "EMPTY_BOOK":
        return "REJECTED"
    if reason == "MALFORMED_BOOK":
        return "REJECTED_MALFORMED_BOOK"
    if reason == "INVALID_SIDE":
        return "REJECTED_INVALID_SIDE"
    return f"REJECTED_{reason.split(' ', 1)[0]}"

def walk_book_fill(raw_depth_levels, qty_to_fill, protection_price, side):
    if (
        isinstance(qty_to_fill, bool)
        or not isinstance(qty_to_fill, Integral)
        or qty_to_fill <= 0
        or side not in {"BUY", "SELL"}
    ):
        return {"filled_qty": 0, "remaining_qty": qty_to_fill, "avg_fill_price": None, "exhausted": True}
    try:
        protection_price = float(protection_price)
    except (TypeError, ValueError, OverflowError):
        return {"filled_qty": 0, "remaining_qty": qty_to_fill, "avg_fill_price": None, "exhausted": True}
    if not math.isfinite(protection_price) or protection_price <= 0.0:
        return {"filled_qty": 0, "remaining_qty": qty_to_fill, "avg_fill_price": None, "exhausted": True}
    levels = _clean_depth(raw_depth_levels, ascending=(side == "BUY"))
    if not levels:
        return {"filled_qty": 0, "remaining_qty": qty_to_fill, "avg_fill_price": None, "exhausted": True}
    remaining, notional, filled = int(qty_to_fill), 0.0, 0

    for price, qty in levels:
        if not float(qty).is_integer():
            return {
                "filled_qty": 0,
                "remaining_qty": int(qty_to_fill),
                "avg_fill_price": None,
                "exhausted": True,
            }
        if side == "SELL" and price < protection_price: break
        if side == "BUY"  and price > protection_price: break
        take = min(remaining, int(qty))
        notional  += take * price
        filled    += take
        remaining -= take
        if remaining <= 0: break

    # Brutal Simulation Rule: Flash Crash Penalty is obsolete.
    # What filled is what filled. What didn't is remaining.
    
    return {
        "filled_qty": filled,
        "remaining_qty": int(remaining),
        "avg_fill_price": (notional / filled) if filled > 0 else None,
        "exhausted": remaining > 0
    }

class PaperBroker(BrokerBase):
    """
    Simulated Institutional Execution Engine for Scalping.
    Uses get_db_connection() for WAL-mode concurrent reads with ticker_daemon.
    """
    name = "paper"
    def __init__(self, limit_buffer_pct: float = 0.0015):
        self.limit_buffer = limit_buffer_pct

    def place_order(
        self,
        trade_tag: str,
        ticker: str,
        entry: float,
        sl: float,
        target: float,
        direction: str,
        qty: int,
        *,
        decision_id: Optional[str] = None,
        product_type: str = "CO",
        increases_risk: bool = True,
        atr: float = 0.0,
        sl_trigger: float = 0.0,
        risk_amount: Optional[float] = None,
        in_memory_ltp: Optional[float] = None,
        in_memory_depth_buy: Optional[list] = None,
        in_memory_depth_sell: Optional[list] = None,
        max_hold_seconds: Optional[int] = None,
        expiry_regime: Optional[str] = None,
    ) -> str:
        from src.core.config import MASTER_DB, get_db_connection, PAPER_RISK_PROFILE
        from src.core.clock import utc_now_iso
        from src.core.friction import get_liquidation_vwap

        # Reject malformed orders before the side/protection/book path.  The
        # old ``direction == BUY else SELL`` fallback and SQLite's dynamic
        # typing allowed HOLD, negative, and fractional quantities into the
        # paper ledger.
        if not isinstance(direction, str) or direction.strip().upper() not in {"BUY", "SELL"}:
            return "REJECTED_INVALID_SIDE"
        direction = direction.strip().upper()
        if not isinstance(qty, Integral) or isinstance(qty, bool) or qty <= 0:
            return "REJECTED_INVALID_QUANTITY"
        qty = int(qty)
        try:
            entry_f = float(entry)
            sl_f = float(sl)
            target_f = float(target)
            atr_f = float(atr)
            trigger_f = float(sl_trigger)
        except (TypeError, ValueError, OverflowError) as exc:
            _ = exc
            return "REJECTED_INVALID_ORDER"
        if (
            not all(math.isfinite(value) for value in (entry_f, sl_f, target_f, atr_f, trigger_f))
            or entry_f <= 0.0
            or sl_f <= 0.0
            or target_f <= 0.0
            or atr_f < 0.0
            or trigger_f < 0.0
        ):
            return "REJECTED_INVALID_ORDER"
        entry, sl, target, atr, sl_trigger = entry_f, sl_f, target_f, atr_f, trigger_f
        product_type = str(product_type).upper()
        if product_type not in {"CO", "MIS"}:
            return "REJECTED_INVALID_PRODUCT"

        if risk_amount is not None:
            try:
                risk_amount = float(risk_amount)
            except (TypeError, ValueError, OverflowError) as exc:
                _ = exc
                return "REJECTED_INVALID_RISK_AMOUNT"
            if not math.isfinite(risk_amount) or risk_amount < 0.0:
                return "REJECTED_INVALID_RISK_AMOUNT"

        if max_hold_seconds is not None:
            if isinstance(max_hold_seconds, bool):
                return "REJECTED_INVALID_HOLD_POLICY"
            try:
                max_hold_seconds = int(max_hold_seconds)
            except (TypeError, ValueError, OverflowError) as exc:
                logger.warning(f"Invalid max_hold_seconds {max_hold_seconds}: {exc}")
                return "REJECTED_INVALID_HOLD_POLICY"
            if max_hold_seconds <= 0:
                return "REJECTED_INVALID_HOLD_POLICY"
        if expiry_regime is not None and not isinstance(expiry_regime, str):
            return "REJECTED_INVALID_HOLD_POLICY"

        from src.execution.paper_umpire import classify_instrument_ticker
        inst_type = classify_instrument_ticker(ticker)
        if inst_type == "OPT" and product_type == "CO":
            # Options are barred from Cover Orders by NSE/broker; auto-route to MIS
            product_type = "MIS"

        if product_type == "CO" and not TradingCalcy.validate_cover_order_stop(
            entry=entry,
            stop_loss=sl,
            direction=direction,
            qty=qty,
            product_type=product_type,
        ):
            print(f"🛑 [PaperBroker] REJECTED {ticker}: invalid CO stop range")
            return "REJECTED_INVALID_CO_STOP"

        # Simulate execution latency
        time.sleep(0.010)  # 10ms network + processing latency shift (\tau)

        if in_memory_ltp is not None and in_memory_depth_buy is not None and in_memory_depth_sell is not None:
            ltp = in_memory_ltp
            depth_buy = in_memory_depth_buy
            depth_sell = in_memory_depth_sell
        else:
            conn = get_ltp_db_connection()
            cursor = conn.cursor()
            cursor.execute("SELECT last_price, depth_buy, depth_sell FROM ltp_cache WHERE symbol=?", (ticker,))
            row = cursor.fetchone()
            conn.close()
            
            if not row:
                print(f"🛑 [PaperBroker] Entry {ticker} REJECTED_NO_QUOTE")
                return "REJECTED_NO_QUOTE"
                
            ltp, depth_buy_str, depth_sell_str = row
            import json
            depth_buy = json.loads(depth_buy_str) if depth_buy_str else []
            depth_sell = json.loads(depth_sell_str) if depth_sell_str else []
            
        side = direction
        valid_depth, depth_reason = _validate_depth(ltp, depth_buy, depth_sell, side, is_option=(inst_type == "OPT"))
        if not valid_depth:
            print(f"🛑 [PaperBroker] Entry {ticker} {depth_reason}.")
            return _depth_rejection_status(depth_reason)

        if (
            (direction == "BUY" and (sl_f >= entry_f or target_f <= entry_f))
            or (direction == "SELL" and (sl_f <= entry_f or target_f >= entry_f))
        ):
            return "REJECTED_INVALID_ORDER"

        book = depth_sell if side == "BUY" else depth_buy
        
        # Market Protection limit: 5%
        protection_price = entry * 1.05 if side == "BUY" else entry * 0.95
        
        fill_result = walk_book_fill(book, qty, protection_price, side)
        filled_qty = fill_result["filled_qty"]
        avg_vwap = fill_result["avg_fill_price"] or entry
        
        # --- FILL-OR-KILL (FOK) GATE ---
        if filled_qty < qty:
            print(f"🛑 [PaperBroker] REJECTED_INSUFFICIENT_LIQUIDITY for {ticker}. Requested {qty}, but book only has {filled_qty}.")
            return "REJECTED_INSUFFICIENT_LIQUIDITY"

            
        is_stranded = False
        # Exact volume-weighted average price across depth matches real book-walk execution
        # without introducing artificial tick quantization noise.
        slippage_entry = avg_vwap
                
        # --- ATOMIC LEDGER RESERVATION ---
        conn_ledger = get_db_connection(MASTER_DB)
        cursor_ledger = conn_ledger.cursor()
        
        try:
            conn_ledger.execute("BEGIN EXCLUSIVE;")
            
            # 1. Sum current open notional
            cursor_ledger.execute("SELECT SUM(quantity * entry_price) FROM paper_trades WHERE status='OPEN'")
            current_open_notional = cursor_ledger.fetchone()[0]
            if current_open_notional is None:
                current_open_notional = 0.0
                
            capital = float(PAPER_RISK_PROFILE["deployable_capital"])
            max_total_notional = capital * float(PAPER_RISK_PROFILE["max_total_exposure_pct"])
            max_single_notional = capital * float(PAPER_RISK_PROFILE["max_single_position_exposure_pct"])
            
            prospective_notional = filled_qty * slippage_entry
            
            if prospective_notional > max_single_notional:
                conn_ledger.rollback()
                print(f"🛑 [PaperBroker] REJECTED {ticker}: Single position notional (₹{prospective_notional:,.2f}) > Max (₹{max_single_notional:,.2f})")
                return "REJECTED_EXPOSURE"
                
            if current_open_notional + prospective_notional > max_total_notional:
                conn_ledger.rollback()
                print(f"🛑 [PaperBroker] REJECTED {ticker}: Total open notional (₹{current_open_notional+prospective_notional:,.2f}) > Max (₹{max_total_notional:,.2f})")
                return "REJECTED_EXPOSURE"
                
            # 2. Reservation / Insert
            utc_now = utc_now_iso()
            from src.core.clock import ist_trading_date
            t_date = ist_trading_date().isoformat()
            cols = {row[1] for row in cursor_ledger.execute("PRAGMA table_info(paper_trades)")}
            if "trading_date" in cols:
                if "risk_amount" in cols:
                    cursor_ledger.execute("""
                        INSERT INTO paper_trades (
                            trade_tag, trading_date, ticker, direction, entry_price, stop_loss, target, quantity,
                            entry_timestamp, stranded, product_type, atr, anchor_price, sl_trigger,
                            requested_qty, filled_qty, fill_status, risk_amount
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (trade_tag, t_date, ticker, direction, slippage_entry, sl, target, filled_qty, utc_now, 1 if is_stranded else 0, product_type, atr, entry, sl_trigger, qty, filled_qty, "FOK_FILLED", risk_amount))
                else:
                    cursor_ledger.execute("""
                        INSERT INTO paper_trades (
                            trade_tag, trading_date, ticker, direction, entry_price, stop_loss, target, quantity,
                            entry_timestamp, stranded, product_type, atr, anchor_price, sl_trigger,
                            requested_qty, filled_qty, fill_status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (trade_tag, t_date, ticker, direction, slippage_entry, sl, target, filled_qty, utc_now, 1 if is_stranded else 0, product_type, atr, entry, sl_trigger, qty, filled_qty, "FOK_FILLED"))
            else:
                if "risk_amount" in cols:
                    cursor_ledger.execute("""
                        INSERT INTO paper_trades (
                            trade_tag, ticker, direction, entry_price, stop_loss, target, quantity,
                            entry_timestamp, stranded, product_type, atr, anchor_price, sl_trigger,
                            requested_qty, filled_qty, fill_status, risk_amount
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (trade_tag, ticker, direction, slippage_entry, sl, target, filled_qty, utc_now, 1 if is_stranded else 0, product_type, atr, entry, sl_trigger, qty, filled_qty, "FOK_FILLED", risk_amount))
                else:
                    cursor_ledger.execute("""
                        INSERT INTO paper_trades (
                            trade_tag, ticker, direction, entry_price, stop_loss, target, quantity,
                            entry_timestamp, stranded, product_type, atr, anchor_price, sl_trigger,
                            requested_qty, filled_qty, fill_status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (trade_tag, ticker, direction, slippage_entry, sl, target, filled_qty, utc_now, 1 if is_stranded else 0, product_type, atr, entry, sl_trigger, qty, filled_qty, "FOK_FILLED"))
            
            # Regime metadata is execution provenance.  Keep it on the durable
            # trade row so the guardian does not reconstruct 0-DTE behaviour
            # from wall-clock time after a restart.
            if max_hold_seconds is not None or expiry_regime is not None:
                cursor_ledger.execute(
                    "UPDATE paper_trades SET max_hold_seconds=?, expiry_regime=? WHERE trade_tag=?",
                    (max_hold_seconds, expiry_regime, trade_tag),
                )
            conn_ledger.commit()
            
        except Exception as e:
            conn_ledger.rollback()
            print(f"⚠️ [PaperBroker] Database error during atomic reservation: {e}")
            return "REJECTED_ERROR"
        finally:
            conn_ledger.close()
            
        print(f"⏳ [PaperBroker] Market Order Placed -> Tag: {trade_tag} | {product_type} | Ticker: {ticker} | Qty: {filled_qty} | Base: ₹{entry} | Filled: ₹{slippage_entry}")
        return "CONFIRMED"

    def modify_sl(self, trade_tag: str, new_sl: float, old_sl: float) -> str:
        conn = get_db_connection(MASTER_DB)
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE paper_trades "
            "SET stop_loss = ?, modify_count = COALESCE(modify_count, 0) + 1 "
            "WHERE trade_tag = ? AND stop_loss = ?",
            (new_sl, trade_tag, old_sl),
        )
        rowcount = cursor.rowcount
        conn.commit()
        conn.close()
        
        if rowcount == 0:
            print(f"⚠️ [PaperBroker] modify_sl RACE DETECTED for {trade_tag}. Expected SL {old_sl} but it was modified. Aborting update.")
            return "REJECTED"
            
        print(f"🛡️ [PaperBroker] Stop Loss modified for {trade_tag} -> New SL: ₹{new_sl}")
        return "CONFIRMED"


    def reconcile_state(self) -> None:
        pass  # In paper, local DB is the venue

    def cancel_order(self, trade_tag: str) -> bool:
        print(f"🛑 [PaperBroker] Cancelled {trade_tag}")
        return True

    def get_ltp(self, ticker: str) -> float:
        conn = get_ltp_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT last_price FROM ltp_cache WHERE symbol=?", (ticker,))
        row = cursor.fetchone()
        conn.close()
        return row[0] if row else 0.0

        
    def close_position(
        self, 
        trade_tag: str,
        in_memory_ltp: Optional[float] = None,
        in_memory_depth_buy: Optional[list] = None,
        in_memory_depth_sell: Optional[list] = None,
        *,
        exit_reason: Optional[str] = None,
        quantity: Optional[int] = None,
    ) -> int:
        # Resolve the ledger path at call time.  Tests and recovery tools can
        # inject a ledger path after this module has already been imported.
        from src.core.config import MASTER_DB as active_master_db
        conn = get_db_connection(active_master_db)
        cursor = conn.cursor()
        # Serialize the read/price discovery/update sequence so concurrent exits
        # cannot both act on the same open quantity.
        conn.execute("BEGIN IMMEDIATE;")
        
        # 1. Get trade details
        cursor.execute(
            "SELECT ticker, direction, entry_price, quantity, status, filled_qty, trade_tag "
            "FROM paper_trades WHERE trade_tag=?",
            (trade_tag,),
        )
        trade = cursor.fetchone()
        if not trade:
            cursor.execute(
                "SELECT ticker, direction, entry_price, quantity, status, filled_qty, trade_tag "
                "FROM paper_trades WHERE ticker=? AND status='OPEN' ORDER BY rowid DESC LIMIT 1",
                (trade_tag,),
            )
            trade = cursor.fetchone()
        if not trade:
            conn.rollback()
            conn.close()
            return 0

        ticker, direction, entry, qty, status, original_qty, trade_tag = trade
        if status != "OPEN":
            conn.rollback()
            conn.close()
            return 0
        if (
            not isinstance(direction, str)
            or direction.upper() not in {"BUY", "SELL"}
            or isinstance(qty, bool)
            or not isinstance(qty, Integral)
            or qty <= 0
        ):
            print(f"🛑 [PaperBroker] Exit {ticker} INVALID_LEDGER_QUANTITY. Preserving OPEN.")
            conn.rollback()
            conn.close()
            return int(qty) if isinstance(qty, Integral) and not isinstance(qty, bool) and qty > 0 else 0
        direction = direction.upper()
        if quantity is None:
            exit_qty = int(qty)
        elif (
            isinstance(quantity, bool)
            or not isinstance(quantity, Integral)
            or quantity <= 0
            or quantity > qty
        ):
            print(f"🛑 [PaperBroker] Exit {ticker} INVALID_EXIT_QUANTITY. Preserving OPEN.")
            conn.rollback()
            conn.close()
            return int(qty)
        else:
            exit_qty = int(quantity)
        if (
            isinstance(original_qty, bool)
            or not isinstance(original_qty, Integral)
            or original_qty < qty
            or original_qty <= 0
        ):
            original_qty = qty
        normalized_entry = _positive_finite_price(entry)
        if normalized_entry is None:
            print(f"🛑 [PaperBroker] Exit {ticker} INVALID_ENTRY_PRICE. Preserving OPEN.")
            conn.rollback()
            conn.close()
            return int(qty)
        entry = normalized_entry
        
        # Simulate execution latency
        time.sleep(0.010)  # 10ms shift
        
        if in_memory_ltp is not None and in_memory_depth_buy is not None and in_memory_depth_sell is not None:
            ltp = in_memory_ltp
            depth_buy = in_memory_depth_buy
            depth_sell = in_memory_depth_sell
        else:
            # 2. Get LTP and Depth
            ltp_conn = get_ltp_db_connection()
            ltp_cursor = ltp_conn.cursor()
            cache_timestamp = None
            try:
                ltp_cursor.execute(
                    "SELECT last_price, depth_buy, depth_sell, last_update FROM ltp_cache WHERE symbol=?",
                    (ticker,),
                )
                row = ltp_cursor.fetchone()
            except sqlite3.OperationalError:
                # Legacy test/recovery caches may predate last_update. The
                # production schema always has it; preserve compatibility for
                # those isolated stores without weakening the live cache path.
                ltp_cursor.execute("SELECT last_price, depth_buy, depth_sell FROM ltp_cache WHERE symbol=?", (ticker,))
                row = ltp_cursor.fetchone()
            ltp_conn.close()
            
            if not row:
                conn.rollback()
                conn.close()
                return qty
                
            if len(row) >= 4:
                ltp, depth_buy_str, depth_sell_str, cache_timestamp = row[:4]
            else:
                ltp, depth_buy_str, depth_sell_str = row
            if cache_timestamp:
                try:
                    from src.core.clock import age_seconds
                    cache_text = str(cache_timestamp).strip()
                    if cache_text and cache_text[-1] not in ("Z", "z") and "+" not in cache_text:
                        # SQLite CURRENT_TIMESTAMP and legacy cache rows are
                        # UTC by contract, unlike legacy ledger timestamps.
                        cache_text = f"{cache_text}Z"
                    quote_age = age_seconds(cache_text)
                    if quote_age > 15.0 or quote_age < -5.0:
                        conn.rollback()
                        conn.close()
                        print(f"🛑 [PaperBroker] Exit {ticker} STALE_QUOTE (age={quote_age:.1f}s). Preserving OPEN.")
                        return qty
                except (TypeError, ValueError, OverflowError, OSError):
                    conn.rollback()
                    conn.close()
                    print(f"🛑 [PaperBroker] Exit {ticker} INVALID_QUOTE_TIMESTAMP. Preserving OPEN.")
                    return qty
            import json
            try:
                depth_buy = json.loads(depth_buy_str) if depth_buy_str else []
                depth_sell = json.loads(depth_sell_str) if depth_sell_str else []
            except (TypeError, ValueError, json.JSONDecodeError) as error:
                conn.rollback()
                conn.close()
                print(f"🛑 [PaperBroker] Exit {ticker} MALFORMED_BOOK ({error}). Preserving OPEN.")
                return qty

        ltp = _positive_finite_price(ltp)
        if ltp is None:
            print(f"🛑 [PaperBroker] Exit {ticker} INVALID_LTP. Preserving OPEN.")
            conn.rollback()
            conn.close()
            return qty
        
        side = "SELL" if direction == "BUY" else "BUY"
        from src.execution.paper_umpire import classify_instrument_ticker
        is_opt = (classify_instrument_ticker(ticker) == "OPT")
        valid_depth, depth_reason = _validate_depth(ltp, depth_buy, depth_sell, side, is_option=is_opt)
        if not valid_depth:
            if depth_reason != "EMPTY_BOOK":
                print(f"🛑 [PaperBroker] Exit {ticker} {depth_reason}. Preserving OPEN.")
                conn.rollback()
                conn.close()
                return qty
            # STRANDED / CIRCUIT BREAKER - 0 Fill.
            cursor.execute("UPDATE paper_trades SET stranded=1 WHERE trade_tag=?", (trade_tag,))
            conn.commit()
            conn.close()
            print(f"🛑 [PaperBroker] Exit completely stranded. Zero fill for {ticker}.")
            return qty

        book = depth_buy if side == "SELL" else depth_sell
        
        # Protection price: 5% limit
        protection_price = ltp * 1.05 if side == "BUY" else ltp * 0.95
        
        fill_result = walk_book_fill(book, exit_qty, protection_price, side)
        filled_qty = fill_result["filled_qty"]
        avg_vwap = fill_result["avg_fill_price"] or 0.0
            
        if filled_qty == 0:
            cursor.execute("UPDATE paper_trades SET stranded=1 WHERE trade_tag=?", (trade_tag,))
            conn.commit()
            conn.close()
            print(f"🛑 [PaperBroker] Exit completely stranded. Zero fill for {ticker}.")
            return qty
        else:
            is_stranded = False
            remaining_qty = qty - filled_qty
            # Exact volume-weighted average price across depth matches real book-walk execution
            # without introducing artificial tick quantization noise.
            slippage_exit = _positive_finite_price(avg_vwap)
            if slippage_exit is None:
                print(f"🛑 [PaperBroker] Exit {ticker} INVALID_EXIT_PRICE. Preserving OPEN.")
                conn.rollback()
                conn.close()
                return qty

        # 4. Calculate PNL & Friction
        from src.core.friction import friction_buy, friction_sell
        from src.execution.paper_umpire import classify_instrument_ticker
        inst_type = classify_instrument_ticker(ticker)
        # Entry fees were paid once for the original filled order.  Allocate
        # that fixed cost over exit slices; recalculating it on every partial
        # exit incorrectly re-applies per-order brokerage caps.
        entry_fee_total = (
            friction_buy(entry, int(original_qty), instrument_type=inst_type)
            if direction == "BUY"
            else friction_sell(entry, int(original_qty), instrument_type=inst_type)
        )
        cost_in = entry_fee_total * (filled_qty / int(original_qty))
        cost_out = (
            friction_sell(slippage_exit, filled_qty, instrument_type=inst_type)
            if direction == "BUY"
            else friction_buy(slippage_exit, filled_qty, instrument_type=inst_type)
        )
        
        gross = (slippage_exit - entry) * filled_qty if direction == "BUY" else (entry - slippage_exit) * filled_qty
        net_pnl = gross - (cost_in + cost_out)
        pnl_pct = (net_pnl / (entry * filled_qty)) * 100
        from src.core.clock import utc_now_iso
        exit_ts = utc_now_iso()
        
        # 5. Update Database unconditionally for the filled slice
        is_t1_exit = "T1" in str(exit_reason or "").upper()
        t1_increment = filled_qty if is_t1_exit else 0
        if remaining_qty > 0:
            cursor.execute("""
                UPDATE paper_trades 
                SET quantity=?, pnl_rupees=IFNULL(pnl_rupees, 0) + ?, stranded=1,
                    t1_exit_qty=COALESCE(t1_exit_qty, 0) + ?,
                    exit_reason=COALESCE(?, exit_reason)
                WHERE trade_tag=?
            """, (remaining_qty, net_pnl, t1_increment, exit_reason, trade_tag))
            conn.commit()
            conn.close()
            print(f"⚠️ [PaperBroker] Partial Exit -> ID: {trade_tag} | Ticker: {ticker} | Exited: {filled_qty} | Remaining: {remaining_qty} | Slice Net PNL: ₹{net_pnl:.2f}")
            return remaining_qty
        else:
            cursor.execute("""
                UPDATE paper_trades 
                SET status='CLOSED', exit_timestamp=?, exit_price=?, pnl_rupees=IFNULL(pnl_rupees, 0) + ?, pnl_pct=?, stranded=?,
                    t1_exit_qty=COALESCE(t1_exit_qty, 0) + ?,
                    exit_reason=COALESCE(?, exit_reason)
                WHERE trade_tag=?
            """, (exit_ts, slippage_exit, net_pnl, pnl_pct, 1 if is_stranded else 0, t1_increment, exit_reason, trade_tag))
            
            conn.commit()
            conn.close()
            print(f"🛑 [PaperBroker] Position Closed -> ID: {trade_tag} | Ticker: {ticker} | Base Exit: ₹{ltp} | Filled: ₹{slippage_exit} | Net PNL: ₹{net_pnl:.2f}")
            return 0

    def close_position_with_context(
        self,
        trade_tag: str,
        *,
        ltp: Optional[float] = None,
        depth_buy: Optional[list] = None,
        depth_sell: Optional[list] = None,
        exit_reason: Optional[str] = None,
        quantity: Optional[int] = None,
    ) -> int:
        """Close against the exact snapshot that caused the paper exit."""
        return self.close_position(
            trade_tag,
            in_memory_ltp=ltp,
            in_memory_depth_buy=depth_buy,
            in_memory_depth_sell=depth_sell,
            exit_reason=exit_reason,
            quantity=quantity,
        )



    def mark_stranded_eod(self, trade_tag: str, ltp: float) -> bool:
        normalized_ltp = _positive_finite_price(ltp)
        if normalized_ltp is None:
            print(f"🛑 [PaperBroker] Refusing STRANDED_EOD for {trade_tag}: invalid mark price {ltp!r}")
            return False
        ltp = normalized_ltp

        conn = get_db_connection(MASTER_DB)
        cursor = conn.cursor()
        cursor.execute(
            "SELECT ticker, direction, entry_price, quantity, status, filled_qty "
            "FROM paper_trades WHERE trade_tag=?",
            (trade_tag,),
        )
        trade = cursor.fetchone()
        if not trade:
            conn.close()
            return False

        ticker, direction, entry, qty, status, original_qty = trade
        if status != "OPEN":
            conn.close()
            return False
        if (
            not isinstance(direction, str)
            or direction.upper() not in {"BUY", "SELL"}
            or isinstance(qty, bool)
            or not isinstance(qty, Integral)
            or qty <= 0
        ):
            conn.close()
            return False
        direction = direction.upper()
        normalized_entry = _positive_finite_price(entry)
        if normalized_entry is None:
            conn.close()
            return False
        entry = normalized_entry
        if (
            isinstance(original_qty, bool)
            or not isinstance(original_qty, Integral)
            or original_qty < qty
            or original_qty <= 0
        ):
            original_qty = qty

        gross = (ltp - entry) * qty if direction == "BUY" else (entry - ltp) * qty
        from src.core.friction import friction_buy, friction_sell
        from src.execution.paper_umpire import classify_instrument_ticker
        inst_type = classify_instrument_ticker(ticker)
        entry_fee_total = (
            friction_buy(entry, int(original_qty), instrument_type=inst_type)
            if direction == "BUY"
            else friction_sell(entry, int(original_qty), instrument_type=inst_type)
        )
        entry_fee_slice = entry_fee_total * (qty / int(original_qty))
        exit_fee = (
            friction_sell(ltp, qty, instrument_type=inst_type)
            if direction == "BUY"
            else friction_buy(ltp, qty, instrument_type=inst_type)
        )
        net_pnl = gross - entry_fee_slice - exit_fee
        from src.core.clock import utc_now_iso
        exit_ts = utc_now_iso()

        cursor.execute("""
            UPDATE paper_trades 
            SET status='STRANDED_EOD', exit_timestamp=?, exit_price=?, pnl_rupees=IFNULL(pnl_rupees, 0) + ?, stranded=1,
                exit_reason='STRANDED_EOD'
            WHERE trade_tag=? AND status='OPEN'
        """, (exit_ts, ltp, net_pnl, trade_tag))

        if cursor.rowcount != 1:
            conn.rollback()
            conn.close()
            print(f"⚠️ [PaperBroker] STRANDED_EOD race detected for {trade_tag}; preserving confirmed state.")
            return False

        conn.commit()
        conn.close()
        print(f"💀 [PaperBroker] Forced STRANDED_EOD -> ID: {trade_tag} | Ticker: {ticker} | MTM Price: ₹{ltp} | MTM PNL: ₹{net_pnl:.2f}")
        return True

    def get_daily_pnl(self, target_date: Optional[str] = None) -> float:
        """Returns the net realized PNL for the current or specified trading day from the paper ledger."""
        from src.core.clock import ist_trading_date, trading_day_utc_bounds
        conn = get_db_connection(MASTER_DB)
        cursor = conn.cursor()

        date_str = target_date or ist_trading_date().isoformat()
        if target_date is None:
            start_utc, end_utc = trading_day_utc_bounds()
        else:
            try:
                requested_day = datetime.datetime.strptime(str(date_str), "%Y-%m-%d")
                requested_day = IST.localize(requested_day)
            except (TypeError, ValueError, OverflowError):
                conn.close()
                return 0.0
            start_utc, end_utc = trading_day_utc_bounds(requested_day)

        cursor.execute("""
            SELECT SUM(pnl_rupees)
            FROM paper_trades
            WHERE status IN ('CLOSED', 'STRANDED_EOD')
              AND (
                  trading_date = ?
                  OR (exit_timestamp >= ? AND exit_timestamp < ?)
              )
        """, (date_str, start_utc, end_utc))

        row = cursor.fetchone()
        conn.close()

        if row and row[0] is not None:
            return float(row[0])
        return 0.0

    def get_trades_for_date(self, target_date: Optional[str] = None) -> list[dict]:
        """Returns all trades for a given trading date (default: today)."""
        from src.core.clock import ist_trading_date
        date_str = target_date or ist_trading_date().isoformat()
        conn = get_db_connection(MASTER_DB)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("""
            SELECT * FROM paper_trades
            WHERE trading_date = ?
            ORDER BY trade_id ASC
        """, (date_str,))
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        return rows

    def get_open_positions(self) -> list[dict]:
        """Returns a list of open positions from the ledger. Matches live broker schema."""
        conn = get_db_connection(MASTER_DB)
        cursor = conn.cursor()
        cursor.execute("""
            SELECT trade_tag, ticker, direction, entry_price, stop_loss, target, quantity, entry_timestamp, atr, risk_amount, max_hold_seconds, expiry_regime, requested_qty, t1_exit_qty
            FROM paper_trades 
            WHERE status = 'OPEN'
        """)
        rows = cursor.fetchall()
        conn.close()
        
        positions = []
        for row in rows:
            positions.append({
                "trade_id": row[0],  # using trade_tag as the trade_id field for compatibility
                "symbol": row[1],
                "direction": row[2],
                "entry_price": row[3],
                "sl": row[4],
                "target": row[5],
                "quantity": row[6],
                "entry_timestamp": row[7],
                "atr": row[8],
                "risk_amount": row[9],
                "max_hold_seconds": row[10],
                "expiry_regime": row[11],
                "requested_qty": row[12],
                "t1_exit_qty": row[13] or 0,
            })
        return positions

    def place_catastrophe_sl(self, ticker: str, direction: str, qty: int, trigger_price: float, trade_id: str) -> str:
        # Paper trading doesn't strictly need a second exchange-level SL since the umpire simulates it.
        return f"CAT_{trade_id}"

    def modify_catastrophe_sl(self, catastrophe_id: str, new_trigger_price: float) -> bool:
        return True

    def exit_via_catastrophe_sl(self, trade_id: str, catastrophe_id: str) -> bool:
        return self.close_position(trade_id)
