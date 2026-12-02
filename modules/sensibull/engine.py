"""module_sensibull.py — Sub-Second Option Chain Surface & 4x2 Dealer Positioning Engine.

Sensibull Alternate (Machine-First Derivatives Microstructure & Wall Engine):
Replaces human discretionary Sensibull option chain watching with deterministic machine-first telemetry:
1. True Call Wall & Put Wall Detection + Headroom Veto:
   - Detects Major Resistance (Call Wall = max Call OI) and Major Support (Put Wall = max Put OI).
   - Enforces Headroom Veto: Rejects trades if spot is within < 0.80 ATR of the wall.
2. The 4x2 Dealer Positioning Matrix:
   - De-confounds option price moves from underlying spot drift:
     ΔP_residual = ΔP_opt - (Delta * ΔS)
   - Classifies states: LONG_BUILDUP, SHORT_BUILDUP, SHORT_COVERING, LONG_UNWINDING.
   - Enforces Lot-Normalized Theta Tolerance: max(1, lot_size // 2).
   - Inferred Dealer Net Delta Flow: |Delta_P| * |Delta_OI_P| * S_P + Delta_C * |Delta_OI_C| * S_C.
3. DTE-Weighted Max Pain Magnet:
   - Calculates Max Pain strike and scales pin weight from 0.15 (4-DTE) to 0.95 (0-DTE).
4. Dual-Direction Viability Evaluation:
   - Evaluates is_viable_ce (Call Breakout viable) and is_viable_pe (Put Breakdown viable).
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
import logging
import math
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("ModuleSensibull")


@dataclass
class OptionStrikeData:
    """Represents data for a single option strike."""
    strike: float
    call_oi: int = 0
    put_oi: int = 0
    call_ltp: float = 0.0
    put_ltp: float = 0.0
    call_change_oi: int = 0
    put_change_oi: int = 0
    call_volume: int = 0
    put_volume: int = 0
    call_bid: float = 0.0
    call_ask: float = 0.0
    put_bid: float = 0.0
    put_ask: float = 0.0
    call_iv: float = 0.0
    put_iv: float = 0.0
    call_delta: float = 0.50
    put_delta: float = -0.50
    call_prev_close: float = 0.0
    put_prev_close: float = 0.0


@dataclass
class SensibullAnalysisResult:
    """Canonical output of the Sensibull derivatives analysis engine."""
    symbol: str
    underlying_price: float
    atm_strike: float
    call_wall_strike: float
    put_wall_strike: float
    call_wall_oi: int
    put_wall_oi: int
    call_wall_headroom_atr: float
    put_wall_headroom_atr: float
    max_pain_strike: float
    effective_max_pain_weight: float
    pcr: float
    ce_state: str                 # LONG_BUILDUP, SHORT_BUILDUP, SHORT_COVERING, LONG_UNWINDING, AMBIGUOUS
    pe_state: str                 # LONG_BUILDUP, SHORT_BUILDUP, SHORT_COVERING, LONG_UNWINDING, AMBIGUOUS
    net_inferred_delta_flow: float  # In underlying share equivalents
    net_inferred_lots_flow: float   # Normalized by lot size
    is_viable_ce: bool            # True if Call buying conditions are satisfied
    is_viable_pe: bool            # True if Put buying conditions are satisfied
    veto_reasons: List[str] = field(default_factory=list)
    raw_observations: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class SensibullEngine:
    """
    Sub-Second Derivatives Analytics Engine.
    Interrogates option chain surface to detect dealer traps, gamma walls, and flow asymmetry.
    """

    MIN_HEADROOM_ATR = 0.80      # Minimum ATR headroom to wall required to enter
    MAX_SPREAD_PCT = 2.5         # Maximum bid-ask spread % permitted for execution
    MIN_ATM_OI_LOTS = 15         # Minimum ATM liquidity floor in lots

    @staticmethod
    def calculate_max_pain(chain: List[OptionStrikeData], dte: float = 2.0) -> Tuple[float, float]:
        """
        Calculates the institutional Max Pain strike (strike where option writers pay minimum).
        DTE scaling: Weight increases as expiry approaches (0.15 on 4-DTE to 0.95 on 0-DTE).
        """
        if not chain:
            return 0.0, 0.0

        strikes = sorted([s.strike for s in chain])
        min_payout = float("inf")
        max_pain = strikes[len(strikes) // 2]

        for settlement_price in strikes:
            total_payout = 0.0
            for s in chain:
                # Call writer payout if settlement > strike
                if settlement_price > s.strike:
                    total_payout += (settlement_price - s.strike) * s.call_oi
                # Put writer payout if settlement < strike
                if settlement_price < s.strike:
                    total_payout += (s.strike - settlement_price) * s.put_oi

            if total_payout < min_payout:
                min_payout = total_payout
                max_pain = settlement_price

        # DTE-scaled weight: 0-DTE = 0.95, 1-DTE = 0.70, 2-DTE = 0.45, >=4-DTE = 0.15
        if dte <= 0.2:
            effective_weight = 0.95
        elif dte <= 1.0:
            effective_weight = 0.70
        elif dte <= 2.0:
            effective_weight = 0.45
        elif dte <= 3.0:
            effective_weight = 0.25
        else:
            effective_weight = 0.15

        return max_pain, effective_weight

    @staticmethod
    def classify_positioning_proxy(
        ce_oi_chg: int,
        pe_oi_chg: int,
        ce_px_chg: float,
        pe_px_chg: float,
        spot_px_chg: float = 0.0,
        ce_delta: float = 0.50,
        pe_delta: float = -0.50,
        lot_size: int = 1,
        theta_decay_expected: float = 0.05,
    ) -> Tuple[str, str, float, float]:
        """
        4x2 Dealer Positioning State Table with Residual Price De-Confounding:
        De-confounds option price change from underlying spot move:
            ΔP_residual = ΔP_opt - (Delta * ΔS)
        Returns: (ce_state, pe_state, net_delta_shares, net_delta_lots)
        """
        ce_residual = round(ce_px_chg - (ce_delta * spot_px_chg), 4)
        pe_residual = round(pe_px_chg - (pe_delta * spot_px_chg), 4)

        # Lot-size normalized theta tolerance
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

        # 4x2 Sign Table
        ce_sign_table = {
            "SHORT_COVERING": 1.0,
            "LONG_BUILDUP": 1.0,
            "SHORT_BUILDUP": -1.0,
            "LONG_UNWINDING": -1.0,
            "AMBIGUOUS_THETA_DECAY": 0.0,
            "NEUTRAL": 0.0,
        }
        pe_sign_table = {
            "SHORT_BUILDUP": 1.0,      # Floor support / writing -> Bullish
            "LONG_UNWINDING": 1.0,
            "LONG_BUILDUP": -1.0,      # Hedging / buying puts -> Bearish
            "SHORT_COVERING": -1.0,
            "AMBIGUOUS_THETA_DECAY": 0.0,
            "NEUTRAL": 0.0,
        }

        s_ce = ce_sign_table.get(ce_state, 0.0)
        s_pe = pe_sign_table.get(pe_state, 0.0)

        # Inferred Dealer Net Delta Flow (in underlying shares):
        net_delta_shares = (abs(pe_delta) * abs(pe_oi_chg) * s_pe) + (ce_delta * abs(ce_oi_chg) * s_ce)
        net_delta_lots = net_delta_shares / max(1, lot_size)

        return ce_state, pe_state, round(net_delta_shares, 1), round(net_delta_lots, 1)

    def analyze(
        self,
        symbol: str,
        spot_price: float,
        chain: List[OptionStrikeData],
        lot_size: int = 1,
        atr_5m: float = 1.0,
        dte: float = 2.0,
        spot_px_chg: float = 0.0,
    ) -> Optional[SensibullAnalysisResult]:
        """
        Full Sensibull Interrogation:
        Computes Walls, Headroom ATR, 4x2 Matrix, Max Pain, PCR, and Viability Verdicts.
        """
        if not chain or spot_price <= 0:
            return None

        # Resolve ATM Strike
        atm_strike_obj = min(chain, key=lambda s: abs(s.strike - spot_price))

        # Directional Wall Detection: Call Wall sits AT/ABOVE spot; Put Wall sits AT/BELOW spot.
        # Taking max(chain) across all strikes causes a breached ITM wall behind spot to read negative headroom.
        effective_atr = max(atr_5m, 0.001 * spot_price)
        calls_above = [s for s in chain if s.strike >= spot_price]
        puts_below = [s for s in chain if s.strike <= spot_price]

        call_wall_obj = max(calls_above, key=lambda s: s.call_oi) if calls_above else None
        put_wall_obj = max(puts_below, key=lambda s: s.put_oi) if puts_below else None

        call_wall_strike = call_wall_obj.strike if call_wall_obj is not None else 0.0
        put_wall_strike = put_wall_obj.strike if put_wall_obj is not None else 0.0
        call_wall_oi = call_wall_obj.call_oi if call_wall_obj is not None else 0
        put_wall_oi = put_wall_obj.put_oi if put_wall_obj is not None else 0

        call_headroom_atr = (
            round((call_wall_strike - spot_price) / effective_atr, 2)
            if call_wall_obj is not None
            else 9.99
        )
        put_headroom_atr = (
            round((spot_price - put_wall_strike) / effective_atr, 2)
            if put_wall_obj is not None
            else 9.99
        )

        # Max Pain & Weighting
        max_pain_strike, mp_weight = self.calculate_max_pain(chain, dte=dte)

        # Total PCR
        total_call_oi = sum(s.call_oi for s in chain)
        total_put_oi = sum(s.put_oi for s in chain)
        pcr = round(total_put_oi / max(1, total_call_oi), 3)

        # 4x2 Dealer Positioning Classification
        ce_close = getattr(atm_strike_obj, "call_prev_close", 0.0) or 0.0
        pe_close = getattr(atm_strike_obj, "put_prev_close", 0.0) or 0.0

        if ce_close > 0:
            ce_px_chg = round(atm_strike_obj.call_ltp - ce_close, 2)
        elif spot_px_chg != 0.0:
            ce_px_chg = round(atm_strike_obj.call_delta * spot_px_chg, 2)
        else:
            ce_px_chg = round(atm_strike_obj.call_ltp - (atm_strike_obj.call_bid or atm_strike_obj.call_ltp), 2)

        if pe_close > 0:
            pe_px_chg = round(atm_strike_obj.put_ltp - pe_close, 2)
        elif spot_px_chg != 0.0:
            pe_px_chg = round(atm_strike_obj.put_delta * spot_px_chg, 2)
        else:
            pe_px_chg = round(atm_strike_obj.put_ltp - (atm_strike_obj.put_ask or atm_strike_obj.put_ltp), 2)

        ce_state, pe_state, delta_shares, delta_lots = self.classify_positioning_proxy(
            ce_oi_chg=atm_strike_obj.call_change_oi,
            pe_oi_chg=atm_strike_obj.put_change_oi,
            ce_px_chg=ce_px_chg,
            pe_px_chg=pe_px_chg,
            spot_px_chg=spot_px_chg,
            ce_delta=atm_strike_obj.call_delta,
            pe_delta=atm_strike_obj.put_delta,
            lot_size=lot_size,
        )

        # Liquidity Audit
        ce_spread_pct = (
            ((atm_strike_obj.call_ask - atm_strike_obj.call_bid) / atm_strike_obj.call_ltp) * 100.0
            if (atm_strike_obj.call_ltp > 0 and atm_strike_obj.call_ask > 0)
            else 999.0
        )
        pe_spread_pct = (
            ((atm_strike_obj.put_ask - atm_strike_obj.put_bid) / atm_strike_obj.put_ltp) * 100.0
            if (atm_strike_obj.put_ltp > 0 and atm_strike_obj.put_ask > 0)
            else 999.0
        )

        ce_liquid = ce_spread_pct <= self.MAX_SPREAD_PCT and (atm_strike_obj.call_oi / lot_size) >= self.MIN_ATM_OI_LOTS
        pe_liquid = pe_spread_pct <= self.MAX_SPREAD_PCT and (atm_strike_obj.put_oi / lot_size) >= self.MIN_ATM_OI_LOTS

        veto_reasons: List[str] = []

        # Viability Checks
        # CE Viability: Net delta flow > 0, Call Wall Headroom >= 0.80 ATR, ATM CE liquid
        is_viable_ce = True
        if delta_shares <= 0:
            is_viable_ce = False
            veto_reasons.append(f"Bearish/Neutral Dealer Delta Flow ({delta_shares} shares)")
        if call_headroom_atr < self.MIN_HEADROOM_ATR:
            is_viable_ce = False
            veto_reasons.append(f"Insufficient Call Wall Headroom ({call_headroom_atr:.2f} ATR < {self.MIN_HEADROOM_ATR} ATR)")
        if not ce_liquid:
            is_viable_ce = False
            veto_reasons.append(f"Illiquid ATM Call (Spread {ce_spread_pct:.1f}%, OI Lots {atm_strike_obj.call_oi // lot_size})")

        # PE Viability: Net delta flow < 0, Put Wall Headroom >= 0.80 ATR, ATM PE liquid
        is_viable_pe = True
        if delta_shares >= 0:
            is_viable_pe = False
            veto_reasons.append(f"Bullish/Neutral Dealer Delta Flow ({delta_shares} shares)")
        if put_headroom_atr < self.MIN_HEADROOM_ATR:
            is_viable_pe = False
            veto_reasons.append(f"Insufficient Put Wall Headroom ({put_headroom_atr:.2f} ATR < {self.MIN_HEADROOM_ATR} ATR)")
        if not pe_liquid:
            is_viable_pe = False
            veto_reasons.append(f"Illiquid ATM Put (Spread {pe_spread_pct:.1f}%, OI Lots {atm_strike_obj.put_oi // lot_size})")

        return SensibullAnalysisResult(
            symbol=symbol.upper(),
            underlying_price=round(spot_price, 2),
            atm_strike=atm_strike_obj.strike,
            call_wall_strike=call_wall_strike,
            put_wall_strike=put_wall_strike,
            call_wall_oi=call_wall_oi,
            put_wall_oi=put_wall_oi,
            call_wall_headroom_atr=call_headroom_atr,
            put_wall_headroom_atr=put_headroom_atr,
            max_pain_strike=max_pain_strike,
            effective_max_pain_weight=mp_weight,
            pcr=pcr,
            ce_state=ce_state,
            pe_state=pe_state,
            net_inferred_delta_flow=delta_shares,
            net_inferred_lots_flow=delta_lots,
            is_viable_ce=is_viable_ce,
            is_viable_pe=is_viable_pe,
            veto_reasons=veto_reasons,
            raw_observations={
                "call_ltp": atm_strike_obj.call_ltp,
                "put_ltp": atm_strike_obj.put_ltp,
                "call_spread_pct": round(ce_spread_pct, 2),
                "put_spread_pct": round(pe_spread_pct, 2),
                "call_oi_lots": atm_strike_obj.call_oi // lot_size,
                "put_oi_lots": atm_strike_obj.put_oi // lot_size,
                "call_wall_present": call_wall_obj is not None,
                "put_wall_present": put_wall_obj is not None,
            },
        )
