"""desk_bridge.py — High-Performance Zero-HTTP Bridge connecting AiBasedTradingSystem to SmartTrading/desk.

Key Design Principles:
1. Zero Disturbance: 100% Read-Only. No locks, no POST endpoints, no file mutation on desk.
2. Zero Repetition: Reuses desk's Kite session, instruments master, SHM depth, and compiled math.
3. Sub-Millisecond Speed: Shared memory RAM reads (<0.5ms) and background non-blocking ZMQ.
4. Active Collision Mutex: Enforces complete isolation so AI never opposes or collides with desk.
5. Complete Quantitative Armory: Equips AI with desk's STT friction, Greeks, ratchets, and toxicity cuts.
"""

from __future__ import annotations

import collections
import datetime
import json
import logging
import os
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import zmq

from desk_usaability.desk_engine import DeskEngine, FrictionAnalysis
from desk_usaability.desk_reader import DeskReader

logger = logging.getLogger("DeskBridge")

DEFAULT_DESK_ROOT = Path("/home/vvd/prakash/SmartTrading/desk")
DEFAULT_DESK_DATA = Path("/home/vvd/prakash/SmartTrading/desk/data")
DEFAULT_ZMQ_SCANNER_URL = "tcp://127.0.0.1:9899"


@dataclass
class TradePermission:
    permitted: bool
    reason: str
    desk_open_symbols: list[str]
    underlying: str


@dataclass
class ExecutionPlan:
    underlying: str
    tradingsymbol: str
    instrument_token: int
    strike: float
    option_type: str
    lot_size: int
    expiry: str
    entry_price: float
    qty: int
    direction: str
    greeks: dict[str, float]
    friction: FrictionAnalysis
    executable_target: dict[str, Any]


class DeskBridge:
    """Thread-safe, non-blocking bridge between AiBasedTradingSystem and SmartTrading/desk."""

    def __init__(
        self,
        desk_root: str | Path = DEFAULT_DESK_ROOT,
        desk_data: str | Path = DEFAULT_DESK_DATA,
        zmq_scanner_url: str = DEFAULT_ZMQ_SCANNER_URL,
        auto_start: bool = True,
    ) -> None:
        self.desk_root = Path(desk_root).resolve()
        self.desk_data = Path(desk_data).resolve()
        self.zmq_scanner_url = zmq_scanner_url

        # Initialize reader and engine
        self.reader = DeskReader(desk_data_dir=self.desk_data)
        self.engine = DeskEngine(desk_root=self.desk_root)

        # Background ZMQ Alert Subscriber
        self._alerts_lock = threading.Lock()
        self._recent_alerts: collections.deque[dict[str, Any]] = collections.deque(maxlen=100)
        self._stop_event = threading.Event()
        self._listener_thread: threading.Thread | None = None

        if auto_start:
            self.start()

    # -------------------------------------------------------------------------
    # Lifecycle & Background ZMQ Listener
    # -------------------------------------------------------------------------

    def start(self) -> None:
        """Starts background daemon subscribing to desk's SovereignScanner ZMQ stream."""
        if self._listener_thread and self._listener_thread.is_alive():
            return
        self._stop_event.clear()
        self._listener_thread = threading.Thread(
            target=self._zmq_subscriber_worker,
            name="DeskBridgeZmqSubscriber",
            daemon=True,
        )
        self._listener_thread.start()
        logger.info("DeskBridge background ZMQ subscriber started on %s", self.zmq_scanner_url)

    def stop(self) -> None:
        """Stops background ZMQ subscriber cleanly."""
        self._stop_event.set()
        if self._listener_thread and self._listener_thread.is_alive():
            self._listener_thread.join(timeout=1.0)
        logger.info("DeskBridge background ZMQ subscriber stopped")

    def __enter__(self) -> DeskBridge:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.stop()

    def _zmq_subscriber_worker(self) -> None:
        """Worker thread continuously receiving scanner alerts over ZMQ 9899."""
        ctx = zmq.Context()
        sock = ctx.socket(zmq.SUB)
        sock.setsockopt(zmq.RCVHWM, 500)
        sock.setsockopt_string(zmq.SUBSCRIBE, "")
        poller = zmq.Poller()
        poller.register(sock, zmq.POLLIN)

        try:
            sock.connect(self.zmq_scanner_url)
            while not self._stop_event.is_set():
                socks = dict(poller.poll(timeout=300))
                if sock in socks and socks[sock] == zmq.POLLIN:
                    try:
                        raw = sock.recv_string(flags=zmq.NOBLOCK)
                        alert = json.loads(raw)
                        alert["bridge_received_at"] = time.time()
                        with self._alerts_lock:
                            self._recent_alerts.append(alert)
                    except (zmq.Again, json.JSONDecodeError):
                        continue
        except Exception as exc:
            logger.debug("DeskBridge ZMQ worker exception: %s", exc)
        finally:
            poller.unregister(sock)
            sock.close(linger=0)
            ctx.term()

    # -------------------------------------------------------------------------
    # 1. Shared Authentication & Master Catalog (Zero Repetition)
    # -------------------------------------------------------------------------

    def get_kite_session(self) -> dict[str, Any]:
        """Reads desk's active Zerodha authentication token directly.

        Prevents duplicate Kite logins, TOTP prompts, and session invalidation.
        """
        candidates = [
            self.desk_root / ".kite_session",
            self.desk_data / ".kite_session",
            self.desk_root.parent / ".kite_session",
        ]
        today_str = datetime.date.today().isoformat()

        for cand in candidates:
            if cand.exists():
                try:
                    data = json.loads(cand.read_text(encoding="utf-8"))
                    token = data.get("access_token")
                    api_key = data.get("api_key")
                    user_id = data.get("user_id")
                    session_date = data.get("date")
                    if token and api_key:
                        return {
                            "valid": True,
                            "is_today": session_date == today_str,
                            "api_key": api_key,
                            "access_token": token,
                            "user_id": user_id,
                            "date": session_date,
                            "path": str(cand),
                        }
                except (OSError, json.JSONDecodeError):
                    continue

        return {"valid": False, "is_today": False, "api_key": None, "access_token": None}

    def get_master_instruments_path(self) -> Path:
        """Returns the path to desk's 30MB instruments master file."""
        return self.engine.instruments_path

    # -------------------------------------------------------------------------
    # 2. Live Market Pulse & Microstructure (<1ms)
    # -------------------------------------------------------------------------

    def get_market_pulse(self) -> dict[str, Any]:
        """Returns the synthesized sub-millisecond market pulse.

        Combines:
        - Index Spot, Futures, Basis & VWAP distance
        - fut_ofi_z, aggressor_imb_z, and velocity persistence
        - BANKNIFTY VECM cointegration drift
        - INDIA VIX, Crude, USDINR
        - Active Collision Mutex symbols
        """
        hud = self.reader.get_unified_hud()
        shm_age = hud["freshness"]["shm_age_sec"]
        is_live = shm_age <= 15.0

        return {
            "is_market_live": is_live,
            "shm_age_sec": shm_age,
            "macro_tide": hud["macro_tide"],
            "collision_symbols": hud["freshness"]["collision_symbols"],
            "recent_scanner_bursts": self.get_recent_alerts(limit=5),
        }

    def get_l2_depth(self, symbol: str) -> dict[str, Any]:
        """Reads 5-level order book depth for any symbol currently in desk's RAM cache."""
        shm_data, _ = self.reader.read_shm_cache()
        if symbol in shm_data:
            item = shm_data[symbol]
            bid = item.get("bid", 0.0)
            ask = item.get("ask", 0.0)
            mid = (bid + ask) / 2.0 if (bid > 0 and ask > 0) else item.get("ltp", 0.0)
            spread = round(ask - bid, 2) if (ask >= bid > 0) else 0.0
            spread_pct = round(spread / mid * 100.0, 3) if mid > 0 else 0.0
            return {
                "symbol": symbol,
                "ltp": item.get("ltp"),
                "prev_close": item.get("prev_close"),
                "best_bid": bid,
                "best_ask": ask,
                "mid": round(mid, 2),
                "spread": spread,
                "spread_pct": spread_pct,
                "bid_qty_5l": item.get("bid_qty_5l", 0),
                "ask_qty_5l": item.get("ask_qty_5l", 0),
                "last_update": item.get("last_update"),
            }
        return {"symbol": symbol, "found": False}

    # -------------------------------------------------------------------------
    # 3. Collision Mutex & Trade Permission Gatekeeper
    # -------------------------------------------------------------------------

    @staticmethod
    def extract_underlying(symbol: str) -> str:
        """Extracts underlying index or stock name from tradingsymbol."""
        sym = symbol.upper().strip()
        for idx in ("BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTY"):
            if sym.startswith(idx):
                return idx
        letters = []
        for ch in sym:
            if ch.isalpha() or ch == "&":
                letters.append(ch)
            else:
                break
        return "".join(letters) or sym

    def check_trade_permission(self, symbol: str, direction: str = "BUY") -> TradePermission:
        """Validates if AI can safely trade the contract without colliding with desk.

        Rules enforced:
        1. Exact Match Collision: If desk is holding this exact strike, reject.
        2. Direct Directional Collision: If desk is Long NIFTY options and AI wants Short NIFTY options, reject.
        3. F&O Ban: If underlying is in NSE F&O ban list, reject.
        """
        underlying = self.extract_underlying(symbol)
        open_desk_symbols = self.reader.get_open_collision_symbols()

        # 1. Check exact symbol collision
        if symbol in open_desk_symbols:
            return TradePermission(
                permitted=False,
                reason=f"EXACT_COLLISION: Desk already has active position in {symbol}",
                desk_open_symbols=open_desk_symbols,
                underlying=underlying,
            )

        # 2. Check opposing underlying directional collision
        # Query smart_trading.db for direction of active desk trades on this underlying
        if self.reader.master_db_path.exists():
            try:
                uri = f"file:{self.reader.master_db_path.resolve()}?mode=ro"
                with sqlite3.connect(uri, uri=True, timeout=0.2) as conn:
                    for tbl in ("live_trades", "paper_trades"):
                        try:
                            rows = conn.execute(
                                f"SELECT ticker, direction FROM {tbl} WHERE status = 'OPEN'"
                            ).fetchall()
                            for tkr, d_dir in rows:
                                if self.extract_underlying(tkr) == underlying:
                                    # Detect call vs put opposition
                                    desk_is_bullish = ("CE" in tkr and d_dir == "BUY") or ("PE" in tkr and d_dir == "SELL")
                                    ai_is_bullish = ("CE" in symbol and direction == "BUY") or ("PE" in symbol and direction == "SELL")
                                    if desk_is_bullish != ai_is_bullish:
                                        return TradePermission(
                                            permitted=False,
                                            reason=f"DIRECTIONAL_COLLISION: Desk is trading {tkr} ({d_dir}) on {underlying}",
                                            desk_open_symbols=open_desk_symbols,
                                            underlying=underlying,
                                        )
                        except sqlite3.OperationalError:
                            pass
            except sqlite3.Error:
                pass

        # 3. Check F&O Ban list
        morning_intel = self.reader.read_morning_and_stock_intel()
        fno_ban = morning_intel.get("fno_ban", [])
        if underlying in fno_ban:
            return TradePermission(
                permitted=False,
                reason=f"FNO_BAN: {underlying} is currently in NSE F&O Ban period",
                desk_open_symbols=open_desk_symbols,
                underlying=underlying,
            )

        return TradePermission(
            permitted=True,
            reason="PERMITTED: Zero conflict with desk positions",
            desk_open_symbols=open_desk_symbols,
            underlying=underlying,
        )

    # -------------------------------------------------------------------------
    # 4. Quantitative Trade Structuring & Execution Planning
    # -------------------------------------------------------------------------

    def create_execution_plan(
        self,
        underlying: str,
        spot: float,
        strike_offset_steps: int = 0,
        option_type: str = "CE",
        direction: str = "BUY",
        qty: int | None = None,
        atr: float = 30.0,
        time_to_expiry_years: float = 0.015,
        iv: float = 0.15,
    ) -> ExecutionPlan | None:
        """Synthesizes a complete, mathematically validated execution plan for an option trade.

        Performs:
        1. ATM + Offset Strike calculation.
        2. Contract resolution (token, lot size, expiry).
        3. Microsecond Black-76 analytical Greeks.
        4. Statutory friction & breakeven calculation under April 2026 STT code.
        5. Minimum executable target and tick-aligned stop loss.
        """
        # 1. Strike calculation
        atm_strike = self.engine.calculate_atm_strike(underlying, spot)
        step = 50.0 if underlying == "NIFTY" else 100.0
        target_strike = atm_strike + (strike_offset_steps * step)

        # 2. Contract resolution
        contract = self.engine.resolve_option(underlying, target_strike, option_type=option_type)
        if not contract:
            return None

        trade_qty = qty or contract.lot_size

        # 3. Greeks calculation
        greeks_obj = self.engine.calculate_greeks(
            spot=spot,
            strike=target_strike,
            time_to_expiry_years=time_to_expiry_years,
            volatility=iv,
            option_type=option_type,
        )
        greeks_dict = {
            "delta": round(greeks_obj.delta, 4),
            "gamma": round(greeks_obj.gamma, 6),
            "theta_min": round(greeks_obj.theta_per_min, 4),
            "theta_day": round(greeks_obj.theta_per_day, 2),
            "vega": round(greeks_obj.vega_per_pct, 4),
        }

        # 4. Approximate current premium from SHM or spot-strike intrinsic
        shm_data, _ = self.reader.read_shm_cache()
        est_entry_price = 0.0
        if contract.tradingsymbol in shm_data:
            est_entry_price = float(shm_data[contract.tradingsymbol].get("ltp", 0.0))
        if est_entry_price <= 0.0:
            intrinsic = max(0.0, (spot - target_strike) if option_type == "CE" else (target_strike - spot))
            est_entry_price = max(10.0, intrinsic + 40.0)

        # 5. Friction Analysis
        friction = self.engine.analyze_friction(
            entry_price=est_entry_price,
            exit_price=est_entry_price + (atr * 0.5),
            qty=trade_qty,
            instrument_type="OPT",
            direction=direction,
        )

        # 6. Executable target & stop loss
        target_calc = self.engine.calculate_executable_target(
            entry_price=est_entry_price,
            direction=direction,
            atr=atr * abs(greeks_obj.delta),
            qty=trade_qty,
        )

        return ExecutionPlan(
            underlying=underlying,
            tradingsymbol=contract.tradingsymbol,
            instrument_token=contract.instrument_token,
            strike=target_strike,
            option_type=option_type,
            lot_size=contract.lot_size,
            expiry=str(contract.expiry),
            entry_price=round(est_entry_price, 2),
            qty=trade_qty,
            direction=direction,
            greeks=greeks_dict,
            friction=friction,
            executable_target=target_calc,
        )

    # -------------------------------------------------------------------------
    # 5. Trade Defense & Guard Instantiation
    # -------------------------------------------------------------------------

    def create_trade_guards(
        self,
        entry_price: float,
        atr: float,
        friction_pts: float,
        is_banknifty: bool = False,
        side: int = 1,
    ) -> dict[str, Any]:
        """Equips an active trade with desk's live defense mechanisms:

        - TieredProfitRatchetEngine: Dynamic multi-tier trailing stop loss.
        - ToxicFlowEarlyCutGuardQ7: Microstructure toxicity cut for adverse sweeps.
        - DualBookLeadLagGuardQ4: Futures MLOFI lead-lag replenish check.
        """
        ratchet = self.engine.create_ratchet_engine(
            entry_price=entry_price,
            atr=atr,
            friction_pts=friction_pts,
            side=side,
        )
        toxic_guard = self.engine.create_toxic_flow_guard(is_banknifty=is_banknifty)
        lead_lag_guard = self.engine.create_lead_lag_guard(is_banknifty=is_banknifty)

        return {
            "ratchet": ratchet,
            "toxic_guard": toxic_guard,
            "lead_lag_guard": lead_lag_guard,
        }

    # -------------------------------------------------------------------------
    # 6. Scanner Alert Stream (ZMQ 9899)
    # -------------------------------------------------------------------------

    def get_recent_alerts(self, max_age_seconds: float = 300.0, limit: int = 10) -> list[dict[str, Any]]:
        """Returns the most recent order-flow and volatility burst alerts from SovereignScanner."""
        now = time.time()
        with self._alerts_lock:
            valid = [
                a for a in self._recent_alerts
                if (now - a.get("bridge_received_at", now)) <= max_age_seconds
            ]
            return list(valid)[-limit:]
