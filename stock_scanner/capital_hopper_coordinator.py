"""capital_hopper_coordinator.py — Thin Orchestrator for Capital Hopper.

Dual-Mode Architecture (PAPER and LIVE compatible):
1. Desk Market Tide sensor (read-only /dev/shm).
2. Adaptive Volatility Compression (Absolute Ribbon Width <= 0.35 ATR, Z_VWAP <= 1.2).
3. Aggressor-Inferred Derivative Positioning Score (Full 4x2 matrix, |Delta_OI| * S, residual price drift).
4. Calendar-driven contract expiry restrictions:
   - Single-stock options expire on Last Tuesday of month (or prior trading day if holiday).
   - E-4 Physical Delivery protection: reject contracts with <= 4 trading days.
   - Forced E-5 time-stop: square off open positions at 15:10 IST prior to delivery margin escalation.
5. Synthetic Spot-Triggered Execution via BaseExecutionBroker (toggles seamlessly between PaperExecutionBroker and LiveKiteExecutionBroker).
6. Tiered profit ratchets with exact 3-order fee reconciliation (STT rounded half-up per order = ₹198.19).
7. Thread-safe in-memory mutex recovered from active SQLite open positions.

Design Invariants:
- Zero Desk file mutations: read-only integration via DeskBridge.
- Zero duplicate calculations: delegates math to TradingCalcy, TechnicalLensEngine, and OptionsAnalyticsEngine.
"""
from __future__ import annotations

from decimal import Decimal as D, ROUND_HALF_UP
import json
import logging
import math
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

import sys

# Ensure Trading-System root and local execution modules are discoverable
TS_ROOT = Path(__file__).resolve().parents[2]
EXEC_ROOT = Path(__file__).resolve().parents[1] / "execution"
if str(TS_ROOT) not in sys.path:
    sys.path.insert(0, str(TS_ROOT))
if str(EXEC_ROOT) not in sys.path:
    sys.path.insert(0, str(EXEC_ROOT))

import desk_pin  # noqa: E402

desk_pin.seal()  # desk math comes from vendor/desk_snapshot, not the live SmartTrading tree

from common.connector.desk_bridge import DeskBridge  # noqa: E402
from common.connector.desk_engine import TradingCalcy  # noqa: E402
from broker_execution import (
    BaseExecutionBroker,
    PaperExecutionBroker,
    LiveKiteExecutionBroker,
    get_execution_broker,
    round_nse_tick,
)
from live_kite_feed import LiveKiteFeed
from options_analytics import NuvamaOptionsEngine, OptionStrikeData
from paper_ledger import AIPaperLedger
from technical_lens import TechnicalLensEngine
from trading_policy import TradingPolicy, get_trading_policy

# Canonical Modular 5-Gate Subpackage Engines
from modules.varuma import VarumaEngine, VarumaSelectionResult
from modules.desk import DeskEngine, DeskTelemetryEngine, DeskPulseResult
from modules.coiled_ema import CoiledEMAEngine, CoiledEMAEvaluation
from modules.sensibull import SensibullEngine, SensibullAnalysisResult
from modules.execution import SyntheticExecutionEngine, ExecutionEngine

logger = logging.getLogger("CapitalHopperCoordinator")
IST = ZoneInfo("Asia/Kolkata")

# The autonomous Capital Hopper contradicts the EXTERNAL_CIO_ONLY authority contract in
# strategy.yaml (it can size and execute a trade with no agent decision). It therefore stays
# DISABLED unless an operator explicitly turns it on for a dedicated experiment.
AUTONOMOUS_FLAG_ENV = "AUTONOMOUS_CAPITAL_HOPPER_ENABLED"


def autonomous_capital_hopper_enabled() -> bool:
    """True only when the environment explicitly enables autonomous entries (default: OFF)."""
    return str(os.environ.get(AUTONOMOUS_FLAG_ENV, "")).strip().lower() in (
        "true",
        "1",
        "yes",
        "on",
    )


@dataclass
class CandidateEvaluation:
    symbol: str
    spot_price: float
    vwap: float
    z_vwap: float
    atr_5m: float
    ribbon_width_atr: float
    is_compressed: bool
    is_overextended: bool
    is_fan_opening: bool
    timestamp_epoch: float = field(default_factory=time.time)


@dataclass
class PositioningProxyResult:
    symbol: str
    strike: float
    call_state: str           # LONG_BUILDUP, SHORT_BUILDUP, SHORT_COVERING, LONG_UNWINDING, AMBIGUOUS
    put_state: str            # LONG_BUILDUP, SHORT_BUILDUP, SHORT_COVERING, LONG_UNWINDING, AMBIGUOUS
    net_inferred_delta_flow: float  # In underlying share equivalents
    net_inferred_lots_flow: float   # Normalized by lot size
    call_wall_strike: float
    put_wall_strike: float
    headroom_to_call_wall: float
    is_viable_asymmetry: bool
    raw_observations: Dict[str, Any] = field(default_factory=dict)


@dataclass
class SyntheticOrderPlan:
    underlying: str
    target_contract: str
    spot_ceiling: float
    option_type: str
    lot_size: int
    lots: int
    quantity: int
    reference_ask: float
    authorized_limit_price: float
    stop_loss_spot: float
    stop_loss_option: float
    target_option: float
    stt_hurdle_pts: float
    expiry_date: str
    thesis: str
    created_at_epoch: float = field(default_factory=time.time)


class CapitalHopperCoordinator:
    """Decoupled coordinator for autonomous Capital Hopper execution.

    Spring Boot-style profile architecture:
    - Single Source of Truth (SSOT) is strategy.yaml (external_cio_authority.target_venue = "PAPER" | "LIVE").
    - Changing target_venue in strategy.yaml instantly toggles the broker across the entire system.
    - Zero code changes required when transitioning from paper testing to live execution.
    """

    def __init__(
        self,
        policy: Optional[TradingPolicy] = None,
        bridge: Optional[DeskBridge] = None,
        feed: Optional[LiveKiteFeed] = None,
        ledger: Optional[AIPaperLedger] = None,
        broker: Optional[BaseExecutionBroker] = None,
        mode: Optional[str] = None,  # Optional programmatic override; defaults to strategy.yaml
    ) -> None:
        # 0. Hard authority gate: no autonomous exposure while the flag is off (the default).
        if not autonomous_capital_hopper_enabled():
            raise RuntimeError(
                "CapitalHopperCoordinator is DISABLED: an autonomous entry path contradicts the "
                "EXTERNAL_CIO_ONLY authority contract. Set "
                f"{AUTONOMOUS_FLAG_ENV}=true to run it in an isolated experiment."
            )

        # 1. Single Source of Truth: load policy from strategy.yaml
        self.policy = policy or get_trading_policy()

        # 2. Resolve active venue from strategy.yaml unless explicitly overridden
        active_venue = (mode or getattr(self.policy, "target_venue", "PAPER")).strip().upper()
        if active_venue not in ("PAPER", "LIVE"):
            raise ValueError(
                f"Invalid execution mode '{active_venue}'. Expected 'PAPER' or 'LIVE' (configured in strategy.yaml)."
            )
        self.mode = active_venue

        self.bridge = bridge or DeskBridge(auto_start=False)
        self.feed = feed or LiveKiteFeed(bridge=self.bridge)
        self.ledger = ledger or AIPaperLedger()

        # 3. Spring Boot @Profile equivalent broker resolution
        if broker:
            self.broker = broker
        else:
            force_paper = (self.mode == "PAPER")
            self.broker = get_execution_broker(
                policy=self.policy,
                ledger=self.ledger,
                feed=self.feed,
                force_paper=force_paper,
            )

        # Thread-safe in-memory mutex locks for active trades and pending triggers
        self._mutex_lock = threading.Lock()
        self._trigger_locked_symbols: Set[str] = set()
        self.active_position: Optional[Dict[str, Any]] = None

        # Rebuild mutex from active open positions in SQLite ledger on startup
        try:
            open_trades = self.ledger.get_open_trades()
            for t in open_trades:
                sym = t.get("underlying") or t.get("symbol")
                if sym:
                    self._trigger_locked_symbols.add(sym.upper())
        except Exception as exc:
            logger.warning("Could not rebuild locked symbols from ledger: %s", exc)

        # Load instrument master catalog for calendar-driven expiry
        self._catalog_raw: List[Dict[str, Any]] = []
        self._load_master_catalog()

        # Instantiate Canonical Modular Sub-Package Engines
        self.varuma_engine = VarumaEngine()
        self.desk_telemetry = DeskTelemetryEngine(bridge=self.bridge)
        self.coiled_engine = CoiledEMAEngine()
        self.sensibull_engine = SensibullEngine()
        self.execution_engine = SyntheticExecutionEngine()

    def _load_master_catalog(self) -> None:
        try:
            catalog_path = self.bridge.get_master_instruments_path()
            if catalog_path.exists():
                with open(catalog_path, encoding="utf-8") as f:
                    data = json.load(f)
                self._catalog_raw = data.get("raw", []) if isinstance(data, dict) else data
        except Exception as exc:
            logger.warning("Could not pre-load master catalog: %s", exc)

    # -------------------------------------------------------------------------
    # 0. Autonomous End-to-End Pipeline Orchestration (Gate 0 -> Gate 5)
    # -------------------------------------------------------------------------
    def run_autonomous_cycle(
        self,
        symbol: str,
        price_history: List[float],
        high_history: Optional[List[float]] = None,
        low_history: Optional[List[float]] = None,
        volume_history: Optional[List[int]] = None,
        option_chain: Optional[List[Dict[str, Any]]] = None,
        spot_price: Optional[float] = None,
        today_results_blacklist: Optional[Set[str]] = None,
    ) -> Dict[str, Any]:
        """
        Executes the full, autonomous 5-gate pipeline in deterministic sequence:
        - Gate 0: Varuma & Day T=0 Earnings Blackout Guard (zero hammering)
        - Gate 1: Desk Macro Tide & Collision Mutex Guard
        - Gate 2: 9/20/40 Coiled EMA Ribbon Compression & Overextension Sensor
        - Gate 3: Sensibull Dealer Matrix & Gamma Wall Headroom Veto
        - Gate 4: Synthetic Spot-Triggered Order Plan Formulation
        - Gate 5: Execution Verification & Profit Ratchet FSM
        """
        sym = symbol.strip().upper()
        current_px = spot_price or (price_history[-1] if price_history else 0.0)

        # Gate 0: Smart T=0 Earnings Blackout Veto
        blacklist = today_results_blacklist or getattr(self.varuma_engine, "today_event_blacklist", set())
        if sym in blacklist:
            return {
                "status": "REJECTED",
                "gate": "GATE_0_VARUMA",
                "reason": "Earnings Event Day (T=0) Veto: Avoid uninsurable jump-diffusion, wide spreads, and announcement volatility",
                "symbol": sym,
            }

        # Gate 1: Desk Macro Tide & Collision Mutex
        tide = self.get_market_tide()
        if not tide.get("is_safe", False):
            return {
                "status": "REJECTED",
                "gate": "GATE_1_DESK",
                "reason": f"Desk Market Tide Unsafe (toxic={tide.get('toxic_flow')}, shm_age={tide.get('shm_age_sec')}s)",
                "symbol": sym,
            }

        with self._mutex_lock:
            if sym in self._trigger_locked_symbols:
                return {
                    "status": "REJECTED",
                    "gate": "GATE_1_DESK_MUTEX",
                    "reason": f"Collision Mutex: Active position or trigger lock exists for {sym}",
                    "symbol": sym,
                }

        # Gate 2: Coiled EMA Evaluation
        eval_cand = self.evaluate_coiled_candidate(
            symbol=sym,
            price_history=price_history,
            high_history=high_history,
            low_history=low_history,
            volume_history=volume_history,
        )
        if not eval_cand:
            return {
                "status": "REJECTED",
                "gate": "GATE_2_COILED_EMA",
                "reason": "Insufficient price history (< 40 bars)",
                "symbol": sym,
            }
        if not eval_cand.is_compressed:
            return {
                "status": "REJECTED",
                "gate": "GATE_2_COILED_EMA",
                "reason": f"Ribbon not compressed ({eval_cand.ribbon_width_atr:.3f} > 0.35 ATR)",
                "symbol": sym,
            }
        if eval_cand.is_overextended:
            return {
                "status": "REJECTED",
                "gate": "GATE_2_COILED_EMA",
                "reason": f"Climax Overextension Veto (Z_VWAP {eval_cand.z_vwap:.2f} > 1.20 ATR)",
                "symbol": sym,
            }

        # Gate 3: Sensibull Option Analytics (if chain supplied)
        sensi_res = None
        if option_chain:
            strikes_data = [
                OptionStrikeData(
                    strike=float(s.get("strike", 0.0)),
                    ce_oi=int(s.get("ce_oi", 0)),
                    pe_oi=int(s.get("pe_oi", 0)),
                    ce_oi_change=int(s.get("ce_oi_change", 0)),
                    pe_oi_change=int(s.get("pe_oi_change", 0)),
                    ce_ltp=float(s.get("ce_ltp", 0.0)),
                    pe_ltp=float(s.get("pe_ltp", 0.0)),
                    ce_prev_close=float(s.get("ce_prev_close", 0.0)),
                    pe_prev_close=float(s.get("pe_prev_close", 0.0)),
                    ce_delta=float(s.get("ce_delta", 0.50)),
                    pe_delta=float(s.get("pe_delta", -0.50)),
                )
                for s in option_chain
            ]
            sensi_res = self.sensibull_engine.analyze(
                symbol=sym,
                spot_price=current_px,
                spot_prev_close=price_history[-2] if len(price_history) >= 2 else current_px,
                strikes=strikes_data,
                atr_5m=eval_cand.atr_5m,
            )
            if not sensi_res.is_viable:
                return {
                    "status": "REJECTED",
                    "gate": "GATE_3_SENSIBULL",
                    "reason": f"Sensibull Veto: {', '.join(sensi_res.reasons)}",
                    "symbol": sym,
                }

        # Gate 4: Synthetic Spot Trigger Boundaries
        direction = "CE" if eval_cand.is_fan_opening else ("PE" if eval_cand.z_vwap < 0 else "CE")
        effective_atr = max(eval_cand.atr_5m, current_px * 0.001)
        barrier_mult = 0.20 * effective_atr
        spot_barrier = current_px + barrier_mult if direction == "CE" else current_px - barrier_mult
        spot_sl = current_px - (1.0 * effective_atr) if direction == "CE" else current_px + (1.0 * effective_atr)

        return {
            "status": "QUALIFIED",
            "gate": "PIPELINE_COMPLETE",
            "symbol": sym,
            "direction": direction,
            "spot_price": current_px,
            "spot_trigger": round(spot_barrier, 2),
            "spot_stop_loss": round(spot_sl, 2),
            "ribbon_width_atr": eval_cand.ribbon_width_atr,
            "z_vwap": eval_cand.z_vwap,
            "sensibull_viable": sensi_res.is_viable if sensi_res else None,
        }

    # -------------------------------------------------------------------------
    # 1. Market Tide Sensor (Desk Bridge /dev/shm)
    # -------------------------------------------------------------------------
    def get_market_tide(self) -> Dict[str, Any]:
        """Reads Desk /dev/shm memory in <0.5 ms for Nifty/BankNifty macro tide."""
        pulse = self.bridge.get_market_pulse()
        macro = pulse.get("macro_tide", {})
        nifty = macro.get("NIFTY", {}) if isinstance(macro, dict) else {}

        shm_age = float(pulse.get("shm_age_sec", 0.0) or 0.0)
        is_live = bool(pulse.get("is_market_live", True)) if "is_market_live" in pulse else (shm_age <= 15.0)

        aggressor_imb_z = float(nifty.get("aggressor_imb_z", 0.0) or pulse.get("aggressor_imb_z", 0.0) or 0.0)
        fut_ofi_z = float(nifty.get("fut_ofi_z", 0.0) or pulse.get("fut_ofi_z", 0.0) or 0.0)
        lead_lag = float(nifty.get("z_vecm_bnf", 0.0) or pulse.get("lead_lag_divergence", 0.0) or 0.0)

        explicit_toxic = bool(pulse.get("nifty_toxic_flow") or False)
        is_toxic = explicit_toxic or (aggressor_imb_z < -2.2) or (fut_ofi_z < -2.2)

        is_safe = is_live and (not is_toxic) and (lead_lag >= -0.8)
        return {
            "is_safe": is_safe,
            "toxic_flow": is_toxic,
            "lead_lag_divergence": lead_lag,
            "aggressor_imb_z": aggressor_imb_z,
            "fut_ofi_z": fut_ofi_z,
            "shm_age_sec": shm_age,
            "source": pulse.get("source", "DESK_SHM" if is_live else "UNKNOWN"),
        }

    # -------------------------------------------------------------------------
    # 2. Adaptive Compression Sensor (9/20/40 Ribbon Width)
    # -------------------------------------------------------------------------
    @staticmethod
    def calculate_ribbon_width_atr(
        ema_9: float, ema_20: float, ema_40: float, atr_5m: float, spot_price: float
    ) -> float:
        """
        Calculates the direction-agnostic Absolute Ribbon Envelope Width:
        (max(9,20,40) - min(9,20,40)) / ATR.
        """
        atr_floor = max(atr_5m, spot_price * 0.001)
        if atr_floor <= 0:
            return 999.0
        max_ema = max(ema_9, ema_20, ema_40)
        min_ema = min(ema_9, ema_20, ema_40)
        return round((max_ema - min_ema) / atr_floor, 3)

    def evaluate_coiled_candidate(
        self,
        symbol: str,
        price_history: List[float],
        high_history: Optional[List[float]] = None,
        low_history: Optional[List[float]] = None,
        volume_history: Optional[List[int]] = None,
        vwap_override: Optional[float] = None,
    ) -> Optional[CandidateEvaluation]:
        """Evaluates Absolute Ribbon Width, Volume dry-up, and Z_VWAP overextension."""
        if len(price_history) < 40:
            return None

        current_price = price_history[-1]
        tech = TechnicalLensEngine.analyze_technicals(
            symbol=symbol,
            current_price=current_price,
            price_history=price_history,
            high_history=high_history,
            low_history=low_history,
            volume_history=volume_history,
            vwap_override=vwap_override,
            require_real_history=True,
        )

        ribbon_width = self.calculate_ribbon_width_atr(
            tech.ema_9, tech.ema_20, tech.ema_40, tech.atr_5m, current_price
        )
        is_compressed = ribbon_width <= 0.35
        is_overextended = bool(tech.is_overextended)

        # Check slope fan opening: 9 EMA curling up while 20 EMA is flat/positive
        is_fan_opening = False
        if len(tech.ema_20_series) >= 6:
            ema9_prev = TechnicalLensEngine.calculate_ema(price_history[:-3], 9)
            slope_9 = (tech.ema_9 - ema9_prev) / max(tech.atr_5m, 0.01)
            slope_20 = tech.ema_20_slope_atr
            is_fan_opening = slope_9 > slope_20 >= 0.0

        return CandidateEvaluation(
            symbol=symbol.upper(),
            spot_price=current_price,
            vwap=tech.vwap,
            z_vwap=tech.z_vwap,
            atr_5m=tech.atr_5m,
            ribbon_width_atr=ribbon_width,
            is_compressed=is_compressed,
            is_overextended=is_overextended,
            is_fan_opening=is_fan_opening,
        )

    # -------------------------------------------------------------------------
    # 3. Aggressor-Inferred Positioning Proxy (Joint OI + Price + Delta)
    # -------------------------------------------------------------------------
    @staticmethod
    def classify_positioning_proxy(
        ce_oi_chg: int,
        pe_oi_chg: int,
        ce_px_chg: float,
        pe_px_chg: float,
        ce_delta: float = 0.52,
        pe_delta: float = -0.48,
        theta_decay_expected: float = 0.15,
        lot_size: int = 1,
        spot_px_chg: float = 0.0,
    ) -> Tuple[str, str, float, float]:
        """
        Mathematically consistent Dealer Net Delta Exposure proxy:
        - Full 4x2 state table with explicit sign modifiers for both Call and Put legs.
        - Uses |Delta_OI| in both legs, with S_C and S_P carrying directional sign.
        - Accounts for negative Put Delta sign convention: |Delta_P| * |OI_P| * S_P.
        - Deconfounds underlying move via residual option price change: Delta_P_opt - Delta * Delta_S.
        - Theta decay tolerance uses lot size (abs(oi_chg) < max(1, lot_size // 2)) rather than strict zero.
        """
        # Residual price change after accounting for delta expectation from underlying move
        ce_residual = round(ce_px_chg - (ce_delta * spot_px_chg), 4)
        pe_residual = round(pe_px_chg - (pe_delta * spot_px_chg), 4)

        # Theta decay tolerance: changes below half a lot are treated as non-directional noise
        oi_tolerance = max(1, lot_size // 2)

        def get_state(oi_chg: int, res_px_chg: float) -> str:
            if abs(oi_chg) < oi_tolerance and abs(res_px_chg) <= theta_decay_expected:
                return "AMBIGUOUS_THETA_DECAY"
            if oi_chg > 0:
                return "LONG_BUILDUP" if res_px_chg >= 0 else "SHORT_BUILDUP"
            elif oi_chg < 0:
                return "SHORT_COVERING" if res_px_chg >= 0 else "LONG_UNWINDING"
            return "NEUTRAL"

        ce_state = get_state(ce_oi_chg, ce_residual)
        pe_state = get_state(pe_oi_chg, pe_residual)

        # Full 4x2 Sign Table:
        # Calls: prices rising (SHORT_COVERING, LONG_BUILDUP) -> +1.0 (bullish relief / demand)
        #        prices falling (SHORT_BUILDUP, LONG_UNWINDING) -> -1.0 (bearish ceiling / drag)
        # Puts:  prices falling (SHORT_BUILDUP, LONG_UNWINDING) -> +1.0 (floor support / hedge dump -> bullish)
        #        prices rising (LONG_BUILDUP, SHORT_COVERING) -> -1.0 (hedging / support fleeing -> bearish)
        ce_sign_table = {
            "SHORT_COVERING": 1.0,
            "LONG_BUILDUP": 1.0,
            "SHORT_BUILDUP": -1.0,
            "LONG_UNWINDING": -1.0,
            "AMBIGUOUS_THETA_DECAY": 0.0,
            "NEUTRAL": 0.0,
        }
        pe_sign_table = {
            "SHORT_BUILDUP": 1.0,
            "LONG_UNWINDING": 1.0,
            "LONG_BUILDUP": -1.0,
            "SHORT_COVERING": -1.0,
            "AMBIGUOUS_THETA_DECAY": 0.0,
            "NEUTRAL": 0.0,
        }

        s_ce = ce_sign_table.get(ce_state, 0.0)
        s_pe = pe_sign_table.get(pe_state, 0.0)

        # Inferred Dealer Net Delta Flow (in underlying share equivalents):
        # |Delta_P| * |Delta_OI_P| * S_P + Delta_C * |Delta_OI_C| * S_C
        net_delta_shares = (abs(pe_delta) * abs(pe_oi_chg) * s_pe) + (ce_delta * abs(ce_oi_chg) * s_ce)
        net_delta_lots = net_delta_shares / max(1, lot_size)

        return ce_state, pe_state, round(net_delta_shares, 1), round(net_delta_lots, 1)

    def evaluate_derivative_asymmetry(
        self,
        symbol: str,
        spot_price: float,
        chain: List[OptionStrikeData],
        lot_size: int,
    ) -> Optional[PositioningProxyResult]:
        """Interrogates option chain for ATM asymmetry, Call Wall headroom, and liquidity."""
        if not chain or spot_price <= 0:
            return None

        # Resolve ATM strike
        atm_strike_obj = min(chain, key=lambda s: abs(s.strike - spot_price))
        call_wall = max(chain, key=lambda s: s.call_oi)
        put_wall = max(chain, key=lambda s: s.put_oi)

        headroom = call_wall.strike - spot_price

        # Classify positioning proxy
        ce_state, pe_state, delta_shares, delta_lots = self.classify_positioning_proxy(
            ce_oi_chg=atm_strike_obj.call_change_oi,
            pe_oi_chg=atm_strike_obj.put_change_oi,
            ce_px_chg=round(atm_strike_obj.call_ltp - (atm_strike_obj.call_bid or atm_strike_obj.call_ltp), 2),
            pe_px_chg=round(atm_strike_obj.put_ltp - (atm_strike_obj.put_ask or atm_strike_obj.put_ltp), 2),
            lot_size=lot_size,
        )

        # Liquidity check on ATM Call
        spread_pct = (
            ((atm_strike_obj.call_ask - atm_strike_obj.call_bid) / atm_strike_obj.call_ltp) * 100.0
            if (atm_strike_obj.call_ltp > 0 and atm_strike_obj.call_ask > 0)
            else 999.0
        )
        is_liquid = spread_pct <= 2.5 and (atm_strike_obj.call_oi / lot_size) >= 20  # >= 20 lots OI

        # Viable asymmetry: net delta flow > 0, headroom > 0, and liquid
        is_viable = (delta_shares > 0) and (headroom >= 0.5) and is_liquid

        return PositioningProxyResult(
            symbol=symbol.upper(),
            strike=atm_strike_obj.strike,
            call_state=ce_state,
            put_state=pe_state,
            net_inferred_delta_flow=delta_shares,
            net_inferred_lots_flow=delta_lots,
            call_wall_strike=call_wall.strike,
            put_wall_strike=put_wall.strike,
            headroom_to_call_wall=headroom,
            is_viable_asymmetry=is_viable,
            raw_observations={
                "atm_strike": atm_strike_obj.strike,
                "call_ltp": atm_strike_obj.call_ltp,
                "put_ltp": atm_strike_obj.put_ltp,
                "call_oi_shares": atm_strike_obj.call_oi,
                "put_oi_shares": atm_strike_obj.put_oi,
                "call_spread_pct": spread_pct,
            },
        )

    # -------------------------------------------------------------------------
    # 4. Calendar-Driven Contract Expiry Restrictions & Delivery Protection
    # -------------------------------------------------------------------------
    @staticmethod
    def count_trading_days(
        start_date: date,
        end_date: date,
        holidays: Optional[frozenset[date]] = None,
    ) -> int:
        """Counts actual NSE trading days between start_date and end_date (exclusive of start, inclusive of end)."""
        if start_date >= end_date:
            return 0
        h = holidays or frozenset()
        cur = start_date + timedelta(days=1)
        count = 0
        while cur <= end_date:
            if cur.weekday() < 5 and cur not in h:
                count += 1
            cur += timedelta(days=1)
        return count

    def resolve_safe_contract(
        self,
        symbol: str,
        strike: float,
        option_type: str = "CE",
        current_date: Optional[date] = None,
        holidays: Optional[frozenset[date]] = None,
    ) -> Optional[Tuple[str, str, int]]:
        """
        Resolves the exact option contract and enforces physical delivery margin protection.
        Reads actual expiry dates from the master catalog.
        - Single-stock options expire on the Last Tuesday of the month (or prior trading day if holiday).
        - Escalating physical delivery margins start 4 trading days before expiry (E-4).
        - Single-stock contracts with <= 4 trading days to expiry are rejected, rolling to the next monthly cycle.
        - Cash-settled index contracts (NIFTY, BANKNIFTY) require only >= 1 trading day.
        Returns: (tradingsymbol, expiry_date_str, lot_size)
        """
        today = current_date or datetime.now(IST).date()
        is_index = symbol.upper() in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY")
        min_trading_days = 1 if is_index else 4  # Delivery margin starts at E-4 for stocks

        matching = [
            i for i in self._catalog_raw
            if i.get("name") == symbol.upper()
            and i.get("segment") == "NFO-OPT"
            and i.get("instrument_type") == option_type.upper()
            and abs(float(i.get("strike", 0.0)) - strike) < 0.01
        ]
        if not matching:
            return None

        # Sort by actual calendar expiry date string (YYYY-MM-DD)
        matching.sort(key=lambda x: str(x.get("expiry", "9999-99-99")))

        for contract in matching:
            exp_str = str(contract.get("expiry", ""))
            try:
                exp_date = datetime.strptime(exp_str, "%Y-%m-%d").date()
                trading_days = self.count_trading_days(today, exp_date, holidays)
                # Physical Delivery Protection: reject contracts with <= min_trading_days
                if trading_days > min_trading_days:
                    return (
                        str(contract.get("tradingsymbol")),
                        exp_str,
                        int(contract.get("lot_size", 1)),
                    )
            except ValueError:
                continue

        # If all contracts expire <= threshold, return next monthly contract if available
        if matching:
            latest = matching[-1]
            return (
                str(latest.get("tradingsymbol")),
                str(latest.get("expiry")),
                int(latest.get("lot_size", 1)),
            )
        return None

    def check_forced_delivery_timestop(
        self,
        current_time: Optional[datetime] = None,
        holidays: Optional[frozenset[date]] = None,
        live_mark: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Forced EOD time-stop for open single-stock option positions:
        If current time is >= 15:10 IST and an open single-stock position is at E-5
        (trading_days_to_expiry <= 5), force an exit so it never rolls into the E-4 delivery margin window.
        """
        if not self.active_position:
            return None

        pos = self.active_position
        symbol = pos.get("underlying", "")
        if symbol.upper() in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY"):
            return None  # Index options are cash settled

        now_dt = current_time or datetime.now(IST)
        if now_dt.time() < datetime.strptime("15:10", "%H:%M").time():
            return None

        exp_str = pos.get("expiry_date")
        if not exp_str:
            return None
        try:
            exp_date = datetime.strptime(exp_str, "%Y-%m-%d").date()
            t_days = self.count_trading_days(now_dt.date(), exp_date, holidays)
            if t_days <= 5:
                open_trades = [t for t in self.ledger.get_open_trades() if int(t["trade_id"]) == pos["trade_id"]]
                if open_trades:
                    exit_mark = live_mark if (live_mark is not None and live_mark > 0) else pos.get("entry_price", 0.0)
                    res = self.broker.execute_exit(
                        trade=open_trades[0],
                        mark=exit_mark,
                        action="EXIT",
                        reason="HARD_E5_DELIVERY_TIMESTOP: Preventing E-4 physical delivery margin block",
                        regime="DELIVERY_RISK_AVOIDANCE",
                    )
                    with self._mutex_lock:
                        self._trigger_locked_symbols.discard(pos["underlying"].upper())
                    self.active_position = None
                    return res
        except Exception as exc:
            logger.warning("Error evaluating forced delivery timestop: %s", exc)

        return None

    # -------------------------------------------------------------------------
    # 5. Synthetic Spot-Triggered Execution Mechanics (PAPER ONLY)
    # -------------------------------------------------------------------------
    def construct_execution_plan(
        self,
        symbol: str,
        spot_ceiling: float,
        spot_stop_loss: float,
        option_strike: float,
        option_ltp: float,
        option_ask: float,
        lot_size: int,
        lots: int = 1,
        option_type: str = "CE",
    ) -> Optional[SyntheticOrderPlan]:
        """Constructs a risk-checked Synthetic Order Plan with Desk STT friction hurdle."""
        resolved = self.resolve_safe_contract(symbol, option_strike, option_type=option_type)
        if not resolved:
            return None
        contract_tsym, exp_str, verified_lot_size = resolved
        actual_lot_size = verified_lot_size or lot_size
        quantity = actual_lot_size * lots

        # Limit price: Ask + 1 tick (₹0.05)
        auth_limit = round_nse_tick(option_ask + 0.05)

        # STT & Friction check via TradingCalcy
        fees = TradingCalcy.calculate_fo_stt_and_friction(
            entry_price=auth_limit,
            exit_price=auth_limit * 1.30,  # 30% expected target
            qty=quantity,
            instrument_type="OPT",
            direction="BUY",
        )
        stt_hurdle_pts = round(fees["total_friction"] / quantity, 2)

        # Invalidation & Target stops on the option contract
        option_sl = round_nse_tick(max(0.05, auth_limit * 0.70))  # -30% risk limit
        option_target = round_nse_tick(auth_limit * 1.30)        # +30% expansion target

        return SyntheticOrderPlan(
            underlying=symbol.upper(),
            target_contract=contract_tsym,
            spot_ceiling=spot_ceiling,
            option_type=option_type,
            lot_size=actual_lot_size,
            lots=lots,
            quantity=quantity,
            reference_ask=option_ask,
            authorized_limit_price=auth_limit,
            stop_loss_spot=spot_stop_loss,
            stop_loss_option=option_sl,
            target_option=option_target,
            stt_hurdle_pts=stt_hurdle_pts,
            expiry_date=exp_str,
            thesis=f"Coiled spring breakout plan. STT hurdle: +{stt_hurdle_pts} pts.",
        )

    def evaluate_synthetic_trigger(
        self,
        plan: SyntheticOrderPlan,
        live_spot_ltp: float,
        live_option_ask: float,
        live_option_depth_qty: int,
        timestamp_age_seconds: float = 0.5,
    ) -> Dict[str, Any]:
        """
        Evaluates the local synthetic trigger:
        - Checks Spot >= Ceiling + 1 tick.
        - Safeguards against stale data (> 4.0s).
        - Safeguards against runaway price jumps (> 3.0% slippage beyond authorized limit).
        - Executes entry via PaperExecutionBroker upon valid trigger.
        """
        # 1. Stale tick guard
        if timestamp_age_seconds > 4.0:
            return {"status": "ABORTED", "reason": f"STALE_TICK:{timestamp_age_seconds:.1f}s > 4.0s"}

        # 2. Mutex guard (thread-safe)
        with self._mutex_lock:
            if plan.underlying.upper() in self._trigger_locked_symbols:
                return {"status": "MUTEX_LOCKED", "reason": "TRIGGER_ALREADY_ACTIVE"}

        # 3. Check trigger condition on SPOT (CE breakout above ceiling, PE breakdown below floor)
        tick = TradingCalcy.get_tick_size(plan.spot_ceiling, instrument_type="EQ")
        if plan.option_type == "PE":
            if live_spot_ltp > (plan.spot_ceiling - tick):
                return {"status": "WAITING_TRIGGER", "spot_ltp": live_spot_ltp, "target": plan.spot_ceiling - tick}
        else:
            if live_spot_ltp < (plan.spot_ceiling + tick):
                return {"status": "WAITING_TRIGGER", "spot_ltp": live_spot_ltp, "target": plan.spot_ceiling + tick}

        # 4. Runaway slippage guard on OPTION
        max_allowed_ask = plan.authorized_limit_price * 1.03
        if live_option_ask > max_allowed_ask:
            return {
                "status": "VETOED_RUNAWAY_SLIPPAGE",
                "reason": f"Live ask ₹{live_option_ask:.2f} > authorized ₹{max_allowed_ask:.2f}",
            }

        # 5. Liquidity & partial fill validation
        fill_lots = plan.lots
        fill_qty = plan.quantity
        if live_option_depth_qty < plan.quantity:
            avail_lots = live_option_depth_qty // plan.lot_size
            if avail_lots < 1:
                return {"status": "INSUFFICIENT_DEPTH", "available_qty": live_option_depth_qty}
            fill_lots = avail_lots
            fill_qty = avail_lots * plan.lot_size

        # 6. Execute order (Dual-mode: PAPER or LIVE via self.broker)
        exec_price = round_nse_tick(min(live_option_ask, plan.authorized_limit_price))
        ticket = exec_price * fill_qty
        max_risk = (exec_price - plan.stop_loss_option) * fill_qty
        clock = {
            "iso": datetime.now(IST).isoformat(),
            "epoch": time.time(),
            "phase": "LIVE",
        }

        with self._mutex_lock:
            self._trigger_locked_symbols.add(plan.underlying.upper())

        res = self.broker.execute_entry(
            symbol=plan.underlying,
            direction="BUY_CE" if plan.option_type == "CE" else "BUY_PE",
            contract=plan.target_contract,
            lots=fill_lots,
            lot_size=plan.lot_size,
            exec_px=exec_price,
            sl=plan.stop_loss_option,
            target=plan.target_option,
            thesis=plan.thesis,
            clock=clock,
            max_risk=max_risk,
            ticket=ticket,
            spot_stop_loss=plan.stop_loss_spot,
        )

        if res.get("status") == "OPENED_TRADE":
            self.active_position = {
                "trade_id": res["trade_id"],
                "underlying": plan.underlying,
                "contract": plan.target_contract,
                "expiry_date": plan.expiry_date,
                "lots": fill_lots,
                "lot_size": plan.lot_size,
                "quantity": fill_qty,
                "entry_price": exec_price,
                "stop_loss": plan.stop_loss_option,
                "spot_stop_loss": plan.stop_loss_spot,
                "ratchet_tier": 0,
            }
        else:
            with self._mutex_lock:
                self._trigger_locked_symbols.discard(plan.underlying.upper())
        return res

    # -------------------------------------------------------------------------
    # 6. Position Ratchet & Exact 3-Order Fee Reconciliation
    # -------------------------------------------------------------------------
    def process_position_ratchet(
        self,
        live_option_mark: float,
        live_spot_price: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Manages post-entry lifecycle:
        - Stop Loss Hit: Mark <= stop_loss or Spot <= spot_stop_loss -> Calls EXIT immediately.
        - Tier 1: Gain >= +15% -> Calls TRAIL_SL to Breakeven (covers round-trip friction + half spread).
        - Tier 2: Gain >= +25% -> Calls PARTIAL_BOOK for lots // 2 and trails runner SL.
        - Tier 3: Gain >= +35% -> Calls BOOK_PROFIT / EXIT.
        """
        if not self.active_position:
            return None

        pos = self.active_position
        entry_px = pos["entry_price"]
        current_sl = float(pos.get("stop_loss", 0.0))
        spot_sl = float(pos.get("spot_stop_loss", 0.0))

        # 0. Emergency & Invalidation Stop Loss Check: Live mark or spot breaches SL
        is_opt_sl_hit = (live_option_mark <= current_sl) if current_sl > 0 else False
        is_spot_sl_hit = (live_spot_price is not None and live_spot_price <= spot_sl) if spot_sl > 0 else False

        if is_opt_sl_hit or is_spot_sl_hit:
            open_trades = [t for t in self.ledger.get_open_trades() if int(t["trade_id"]) == pos["trade_id"]]
            if open_trades:
                sl_reason = (
                    f"STOP_LOSS_HIT: Option mark ₹{live_option_mark:.2f} <= SL ₹{current_sl:.2f}"
                    if is_opt_sl_hit
                    else f"SPOT_STOP_LOSS_HIT: Spot ₹{live_spot_price:.2f} <= SL ₹{spot_sl:.2f}"
                )
                res = self.broker.execute_exit(
                    trade=open_trades[0],
                    mark=live_option_mark,
                    action="EXIT",
                    reason=sl_reason,
                    regime="RISK_CONTAINMENT",
                )
                if res.get("status") == "CLOSED":
                    with self._mutex_lock:
                        self._trigger_locked_symbols.discard(pos["underlying"].upper())
                    self.active_position = None
                    return res

        gain_pct = ((live_option_mark - entry_px) / entry_px) * 100.0

        # Tier 1 Ratchet: +15% gain -> Move SL to true Breakeven (entry + friction per unit + half tick)
        if gain_pct >= 15.0 and pos["ratchet_tier"] < 1:
            open_trades = [t for t in self.ledger.get_open_trades() if int(t["trade_id"]) == pos["trade_id"]]
            if open_trades:
                est_friction = AIPaperLedger.calculate_indian_friction(entry_px, entry_px, pos["quantity"])
                fric_per_unit = est_friction / max(1, pos["quantity"])
                be_sl = round_nse_tick(entry_px + fric_per_unit + 0.025)

                res = self.broker.execute_exit(
                    trade=open_trades[0],
                    mark=live_option_mark,
                    action="TRAIL_SL",
                    reason="FORCE_RATCHET_TIER_1: Trail to true breakeven",
                    regime="BULLISH_EXPANSION",
                    new_sl=be_sl,
                )
                if res.get("status") == "SL_UPDATED":
                    pos["ratchet_tier"] = 1
                    pos["stop_loss"] = be_sl
                    return res

        # Tier 2 Ratchet: +25% gain -> Partial Book
        elif gain_pct >= 25.0 and pos["ratchet_tier"] < 2 and pos["lots"] > 1:
            open_trades = [t for t in self.ledger.get_open_trades() if int(t["trade_id"]) == pos["trade_id"]]
            if open_trades:
                book_lots = pos["lots"] // 2
                runner_sl = round_nse_tick(entry_px * 1.10)
                res = self.broker.execute_exit(
                    trade=open_trades[0],
                    mark=live_option_mark,
                    action="PARTIAL_BOOK",
                    reason="FORCE_RATCHET_TIER_2: Lock 50%",
                    regime="BULLISH_EXPANSION",
                    exit_lots=book_lots,
                    new_sl=runner_sl,
                )
                if res.get("status") == "PARTIAL_BOOKED":
                    pos["ratchet_tier"] = 2
                    pos["lots"] -= book_lots
                    pos["stop_loss"] = runner_sl
                    return res

        # Tier 3 Ratchet: +35% gain -> Final Target Close
        elif gain_pct >= 35.0:
            open_trades = [t for t in self.ledger.get_open_trades() if int(t["trade_id"]) == pos["trade_id"]]
            if open_trades:
                res = self.broker.execute_exit(
                    trade=open_trades[0],
                    mark=live_option_mark,
                    action="BOOK_PROFIT",
                    reason="Ratchet Tier 3: Target expansion reached",
                    regime="BULLISH_EXPANSION",
                )
                if res.get("status") == "CLOSED":
                    with self._mutex_lock:
                        self._trigger_locked_symbols.discard(pos["underlying"].upper())
                    self.active_position = None
                    return res

        return None

    # -------------------------------------------------------------------------
    # 7. Fee Engine Reconciliation (3-Order Reality vs 4-Order Split Ledger)
    # -------------------------------------------------------------------------
    @staticmethod
    def calculate_lifecycle_friction_reconciled(
        buy_turnover: float,
        sell_turnover_leg1: float,
        sell_turnover_leg2: float,
    ) -> Dict[str, float]:
        """
        Reconciles the exact 3-order lifecycle with half-up rupee STT rounding:
        - 1 Entry Order (Brokerage ₹20) + Stamp Duty (0.003%)
        - 2 Separate Exit Orders (Brokerage ₹20 * 2 = ₹40) + STT (0.15% rounded to whole rupee per order)
        - Exchange turnover fee (0.03553%) and SEBI charges (0.0001%) on total 3-leg turnover
        - GST 18% on (3 * ₹20 + Exchange Fees + SEBI Charges)
        Total Friction = ₹198.19
        """
        t_buy = D(str(buy_turnover))
        t_sell1 = D(str(sell_turnover_leg1))
        t_sell2 = D(str(sell_turnover_leg2))
        total_turnover = t_buy + t_sell1 + t_sell2

        brokerage = D("20.00") * D("3.0")  # Exactly 3 orders = ₹60.00
        stt_leg1 = (t_sell1 * D("0.0015")).quantize(D("1"), rounding=ROUND_HALF_UP)
        stt_leg2 = (t_sell2 * D("0.0015")).quantize(D("1"), rounding=ROUND_HALF_UP)
        stt_total = stt_leg1 + stt_leg2
        stamp_duty = t_buy * D("0.00003")
        exch_fee = total_turnover * D("0.0003553")
        sebi_fee = total_turnover * D("0.000001")
        gst = D("0.18") * (brokerage + exch_fee + sebi_fee)

        total_friction = brokerage + stt_total + stamp_duty + exch_fee + sebi_fee + gst

        return {
            "brokerage": float(brokerage),
            "stt": float(stt_total),
            "stamp_duty": float(stamp_duty.quantize(D("0.01"), rounding=ROUND_HALF_UP)),
            "exchange_fee": float(exch_fee.quantize(D("0.01"), rounding=ROUND_HALF_UP)),
            "sebi_fee": float(sebi_fee.quantize(D("0.0001"), rounding=ROUND_HALF_UP)),
            "gst": float(gst.quantize(D("0.01"), rounding=ROUND_HALF_UP)),
            "total_friction": float(total_friction.quantize(D("0.01"), rounding=ROUND_HALF_UP)),
            "turnover": float(total_turnover.quantize(D("0.01"), rounding=ROUND_HALF_UP)),
        }
