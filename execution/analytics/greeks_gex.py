"""
Frontier Autonomous Options Engine
Upgrades institutional derivatives analytics beyond retail Nuvama dashboards:
1. Pure-Python Black-Scholes Greeks (Delta, Gamma, Vega, Theta).
2. Net Gamma Exposure (GEX) mapping & Volatility Flip detection (Short Gamma vs Long Gamma).
3. Institutional Gamma Squeeze Telemetry (Call writer capitulation alerts).
4. Sector Leadership Matrix (Banking, IT, Auto, Energy confluence).
5. Frontier Alpha Synthesis & Autonomous Paper Execution.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timezone
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from execution.analytics.options_analytics import NuvamaAnalyticsResult, NuvamaOptionsEngine, OptionStrikeData

IST = ZoneInfo("Asia/Kolkata")
SESSION_OPEN_IST = dtime(9, 15)
SESSION_CLOSE_IST = dtime(15, 30)


def effective_dte_days(
    t_days: Optional[float],
    now_ist: Optional[datetime] = None,
    session_minutes: float = 375.0,
) -> float:
    """Converts integer trading-days-to-expiry (`0` on 0-DTE!) into remaining-life DTE in day units."""
    if t_days is None:
        t_days = 1.0
    t_days_f = max(0.0, float(t_days))
    sess_min = max(60.0, float(session_minutes or 375.0))
    now = now_ist or datetime.now(IST)
    t = now.time()
    close_tot = 9 * 60 + 15 + int(round(sess_min))
    close_t = dtime(close_tot // 60, close_tot % 60)
    if t < SESSION_OPEN_IST:
        frac_today = 1.0
    elif t >= close_t:
        frac_today = 0.0
    else:
        mins_open = (t.hour - 9) * 60 + (t.minute - 15)
        frac_today = max(0.0, 1.0 - (mins_open / sess_min))
    return round(max(0.02, frac_today + t_days_f), 4)


def calendar_session_dte(
    t_days: Optional[float],
    now_ist: Optional[datetime] = None,
    session_minutes: float = 375.0,
) -> float:
    """Calendar-clock remaining DTE (a 375m 0-DTE session at 09:15 is 375/1440 = 0.2604 calendar days)."""
    sess_min = max(60.0, float(session_minutes or 375.0))
    if t_days is None:
        t_days = 1.0
    t_days_f = max(0.0, float(t_days))
    now = now_ist or datetime.now(IST)
    t = now.time()
    close_tot = 9 * 60 + 15 + int(round(sess_min))
    close_t = dtime(close_tot // 60, close_tot % 60)
    if t < SESSION_OPEN_IST:
        rem_min = sess_min
    elif t >= close_t:
        rem_min = 0.0
    else:
        mins_open = max(0, (t.hour - 9) * 60 + (t.minute - 15))
        rem_min = max(0.0, sess_min - mins_open)
    return round(max(0.005, (rem_min / 1440.0) + t_days_f), 4)


def compute_session_vrp(
    *,
    atm_iv: float,
    realized_vol_annual: float,
    t_days: Optional[float],
    now_ist: Optional[datetime] = None,
    session_minutes: float = 375.0,
) -> Dict[str, Any]:
    """Compares calendar-clock 1-session option-implied move vs trading-day realized daily volatility.

    On 0-DTE at 09:15, a 375m session is only 0.2604 calendar days, so 22% annualized IV prices
    only 0.22 * sqrt(0.2604/365) = 0.59% expected move — below a 0.80% daily realized move (~30% IV
    breakeven). Ignoring the calendar/trading clock split misreads cheap 0-DTE options as rich.
    """
    cal_dte = calendar_session_dte(t_days, now_ist=now_ist, session_minutes=session_minutes)
    iv = float(atm_iv or 0.0)
    rv_ann = float(realized_vol_annual or 0.0)
    realized_1d_pct = (rv_ann / math.sqrt(252.0)) * 100.0 if rv_ann > 0 else 0.0
    if iv <= 0 or realized_1d_pct <= 0:
        return {
            "calendar_dte_days": cal_dte,
            "expected_session_move_pct": None,
            "realized_session_move_pct": round(realized_1d_pct, 3) if realized_1d_pct > 0 else None,
            "breakeven_iv_pct": None,
            "session_vrp_ratio": None,
            "session_vrp_regime": "UNAVAILABLE",
        }
    # Expected 1-session move implied on the calendar clock; for >0 DTE scale 1-day slice proportionally.
    sess_cal_days = max(cal_dte, 0.005) if (t_days is not None and float(t_days) <= 0.0) else (float(session_minutes) / 1440.0)
    expected_move_pct = iv * math.sqrt(sess_cal_days / 365.0) * 100.0
    breakeven_iv = (realized_1d_pct / 100.0) * math.sqrt(365.0 / sess_cal_days) * 100.0
    ratio = expected_move_pct / max(1e-9, realized_1d_pct)
    if ratio < 0.85:
        regime = "CHEAP_IV_BELOW_RV"
    elif ratio > 1.35:
        regime = "EXPENSIVE_IV_PREMIUM"
    else:
        regime = "FAIR_VRP"
    return {
        "calendar_dte_days": cal_dte,
        "expected_session_move_pct": round(expected_move_pct, 3),
        "realized_session_move_pct": round(realized_1d_pct, 3),
        "breakeven_iv_pct": round(breakeven_iv, 2),
        "session_vrp_ratio": round(ratio, 3),
        "session_vrp_regime": regime,
    }


def norm_cdf(x: float) -> float:
    """Standard normal cumulative distribution function."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def norm_pdf(x: float) -> float:
    """Standard normal probability density function."""
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


@dataclass
class OptionGreeks:
    delta_call: float
    delta_put: float
    gamma: float
    theta_call: float
    vega: float
    gex_call: float  # -1 * Spot * Gamma * Call_OI * Lot_Size (Dealers Short Call Gamma)
    gex_put: float   # +1 * Spot * Gamma * Put_OI * Lot_Size  (Dealers Long Put Gamma)
    net_gex: float   # gex_put + gex_call


@dataclass
class FrontierAnalysisResult:
    symbol: str
    underlying_price: float
    net_gex_crores: float            # Total market Net Gamma Exposure in ₹ Crores
    gex_regime: str                  # "LONG_GAMMA_PIN" (Mean Reversion) or "SHORT_GAMMA_VOL" (Explosive Momentum)
    gex_flip_strike: float           # The exact price level where dealer hedging flips from stabilizing to accelerating
    gamma_squeeze_score: float       # 0.0 to 100.0 score of immediate short-covering gamma blast
    nuvama: NuvamaAnalyticsResult
    sector_confluence: str           # "CONFIRMED_LEADERSHIP", "DIVERGENT", "NEUTRAL"
    actionable_signal: str           # "BUY_CE", "BUY_PE", "STAND_ASIDE"
    conviction_pct: int              # 0 to 100
    execution_strategy: str          # "GAMMA_MOMENTUM_BREAKOUT", "MEAN_REVERSION_PIN", "WAIT_FOR_GEX_FLIP"
    frontier_thesis: str


class FrontierAnalyticsEngine:
    """
    Quantitative derivatives engine modeled after institutional prop trading desks.
    """

    @staticmethod
    def calculate_greeks(
        spot: float,
        strike: float,
        dte: float,
        iv: float = 0.15,
        r: float = 0.053,
        call_oi: int = 0,
        put_oi: int = 0,
        lot_size: int = 1,
        is_forward: bool = False,
    ) -> OptionGreeks:
        """
        Calculates Black-Scholes Greeks and Net Dealer Gamma Exposure (GEX).
        When is_forward=True, applies Black-76 pricing with zero interest-rate drift.
        """
        if spot <= 0 or strike <= 0 or iv <= 0:
            return OptionGreeks(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

        t = max(0.02 / 365.0, float(dte) / 365.0)
        sqrt_t = math.sqrt(t)

        drift = (0.5 * iv * iv) * t if is_forward else (r + 0.5 * iv * iv) * t
        d1 = (math.log(spot / strike) + drift) / (iv * sqrt_t)
        d2 = d1 - iv * sqrt_t

        delta_c = norm_cdf(d1)
        delta_p = delta_c - 1.0

        pdf_d1 = norm_pdf(d1)
        gamma = pdf_d1 / (spot * iv * sqrt_t)
        cdf_d2 = norm_cdf(d2)

        # Theta in ₹ per day (includes rKe^{-rT}N(d2) interest rate carry term)
        theta_c = (-(spot * pdf_d1 * iv) / (2.0 * sqrt_t) - r * strike * math.exp(-r * t) * cdf_d2) / 365.0
        vega = spot * sqrt_t * pdf_d1 / 100.0

        # GEX calculation:
        # Market Makers are typically short calls to retail and short puts to hedgers.
        # Net GEX = Spot * Gamma * (Put_OI - Call_OI) * Lot_Size / 1e7 (in ₹ Crores)
        gex_call = -1.0 * spot * gamma * call_oi * lot_size / 1e7
        gex_put = 1.0 * spot * gamma * put_oi * lot_size / 1e7
        net_gex = gex_call + gex_put

        return OptionGreeks(
            delta_call=round(delta_c, 3),
            delta_put=round(delta_p, 3),
            gamma=gamma,
            theta_call=round(theta_c, 2),
            vega=round(vega, 2),
            gex_call=round(gex_call, 2),
            gex_put=round(gex_put, 2),
            net_gex=round(net_gex, 2),
        )

    @staticmethod
    def solve_effective_iv(
        market_price: float,
        spot: float,
        strike: float,
        dte: float,
        option_type: str = "CE",
        r: float = 0.053,
        default_iv: float = 0.14,
        solver: Optional[object] = None,
    ) -> float:
        """Solves implied volatility from option mid/ltp via a local solver or pure-Python BSM bisection."""
        px = float(market_price or 0.0)
        if px <= 0.0 or spot <= 0.0 or strike <= 0.0:
            return default_iv
        t = max(0.02 / 365.0, float(dte) / 365.0)
        opt = "CE" if "PE" not in str(option_type or "CE").upper() else "PE"

        if solver is not None and hasattr(solver, "solve_iv"):
            try:
                v = solver.solve_iv(px, spot, strike, t, option_type=opt)
                if v and 0.02 <= float(v) <= 2.50:
                    return round(float(v), 4)
            except Exception:
                pass

        disc = math.exp(-r * t)
        intrinsic = max(0.0, (spot - strike * disc) if opt == "CE" else (strike * disc - spot))
        if px <= intrinsic + 0.05:
            return default_iv

        lo, hi = 0.015, 2.50
        sqrt_t = math.sqrt(t)
        for _ in range(36):
            mid = 0.5 * (lo + hi)
            d1 = (math.log(spot / strike) + (r + 0.5 * mid * mid) * t) / (mid * sqrt_t)
            d2 = d1 - mid * sqrt_t
            theo = (
                spot * norm_cdf(d1) - strike * disc * norm_cdf(d2)
                if opt == "CE"
                else strike * disc * norm_cdf(-d2) - spot * norm_cdf(-d1)
            )
            if abs(theo - px) < 1e-4:
                lo = hi = mid
                break
            if theo < px:
                lo = mid
            else:
                hi = mid
        solved = 0.5 * (lo + hi)
        if not math.isfinite(solved) or solved < 0.02 or solved > 2.49:
            return default_iv
        return round(solved, 4)

    @classmethod
    def evaluate_frontier_landscape(
        cls,
        symbol: str,
        underlying_price: float,
        chain: List[OptionStrikeData],
        dte: float = 2.0,
        sector_confluence_state: str = "CONFIRMED_LEADERSHIP",
        iv: Optional[float] = None,
        lot_size: Optional[int] = None,
        strike_step: Optional[float] = None,
    ) -> FrontierAnalysisResult:
        """
        Synthesizes Nuvama Open Interest walls with institutional Net GEX and Gamma Squeeze mechanics.
        """
        spec = NuvamaOptionsEngine.SYMBOL_SPECS.get(
            symbol.upper(), NuvamaOptionsEngine.SYMBOL_SPECS["NIFTY"]
        )
        eff_lot_size = int(lot_size or spec["lot_size"])
        eff_strike_step = float(strike_step or spec["strike_step"])

        # Resolve live median near-ATM implied volatility rather than always hardcoding 14%
        eff_iv = float(iv) if (iv is not None and iv > 0) else 0.0
        if eff_iv <= 0.0 and chain and underlying_price > 0:
            atm_ivs: List[float] = []
            for row in sorted(chain, key=lambda x: abs(x.strike - underlying_price))[:3]:
                for opt_t, bid, ask, ltp in (
                    ("CE", row.call_bid, row.call_ask, row.call_ltp),
                    ("PE", row.put_bid, row.put_ask, row.put_ltp),
                ):
                    px = ((bid + ask) / 2.0) if (bid > 0 and ask >= bid) else ltp
                    if px > 0:
                        est = cls.solve_effective_iv(px, underlying_price, row.strike, dte, option_type=opt_t, default_iv=0.0)
                        if est > 0:
                            atm_ivs.append(est)
            if atm_ivs:
                atm_ivs.sort()
                eff_iv = atm_ivs[len(atm_ivs) // 2]
        eff_iv = max(0.08, eff_iv or 0.14)

        # 1. Base Nuvama Analytics (Max Pain, Walls, Velocity)
        nuvama_res = NuvamaOptionsEngine.analyze(
            underlying_price=underlying_price,
            chain=chain,
            symbol=symbol,
            dte=dte,
        )

        if not chain or underlying_price <= 0.0:
            return FrontierAnalysisResult(
                symbol=symbol,
                underlying_price=underlying_price,
                net_gex_crores=0.0,
                gex_regime="TRANSITIONAL_NEUTRAL",
                gex_flip_strike=0.0,
                gamma_squeeze_score=0.0,
                nuvama=nuvama_res,
                sector_confluence=sector_confluence_state,
                actionable_signal="STAND_ASIDE",
                conviction_pct=0,
                execution_strategy="WAIT_FOR_GEX_FLIP",
                frontier_thesis="Insufficient option chain data for Greeks/GEX evaluation.",
            )

        # 2. Compute Synthetic Forward F via Put-Call Parity at near-ATM strikes (Black-76 pricing)
        pricing_forward = underlying_price
        if chain and underlying_price > 0:
            candidates = sorted(chain, key=lambda x: abs(x.strike - underlying_price))
            for item in candidates[:3]:
                # Require tight, contemporaneous quotes on both legs (never mix stale LTP with live quote)
                has_live_c = (item.call_bid > 0 and item.call_ask > 0 and item.call_ask >= item.call_bid)
                has_live_p = (item.put_bid > 0 and item.put_ask > 0 and item.put_ask >= item.put_bid)
                if has_live_c and has_live_p:
                    c_mid = (item.call_bid + item.call_ask) / 2.0
                    p_mid = (item.put_bid + item.put_ask) / 2.0
                    c_spread_ok = (item.call_ask - item.call_bid) <= max(0.50, c_mid * 0.05)
                    p_spread_ok = (item.put_ask - item.put_bid) <= max(0.50, p_mid * 0.05)
                    if c_spread_ok and p_spread_ok:
                        synthetic_f = item.strike + (c_mid - p_mid)
                        if abs(synthetic_f - underlying_price) <= (underlying_price * 0.02):
                            pricing_forward = round(synthetic_f, 2)
                            break
                elif item.call_ltp > 0 and item.put_ltp > 0:
                    # Fallback for tape/mock playback without L2 book
                    synthetic_f = item.strike + (item.call_ltp - item.put_ltp)
                    if abs(synthetic_f - underlying_price) <= (underlying_price * 0.02):
                        pricing_forward = round(synthetic_f, 2)
                        break

        total_net_gex = 0.0
        total_abs_gex = 0.0
        strike_gex: List[Tuple[float, float]] = []

        is_fwd = (pricing_forward != underlying_price)
        for item in chain:
            greeks = cls.calculate_greeks(
                spot=pricing_forward,
                strike=item.strike,
                dte=dte,
                iv=eff_iv,
                call_oi=item.call_oi,
                put_oi=item.put_oi,
                lot_size=eff_lot_size,
                is_forward=is_fwd,
            )
            total_net_gex += greeks.net_gex
            total_abs_gex += abs(greeks.net_gex)
            strike_gex.append((item.strike, greeks.net_gex))

        # 3. Detect the GEX Flip (Zero Gamma) level. The standard definition (SpotGamma /
        # SqueezeMetrics) is the SPOT level S* where aggregate dealer gamma changes sign:
        #     sum_k NetGEX(K_k; S*) = 0
        # This is NOT a cumulative sum across strikes at the current spot (that answers a
        # different question and is not invariant to iteration order). Scan ~40 candidate
        # spots around the current price and interpolate the zero crossing; fall back to a
        # per-strike sign change only if no crossing exists.
        strike_gex.sort(key=lambda x: x[0])
        gex_flip = nuvama_res.call_wall_strike
        strikes = [float(item.strike) for item in chain if float(item.strike) > 0]
        min_k = min(strikes) - eff_strike_step if strikes else underlying_price * 0.96
        max_k = max(strikes) + eff_strike_step if strikes else underlying_price * 1.04
        lo_spot = max(underlying_price * 0.90, min(min_k, underlying_price * 0.96))
        hi_spot = min(underlying_price * 1.10, max(max_k, underlying_price * 1.04))
        if hi_spot <= lo_spot:
            lo_spot, hi_spot = underlying_price * 0.95, underlying_price * 1.05
        n_scan = 41
        scan_spots = [lo_spot + (hi_spot - lo_spot) * i / (n_scan - 1) for i in range(n_scan)]
        scan_gex: List[Tuple[float, float]] = []
        for s_cand in scan_spots:
            tot = 0.0
            for item in chain:
                g = cls.calculate_greeks(
                    spot=s_cand,
                    strike=item.strike,
                    dte=dte,
                    iv=eff_iv,
                    call_oi=item.call_oi,
                    put_oi=item.put_oi,
                    lot_size=eff_lot_size,
                    is_forward=False,
                )
                tot += g.net_gex
            scan_gex.append((s_cand, tot))
        crossings: List[float] = []
        for i in range(len(scan_gex) - 1):
            s1, g1 = scan_gex[i]
            s2, g2 = scan_gex[i + 1]
            if (g1 <= 0 < g2) or (g1 >= 0 > g2):
                if abs(g2 - g1) > 1e-12:
                    crossings.append(round(s1 + (s2 - s1) * (-g1) / (g2 - g1), 1))
        if crossings:
            gex_flip = min(crossings, key=lambda x: abs(x - underlying_price))
        else:
            # Per-strike sign change fallback (noisier, but better than nothing).
            for i in range(len(strike_gex) - 1):
                s1, g1 = strike_gex[i]
                s2, g2 = strike_gex[i + 1]
                if (g1 < 0 and g2 > 0) or (g1 > 0 and g2 < 0):
                    gex_flip = round((s1 + s2) / 2.0, 1)
                    break

        # 4. Scale-Free Normalized GEX Regime (invariant across NIFTY and mid-cap stock OI notions)
        net_gex_ratio = (total_net_gex / total_abs_gex) if total_abs_gex > 0 else 0.0
        if total_abs_gex > 0.25 and net_gex_ratio < -0.10:
            gex_regime = "SHORT_GAMMA_VOLATILITY"
        elif total_abs_gex > 0.25 and net_gex_ratio > 0.10:
            gex_regime = "LONG_GAMMA_PINNING"
        else:
            gex_regime = "TRANSITIONAL_NEUTRAL"

        # 5. Gamma Squeeze Probability Telemetry
        dist_to_call_wall = nuvama_res.call_wall_strike - underlying_price
        tot_chain_oi = sum(s.call_oi + s.put_oi for s in chain)
        vel_threshold = max(eff_lot_size * 5.0, tot_chain_oi * 0.015)
        squeeze_score = 0.0

        if dist_to_call_wall <= (eff_strike_step * 1.5):
            squeeze_score += 40.0
        if nuvama_res.near_atm_oi_velocity > vel_threshold:
            squeeze_score += 30.0
        if gex_regime == "SHORT_GAMMA_VOLATILITY":
            squeeze_score += 20.0
        if sector_confluence_state == "CONFIRMED_LEADERSHIP":
            squeeze_score += 10.0

        squeeze_score = min(100.0, squeeze_score)

        # 6. Actionable Alpha Decision
        signal = "STAND_ASIDE"
        strategy = "WAIT_FOR_GEX_FLIP"
        conviction = 50
        thesis_parts = []

        if squeeze_score >= 70.0 and nuvama_res.trade_recommendation == "BUY_CE":
            signal = "BUY_CE"
            strategy = "GAMMA_MOMENTUM_BREAKOUT"
            conviction = int(squeeze_score)
            thesis_parts.append(
                f"🚨 GAMMA SQUEEZE ALERT ({squeeze_score:.0f}/100): "
                f"Spot ({underlying_price:.1f}) pressing Call Wall ({nuvama_res.call_wall_strike:.0f}). "
                f"Dealers trapped in {gex_regime}. Short-covering forced futures buying underway."
            )
        elif gex_regime == "LONG_GAMMA_PINNING" and abs(underlying_price - nuvama_res.max_pain_strike) > eff_strike_step:
            signal = "STAND_ASIDE"
            strategy = "MEAN_REVERSION_PIN"
            conviction = 55
            thesis_parts.append(
                f"🧲 MAX PAIN PIN RISK: Market in Long Gamma ({total_net_gex:+.1f} Cr) with spot ({underlying_price:.1f}) separated from Max Pain ({nuvama_res.max_pain_strike:.0f}) — pinning/fade risk hurts breakout long premium."
            )
        elif nuvama_res.trade_recommendation in ("BUY_CE", "BUY_PE") and sector_confluence_state == "CONFIRMED_LEADERSHIP":
            signal = nuvama_res.trade_recommendation
            strategy = "SECTOR_CONFLUENCE_TREND"
            conviction = 84
            thesis_parts.append(
                f"🏛️ SECTOR CONFLUENCE: {symbol} aligned with broader peer group flow. "
                f"Institutional flow confirmed at {nuvama_res.sentiment}."
            )
        else:
            thesis_parts.append(
                f"⚖️ RANGEBOUND: Net GEX={total_net_gex:+.1f} Cr. Squeeze score low ({squeeze_score:.0f}/100). Stand aside."
            )

        return FrontierAnalysisResult(
            symbol=symbol,
            underlying_price=underlying_price,
            net_gex_crores=round(total_net_gex, 2),
            gex_regime=gex_regime,
            gex_flip_strike=gex_flip,
            gamma_squeeze_score=round(squeeze_score, 1),
            nuvama=nuvama_res,
            sector_confluence=sector_confluence_state,
            actionable_signal=signal,
            conviction_pct=conviction,
            execution_strategy=strategy,
            frontier_thesis=" | ".join(thesis_parts),
        )


GreeksGexEngine = FrontierAnalyticsEngine
GexAnalysisResult = FrontierAnalysisResult

