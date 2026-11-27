"""desk_engine.py — High-Performance Quantitative Physics & Risk Engine from SmartTrading/desk.

Directly equips the AI Trader with the compiled mathematical algorithms of desk:
1. TradingCalcy: Indian tax code, STT, friction hurdle, breakeven moves, executable targets.
2. GreeksCalculator: Analytical Black-76/BSM Greeks, Delta, Gamma, Theta/min, Vega.
3. OptionResolver: Instant sub-50μs contract resolution (token, lot size, expiry).
4. TieredProfitRatchetEngine: Monotonic multi-tier trailing stop loss ratchet.
5. StochasticHJBStopEngine: Hamilton-Jacobi-Bellman optimal boundary stopping.
6. ToxicFlowEarlyCutGuard: Microstructure toxicity detection & informed sweep cuts.
7. DualBookLeadLagGuard: Futures MLOFI impulse leading option L2 quote replenishment.
"""

from __future__ import annotations

import logging
import math
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("DeskEngine")

DESK_ROOT = Path("/home/vvd/prakash/SmartTrading/desk")
if str(DESK_ROOT) not in sys.path:
    sys.path.insert(0, str(DESK_ROOT))

# Lazy or direct imports from desk math and scanner
from src.math.trading_calcy import TradingCalcy
from src.math.greeks import GreeksCalculator, OptionGreeks
from src.scanner.option_resolver import OptionResolver, ResolvedOptionContract
from src.math.tiered_ratchet_engine import TieredProfitRatchetEngine, px_to_ticks, ticks_to_px
from src.microstructure.toxic_flow_early_cut import ToxicFlowEarlyCutGuardQ7
from src.microstructure.dual_book_lead_lag import DualBookLeadLagGuardQ4


@dataclass(frozen=True)
class FrictionAnalysis:
    total_friction: float
    breakeven_points: float
    brokerage: float
    stt: float
    exchange_charges: float
    sebi_charges: float
    stamp_duty: float
    gst: float


class DeskEngine:
    """Full-potential quantitative physics and execution math from SmartTrading/desk."""

    def __init__(self, desk_root: str | Path = DESK_ROOT) -> None:
        self.desk_root = Path(desk_root).resolve()
        self.instruments_path = self.desk_root / "data" / "instruments.json"
        self._resolver: OptionResolver | None = None

    @property
    def resolver(self) -> OptionResolver:
        if self._resolver is None:
            if not self.instruments_path.exists():
                raise FileNotFoundError(f"Instruments master not found at {self.instruments_path}")
            self._resolver = OptionResolver(self.instruments_path)
        return self._resolver

    # -------------------------------------------------------------------------
    # 1. TradingCalcy — Friction, Breakeven & Fee Viability
    # -------------------------------------------------------------------------

    def analyze_friction(
        self,
        entry_price: float,
        exit_price: float,
        qty: int,
        instrument_type: str = "OPT",
        direction: str = "BUY",
    ) -> FrictionAnalysis:
        """Calculates exact statutory charges under Indian market schedule (April 2026)."""
        fee_dict = TradingCalcy.calculate_fo_stt_and_friction(
            entry_price=entry_price,
            exit_price=exit_price,
            qty=qty,
            instrument_type=instrument_type,
            direction=direction,
        )
        be_move = TradingCalcy.calculate_break_even_move(
            entry_price=entry_price,
            exit_price=entry_price,
            qty=qty,
            direction=direction,
            instrument_type=instrument_type,
        )
        return FrictionAnalysis(
            total_friction=round(fee_dict["total_friction"], 2),
            breakeven_points=round(be_move, 2),
            brokerage=round(fee_dict["brokerage"], 2),
            stt=round(fee_dict["stt"], 2),
            exchange_charges=round(fee_dict["exchange_txn_charge"], 2),
            sebi_charges=round(fee_dict["sebi_charges"], 2),
            stamp_duty=round(fee_dict["stamp_duty"], 2),
            gst=round(fee_dict["gst"], 2),
        )

    def calculate_executable_target(
        self,
        entry_price: float,
        direction: str,
        atr: float,
        qty: int,
        min_rr: float = 1.5,
    ) -> dict[str, Any]:
        """Calculates tick-aligned profit target and stop loss respecting the fee floor."""
        canonical_tick = TradingCalcy.get_tick_size(entry_price)
        return TradingCalcy.calculate_executable_target(
            entry_price=entry_price,
            direction=direction,
            atr=atr,
            qty=qty,
            tick_size=canonical_tick,
            min_rr=min_rr,
        )

    # -------------------------------------------------------------------------
    # 2. GreeksCalculator — Analytical Greeks & Implied Volatility
    # -------------------------------------------------------------------------

    def calculate_greeks(
        self,
        spot: float,
        strike: float,
        time_to_expiry_years: float,
        volatility: float = 0.15,
        risk_free_rate: float = 0.07,
        option_type: str = "CE",
    ) -> OptionGreeks:
        """Computes high-precision Delta, Gamma, Theta/min, Theta/day, and Vega in microseconds."""
        return GreeksCalculator.calculate_greeks(
            spot=spot,
            strike=strike,
            time_to_expiry_years=time_to_expiry_years,
            risk_free_rate=risk_free_rate,
            volatility=volatility,
            option_type=option_type,
        )

    # -------------------------------------------------------------------------
    # 3. OptionResolver — Sub-50μs Contract Resolution
    # -------------------------------------------------------------------------

    def resolve_option(
        self,
        underlying: str,
        strike: float,
        option_type: str = "CE",
        expiry: date | None = None,
    ) -> ResolvedOptionContract | None:
        """Resolves exact Kite tradingsymbol, instrument_token, lot_size, and tick_size."""
        exp = expiry or self.resolver.get_nearest_expiry(underlying)
        if not exp:
            return None
        return self.resolver.resolve_contract(underlying, exp, strike, option_type)

    def calculate_atm_strike(self, underlying: str, spot: float) -> float:
        """Rounds spot price to the nearest exchange strike interval (50 for Nifty, 100 BNF)."""
        return self.resolver.calculate_atm_strike(underlying, spot)

    # -------------------------------------------------------------------------
    # 4. Tiered Profit Ratchet Engine — Monotonic Trailing Stops
    # -------------------------------------------------------------------------

    def create_ratchet_engine(
        self,
        entry_price: float,
        atr: float,
        friction_pts: float,
        breakeven_pts: float | None = None,
        side: int = 1,  # 1 for Long, -1 for Short
        ts_ns: int | None = None,
    ) -> TieredProfitRatchetEngine:
        """Instantiates desk's multi-tier trailing stop loss ratchet."""
        be_pts = breakeven_pts if breakeven_pts is not None else friction_pts
        return TieredProfitRatchetEngine(
            side=side,
            entry_t=px_to_ticks(entry_price),
            atr_t=px_to_ticks(atr),
            fric_t=px_to_ticks(friction_pts),
            be_off_t=px_to_ticks(be_pts),
            ts_ns=ts_ns or time.time_ns(),
        )

    # -------------------------------------------------------------------------
    # 5. Microstructure Toxicity & Lead-Lag Guards
    # -------------------------------------------------------------------------

    def create_toxic_flow_guard(self, is_banknifty: bool = False) -> ToxicFlowEarlyCutGuardQ7:
        """Instantiates desk's toxic flow sweep detector for early trade cuts."""
        return ToxicFlowEarlyCutGuardQ7(is_banknifty=is_banknifty)

    def create_lead_lag_guard(self, is_banknifty: bool = False) -> DualBookLeadLagGuardQ4:
        """Instantiates desk's Futures MLOFI to Option L2 quote replenishment guard."""
        return DualBookLeadLagGuardQ4(is_banknifty=is_banknifty)
