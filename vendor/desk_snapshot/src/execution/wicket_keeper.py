import os
import sys
import time
import logging
import math
from pathlib import Path
from datetime import datetime
from typing import Callable
import threading
import pytz
import random
import sqlite3

__risk_class__ = "R5"

# Ensure src is in python path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from src.broker.kite_adapter import KiteDataAdapter
from src.broker.factory import BrokerFactory
from src.execution.paper_umpire import classify_instrument_ticker
from src.math.trading_calcy import TradingCalcy
from src.core.config import (
    OPTIONS_MAX_HOLD_SECONDS,
    OPTIONS_MIS_FORCE_EXIT_TIME,
    OPTIONS_MAX_RISK_PER_TRADE,
    MASTER_DB,
    LTP_CACHE_DB,
    configure_database_paths,
    get_db_connection,
    F_STAT_NIFTY,
    F_STAT_BANKNIFTY,
    SCALP_HARD_STOP_PTS_NORMAL,
    SCALP_HARD_STOP_PTS_0DTE,
    SCALP_TARGET_PTS_NORMAL,
    SCALP_FAST_STALL_SECONDS,
    SCALP_MACRO_HOLD_CAP_SECONDS,
    SCALP_MIN_MFE_FOR_TRAIL_ARM_PTS,
    SCALP_TIER1_MFE_PTS,
    SCALP_TIER1_MFE_PTS_BN,
    SCALP_TIER1_LOCK_PTS_BN,
)
from src.core.logging_setup import configure_logging

configure_logging()
logger = logging.getLogger("Wicket-Keeper")

# Module-level constant — avoid recreating timezone object on every tick
IST = pytz.timezone('Asia/Kolkata')
BOOK_FRESHNESS_LIMIT_SECONDS = 5.0


class APIRateLimiter:
    """Token bucket to prevent exceeding SEBI/Zerodha 10 req/sec limit."""
    def __init__(self, calls_per_sec: float = 5.0):
        self.interval = 1.0 / calls_per_sec
        self.last_call = 0.0
        
    def wait(self):
        now = time.perf_counter()
        elapsed = now - self.last_call
        if elapsed < self.interval:
            time.sleep(self.interval - elapsed)
        self.last_call = time.perf_counter()


class WicketKeeper:
    def __init__(
        self,
        db_path: str | Path | None = None,
        cache_path: str | Path | None = None,
        pub_port: int | str | None = None,
        sub_port: int | str | None = None,
        *,
        pid_path: str | Path | None = None,
        log_path: str | Path | None = None,
        adapter=None,
        broker=None,
        clock: Callable[[], datetime] | None = None,
        exit_callback: Callable[[str, float, float, float], None] | None = None,
    ):
        from src.database.schema import assert_schema_ready, setup_database

        self.db_path = Path(db_path) if db_path is not None else Path(MASTER_DB)
        self.cache_path = Path(cache_path) if cache_path is not None else Path(LTP_CACHE_DB)
        self.pub_port = pub_port
        self.sub_port = sub_port
        self.log_path = Path(log_path) if log_path is not None else None
        if db_path is not None or cache_path is not None:
            configure_database_paths(db_path=db_path, cache_path=cache_path)

        # Schema readiness is a startup precondition, before a broker ledger poll can
        # occur.  ``force`` is scoped to the injected paths and remains idempotent.
        setup_database(force=True, db_path=self.db_path, cache_path=self.cache_path)
        assert_schema_ready(db_path=self.db_path, cache_path=self.cache_path)

        self.adapter = adapter if adapter is not None else KiteDataAdapter()
        self.broker = broker if broker is not None else BrokerFactory.get_broker()
        self.poll_interval = 1 # seconds
        self.rate_limiter = APIRateLimiter(calls_per_sec=5.0)
        self._clock_injected = clock is not None
        self._clock = clock or (lambda: datetime.now(IST))
        self.exit_callback = exit_callback
        self._stop_event = threading.Event()
        self._closed = False
        self._chase_log_times = {}
        self._feed_stall_log_times = {}
        self._software_sl = {}
        self._kobp_trackers = {}
        self._ratchet_engines = {}
        self._peak_mfe = {}
        self._reload_guards = {}
        self._toxic_flow_guards = {}
        self._runner_floors = {}
        self._bid_collapse_ticks = {}
        self._hjb_engines = {}
        
        root_dir = Path(__file__).resolve().parent.parent.parent
        self.pid_file = (
            Path(pid_path)
            if pid_path is not None
            else root_dir / "runtime" / "wicket_keeper.pid"
        )
        self.pid_file.parent.mkdir(parents=True, exist_ok=True)
        self._check_singleton()

    def _check_singleton(self):
        if not os.environ.get("PYTEST_CURRENT_TEST"):
            if os.path.exists(self.pid_file):
                with open(self.pid_file, "r") as f:
                    try:
                        old_pid = int(f.read().strip())
                        os.kill(old_pid, 0)
                        logger.critical(f"🚨 Wicket-Keeper is already running (PID {old_pid}). Aborting duplicate launch.")
                        sys.exit(1)
                    except (ValueError, OSError):
                        old_pid = None  # Process is dead or invalid pid file
        
        with open(self.pid_file, "w") as f:
            f.write(str(os.getpid()))

    def run(self):
        logger.info("🏏 Wicket-Keeper Booted. Guarding Portfolio with Break-Even & Trailing Locks...")
        
        tick_counter = 0
        try:
            while not self._stop_event.is_set():
                try:
                    # 0. Periodic State Reconciliation
                    if tick_counter % 30 == 0:
                        self.broker.reconcile_state()

                    self.guard_portfolio()
                except Exception as e:
                    logger.error(f"Error in Wicket-Keeper loop: {e}")

                tick_counter += 1
                self._stop_event.wait(self.poll_interval)
        finally:
            self.close()

    def close(self) -> None:
        """Stop polling and release the injected pid path."""
        if self._closed:
            return
        self._stop_event.set()
        try:
            if self.pid_file.exists():
                contents = self.pid_file.read_text().strip()
                if contents == str(os.getpid()):
                    self.pid_file.unlink()
        finally:
            self._closed = True

    stop = close

    def _close_position(
        self,
        trade_id: str,
        market_data: dict | None,
        exit_reason: str,
        *,
        quantity: int | None = None,
    ) -> int:
        """Carry the triggering snapshot into paper fills without coupling live exits."""
        close_with_context = getattr(self.broker, "close_position_with_context", None)
        if close_with_context is None or market_data is None:
            return self.broker.close_position(trade_id, quantity=quantity, exit_reason=exit_reason)
        return close_with_context(
            trade_id,
            ltp=market_data["ltp"],
            depth_buy=market_data["depth_buy"],
            depth_sell=market_data["depth_sell"],
            exit_reason=exit_reason,
            quantity=quantity,
        )

    @staticmethod
    def _t1_quantity(trade: dict, lot_size: int) -> int:
        """Return the one-time T1 tranche, quantized to whole NSE lots.

        A one-lot position cannot be scaled out.  For larger positions the
        tranche is half the original lot count, rounded down, so the runner is
        always at least one whole lot and no fractional exchange quantity can
        be emitted.
        """
        if isinstance(lot_size, bool) or not isinstance(lot_size, int) or lot_size <= 0:
            return 0
        raw = trade.get("requested_qty", trade.get("quantity"))
        try:
            original = int(raw)
        except (TypeError, ValueError, OverflowError) as exc:
            logger.debug("Failed parsing quantity %r for T1 sizing: %s", raw, exc)
            return 0
        if original <= 0 or original % lot_size != 0:
            return 0
        lots = original // lot_size
        if lots < 2:
            return 0
        return (lots // 2) * lot_size

    def get_software_sl(self, trade_id: str) -> float | None:
        """Return the current software trailing stop for an open trade."""
        return self._software_sl.get(trade_id)

    def _log_feed_stall(self, symbol: str, age_seconds: float | None) -> None:
        """Rate-limit an explicit warning when cached position data is stale."""
        now = self._clock()
        now_epoch = now.timestamp() if isinstance(now, datetime) else float(now)
        last_log = self._feed_stall_log_times.get(symbol, 0.0)
        if now_epoch - last_log < 60.0:
            return
        age_text = f"{age_seconds:.1f}s" if age_seconds is not None else "unknown"
        logger.warning(
            "[FEED_STALL_WARNING] %s cache age=%s; book-driven management is frozen",
            symbol,
            age_text,
        )
        self._feed_stall_log_times[symbol] = now_epoch

    def _is_trader_unresponsive(self) -> bool:
        """Checks if Master Trader heartbeat file exists and has gone stale (> 15.0s)."""
        try:
            hp = Path(__file__).resolve().parents[3] / "data" / "trader_health.json"
            if not hp.exists():
                return False  # In test or offline mode without active health file, assume pilot is active
            stat = hp.stat()
            now = self._clock()
            now_epoch = now.timestamp() if isinstance(now, datetime) else float(now)
            return (now_epoch - stat.st_mtime) > 15.0
        except Exception:
            return False

    def guard_portfolio(self):
        # 1. Fetch Open Trades from Broker (Abstracted)
        open_trades = self.broker.get_open_positions()
        
        if not open_trades:
            self._software_sl.clear()
            self._kobp_trackers.clear()
            self._ratchet_engines.clear()
            self._peak_mfe.clear()
            self._reload_guards.clear()
            self._toxic_flow_guards.clear()
            self._runner_floors.clear()
            self._bid_collapse_ticks.clear()
            self._hjb_engines.clear()
            return
            
        symbols = list(set([t["symbol"] for t in open_trades]))
        
        from src.core.config import get_ltp_db_connection
        conn = get_ltp_db_connection(cache_path=self.cache_path)
        cursor = conn.cursor()
        placeholders = ','.join('?' * len(symbols))
        has_age_col = False
        try:
            cursor.execute(
                f"SELECT symbol, last_price, depth_buy, depth_sell, "
                f"last_update "
                f"FROM ltp_cache WHERE symbol IN ({placeholders})",
                symbols,
            )
            rows = cursor.fetchall()
            has_age_col = True
        except sqlite3.OperationalError:
            cursor.execute(f"SELECT symbol, last_price, depth_buy, depth_sell FROM ltp_cache WHERE symbol IN ({placeholders})", symbols)
            rows = cursor.fetchall()
        conn.close()
        
        market_data = {}
        import json

        from src.core.clock import age_seconds, UTC
        clock_value = self._clock()
        if isinstance(clock_value, datetime):
            reference_time = clock_value
        else:
            reference_time = datetime.fromtimestamp(float(clock_value), UTC)

        for r in rows:
            sym, ltp, dbuy, dsell = r[:4]
            age_sec = 0.0
            if has_age_col and len(r) > 4 and r[4]:
                try:
                    ts_raw = str(r[4]).strip()
                    if ts_raw and not ts_raw.endswith("Z") and not ts_raw.endswith("z") and "+" not in ts_raw:
                        ts_raw = f"{ts_raw}Z"
                    age_sec = age_seconds(ts_raw, reference=reference_time)
                except (TypeError, ValueError, OverflowError, OSError):
                    logger.warning("⚠️ Invalid quote timestamp in ltp_cache for %s", sym)
                    continue
            if age_sec is not None and age_sec < -5.0 and self._clock_injected:
                # Deterministic replay clocks may intentionally predate the
                # host clock used to stamp a synthetic SQLite row.  Treat that
                # row as current only inside an injected-clock simulation; the
                # live wall-clock path remains fail-closed on future quotes.
                age_sec = 0.0
            if age_sec is not None and (age_sec > 15.0 or age_sec < -5.0):
                logger.warning(f"⚠️ Stale quote in ltp_cache for {sym}: age={age_sec:.1f}s. Skipping portfolio guard.")
                if age_sec > BOOK_FRESHNESS_LIMIT_SECONDS:
                    self._log_feed_stall(sym, age_sec)
                continue
            book_is_fresh = (
                age_sec is not None
                and 0.0 <= age_sec <= BOOK_FRESHNESS_LIMIT_SECONDS
            )
            if not book_is_fresh:
                self._log_feed_stall(sym, age_sec)
            try:
                ltp = float(ltp)
            except (TypeError, ValueError, OverflowError) as exc:
                logger.debug("Suppressed %s in fallback: %s", type(exc).__name__, exc)
                continue
            if not math.isfinite(ltp) or ltp <= 0:
                continue
            depth_buy = json.loads(dbuy) if dbuy else []
            depth_sell = json.loads(dsell) if dsell else []
            if not book_is_fresh:
                depth_buy = []
                depth_sell = []
            
            # --- Update KOBP Tracker globally for this symbol ---
            if book_is_fresh:
                if sym not in self._kobp_trackers:
                    from src.math.kobp_tracker import KineticOrderBookPressure
                    tick_size = TradingCalcy.get_tick_size(ltp, instrument_type="OPT")
                    self._kobp_trackers[sym] = KineticOrderBookPressure(tick_size=tick_size)

                kobp_res = self._kobp_trackers[sym].update(depth_buy, depth_sell, ltp)
            else:
                kobp_res = {"ema_kobp": 0.0, "momentum": 0.0}
            
            market_data[sym] = {
                "ltp": ltp,
                "depth_buy": depth_buy,
                "depth_sell": depth_sell,
                "ema_kobp": kobp_res["ema_kobp"],
                "momentum": kobp_res.get("momentum", 0.0),
                "book_is_fresh": book_is_fresh,
            }

        # Hoist clock outside the per-trade loop — time doesn't change between 3 trades
        now_ist = self._clock()
        current_time = now_ist.strftime("%H:%M")
        now_ts = now_ist.timestamp() if isinstance(now_ist, datetime) else float(now_ist)

        from src.execution.paper_umpire import classify_instrument_ticker, get_lot_size

        for trade in open_trades:
            tid = trade["trade_id"]
            sym = trade["symbol"]
            direction = trade["direction"]
            entry = trade["entry_price"]
            current_sl = trade["sl"]
            target = trade["target"]
            qty = trade["quantity"]
            atr = trade.get("atr")
            if atr is None:
                atr = 0.0
            
            # In 100% Pure CE/PE Options Architecture, all positions are options (MIS product).
            # Force exit deadline is strictly OPTIONS_MIS_FORCE_EXIT_TIME (15:20) before Zerodha's 15:26 auto-squareoff.
            is_option_position = True
            deadline = OPTIONS_MIS_FORCE_EXIT_TIME
            
            is_exit = False
            exit_reason = ""
            
            disable_mis_exit = os.environ.get("DISABLE_MIS_FORCE_EXIT", "0").lower() in ("1", "true", "yes")
            if not disable_mis_exit and current_time >= deadline:
                is_exit, exit_reason = True, f"⏱️ OPTIONS MIS FORCE EXIT (Deadline: {deadline})"

            if is_exit:
                # Delegate entirely to the Broker Abstract Layer
                logger.info(f"{exit_reason} Triggered | {sym} {direction}")
                
                remaining_qty = qty
                for attempt in range(3):
                    # Rate Limit Throttle: Max 5 req/sec
                    self.rate_limiter.wait()
                    try:
                        remaining_qty = self._close_position(tid, market_data.get(sym), exit_reason)
                        if remaining_qty == 0:
                            if tid in self._software_sl:
                                del self._software_sl[tid]
                            if tid in self._reload_guards:
                                del self._reload_guards[tid]
                            if tid in self._runner_floors:
                                del self._runner_floors[tid]
                            self._bid_collapse_ticks.pop(tid, None)
                            if callable(getattr(self, "exit_callback", None)):
                                try:
                                    entry_time = trade.get("entry_time")
                                    now_dt = self._clock()
                                    duration_s = max(1.0, (now_dt - entry_time).total_seconds()) if isinstance(entry_time, datetime) else 10.0
                                    exit_p = market_data[sym]["ltp"] if (market_data and sym in market_data) else entry
                                    pnl_pts = (exit_p - entry) if direction == "BUY" else (entry - exit_p)
                                    self.exit_callback(sym, float(pnl_pts), float(duration_s), float(now_dt.timestamp()))
                                except Exception as cb_err:
                                    logger.exception("exit_callback failed after confirmed closure for %s: %s", sym, cb_err)
                            break
                    except Exception as e:
                        logger.warning(f"⚠️ [WicketKeeper] Exit failed on attempt {attempt+1}: {e}")
                    
                if isinstance(remaining_qty, (int, float)) and remaining_qty > 0:
                    now = self._clock().timestamp()
                    last_log = self._chase_log_times.get(sym, 0)
                    if now - last_log >= 60:
                        logger.warning(f"⚠️ Partial exit/stranded for {sym}. {remaining_qty} contract units remaining. Will retry (CHASE).")
                        self._chase_log_times[sym] = now
                        
                continue # Skip trailing logic since we attempted an exit
                
            # --- START OF PRICE-DEPENDENT LOGIC ---
            
            # 2. Fetch LTP and Book Depth
            if sym not in market_data:
                continue # Missing data
                
            mdata = market_data[sym]
            ltp = mdata["ltp"]
            book_is_fresh = mdata.get("book_is_fresh", True)
            
            if ltp <= 0.0:
                continue # Skip trailing/SL logic if we have stale/missing prices (Fail Closed)

            # Manual Exit Mode: Desk executes signals/entries, but automated trailing stops,
            # ratchets, T1 exits, and profit taking are disabled. Position lifecycle exit is
            # under 100% manual trader discretion.
            manual_exit_mode = os.environ.get("MANUAL_EXIT_MODE", "0").lower() in ("1", "true", "yes")

            # Sovereign Trader Position Gate: Master Trader (Tony Stark) owns 100% of cognitive trade
            # management, trailing stops, Psi breathing, and exit timing.
            # WicketKeeper acts solely as an Emergency Disaster Parachute (Fail-Safe), triggering only if:
            # 1. Total loss exceeds hard rupee risk budget (OPTIONS_MAX_RISK_PER_TRADE = ₹1,500 or MANUAL_EXIT_MAX_LOSS)
            # 2. Hard catastrophe stop floor is explicitly breached (catastrophe_sl)
            # 3. Dead pilot: Trader process is unresponsive/dead (> 15s) and current_sl is breached
            trade_tag_str = str(trade.get("trade_tag", "") or "")
            tid_str = str(tid or "")
            trade_src = str(trade.get("source", "") or "")
            is_trader_trade = (
                tid_str.startswith("TR-")
                or tid_str.startswith("TR_")
                or trade_tag_str.startswith("TR-")
                or trade_tag_str.startswith("TR_")
                or trade_tag_str.startswith("EVENT-PAPER-")
                or trade_src == "smart_trading.trader_driver"
            )
            if manual_exit_mode or is_trader_trade:
                unrealized_pnl = (ltp - entry) * qty if direction == "BUY" else (entry - ltp) * qty
                disable_cat_sl = os.environ.get("DISABLE_CATASTROPHE_SL", "0").lower() in ("1", "true", "yes")
                cat_max_risk = float(os.environ.get("MANUAL_EXIT_MAX_LOSS", str(OPTIONS_MAX_RISK_PER_TRADE)))

                cat_sl = trade.get("catastrophe_sl")
                cat_breached = bool(cat_sl and cat_sl > 0.0 and ((ltp <= cat_sl) if direction == "BUY" else (ltp >= cat_sl)))
                is_dead_pilot = self._is_trader_unresponsive() if is_trader_trade else False
                dead_pilot_breach = bool(is_dead_pilot and current_sl and current_sl > 0.0 and ((ltp <= current_sl) if direction == "BUY" else (ltp >= current_sl)))

                is_catastrophe = False
                if not disable_cat_sl:
                    if unrealized_pnl <= -cat_max_risk:
                        is_catastrophe = True
                    elif is_trader_trade and (cat_breached or dead_pilot_breach):
                        is_catastrophe = True

                if is_catastrophe:
                    reason = (
                        f"🚨 CATASTROPHIC RISK CIRCUIT: PnL=₹{unrealized_pnl:.1f} (Cap: -₹{cat_max_risk:.0f})"
                        if unrealized_pnl <= -cat_max_risk
                        else ("🚨 DEAD PILOT FAIL-SAFE EXIT" if dead_pilot_breach else "🚨 CATASTROPHE SL BREACH")
                    )
                    logger.critical("🚨 [WicketKeeper] %s for %s trade %s (%s)", reason, "Manual-Mode" if manual_exit_mode else "Trader", tid, sym)
                    for attempt in range(3):
                        self.rate_limiter.wait()
                        try:
                            rem = self._close_position(tid, market_data.get(sym), reason)
                            if rem == 0:
                                self._software_sl.pop(tid, None)
                                self._runner_floors.pop(tid, None)
                                self._reload_guards.pop(tid, None)
                                self._bid_collapse_ticks.pop(tid, None)
                                if callable(getattr(self, "exit_callback", None)):
                                    try:
                                        entry_time = trade.get("entry_time")
                                        now_dt = self._clock()
                                        duration_s = max(1.0, (now_dt - entry_time).total_seconds()) if isinstance(entry_time, datetime) else 10.0
                                        exit_p = market_data[sym]["ltp"] if (market_data and sym in market_data) else entry
                                        pnl_pts = (exit_p - entry) if direction == "BUY" else (entry - exit_p)
                                        self.exit_callback(sym, float(pnl_pts), float(duration_s), float(now_dt.timestamp()))
                                    except Exception as cb_err:
                                        logger.exception("exit_callback failed after confirmed emergency closure for %s: %s", sym, cb_err)
                                break
                        except Exception as e:
                            logger.warning("⚠️ [WicketKeeper] Emergency parachute exit attempt %d failed: %s", attempt + 1, e)
                else:
                    if manual_exit_mode:
                        now_ts = time.time()
                        if not hasattr(self, "_manual_mode_log_times"):
                            self._manual_mode_log_times = {}
                        last_log = self._manual_mode_log_times.get(tid, 0)
                        if now_ts - last_log >= 30:
                            self._manual_mode_log_times[tid] = now_ts
                            pnl_pts = (ltp - entry) if direction == "BUY" else (entry - ltp)
                            logger.info(
                                "🖐️ [MANUAL EXIT MODE] Holding %s (%s) | Entry: %.2f | LTP: %.2f | PnL: %+.2f pts (₹%+.1f) | Discretionary Exit Active",
                                sym, direction, entry, ltp, pnl_pts, unrealized_pnl,
                            )
                continue

            if atr <= 0.0:
                continue

            ema_kobp = mdata.get("ema_kobp", 0.0)
                
            # Calculate Liq_VWAP for exit evaluation
            from src.broker.paper_broker import _clean_depth
            from src.core.friction import get_liquidation_vwap
            
            book_side = mdata["depth_buy"] if direction == "BUY" else mdata["depth_sell"]
            clean_book = _clean_depth(book_side, ascending=(direction == "SELL"))
            liq_vwap, executable_qty = get_liquidation_vwap(qty, clean_book) if clean_book else (0.0, 0)
            has_full_exit_liquidity = executable_qty >= qty
            bid_vwap = 0.0
            if clean_book:
                sum_pq = sum(p * q for p, q in clean_book[:5])
                sum_q = sum(q for _, q in clean_book[:5])
                if sum_q > 0.0:
                    bid_vwap = sum_pq / sum_q
                
            # Stops and trailing use the same anti-spoofing source: LTP.  A target
            # remains executable only when the full exit size clears LiqVWAP.
            mfe_rupees = (ltp - entry) if direction == "BUY" else (entry - ltp)
            mfe_atr = mfe_rupees / atr
            if tid not in self._peak_mfe:
                self._peak_mfe[tid] = 0.0
            if mfe_atr > self._peak_mfe[tid]:
                self._peak_mfe[tid] = mfe_atr
            peak_mfe_atr = self._peak_mfe[tid]

            if is_option_position and book_is_fresh:
                if tid not in self._reload_guards:
                    from src.microstructure.reload_exhaustion_guard import WicketKeeperMicrostructureGuard
                    is_nifty_sym = "NIFTY" in sym.upper() and "BANK" not in sym.upper()
                    base_lot = 65.0 if is_nifty_sym else 30.0
                    c_lot = float(get_lot_size(sym) or base_lot)
                    inst_t = classify_instrument_ticker(sym)
                    t_sz = TradingCalcy.get_tick_size(ltp, instrument_type=inst_t)
                    self._reload_guards[tid] = WicketKeeperMicrostructureGuard(tick_size=t_sz, lot_size=c_lot)

                guard = self._reload_guards[tid]
                guard_now_ts = now_ist.timestamp() if isinstance(now_ist, datetime) else float(now_ist)
                guard.update_from_depth_dicts(
                    depth_buy=mdata.get("depth_buy", []),
                    depth_sell=mdata.get("depth_sell", []),
                    ltp=ltp,
                    t=guard_now_ts,
                    v_cum=float(mdata.get("volume", 0.0) or 0.0),
                )

            # Initialize software SL if missing
            if tid not in self._software_sl:
                self._software_sl[tid] = current_sl

            software_sl = self._software_sl[tid]

            # T1 is a real tranche exit, not another ratchet label.  It is
            # deliberately armed only for an original multi-lot position and
            # only while the current quote still clears the fee/risk hurdle.
            # The broker remains the authority for the confirmed filled slice.
            from src.execution.paper_umpire import get_lot_size
            t1_lot_size = get_lot_size(sym)
            t1_total_qty = self._t1_quantity(trade, t1_lot_size)
            try:
                t1_done_qty = max(0, int(trade.get("t1_exit_qty") or 0))
            except (TypeError, ValueError, OverflowError):
                t1_done_qty = 0
            is_runner_pos = bool(t1_done_qty > 0 or tid in self._runner_floors)
            t1_remaining_qty = max(0, t1_total_qty - t1_done_qty)
            t1_trigger_pts = 0.0
            if t1_remaining_qty > 0:
                from src.core.friction import breakeven_px, round_to_tick
                from src.microstructure.t1_cash_lock import compute_t1_cash_lock_target
                t1_tick = TradingCalcy.get_tick_size(ltp, instrument_type="OPT")
                is_bn = "BANKNIFTY" in sym.upper()

                # Get spread from depth if available
                t1_spread = t1_tick
                depth_b = mdata.get("depth_buy")
                depth_a = mdata.get("depth_sell")
                if isinstance(depth_b, list) and isinstance(depth_a, list) and depth_b and depth_a:
                    bp0 = float(depth_b[0].get("price", 0.0) or 0.0)
                    ap0 = float(depth_a[0].get("price", 0.0) or 0.0)
                    if ap0 > bp0 > 0.0:
                        t1_spread = ap0 - bp0

                # Exact multi-order campaign cash-lock target covering all 3 executed orders and runner slippage
                c_lot = float(t1_lot_size) if t1_lot_size > 0 else (30.0 if is_bn else 65.0)
                n_total_lots = max(2, int(round(qty / c_lot)))
                n_t1_lots = max(1, int(round(t1_remaining_qty / c_lot)))
                _, dp_t1_exact, _, _ = compute_t1_cash_lock_target(
                    p_entry=entry,
                    n_lots=n_total_lots,
                    spread=t1_spread,
                    n_t1_lots=n_t1_lots,
                    is_banknifty=is_bn,
                    tick_size=t1_tick,
                )

                # Calculate slice breakeven using t1_remaining_qty (the exact slice being exited)
                t1_be = breakeven_px(
                    entry,
                    t1_remaining_qty,
                    direction,
                    tick_size=t1_tick,
                    instrument_type="OPT",
                )
                min_net_pts = 1.25 if is_bn else 0.60
                base_t1_mfe = SCALP_TIER1_MFE_PTS_BN if is_bn else SCALP_TIER1_MFE_PTS
                slice_hurdle = abs(t1_be - entry) + max(2.0 * t1_spread, min_net_pts)
                target_pts = max(slice_hurdle, dp_t1_exact) if dp_t1_exact > 0.0 else max(base_t1_mfe, slice_hurdle)
                t1_trigger_pts = round_to_tick(target_pts, t1_tick)
                current_t1_mfe = (ltp - entry) if direction == "BUY" else (entry - ltp)
                t1_book = clean_book
                t1_vwap, t1_liquidity = get_liquidation_vwap(t1_remaining_qty, t1_book) if t1_book else (0.0, 0)
                t1_price_ready = current_t1_mfe >= t1_trigger_pts - 1e-9
                if t1_price_ready:
                    t1_reason = (
                        f"💰 T1 PARTIAL PROFIT ({t1_remaining_qty} units, "
                        f"trigger +{t1_trigger_pts:.2f} pts, book VWAP {t1_vwap:.2f})"
                    )
                    self.rate_limiter.wait()
                    try:
                        remaining_after_t1 = self._close_position(
                            tid,
                            mdata,
                            t1_reason,
                            quantity=t1_remaining_qty,
                        )
                    except Exception as error:
                        remaining_after_t1 = qty
                        logger.error("⚠️ [WicketKeeper] T1 partial exit failed for %s: %s", sym, error)

                    # A partial exit must leave a non-zero runner.  If a broker
                    # reports zero for a requested partial, stop treating this
                    # row as a runner and let reconciliation own the outcome.
                    if remaining_after_t1 == 0:
                        logger.critical(
                            "T1 broker response flattened position unexpectedly | tag=%s requested=%s",
                            tid,
                            t1_remaining_qty,
                        )
                        continue
                    if remaining_after_t1 < qty:
                        runner_qty = int(remaining_after_t1)
                        exited_qty = qty - runner_qty
                        t1_exit_px = t1_vwap if (t1_vwap > 0.0 and t1_liquidity >= t1_remaining_qty) else ltp

                        # PR07 / Baseline 1: Pooled Desk Breakeven Floor (S_min)
                        try:
                            t1_gross = (
                                (t1_exit_px - entry) * exited_qty
                                if direction == "BUY"
                                else (entry - t1_exit_px) * exited_qty
                            )
                            t1_fric_data = TradingCalcy.calculate_fo_stt_and_friction(
                                entry_price=entry,
                                exit_price=t1_exit_px,
                                qty=exited_qty,
                                instrument_type="OPT",
                                direction=direction,
                            )
                            t1_fric = float(t1_fric_data.get("total_friction", 0.0))
                            b_banked = max(0.0, t1_gross - t1_fric)

                            runner_fric_data = TradingCalcy.calculate_fo_stt_and_friction(
                                entry_price=entry,
                                exit_price=entry,
                                qty=runner_qty,
                                instrument_type="OPT",
                                direction=direction,
                            )
                            c_exit = float(runner_fric_data.get("total_friction", 0.0))
                            # Trader's Law: Reserve minimum locked green cash (Rs 25.0) so runner exit never flips a banked trade red
                            surplus = b_banked - c_exit - 25.0
                            cushion_pts = max(0.0, surplus / float(runner_qty)) if surplus > 0 else 0.0
                        except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError) as fric_err:
                            logger.warning("[WicketKeeper] Friction pooling fallback for %s: %s", sym, fric_err)
                            cushion_pts = 0.0

                        # Thermal Noise Horizon (Omega_thermal)
                        opt_spread = 2.0 * t1_tick
                        try:
                            depth_buy = mdata.get("depth_buy", [])
                            depth_sell = mdata.get("depth_sell", [])
                            if isinstance(depth_buy, list) and isinstance(depth_sell, list) and depth_buy and depth_sell:
                                best_bid = float(depth_buy[0].get("price", 0.0))
                                best_ask = float(depth_sell[0].get("price", 0.0))
                                if best_ask > best_bid > 0.0:
                                    opt_spread = best_ask - best_bid
                        except (IndexError, TypeError, ValueError, KeyError) as exc:
                            logger.debug("[WicketKeeper] Best bid/ask lookup fallback: %s", exc)
                        is_bn_runner = "BANKNIFTY" in sym.upper()
                        min_omega = 3.50 if is_bn_runner else 1.20
                        raw_omega = max(opt_spread * 1.5 + (2.0 * t1_tick), min_omega)
                        omega_thermal = round_to_tick(raw_omega, t1_tick)

                        if direction == "BUY":
                            s_min = round_to_tick(entry - cushion_pts, t1_tick)
                            disaster_floor = float(trade.get("sl") or trade.get("stop_loss") or s_min)
                            runner_floor = max(entry, s_min, disaster_floor)
                            self._runner_floors[tid] = runner_floor
                            # After T1 locks breakeven, trail runner WIDE so it can breathe to target.
                            # Use 3x thermal cushion instead of tight 1x — stops only on real reversal,
                            # not on noise pullback. Trail distance floored at 0.60 * ATR. Floor is entry (breakeven), never below.
                            wide_omega = round_to_tick(max(omega_thermal * 3.0, 0.60 * atr, 3.0 * t1_tick), t1_tick)
                            runner_sl = max(runner_floor, ltp - wide_omega)
                            runner_sl = min(runner_sl, ltp - t1_tick)
                            self._software_sl[tid] = runner_sl
                            software_sl = runner_sl
                        else:
                            s_min = round_to_tick(entry + cushion_pts, t1_tick)
                            disaster_floor = float(trade.get("sl") or trade.get("stop_loss") or s_min)
                            runner_floor = min(entry, s_min, disaster_floor)
                            self._runner_floors[tid] = runner_floor
                            wide_omega = round_to_tick(max(omega_thermal * 3.0, 0.60 * atr, 3.0 * t1_tick), t1_tick)
                            runner_sl = min(runner_floor, ltp + wide_omega)
                            runner_sl = max(runner_sl, ltp + t1_tick)
                            self._software_sl[tid] = runner_sl
                            software_sl = runner_sl

                        logger.info(
                            "T1 confirmed; runner protected | tag=%s exited=%s remaining=%s runner_sl=%.2f s_min=%.2f omega=%.2f",
                            tid,
                            qty - runner_qty,
                            runner_qty,
                            self._software_sl[tid],
                            s_min,
                            omega_thermal,
                        )
                        continue

            # MOMENTUM DECAY SCRATCH (Institutional Time & Flow Guard)
            from src.core.clock import age_seconds
            entry_ts = trade.get("entry_timestamp")
            trade_age = age_seconds(entry_ts, reference=now_ist) if entry_ts else 0
            
            if atr > 0:
                dynamic_threshold = 0.25
                # Option hold-time thresholds: stagnant underwater options bleed via theta.
                adverse_age_threshold = 45 if is_option_position else 15
                if is_option_position:
                    trade_max_hold = trade.get("max_hold_seconds")
                    if trade_max_hold and isinstance(trade_max_hold, (int, float)) and trade_max_hold > 0:
                        max_hold_seconds = int(trade_max_hold)
                    else:
                        # Do not infer DTE from time-of-day.  The option
                        # resolver's regime metadata is persisted on new paper
                        # trades; legacy rows without that evidence use the
                        # conservative desk-wide cap rather than pretending to
                        # know that they are 0-DTE.
                        max_hold_seconds = OPTIONS_MAX_HOLD_SECONDS
                else:
                    max_hold_seconds = 90
                is_nifty = "NIFTY" in sym and "BANK" not in sym
                be_trigger_atr = float(os.environ.get("SMART_TRADING_BE_TRIGGER_ATR", "0.45" if is_option_position else "0.25"))

                # 0. Immediate Toxic Flow Early Cut (Options only)
                # Evaluates acute institutional sell dumps and ask-pinned iceberg stagnation using
                # ToxicFlowEarlyCutGuardQ7 (Xi_toxic >= Theta_toxic) while preserving Brownian noise buffer.
                # Mod 1: Allow minimum 8.0s hold time unless underlying index futures breaks market structure (VWAP breach).
                is_vwap_breach = bool(trade.get("fut_breached_vwap", False) or mdata.get("fut_breached_vwap", False))
                min_hold_age = 3.0 if is_vwap_breach else float(os.environ.get("SMART_TRADING_TOXIC_MIN_HOLD_SECONDS", "8.0"))
                if not is_exit and not is_runner_pos and is_option_position and direction == "BUY" and book_is_fresh and trade_age <= adverse_age_threshold:
                    if tid not in self._toxic_flow_guards:
                        from src.microstructure.toxic_flow_early_cut import ToxicFlowEarlyCutGuardQ7
                        self._toxic_flow_guards[tid] = ToxicFlowEarlyCutGuardQ7(
                            is_banknifty=not is_nifty, tick_size=TradingCalcy.get_tick_size(ltp, instrument_type="OPT")
                        )
                    tg = self._toxic_flow_guards[tid]
                    depth_b = mdata.get("depth_buy", [])
                    depth_a = mdata.get("depth_sell", [])
                    has_5l_depth = (
                        isinstance(depth_b, list) and isinstance(depth_a, list)
                        and len(depth_b) >= 5 and len(depth_a) >= 5
                    )
                    if has_5l_depth:
                        bp_arr = [float(depth_b[i].get("price", 0.0) or 0.0) for i in range(5)]
                        bq_arr = [float(depth_b[i].get("quantity", 0.0) or 0.0) for i in range(5)]
                        ap_arr = [float(depth_a[i].get("price", 0.0) or 0.0) for i in range(5)]
                        aq_arr = [float(depth_a[i].get("quantity", 0.0) or 0.0) for i in range(5)]
                        v_cum = float(mdata.get("volume", mdata.get("volume_traded", 0.0)) or 0.0)
                        now_ts = now_ist.timestamp() if isinstance(now_ist, datetime) else float(now_ist)
                        if not tg.initialized:
                            tg.on_entry(
                                t_entry=now_ts - max(0.0, trade_age),
                                p_entry=entry,
                                b_p=bp_arr,
                                b_q=bq_arr,
                                a_p=ap_arr,
                                a_q=aq_arr,
                                v_cum=v_cum,
                                t_snapshot=now_ts,
                                p_snapshot=ltp,
                            )
                            tg.mfe_peak = max(0.0, peak_mfe_atr * atr)
                        is_abort, abort_reason, xi_val, theta_val = tg.evaluate_on_tick(
                            t=now_ts,
                            b_p=bp_arr, b_q=bq_arr,
                            a_p=ap_arr, a_q=aq_arr,
                            v_cum=v_cum,
                            ltp=ltp,
                            atr_opt=atr,
                        )
                        is_acute_crash = bool(
                            (direction == "BUY" and (entry - ltp) >= 0.75 * atr)
                            or (direction == "SELL" and (ltp - entry) >= 0.75 * atr)
                        )
                        effective_min_hold = 3.0 if (is_vwap_breach or is_acute_crash) else min_hold_age
                        if is_abort and trade_age >= effective_min_hold:
                            is_exit, exit_reason = True, abort_reason

                    # Fast-path fallback ONLY when depth is shallow or mocked
                    if book_is_fresh and not is_exit and not has_5l_depth and peak_mfe_atr < 0.10:
                        adverse_pts = (entry - ltp) if direction == "BUY" else (ltp - entry)
                        is_toxic_flow = (ema_kobp < -0.35 if direction == "BUY" else ema_kobp > 0.35)
                        min_toxic_adverse = float(os.environ.get("SMART_TRADING_MIN_TOXIC_ADVERSE", "2.00")) if is_nifty else max(10.00, 0.45 * atr)
                        is_acute_shallow = adverse_pts >= 1.50 * atr
                        effective_shallow_hold = 3.0 if is_vwap_breach else min_hold_age
                        if is_toxic_flow and adverse_pts >= min_toxic_adverse and trade_age >= effective_shallow_hold:
                            is_exit, exit_reason = True, f"⚡ TOXIC FLOW EARLY CUT (Age: {trade_age:.1f}s, Adverse: -{adverse_pts:.2f} pts, KOBP: {ema_kobp:.2f})"


                # 1. Adverse Order Flow Scratch: Stagnant scalp with strong opposite KOBP pressure
                if not is_exit and not is_runner_pos and trade_age > adverse_age_threshold and peak_mfe_atr < be_trigger_atr:
                    if direction == "BUY" and ema_kobp < -dynamic_threshold:
                        is_exit, exit_reason = True, f"🔪 ADVERSE FLOW SCRATCH (Age: {int(trade_age)}s, KOBP: {ema_kobp:.2f})"
                    elif direction == "SELL" and ema_kobp > dynamic_threshold:
                        is_exit, exit_reason = True, f"🔪 ADVERSE FLOW SCRATCH (Age: {int(trade_age)}s, KOBP: {ema_kobp:.2f})"

                # 2. Stagnant Underwater Scratch: After stagnant dwell time (default 60s, configurable via SMART_TRADING_STAGNANT_SCRATCH_SECONDS),
                # if scalp never expanded and is underwater, cut it before time decay deepens
                stagnant_scratch_age = float(os.environ.get("SMART_TRADING_STAGNANT_SCRATCH_SECONDS", "60.0"))
                if not is_exit and not is_runner_pos and is_option_position and trade_age > stagnant_scratch_age and peak_mfe_atr < be_trigger_atr:
                    if direction == "BUY" and ltp < entry:
                        is_exit, exit_reason = True, f"⏱️ STAGNANT UNDERWATER SCRATCH (Age: {int(trade_age)}s, LTP: {ltp} < Entry: {entry}, Peak: +{peak_mfe_atr:.2f} ATR)"
                    elif direction == "SELL" and ltp > entry:
                        is_exit, exit_reason = True, f"⏱️ STAGNANT UNDERWATER SCRATCH (Age: {int(trade_age)}s, LTP: {ltp} > Entry: {entry}, Peak: +{peak_mfe_atr:.2f} ATR)"

                # 3. Universal Volatility-Scaled Dynamic Profit Ratchet
                # Invariant across both 0-DTE and Normal days:
                # - Tiers are calibrated strictly by ATR multiples (Brownian noise scale)
                # - Cushion allows runners to breathe outside the 1-spread / Brownian noise floor
                # - Stop monotonically ratchets and is strictly floored at safe breakeven (be_price)
                peak_mfe_pts = peak_mfe_atr * atr
                from src.core.friction import breakeven_px, round_to_tick
                inst_type = classify_instrument_ticker(sym)
                t_size = TradingCalcy.get_tick_size(ltp, instrument_type=inst_type)
                be_price = breakeven_px(entry, qty, direction, tick_size=t_size, instrument_type=inst_type)
                active_tier = 0

                if is_option_position:
                    peak_price = (entry + peak_mfe_pts) if direction == "BUY" else (entry - peak_mfe_pts)
                    from src.microstructure.trailing_cushion import evaluate_trailing_stop_q5

                    phi_re_val = 0.50
                    lambda_pin_val = 0.0
                    reload_guards = getattr(self, "_reload_guards", None)
                    if isinstance(reload_guards, dict) and tid in reload_guards:
                        rg = reload_guards[tid]
                        phi_re_val = getattr(rg, "phi_re", 0.50)
                        lambda_pin_val = getattr(rg, "lambda_pin", 0.0)

                    spread_val = t_size
                    depth_b = mdata.get("depth_buy")
                    depth_a = mdata.get("depth_sell")
                    if isinstance(depth_b, list) and isinstance(depth_a, list) and depth_b and depth_a:
                        bp0 = float(depth_b[0].get("price", 0.0) or 0.0)
                        ap0 = float(depth_a[0].get("price", 0.0) or 0.0)
                        if ap0 > bp0 > 0.0:
                            spread_val = ap0 - bp0

                    runner_floor_val = float(self._runner_floors.get(tid, entry))
                    if is_runner_pos:
                        prev_stop_val = float(self._software_sl.get(tid, runner_floor_val))
                    elif direction == "BUY":
                        prev_stop_val = max(float(self._software_sl.get(tid, 0.0) or 0.0), float(trade.get("sl") or 0.0), float(trade.get("stop_loss") or 0.0))
                    else:
                        prev_stop_val = min(float(self._software_sl.get(tid, 999999.0) or 999999.0), float(trade.get("sl") or 999999.0), float(trade.get("stop_loss") or 999999.0))
                    ratchet_stop, omega_cushion, active_tier, mfe_arm = evaluate_trailing_stop_q5(
                        p_entry=entry,
                        p_peak=peak_price,
                        prev_stop=prev_stop_val,
                        atr_opt=atr,
                        spread=spread_val,
                        phi_re=phi_re_val,
                        lambda_pin=lambda_pin_val,
                        is_banknifty=not is_nifty,
                        tick_size=t_size,
                        is_runner=is_runner_pos,
                        runner_floor=runner_floor_val,
                        is_sell=(direction == "SELL"),
                    )

                    if active_tier > 0:
                        ratchet_price = ratchet_stop
                        tier_label = (
                            f"RUNNER-TIER (Cushion: {omega_cushion:.2f} pts, Peak: +{peak_mfe_pts:.2f} pts)"
                            if is_runner_pos
                            else f"TIER-{active_tier} (Cushion: {omega_cushion:.2f} pts, Peak: +{peak_mfe_pts:.2f} pts)"
                        )
                        if direction == "BUY":
                            self._software_sl[tid] = max(float(self._software_sl.get(tid, ratchet_stop)), ratchet_stop)
                        else:
                            self._software_sl[tid] = min(float(self._software_sl.get(tid, ratchet_stop)), ratchet_stop)
                        software_sl = self._software_sl[tid]

                    else:
                        ratchet_price = None
                        tier_label = None

                    # Invariant: A trade with peak excursion clearing statutory breakeven plus noise floor
                    # must never exit net negative in rupees, provided be_price is below current market price (with tick buffer).
                    min_be_mult = float(os.environ.get("SMART_TRADING_MIN_BE_ATR_MULT", "0.45"))
                    min_be_peak = abs(be_price - entry) + max(min_be_mult * atr, 2.5 * spread_val, 4.0 * t_size)
                    if peak_mfe_pts >= min_be_peak and active_tier > 0:
                        if direction == "BUY" and be_price < ltp:
                            software_sl = max(float(self._software_sl.get(tid, be_price) or be_price), be_price)
                            software_sl = min(software_sl, ltp - t_size)
                            self._software_sl[tid] = software_sl
                            ratchet_price = max(ratchet_price or software_sl, software_sl)
                        elif direction == "SELL" and be_price > ltp:
                            software_sl = min(float(self._software_sl.get(tid, be_price) or be_price), be_price)
                            software_sl = max(software_sl, ltp + t_size)
                            self._software_sl[tid] = software_sl
                            ratchet_price = min(ratchet_price or software_sl, software_sl)

                    if not is_exit and ratchet_price is not None:
                        if direction == "BUY" and ltp <= ratchet_price:
                            is_exit, exit_reason = True, (
                                f"🏃 RUNNER PROFIT TRAIL EXIT ({tier_label}, Out at {ltp:.2f})"
                                if is_runner_pos
                                else f"🛡️ TIERED RATCHET EXIT ({tier_label}, Peak: +{peak_mfe_pts:.2f} pts, Out at {ltp:.2f})"
                            )
                        elif direction == "SELL" and ltp >= ratchet_price:
                            is_exit, exit_reason = True, (
                                f"🏃 RUNNER PROFIT TRAIL EXIT ({tier_label}, Out at {ltp:.2f})"
                                if is_runner_pos
                                else f"🛡️ TIERED RATCHET EXIT ({tier_label}, Peak: +{peak_mfe_pts:.2f} pts, Out at {ltp:.2f})"
                            )

                    # 3b. Jump-Diffusion HJB Trailing Liquidation Free-Boundary Engine
                    if is_option_position and direction == "BUY":
                        if tid not in self._hjb_engines:
                            from src.microstructure.hjb_liquidation import HJBLiquidationBoundaryO1
                            self._hjb_engines[tid] = HJBLiquidationBoundaryO1(tick=t_size)
                            self._hjb_engines[tid].reset_position(
                                entry_price=entry, ofi=ema_kobp, spread=spread_val, t_sec=now_ts - trade_age
                            )
                        hjb_eng = self._hjb_engines[tid]
                        b_star_hjb, hjb_should_exit = hjb_eng.update(
                            t_sec=now_ts,
                            price=ltp,
                            ofi=ema_kobp,
                            spread=spread_val,
                            xi_hazard=float(getattr(self._toxic_flow_guards.get(tid), "xi_toxic", 0.0)),
                            lam_adv=0.08,
                            theta_per_s=0.002,
                            fee_per_unit=float(be_price - entry) if be_price > entry else 0.15,
                            tau_close=max(5.0, float(max_hold_seconds - trade_age)),
                            omega_floor=max(3.0 * spread_val, 0.40 * atr, 4.0 * t_size),
                        )
                        # Ratchet software stop with continuous HJB free-boundary floor
                        if b_star_hjb < ltp and b_star_hjb > float(self._software_sl.get(tid, 0.0) or 0.0):
                            self._software_sl[tid] = b_star_hjb

                be_buffer_pts = abs(be_price - entry)
                # Universal scale-free breakeven retracement guard:
                # 1. Arming hurdle: Peak MFE must clear exact closed-form statutory friction plus Brownian noise floor (2.5 spreads or 0.15 ATR)
                min_peak_required = be_buffer_pts + max(2.5 * spread_val, 0.15 * atr)
                # 2. Minimum execution dwell time: Regime-scaled (at least 45s on normal days, 30s on 0-DTE fast gamma)
                min_scratch_dwell = 30.0 if (not is_option_position or max_hold_seconds <= 60) else float(os.environ.get("SMART_TRADING_BE_SCRATCH_DWELL_SECONDS", "45.0"))
                # 3. True retracement condition: Price has collapsed back to or through net breakeven price (clearing friction)
                if not is_exit and not is_runner_pos and active_tier == 0 and trade_age >= min_scratch_dwell and peak_mfe_atr >= be_trigger_atr and peak_mfe_pts >= min_peak_required:
                    be_threshold = min(be_price, entry + 0.5 * spread_val) if is_option_position else be_price
                    be_threshold_sell = max(be_price, entry - 0.5 * spread_val) if is_option_position else be_price
                    if direction == "BUY" and ltp <= be_threshold:
                        is_exit, exit_reason = True, f"🛡️ BREAKEVEN SCRATCH (Peak MFE was +{peak_mfe_atr:.2f} ATR, retest at BE: {be_price:.2f})"
                    elif direction == "SELL" and ltp >= be_threshold_sell:
                        is_exit, exit_reason = True, f"🛡️ BREAKEVEN SCRATCH (Peak MFE was +{peak_mfe_atr:.2f} ATR, retest at BE: {be_price:.2f})"

                # 4. Maximum Hold Guard: option-aware hard cap for non-expanding scalps
                if not is_exit and not is_runner_pos and trade_age > max_hold_seconds and peak_mfe_atr < be_trigger_atr:
                    is_exit, exit_reason = True, f"⏱️ TIME-DECAY SCRATCH (Age: {int(trade_age)}s, Stagnant Scalp, Peak: +{peak_mfe_atr:.2f} ATR)"

                # 5. Micro-Alpha Exhaustion Profit Take (Biphasic Invariant Guard)
                # Evaluates true structural exhaustion vs healthy Poisson reload pauses using
                # same-side quote weighting & conservation law.
                min_exh_mfe = float(os.environ.get("SMART_TRADING_EXHAUSTION_MIN_MFE_ATR", "0.85"))
                min_exh_age = float(os.environ.get("SMART_TRADING_EXHAUSTION_MIN_AGE_SECONDS", "15.0"))
                if book_is_fresh and not is_exit and not is_runner_pos and min_exh_mfe <= mfe_atr < 1.25 and trade_age >= min_exh_age and peak_mfe_atr < 1.25:
                    if is_option_position and tid in self._reload_guards:
                        guard = self._reload_guards[tid]
                        dbuy_list = mdata.get("depth_buy", [])
                        dsell_list = mdata.get("depth_sell", [])
                        c_bid = float(dbuy_list[0].get("price", ltp)) if (isinstance(dbuy_list, list) and dbuy_list) else ltp
                        c_ask = float(dsell_list[0].get("price", ltp)) if (isinstance(dsell_list, list) and dsell_list) else ltp
                        is_exh, exh_reason, omega_re, trail_px, theta_exit = guard.evaluate_exit_and_cushion(
                            direction=direction,
                            trade_age=trade_age,
                            entry_price=entry,
                            peak_price=peak_price,
                            current_bid=c_bid,
                            current_ask=c_ask,
                            atr=atr,
                        )
                        if is_exh:
                            is_exit, exit_reason = True, exh_reason
                    else:
                        if direction == "BUY" and ema_kobp <= 0.05:
                            is_exit, exit_reason = True, f"🎯 ALPHA EXHAUSTION HARVEST (MFE: +{mfe_atr:.2f} ATR, Age: {int(trade_age)}s, KOBP: {ema_kobp:.2f})"
                        elif direction == "SELL" and ema_kobp >= -0.05:
                            is_exit, exit_reason = True, f"🎯 ALPHA EXHAUSTION HARVEST (MFE: +{mfe_atr:.2f} ATR, Age: {int(trade_age)}s, KOBP: {ema_kobp:.2f})"
            # 5. Check if Target or Stop Loss hit
            # Stops trigger on LTP (Real trades, immune to L2 spoofing). Target uses Liq_VWAP.
            # Scale-Free Universal Dynamic Stop: Monotonic risk bounds scaled to volatility & spread
            effective_sl = current_sl
            if is_option_position and book_is_fresh:
                # 1. Hard catastrophe rupee ceiling per contract unit
                max_risk_pts = float(OPTIONS_MAX_RISK_PER_TRADE) / max(1, qty)
                # 2. Universal noise floor: at least 5 ticks, 3.0 spreads, or 3% premium, min 5.50 pts
                min_sl = max(5.0 * t_size, 3.0 * spread_val, 0.030 * entry, 5.50 if is_nifty else 15.0)
                # 3. Dynamic volatility-scaled stop distance
                sl_dist = min(max_risk_pts, max(min_sl, 1.0 * atr))
                catastrophe_sl = (entry - sl_dist) if direction == "BUY" else (entry + sl_dist)
                # Ensure catastrophe floor respects initial risk limit
                if current_sl and current_sl > 0:
                    effective_sl = max(current_sl, catastrophe_sl) if direction == "BUY" else min(current_sl, catastrophe_sl)
                else:
                    effective_sl = catastrophe_sl

            if not is_exit:
                now_ts = now_ist.timestamp() if isinstance(now_ist, datetime) else float(now_ist)
                best_bid = float(clean_book[0][0]) if clean_book else ltp
                exec_exit_price = liq_vwap if (liq_vwap > 0.0 and has_full_exit_liquidity) else best_bid

                if direction == "BUY":
                    # Dual Executable Stop Trigger:
                    # Detect unprinted bid collapse where market makers pull bids below the catastrophe stop (effective_sl)
                    # or below software trailing stop (software_sl) across 2 consecutive distinct fresh ticks (0.05s <= dt < 1.5s).
                    # Crucial Invariant: Never allow deep level 5 bids to stop out a trade when Best Bid is above trailing stop.
                    is_bid_collapse = False
                    is_catastrophe_breach = bool(effective_sl and exec_exit_price > 0.0 and exec_exit_price <= effective_sl)
                    is_trailing_breach = bool(software_sl and exec_exit_price > 0.0 and exec_exit_price <= software_sl and best_bid <= software_sl)
                    if is_option_position and (is_catastrophe_breach or is_trailing_breach):
                        cnt, prev_t = self._bid_collapse_ticks.get(tid, (0, 0.0))
                        dt = now_ts - prev_t
                        if prev_t > 0.0 and 0.05 <= dt < 1.5:
                            cnt += 1
                            self._bid_collapse_ticks[tid] = (cnt, now_ts)
                        elif prev_t == 0.0 or dt >= 1.5:
                            cnt = 1
                            self._bid_collapse_ticks[tid] = (cnt, now_ts)
                        if cnt >= 2:
                            is_bid_collapse = True
                    else:
                        self._bid_collapse_ticks.pop(tid, None)

                    if is_bid_collapse:
                        sl_ref = effective_sl if is_catastrophe_breach else software_sl
                        eval_px = exec_exit_price if exec_exit_price > 0.0 else bid_vwap
                        is_exit, exit_reason = True, f"🛑 DUAL BID-VWAP STOP TRIGGER (5L Bid VWAP {eval_px:.2f} <= SL: {sl_ref:.2f} across 2 ticks)"
                    elif ltp <= effective_sl:
                        is_exit, exit_reason = True, f"🛑 SOFTWARE DISASTER STOP ({ltp} <= SL: {effective_sl})"
                    elif ltp <= software_sl:
                        is_exit, exit_reason = True, "🛑 SOFTWARE TRAIL STOPPED OUT"
                    elif not is_runner_pos and (ltp >= target or (has_full_exit_liquidity and liq_vwap >= target)):
                        is_exit, exit_reason = True, "🎯 TARGET HIT"
                else: # SELL
                    best_ask = float(clean_book[0][0]) if clean_book else ltp
                    exec_exit_price_ask = liq_vwap if (liq_vwap > 0.0 and has_full_exit_liquidity) else best_ask
                    is_ask_collapse = False
                    is_catastrophe_breach = bool(effective_sl and exec_exit_price_ask > 0.0 and exec_exit_price_ask >= effective_sl)
                    is_trailing_breach = bool(software_sl and exec_exit_price_ask > 0.0 and exec_exit_price_ask >= software_sl and best_ask >= software_sl)
                    if is_option_position and (is_catastrophe_breach or is_trailing_breach):
                        cnt, prev_t = self._bid_collapse_ticks.get(tid, (0, 0.0))
                        dt = now_ts - prev_t
                        if prev_t > 0.0 and 0.05 <= dt < 1.5:
                            cnt += 1
                            self._bid_collapse_ticks[tid] = (cnt, now_ts)
                        elif prev_t == 0.0 or dt >= 1.5:
                            cnt = 1
                            self._bid_collapse_ticks[tid] = (cnt, now_ts)
                        if cnt >= 2:
                            is_ask_collapse = True
                    else:
                        self._bid_collapse_ticks.pop(tid, None)

                    if is_ask_collapse:
                        sl_ref = effective_sl if is_catastrophe_breach else software_sl
                        eval_px = exec_exit_price_ask if exec_exit_price_ask > 0.0 else bid_vwap
                        is_exit, exit_reason = True, f"🛑 DUAL ASK-VWAP STOP TRIGGER (5L Ask VWAP {eval_px:.2f} >= SL: {sl_ref:.2f} across 2 ticks)"
                    elif ltp >= effective_sl:
                        is_exit, exit_reason = True, "🛑 EXCHANGE DISASTER STOPPED OUT"
                    elif ltp >= software_sl:
                        is_exit, exit_reason = True, "🛑 SOFTWARE TRAIL STOPPED OUT"
                    elif not is_runner_pos and (ltp <= target or (has_full_exit_liquidity and liq_vwap <= target)):
                        is_exit, exit_reason = True, "🎯 TARGET HIT"
                    
            if is_exit:
                # Preserve the last executable protection level in memory until
                # the broker confirms the close.  This is useful during a
                # partial/ambiguous target exit and prevents a stale ratchet
                # value from being mistaken for the current stop in telemetry.
                if "TARGET HIT" in exit_reason and tid in self._software_sl:
                    self._software_sl[tid] = ltp if direction == "BUY" else ltp
                logger.info(f"{exit_reason} Triggered | {sym} {direction} | LTP: {ltp} | LiqVWAP: {liq_vwap} | SL: {software_sl} / {current_sl}")
                
                # INVARIANT WARNING (ORDER SUBMISSION CHOKEPOINT):
                # `close_position` MUST remain structurally separate from `place_order`.
                # If a developer ever tries to "clean up" the codebase by routing all orders 
                # (entries and exits) through a single unified `broker.submit_order()` wrapper 
                # inside `reactor.py`, they will accidentally subject mandatory risk exits to 
                # the OFI Adverse Order Flow Gate. This will trap us in short squeezes and 
                # block stop-loss hits. Keep this chokepoint decoupled!
                remaining_qty = qty
                for attempt in range(3):
                    # Rate Limit Throttle: Max 5 req/sec for exits to avoid SEBI 10/sec violation
                    self.rate_limiter.wait()
                    try:
                        remaining_qty = self._close_position(tid, mdata, exit_reason)
                        if remaining_qty == 0:
                            if tid in self._software_sl:
                                del self._software_sl[tid]
                            if tid in self._runner_floors:
                                del self._runner_floors[tid]
                            self._bid_collapse_ticks.pop(tid, None)
                            if callable(getattr(self, "exit_callback", None)):
                                try:
                                    entry_time = trade.get("entry_time")
                                    now_dt = self._clock()
                                    duration_s = max(1.0, (now_dt - entry_time).total_seconds()) if isinstance(entry_time, datetime) else 10.0
                                    pnl_pts = (ltp - entry) if direction == "BUY" else (entry - ltp)
                                    self.exit_callback(sym, float(pnl_pts), float(duration_s), float(now_dt.timestamp()))
                                except Exception as cb_err:
                                    logger.exception("exit_callback failed after confirmed closure for %s: %s", sym, cb_err)
                            break
                    except Exception as e:
                        logger.warning(f"⚠️ [WicketKeeper] Exit failed on attempt {attempt+1}: {e}")
                    
                if isinstance(remaining_qty, (int, float)) and remaining_qty > 0:
                    now = self._clock().timestamp()
                    last_log = self._chase_log_times.get(sym, 0)
                    if now - last_log >= 60:
                        logger.warning(f"⚠️ Partial exit/stranded for {sym}. {remaining_qty} contract units remaining. Will retry (CHASE).")
                        self._chase_log_times[sym] = now
                    
                continue # Skip trailing logic since we attempted an exit
                
            if not book_is_fresh:
                continue

            # 6. Continuous Parabolic Ratchet (Local Shadow Stop) with API Debouncing (10 Ops/Sec Limit)
            instrument_type = classify_instrument_ticker(sym)
            tick_size = TradingCalcy.get_tick_size(ltp, instrument_type=instrument_type)

            # Ask Central Risk Math for safe trailing stop
            potential_sl = TradingCalcy.calculate_safe_trailing_stop(
                entry_price=entry,
                ltp=ltp,
                direction=direction,
                atr=atr,
                qty=qty,
                tick_size=tick_size,
                instrument_type=instrument_type
            )
            
            # --- Continuous Ratchet Gate (Friction-Aware) ---
            # If the calculated trailing stop sits in the "Bleed Zone" (above entry but below breakeven),
            # TradingCalcy returns None. We must NOT choke the trade by moving the stop there,
            # as it guarantees a net loss on noise. Keep giving the trade its initial breathing room.
            if potential_sl is None:
                potential_sl = software_sl

            # --- 4-Tier Monotonic Ratchet for Options (Argon Spec) ---
            if is_option_position and not is_runner_pos:
                if tid not in self._ratchet_engines:
                    try:
                        from src.math.tiered_ratchet_engine import (
                            TieredProfitRatchetEngine,
                            RatchetCfg,
                            px_to_ticks,
                            be_offset_ticks,
                        )
                        side_val = 1 if direction == "BUY" else -1
                        entry_t = px_to_ticks(entry)
                        atr_t = max(1, px_to_ticks(atr))
                        fric_est = TradingCalcy.calculate_fo_stt_and_friction(
                            entry_price=entry,
                            exit_price=entry,
                            qty=qty,
                            instrument_type="OPT",
                            direction=direction,
                        )
                        fric_u = fric_est["total_friction"] / max(1, qty)
                        fric_t = max(1, px_to_ticks(fric_u))
                        from src.core.friction import breakeven_px
                        be_p = breakeven_px(
                            entry,
                            qty,
                            direction,
                            tick_size=tick_size,
                            instrument_type="OPT",
                        )
                        be_off = be_offset_ticks(side_val, entry, be_p)
                        now_ns = int(now_ist.timestamp() * 1e9)
                        is_bn_sym = "BANKNIFTY" in sym.upper()
                        expiry_regime = str(trade.get("expiry_regime") or "").upper()
                        is_0dte = expiry_regime.startswith("ZERO_DTE") or "0DTE" in expiry_regime

                        # Professional institutional calibration:
                        # Normal days (1-5 DTE): hurdle ~0.65x ATR (~2.8 to 3.5 pts on NIFTY, ~7 to 9 pts on BANKNIFTY)
                        # Expiry days (0DTE): hurdle ~0.80x ATR (~4.5 to 5.5 pts on NIFTY, ~11 to 14 pts on BANKNIFTY)
                        friction_pts = abs(be_p - entry)
                        target_mfe_hurdle = (friction_pts + (3.50 if is_0dte else 2.20)) if not is_bn_sym else (friction_pts + (8.50 if is_0dte else 5.50))
                        a_be_norm = max(0.80 if is_0dte else 0.65, target_mfe_hurdle / max(0.5, atr))

                        # Profit lock cushion: Breakeven exit MUST lock meaningful profit above friction
                        # In TieredProfitRatchetEngine: be = self.be_off + c.be_buffer_ticks
                        # Since self.be_off ALREADY includes friction (be_p - entry), be_buffer_ticks must
                        # cover the bid-ask spread crossing and tick slippage plus minimum net green cash.
                        # NIFTY: locks safe_spread + 2 ticks + 0.50 pts (guarantees positive fill after spread)
                        # BANKNIFTY: locks safe_spread + 2 ticks + 1.20 pts
                        opt_spread_raw = (
                            mdata["depth_sell"][0]["price"] - mdata["depth_buy"][0]["price"]
                            if (mdata.get("depth_sell") and mdata.get("depth_buy"))
                            else tick_size
                        )
                        safe_spread = max(tick_size, opt_spread_raw)
                        min_green_pts = (1.50 if is_0dte else 1.20) if is_bn_sym else (0.60 if is_0dte else 0.50)
                        profit_cushion_pts = safe_spread + (2.0 * tick_size) + min_green_pts
                        be_buf_ticks = max(16 if not is_bn_sym else 35, int(round(profit_cushion_pts / tick_size)))
                        min_trail_dist = 40 if is_bn_sym else 24

                        opt_ratchet_cfg = RatchetCfg(
                            a_be=a_be_norm,
                            z_gate=0.50,
                            p_gate=0.60,
                            be_buffer_ticks=be_buf_ticks,
                            dwell_ns=2_000_000_000,
                            min_trail_ticks=min_trail_dist,
                            spread_k=2.5,
                        )
                        self._ratchet_engines[tid] = TieredProfitRatchetEngine(
                            side=side_val,
                            entry_t=entry_t,
                            atr_t=atr_t,
                            fric_t=fric_t,
                            be_off_t=be_off,
                            ts_ns=now_ns,
                            cfg=opt_ratchet_cfg,
                        )
                    except (TypeError, ValueError, KeyError, ZeroDivisionError, OverflowError) as exc:
                        logger.warning("TieredProfitRatchetEngine init failed for %s: %s", tid, exc)

                if tid in self._ratchet_engines and not is_runner_pos:
                    try:
                        from src.math.tiered_ratchet_engine import (
                            px_to_ticks,
                            ticks_to_px,
                            queue_p_up,
                        )
                        eng = self._ratchet_engines[tid]
                        now_ns = int(now_ist.timestamp() * 1e9)
                        exec_px = liq_vwap if (has_full_exit_liquidity and liq_vwap > 0) else ltp
                        exec_t = px_to_ticks(exec_px)
                        q_b = sum(lvl.get("quantity", 0) for lvl in mdata.get("depth_buy", []))
                        q_a = sum(lvl.get("quantity", 0) for lvl in mdata.get("depth_sell", []))
                        p_cont = queue_p_up(q_b, q_a) if direction == "BUY" else queue_p_up(q_a, q_b)
                        spread_raw = (
                            mdata["depth_sell"][0]["price"] - mdata["depth_buy"][0]["price"]
                            if (mdata.get("depth_sell") and mdata.get("depth_buy"))
                            else tick_size
                        )
                        spread_t = max(1, px_to_ticks(spread_raw))
                        # Derive microstructural flow proxy: map order book pressure into standard z units
                        dynamic_ofi_z = min(3.0, max(-3.0, ema_kobp * 2.5))
                        dynamic_vol_acc = min(3.0, max(-3.0, float(mdata.get("momentum", 0.0)) * 5.0))
                        er_proxy = min(1.0, max(0.1, (peak_mfe_atr / (peak_mfe_atr + 0.25)) if peak_mfe_atr > 0 else 0.5))
                        eng.on_tick(
                            ts_ns=now_ns,
                            exec_t=exec_t,
                            ofi_z=dynamic_ofi_z,
                            kobp=ema_kobp,
                            vol_acc_z=dynamic_vol_acc,
                            er=er_proxy,
                            sigma_tps=max(1.0, float(px_to_ticks(atr)) / 10.0),
                            hazard=1.0 / 120.0,
                            spread_t=spread_t,
                            p_cont=p_cont,
                        )
                        if getattr(eng, "closed", False):
                            logger.info("🛡️ [WicketKeeper] Ratchet Engine signaled %s for %s %s", getattr(eng, "reason", "EXIT"), sym, tid)
                            potential_sl = ltp
                        else:
                            ratchet_sl = ticks_to_px(eng.stop_t)
                            if direction == "BUY":
                                if ratchet_sl > potential_sl:
                                    potential_sl = ratchet_sl
                            else:
                                if ratchet_sl < potential_sl:
                                    potential_sl = ratchet_sl
                    except (TypeError, ValueError, KeyError, ZeroDivisionError, OverflowError) as exc:
                        logger.warning("TieredProfitRatchetEngine update failed for %s: %s", tid, exc)
            # -------------------------------
            
            new_exchange_sl = None
            
            # Debounce exchange modify_sl by 5 ticks to avoid rate limit spam
            min_ratchet_move = 5 * tick_size
            
            if direction == "BUY":
                # Update continuous fast software trail
                if potential_sl > software_sl:
                    self._software_sl[tid] = potential_sl
                    
                # Debounce the resting exchange disaster stop
                if potential_sl > current_sl and (potential_sl - current_sl) >= min_ratchet_move:
                    new_exchange_sl = potential_sl
            else: # SELL
                # Update continuous fast software trail
                if potential_sl < software_sl:
                    self._software_sl[tid] = potential_sl

                # Debounce the resting exchange disaster stop
                if potential_sl < current_sl and (current_sl - potential_sl) >= min_ratchet_move:
                    new_exchange_sl = potential_sl

            # 7. Execute Local Ratchet Modification
            # In 100% Pure CE/PE Options Architecture, options use MIS (no Cover Order).
            # All stops are software-only; no resting exchange stop modification is permitted or attempted.
            if new_exchange_sl is not None:
                logger.info(
                    f"🔒 OPT SOFTWARE RATCHET | {sym} {direction} | Entry: {entry} "
                    f"| LTP: {ltp} | Peak MFE: +{peak_mfe_atr:.2f} ATR | SW SL: {self._software_sl[tid]}"
                )

        # Cleanup closed trades from software_sl and ratchet engines memory
        open_tids = {t["trade_id"] for t in open_trades}
        for tid in list(self._software_sl.keys()):
            if tid not in open_tids:
                del self._software_sl[tid]

        for tid in list(self._ratchet_engines.keys()):
            if tid not in open_tids:
                del self._ratchet_engines[tid]

        for tid in list(self._peak_mfe.keys()):
            if tid not in open_tids:
                del self._peak_mfe[tid]

        for tid in list(self._reload_guards.keys()):
            if tid not in open_tids:
                del self._reload_guards[tid]

        for tid in list(self._toxic_flow_guards.keys()):
            if tid not in open_tids:
                del self._toxic_flow_guards[tid]

        for tid in list(self._runner_floors.keys()):
            if tid not in open_tids:
                del self._runner_floors[tid]

        for tid in list(self._hjb_engines.keys()):
            if tid not in open_tids:
                del self._hjb_engines[tid]

        open_syms = {t["symbol"] for t in open_trades}
        for sym in list(self._kobp_trackers.keys()):
            if sym not in open_syms:
                del self._kobp_trackers[sym]

if __name__ == "__main__":
    from src.core.singleton import acquire_singleton_lock
    acquire_singleton_lock("wicket_keeper")
    
    keeper = WicketKeeper()
    keeper.run()
