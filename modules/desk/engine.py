"""modules.desk.engine — High-Speed Telemetry, Freshness Guard & Statutory Fee Engine.

Gate 1 of Capital Hopper AI Trading System:
1. Shared Memory (/dev/shm) Hot Pulse Reader:
   - Sub-millisecond reads from shared memory with seamless fallback to disk.
2. Microsecond Freshness Guard:
   - Invariant: age <= 15.0s. Fails close immediately if pulse is stale or missing.
3. Volatility Floor & Ceiling Guard:
   - Invariant: 10.5 <= India VIX <= 28.0.
   - Blocks option buying in dead volatility (theta drag) and extreme tail risk (IV crush).
4. Collision Mutex:
   - Verifies SmartTrading/desk read-only sqlite database to prevent collisions or opposing trades.
5. Micro-Rupee Statutory Ledger:
   - Computes exact Indian tax schedule (Zerodha April 2026: Brokerage ₹20, STT 0.1%, Exchange 0.0505%, GST 18%, Stamp Duty 0.003%, SEBI ₹10/Cr).
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

logger = logging.getLogger("ModuleDesk")
IST = ZoneInfo("Asia/Kolkata")


@dataclass
class DeskPulse:
    """Represents a snapshot of real-time market telemetry from SmartTrading/desk."""
    timestamp: float
    iso_time: str
    age_seconds: float
    is_fresh: bool
    nifty_ltp: float
    banknifty_ltp: float
    india_vix: float
    macro_regime: str            # BULLISH_SQUEEZE, BEARISH_LIQUIDATION, NEUTRAL, MEAN_REVERSION
    macro_confidence: float      # -1.0 to +1.0
    vix_regime: str              # COMPRESSED_LOW_VOL, NORMAL_EXPANSION, ELEVATED_VOL, EXTREME_TAIL_RISK
    is_vix_viable: bool          # True if 10.5 <= VIX <= 28.0
    open_desk_symbols: List[str] # Active symbols held by desk
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class FrictionEstimate:
    """Exact statutory fee and friction breakdown under Indian regulatory code."""
    entry_price: float
    exit_price: float
    qty: int
    gross_turnover: float
    brokerage: float             # ₹20/order -> ₹40 round-trip
    stt: float                   # 0.1% on sell side turnover
    exchange_charges: float      # 0.0505% on both sides
    sebi_charges: float          # ₹10 per crore (0.0001%)
    stamp_duty: float            # 0.003% on buy side
    gst: float                   # 18% on (brokerage + exchange + sebi)
    total_friction: float
    friction_per_share: float
    breakeven_exit_price: float
    hurdle_3x_pts: float         # Minimum move required to make 3x friction

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DeskPermissionResult:
    """Output of Gate 1 permission and health check."""
    permitted: bool
    symbol: str
    direction: str               # CE or PE
    status: str                  # PERMITTED, STALE_PULSE_LOCKOUT, VIX_TOO_LOW_VETO, VIX_TAIL_RISK_LOCKOUT, DESK_COLLISION_VETO, MACRO_TIDE_CONFLICT
    reason: str
    pulse: Optional[DeskPulse]
    friction: Optional[FrictionEstimate] = None
    reasons: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "permitted": self.permitted,
            "symbol": self.symbol,
            "direction": self.direction,
            "status": self.status,
            "reason": self.reason,
            "pulse": self.pulse.to_dict() if self.pulse else None,
            "friction": self.friction.to_dict() if self.friction else None,
            "reasons": self.reasons,
        }


class DeskTelemetryEngine:
    """
    Gate 1: Autonomous Desk Telemetry, Shared Memory Reader & Micro-Rupee Ledger.
    """

    DEFAULT_SHM_LOCATIONS = [
        Path("/dev/shm/smart_trading/pulse.json"),
        Path("/dev/shm/desk_pulse.json"),
        Path("/home/vvd/prakash/Trading-System/SmartTrading/data/desk_pulse.json"),
        Path("/home/vvd/prakash/Trading-System/SmartTrading/desk/data/desk_pulse.json"),
        Path("/tmp/desk_pulse.json"),
    ]

    DEFAULT_MASTER_DB_PATHS = [
        Path("/home/vvd/prakash/Trading-System/SmartTrading/desk/data/database/smart_trading.db"),
        Path("/home/vvd/prakash/Trading-System/SmartTrading/data/database/smart_trading.db"),
        Path("/dev/shm/smart_trading/smart_trading.db"),
    ]

    def __init__(
        self,
        pulse_path: Optional[Path] = None,
        master_db_path: Optional[Path] = None,
        max_pulse_age_seconds: float = 15.0,
        min_vix: float = 10.5,
        max_vix: float = 28.0,
        bridge: Optional[Any] = None,
    ) -> None:
        self.bridge = bridge
        self.pulse_path = pulse_path
        self.master_db_path = master_db_path
        self.max_pulse_age_seconds = float(max_pulse_age_seconds)
        self.min_vix = float(min_vix)
        self.max_vix = float(max_vix)

    def resolve_pulse_file(self) -> Optional[Path]:
        """Finds the most accessible pulse file, favoring /dev/shm RAM."""
        if self.pulse_path and self.pulse_path.exists():
            return self.pulse_path
        for candidate in self.DEFAULT_SHM_LOCATIONS:
            if candidate.exists():
                return candidate
        return None

    def resolve_master_db(self) -> Optional[Path]:
        """Resolves the desk master sqlite database for collision checks."""
        if self.master_db_path and self.master_db_path.exists():
            return self.master_db_path
        for candidate in self.DEFAULT_MASTER_DB_PATHS:
            if candidate.exists():
                return candidate
        return None

    def _classify_vix(self, vix: float) -> Tuple[str, bool]:
        if vix < self.min_vix:
            return "COMPRESSED_LOW_VOL", False
        if vix <= 22.0:
            return "NORMAL_EXPANSION", True
        if vix <= self.max_vix:
            return "ELEVATED_VOL", True
        return "EXTREME_TAIL_RISK", False

    def calculate_friction_2026(
        self,
        entry_price: float,
        exit_price: float,
        qty: int,
    ) -> FrictionEstimate:
        """April 2026 NSE F&O statutory fee breakdown (STT 0.15% sell, NSE 0.03553%, Rs 20/leg brokerage)."""
        buy_val = float(entry_price) * qty
        sell_val = float(exit_price) * qty
        gross_turnover = buy_val + sell_val
        brokerage = 40.0
        stt = sell_val * 0.0015
        exchange_charges = gross_turnover * 0.0003553
        sebi_charges = gross_turnover * 0.000001
        stamp_duty = buy_val * 0.00003
        gst = (brokerage + exchange_charges + sebi_charges) * 0.18
        total_friction = round(brokerage + stt + exchange_charges + sebi_charges + stamp_duty + gst, 2)
        fps = round(total_friction / max(1, qty), 4)
        return FrictionEstimate(
            entry_price=entry_price,
            exit_price=exit_price,
            qty=qty,
            gross_turnover=round(gross_turnover, 2),
            brokerage=brokerage,
            stt=round(stt, 2),
            exchange_charges=round(exchange_charges, 2),
            sebi_charges=round(sebi_charges, 2),
            stamp_duty=round(stamp_duty, 2),
            gst=round(gst, 2),
            total_friction=total_friction,
            friction_per_share=fps,
            breakeven_exit_price=round(entry_price + fps, 2),
            hurdle_3x_pts=round(fps * 3.0, 2),
        )

    def get_open_desk_symbols(self) -> List[str]:
        """Reads open positions directly from desk SQLite database (and optional bridge) without mutation."""
        symbols: List[str] = []
        db_path = self.resolve_master_db()
        if db_path and db_path.exists():
            try:
                conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
                cursor = conn.cursor()
                for table_name, col_name in (
                    ("positions", "underlying"),
                    ("paper_trades", "ticker"),
                    ("live_trades", "ticker"),
                ):
                    try:
                        cursor.execute(
                            f"SELECT DISTINCT {col_name} FROM {table_name} WHERE status IN ('OPEN', 'ACTIVE', 'TRIGGERED')"
                        )
                        for r in cursor.fetchall():
                            if r[0]:
                                sym = str(r[0]).upper().strip()
                                if sym not in symbols:
                                    symbols.append(sym)
                    except sqlite3.OperationalError:
                        continue
                conn.close()
            except Exception as exc:
                logger.debug("Non-critical collision query note: %s", exc)

        if self.bridge is not None and hasattr(self.bridge, "get_open_positions"):
            try:
                for pos in self.bridge.get_open_positions() or []:
                    sym = str(pos.get("underlying") or pos.get("ticker") or pos.get("symbol") or "").upper().strip()
                    if sym and sym not in symbols:
                        symbols.append(sym)
            except Exception as exc:
                logger.debug("Bridge open positions fallback note: %s", exc)
        return symbols

    @staticmethod
    def _extract_macro_fields(raw_data: Dict[str, Any]) -> Tuple[float, float, float, str, float]:
        """Extracts `(vix, nifty, bnf, regime, conf)` from nested Desk schema with legacy flat fallback."""
        macro_tide = raw_data.get("macro_tide") if isinstance(raw_data.get("macro_tide"), dict) else {}
        nifty_tide = macro_tide.get("NIFTY") if isinstance(macro_tide.get("NIFTY"), dict) else {}
        bnf_tide = macro_tide.get("BANKNIFTY") if isinstance(macro_tide.get("BANKNIFTY"), dict) else {}
        vix_tide = macro_tide.get("INDIA_VIX") if isinstance(macro_tide.get("INDIA_VIX"), dict) else {}
        frontier = raw_data.get("frontier") if isinstance(raw_data.get("frontier"), dict) else {}

        # NEVER default VIX to a hardcoded 14.5: a silent fake number is worse than an offline flag.
        vix = float(vix_tide.get("ltp") or raw_data.get("india_vix") or raw_data.get("vix") or 0.0)
        nifty = float(
            nifty_tide.get("spot") or raw_data.get("nifty_ltp") or raw_data.get("nifty") or raw_data.get("spot") or 0.0
        )
        bnf = float(
            bnf_tide.get("spot") or raw_data.get("banknifty_ltp") or raw_data.get("banknifty") or raw_data.get("bnf_spot") or 0.0
        )
        regime = str(
            frontier.get("regime")
            or raw_data.get("macro_regime")
            or raw_data.get("regime")
            or ("UNKNOWN_OFFLINE" if vix <= 0.0 else "NEUTRAL")
        ).upper()
        conf = float(raw_data.get("macro_confidence", raw_data.get("confidence", 0.0)) or 0.0)
        return vix, nifty, bnf, regime, conf

    def _pulse_from_bridge(self, now: float) -> Optional[DeskPulse]:
        """Reads live/cached Desk telemetry via common.connector.DeskBridge when pulse file is absent."""
        if self.bridge is None or not hasattr(self.bridge, "get_market_pulse"):
            return None
        try:
            raw_data = self.bridge.get_market_pulse() or {}
        except Exception as exc:
            logger.debug("DeskBridge pulse fetch failed: %s", exc)
            return None

        if not raw_data or str(raw_data.get("status", "")).upper() in ("DISCONNECTED", "NO_FILE", "ERROR"):
            return None

        ts = float(raw_data.get("timestamp", raw_data.get("ts", 0.0)) or 0.0)
        if ts <= 0:
            return None

        age_ts = max(0.0, round(now - ts, 3))
        if "shm_age_sec" in raw_data:
            shm_age = float(raw_data.get("shm_age_sec", 999.0) or 999.0)
            is_live = bool(raw_data.get("is_market_live", False))
            if not is_live or shm_age > self.max_pulse_age_seconds:
                is_fresh = False
                age = max(shm_age, age_ts)
            else:
                age = min(shm_age, age_ts)
                is_fresh = age <= self.max_pulse_age_seconds
        else:
            age = age_ts
            is_fresh = age <= self.max_pulse_age_seconds

        vix, nifty, bnf, regime, conf = self._extract_macro_fields(raw_data)
        # A zero/absent VIX from a "fresh" bridge means the schema was unreadable -> fail closed.
        if vix <= 0.0:
            is_fresh = False
            age = float("inf")
        vix_regime, is_vix_viable = self._classify_vix(vix)
        return DeskPulse(
            timestamp=ts,
            iso_time=datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(IST).isoformat(),
            age_seconds=age,
            is_fresh=is_fresh,
            nifty_ltp=nifty,
            banknifty_ltp=bnf,
            india_vix=vix,
            macro_regime=regime,
            macro_confidence=conf,
            vix_regime=vix_regime,
            is_vix_viable=is_vix_viable,
            open_desk_symbols=self.get_open_desk_symbols(),
            metadata={
                "source": "desk_bridge",
                "daily_regime": raw_data.get("daily_regime"),
                "frontier": raw_data.get("frontier"),
                "journal": raw_data.get("journal"),
            },
        )

    def read_pulse(self, now_timestamp: Optional[float] = None) -> DeskPulse:
        """
        Reads market telemetry pulse and performs sub-second freshness verification.
        Fails close if pulse file is missing or age exceeds max_pulse_age_seconds.
        """
        now = now_timestamp if now_timestamp is not None else time.time()
        pulse_file = self.resolve_pulse_file()

        if not pulse_file or not pulse_file.exists():
            if self.pulse_path is None:
                bridge_pulse = self._pulse_from_bridge(now)
                if bridge_pulse is not None:
                    return bridge_pulse
            # Missing pulse -> fail close
            return DeskPulse(
                timestamp=0.0,
                iso_time=datetime.fromtimestamp(0, tz=timezone.utc).isoformat(),
                age_seconds=float("inf"),
                is_fresh=False,
                nifty_ltp=0.0,
                banknifty_ltp=0.0,
                india_vix=0.0,
                macro_regime="UNKNOWN_OFFLINE",
                macro_confidence=0.0,
                vix_regime="OFFLINE",
                is_vix_viable=False,
                open_desk_symbols=self.get_open_desk_symbols(),
                metadata={"error": "PULSE_FILE_NOT_FOUND"},
            )

        try:
            with open(pulse_file, "r", encoding="utf-8") as f:
                raw_data = json.load(f)

            ts = float(raw_data.get("timestamp", raw_data.get("time", 0.0)))
            if ts <= 0:
                mtime = pulse_file.stat().st_mtime
                ts = mtime

            age = max(0.0, round(now - ts, 3))
            is_fresh = age <= self.max_pulse_age_seconds

            vix, nifty, bnf, regime, conf = self._extract_macro_fields(raw_data)
            # A missing VIX must never masquerade as a live 14.5 reading.
            if vix <= 0.0:
                is_fresh = False
                age = float("inf")

            vix_regime, is_vix_viable = self._classify_vix(vix)

            open_symbols = raw_data.get("open_desk_symbols")
            if open_symbols is None:
                open_symbols = self.get_open_desk_symbols()

            iso_t = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(IST).isoformat()

            return DeskPulse(
                timestamp=ts,
                iso_time=iso_t,
                age_seconds=age,
                is_fresh=is_fresh,
                nifty_ltp=nifty,
                banknifty_ltp=bnf,
                india_vix=vix,
                macro_regime=regime,
                macro_confidence=conf,
                vix_regime=vix_regime,
                is_vix_viable=is_vix_viable,
                open_desk_symbols=list(open_symbols),
                metadata=raw_data,
            )

        except Exception as exc:
            logger.warning("Error reading desk pulse from %s: %s", pulse_file, exc)
            return DeskPulse(
                timestamp=0.0,
                iso_time=datetime.fromtimestamp(0, tz=timezone.utc).isoformat(),
                age_seconds=float("inf"),
                is_fresh=False,
                nifty_ltp=0.0,
                banknifty_ltp=0.0,
                india_vix=0.0,
                macro_regime="CORRUPTED_FEED",
                macro_confidence=0.0,
                vix_regime="OFFLINE",
                is_vix_viable=False,
                open_desk_symbols=[],
                metadata={"error": str(exc)},
            )

    def calculate_friction(
        self,
        entry_price: float,
        exit_price: float,
        qty: int,
        direction: str = "BUY",
    ) -> FrictionEstimate:
        """
        Calculates exact micro-rupee friction under Indian April 2026 tax schedule:
        - Brokerage: ₹20 per executed order (₹40 round-trip).
        - STT: 0.1% on sell side turnover for option contracts.
        - Exchange charges: 0.0505% on both buy & sell premium turnover.
        - SEBI turnover charges: ₹10 per crore (0.0001%).
        - Stamp duty: 0.003% on buy side premium.
        - GST: 18% on (Brokerage + Exchange turnover charges + SEBI charges).
        """
        entry_turnover = float(entry_price * qty)
        exit_turnover = float(exit_price * qty)
        gross_turnover = entry_turnover + exit_turnover

        # 1. Brokerage
        brokerage = 40.0  # ₹20 entry + ₹20 exit

        # 2. STT (0.1% on sell side)
        sell_turnover = exit_turnover if direction == "BUY" else entry_turnover
        stt = round(sell_turnover * 0.001, 2)

        # 3. Exchange Turnover Charges (0.0505% on both legs)
        exchange_charges = round(gross_turnover * 0.000505, 2)

        # 4. SEBI Charges (₹10 / crore)
        sebi_charges = round(gross_turnover * 0.000001, 2)

        # 5. Stamp Duty (0.003% on buy side)
        buy_turnover = entry_turnover if direction == "BUY" else exit_turnover
        stamp_duty = round(buy_turnover * 0.00003, 2)

        # 6. GST (18% on Brokerage + Exchange + SEBI)
        taxable_services = brokerage + exchange_charges + sebi_charges
        gst = round(taxable_services * 0.18, 2)

        total_friction = round(brokerage + stt + exchange_charges + sebi_charges + stamp_duty + gst, 2)
        friction_per_share = round(total_friction / max(1, qty), 3)

        if direction == "BUY":
            breakeven = round(entry_price + friction_per_share, 2)
            hurdle_3x = round(friction_per_share * 3.0, 2)
        else:
            breakeven = round(entry_price - friction_per_share, 2)
            hurdle_3x = round(friction_per_share * 3.0, 2)

        return FrictionEstimate(
            entry_price=entry_price,
            exit_price=exit_price,
            qty=qty,
            gross_turnover=round(gross_turnover, 2),
            brokerage=brokerage,
            stt=stt,
            exchange_charges=exchange_charges,
            sebi_charges=sebi_charges,
            stamp_duty=stamp_duty,
            gst=gst,
            total_friction=total_friction,
            friction_per_share=friction_per_share,
            breakeven_exit_price=breakeven,
            hurdle_3x_pts=hurdle_3x,
        )

    def evaluate_permission(
        self,
        symbol: str,
        direction: str,
        candidate_conviction: float = 0.0,
        now_timestamp: Optional[float] = None,
    ) -> DeskPermissionResult:
        """
        Gate 1 Master Gate: Evaluates telemetry freshness, VIX viability, macro tide, and collision mutex.
        """
        pulse = self.read_pulse(now_timestamp=now_timestamp)
        sym = symbol.upper().strip()
        dir_clean = direction.upper().strip()
        reasons: List[str] = []

        # 1. Freshness Check
        if not pulse.is_fresh:
            msg = f"Stale desk pulse feed: age {pulse.age_seconds:.1f}s > {self.max_pulse_age_seconds:.1f}s"
            reasons.append(msg)
            return DeskPermissionResult(
                permitted=False,
                symbol=sym,
                direction=dir_clean,
                status="STALE_PULSE_LOCKOUT",
                reason=msg,
                pulse=pulse,
                reasons=reasons,
            )

        # 2. Volatility Floor & Ceiling Check
        if pulse.india_vix < self.min_vix:
            msg = f"India VIX {pulse.india_vix:.2f} < {self.min_vix:.1f} (Theta decay drag dominates option premium)"
            reasons.append(msg)
            return DeskPermissionResult(
                permitted=False,
                symbol=sym,
                direction=dir_clean,
                status="VIX_TOO_LOW_VETO",
                reason=msg,
                pulse=pulse,
                reasons=reasons,
            )

        if pulse.india_vix > self.max_vix:
            msg = f"India VIX {pulse.india_vix:.2f} > {self.max_vix:.1f} (Extreme tail risk / IV crush hazard)"
            reasons.append(msg)
            return DeskPermissionResult(
                permitted=False,
                symbol=sym,
                direction=dir_clean,
                status="VIX_TAIL_RISK_LOCKOUT",
                reason=msg,
                pulse=pulse,
                reasons=reasons,
            )

        # 3. Collision Mutex Check
        if sym in pulse.open_desk_symbols:
            msg = f"Symbol {sym} already active in SmartTrading/desk positions. Mutex lockout active."
            reasons.append(msg)
            return DeskPermissionResult(
                permitted=False,
                symbol=sym,
                direction=dir_clean,
                status="DESK_COLLISION_VETO",
                reason=msg,
                pulse=pulse,
                reasons=reasons,
            )

        # 4. Macro Tide Alignment Check
        # Under BEARISH_LIQUIDATION, CE trades are locked out unless candidate conviction >= 0.75
        if pulse.macro_regime == "BEARISH_LIQUIDATION" and dir_clean == "CE":
            if candidate_conviction < 0.75:
                msg = f"Macro tide is BEARISH_LIQUIDATION. CE trades prohibited unless conviction >= 0.75 (got {candidate_conviction:.2f})"
                reasons.append(msg)
                return DeskPermissionResult(
                    permitted=False,
                    symbol=sym,
                    direction=dir_clean,
                    status="MACRO_TIDE_CONFLICT",
                    reason=msg,
                    pulse=pulse,
                    reasons=reasons,
                )

        # Under BULLISH_SQUEEZE, PE trades are locked out unless candidate conviction <= -0.75
        if pulse.macro_regime == "BULLISH_SQUEEZE" and dir_clean == "PE":
            if candidate_conviction > -0.75:
                msg = f"Macro tide is BULLISH_SQUEEZE. PE trades prohibited unless conviction <= -0.75 (got {candidate_conviction:.2f})"
                reasons.append(msg)
                return DeskPermissionResult(
                    permitted=False,
                    symbol=sym,
                    direction=dir_clean,
                    status="MACRO_TIDE_CONFLICT",
                    reason=msg,
                    pulse=pulse,
                    reasons=reasons,
                )

        reasons.append(f"Desk Gate 1 passed: Pulse age {pulse.age_seconds:.1f}s, VIX {pulse.india_vix:.2f}, Regime {pulse.macro_regime}")
        return DeskPermissionResult(
            permitted=True,
            symbol=sym,
            direction=dir_clean,
            status="PERMITTED",
            reason="Desk Gate 1 telemetry, freshness, volatility and collision checks passed.",
            pulse=pulse,
            reasons=reasons,
        )
