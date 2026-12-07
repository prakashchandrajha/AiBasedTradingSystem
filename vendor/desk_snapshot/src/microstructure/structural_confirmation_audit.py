"""Causal refinement audit engine for NIFTY ITM_1 + Layer-A 0.40x ATR confirmation.

Strictly offline & zero-lookahead:
- Strict ITM_1 selection using OptionResolver.calculate_atm_strike(NIFTY, F_t) at t_entry,
  never dynamically switching to ATM/OTM on illiquid ticks.
- Full all-entry MAE across 10s, 20s, 30s, 60s, and 120s (no survivor bias), plus separate
  MAE_BEFORE_500_FOR_WINNERS.
- Exact 4-way mutually exclusive competing-event partition within 120s (+500 before -250,
  +500 after -250 before -500, -500 before +500, neither barrier reached).
- Causal Control A (structural acceptance outside broken range) and Control B (executable
  friction, delta+gamma futures points needed, remaining causal structural runway).
- Causal failure taxonomy matching Section 5 verbatim.
"""
from __future__ import annotations

import bisect
from dataclasses import asdict, dataclass
from datetime import datetime
import math
from typing import Any, Sequence
from zoneinfo import ZoneInfo

from src.math.greeks import GreeksCalculator, MIN_T
from src.math.trading_calcy import TradingCalcy
from src.microstructure.fast500_audit import CausalStructureEngine, RISK_FREE_RATE, SECONDS_PER_YEAR
from src.scanner.option_resolver import OptionResolver

IST = ZoneInfo("Asia/Kolkata")
QTY_NIFTY = 65
NIFTY_STEP = 50.0
CAPITAL_LIMIT_RS = 50_000.0
MAX_QUOTE_AGE_SEC = 5.0
ATR_GRID: tuple[float, ...] = (0.30, 0.35, 0.40, 0.45)

FAILURE_CATEGORIES: tuple[str, ...] = (
    "FALSE_BREAK_REENTRY",
    "VWAP_CONFLICT",
    "SPREAD_DETERIORATION",
    "OPTION_ALREADY_EXPANDED",
    "LATE_CONFIRMATION",
    "IV_REVERSAL",
    "STRUCTURE_INVALIDATED",
    "LOW_FOLLOW_THROUGH",
    "OTHER",
)


def delta_gamma_pts_needed_500(
    *,
    option_pts_needed: float,
    delta: float | None,
    gamma: float | None,
) -> float | None:
    """Solve |delta| * dx + 0.5 * gamma * dx^2 = option_pts_needed cleanly."""
    if option_pts_needed <= 0.0 or delta is None or not math.isfinite(delta):
        return None
    d_abs = abs(float(delta))
    if d_abs < 0.05 and (gamma is None or gamma <= 1e-8):
        return None
    g_val = float(gamma) if (gamma is not None and math.isfinite(gamma) and gamma > 1e-8) else 0.0
    if g_val > 1e-8:
        disc = d_abs * d_abs + 2.0 * g_val * float(option_pts_needed)
        if disc >= 0.0:
            return round((-d_abs + math.sqrt(disc)) / g_val, 2)
    return round(float(option_pts_needed) / max(d_abs, 0.05), 2)


def compute_next_causal_structural_obstacle(
    *,
    engine: CausalStructureEngine,
    direction: str,
    fut_ltp: float,
    vwap_fut: float,
    tick_size: float = 0.05,
) -> tuple[float | None, float | None, str]:
    """Find nearest completed causal structural obstacle ahead of `fut_ltp`.

    Uses ONLY completed intervals/pivots/ORB levels strictly prior to current open bar
    plus current causal VWAP. Returns `(obstacle_level, remaining_runway_pts, source_label)`.
    """
    d_sign = 1 if str(direction).upper() in ("BUY", "CE", "LONG") else -1
    min_gap = 2.0 * max(tick_size, 0.05)
    candidates: list[tuple[float, str]] = []

    if d_sign > 0:
        if engine._swing_high is not None and (engine._swing_high - fut_ltp) > min_gap:
            candidates.append((float(engine._swing_high), "SWING_HIGH"))
        if engine._orb_ready and engine._orb_high is not None and (engine._orb_high - fut_ltp) > min_gap:
            candidates.append((float(engine._orb_high), "ORB_HIGH"))
        if vwap_fut > 0.0 and (vwap_fut - fut_ltp) > min_gap:
            candidates.append((float(vwap_fut), "VWAP"))
        bars_5m = list(engine.timing.completed_5m)[-12:]
        if bars_5m:
            hi_60 = max(b.high for b in bars_5m)
            if (hi_60 - fut_ltp) > min_gap:
                candidates.append((float(hi_60), "HIGH_60M"))
        bars_1m = list(engine.timing.completed_1m)[-15:]
        if bars_1m:
            hi_15 = max(b.high for b in bars_1m)
            if (hi_15 - fut_ltp) > min_gap:
                candidates.append((float(hi_15), "HIGH_15M"))
        if not candidates:
            return None, None, "OPEN_SKY"
        best_lvl, best_src = min(candidates, key=lambda x: x[0] - fut_ltp)
        return round(best_lvl, 4), round(best_lvl - fut_ltp, 2), best_src

    if engine._swing_low is not None and (fut_ltp - engine._swing_low) > min_gap:
        candidates.append((float(engine._swing_low), "SWING_LOW"))
    if engine._orb_ready and engine._orb_low is not None and (fut_ltp - engine._orb_low) > min_gap:
        candidates.append((float(engine._orb_low), "ORB_LOW"))
    if vwap_fut > 0.0 and (fut_ltp - vwap_fut) > min_gap:
        candidates.append((float(vwap_fut), "VWAP"))
    bars_5m = list(engine.timing.completed_5m)[-12:]
    if bars_5m:
        lo_60 = min(b.low for b in bars_5m)
        if (fut_ltp - lo_60) > min_gap:
            candidates.append((float(lo_60), "LOW_60M"))
    bars_1m = list(engine.timing.completed_1m)[-15:]
    if bars_1m:
        lo_15 = min(b.low for b in bars_1m)
        if (fut_ltp - lo_15) > min_gap:
            candidates.append((float(lo_15), "LOW_15M"))
    if not candidates:
        return None, None, "OPEN_SKY"
    best_lvl, best_src = min(candidates, key=lambda x: fut_ltp - x[0])
    return round(best_lvl, 4), round(fut_ltp - best_lvl, 2), best_src


def select_strict_strike_at_entry(
    *,
    bucket: str,  # "ITM_1" | "ATM" | "OTM_1_NTM"
    t_entry: float,
    direction: str,
    fut_ltp: float,
    target_expiry: str,
    option_lookup: dict[tuple[str, str, str, float], str],  # (NIFTY, CE|PE, exp, strike) -> symbol
    option_books: dict[str, tuple[list[float], list[tuple[float, float, float, float, float, float, float, float]]]],
    fut_times: Sequence[float],
    fut_prices: Sequence[float],
    qty: int = QTY_NIFTY,
    strike_step: float = NIFTY_STEP,
    capital_limit: float = CAPITAL_LIMIT_RS,
    max_quote_age_sec: float = MAX_QUOTE_AGE_SEC,
    override_strike: float | None = None,
) -> dict[str, Any]:
    """Select EXACT target strike bucket at `t_entry` without dynamic hindsight substitution."""
    side = "CE" if str(direction).upper() in ("BUY", "CE", "LONG") else "PE"
    atm_strike = OptionResolver.calculate_atm_strike("NIFTY", fut_ltp)
    sign_dir = 1.0 if side == "CE" else -1.0
    if override_strike is not None:
        target_strike = round(float(override_strike), 2)
    elif bucket == "ITM_1":
        target_strike = round(atm_strike - sign_dir * strike_step, 2)
    elif bucket == "ATM":
        target_strike = round(atm_strike, 2)
    elif bucket == "OTM_1_NTM":
        target_strike = round(atm_strike + sign_dir * strike_step, 2)
    else:
        raise ValueError(f"Unsupported strict bucket: {bucket}")

    def _fail(reason: str, **extra: Any) -> dict[str, Any]:
        return {
            "available": False,
            "unavailable_reason": reason,
            "strike_bucket": bucket,
            "option_type": side,
            "atm_strike": atm_strike,
            "strike": target_strike,
            "option_symbol": extra.get("option_symbol"),
            **extra,
        }

    sym = option_lookup.get(("NIFTY", side, target_expiry, target_strike))
    if not sym:
        return _fail("MISSING_SYMBOL_IN_MASTER")

    book = option_books.get(sym)
    if not book or not book[0]:
        return _fail("NO_QUOTE_PRIOR_TO_ENTRY", option_symbol=sym)

    o_ts, o_rows = book
    idx = bisect.bisect_right(o_ts, t_entry) - 1
    if idx < 0:
        return _fail("NO_QUOTE_PRIOR_TO_ENTRY", option_symbol=sym)

    quote_age = t_entry - float(o_ts[idx])
    if quote_age > max_quote_age_sec:
        return _fail("STALE_QUOTE_GT_5S", option_symbol=sym, quote_age_sec=round(quote_age, 2))

    bid_ex, ask_ex, b0, a0, l1_ask_q, l5_ask_q, vol, oi = o_rows[idx]
    if b0 <= 0.0 or a0 < b0 or bid_ex <= 0.0 or ask_ex <= 0.0:
        return _fail("CROSSED_OR_ZERO_L1", option_symbol=sym, quote_age_sec=round(quote_age, 2))

    if l5_ask_q < qty:
        return _fail(
            "INSUFFICIENT_L5_DEPTH",
            option_symbol=sym,
            l1_ask_qty=round(l1_ask_q, 1),
            l5_ask_qty=round(l5_ask_q, 1),
        )

    outlay = float(ask_ex) * qty
    if outlay > capital_limit:
        return _fail("EXCEEDS_50K_CAPITAL", option_symbol=sym, capital_outlay_rs=round(outlay, 2))

    mid0 = 0.5 * (b0 + a0)
    spread_pts = max(0.0, a0 - b0)
    buy_fee = float(TradingCalcy.calculate_fo_leg_fees(ask_ex, qty, "BUY", "OPT")["total_friction"])
    sell_fee = float(TradingCalcy.calculate_fo_leg_fees(bid_ex, qty, "SELL", "OPT")["total_friction"])
    exact_rt_friction = round(buy_fee + sell_fee, 2)
    option_pts_needed_500 = round((500.0 + exact_rt_friction + (ask_ex - bid_ex) * qty) / float(qty), 4)

    exp_dt = datetime.strptime(target_expiry, "%Y-%m-%d").replace(hour=15, minute=30, tzinfo=IST)
    tau_years = max(MIN_T, (exp_dt.timestamp() - t_entry) / SECONDS_PER_YEAR)
    spot_equiv = fut_ltp * math.exp(-RISK_FREE_RATE * tau_years)
    iv_now = GreeksCalculator.implied_volatility(
        market_price=mid0,
        spot=spot_equiv,
        strike=target_strike,
        time_to_expiry_years=tau_years,
        option_type=side,
        risk_free_rate=RISK_FREE_RATE,
        forward=fut_ltp,
    )
    delta = gamma = theta_day = vega_pct = None
    if iv_now is not None and math.isfinite(iv_now) and iv_now > 0.0:
        g = GreeksCalculator.calculate_greeks(
            spot=spot_equiv,
            strike=target_strike,
            time_to_expiry_years=tau_years,
            risk_free_rate=RISK_FREE_RATE,
            volatility=iv_now,
            option_type=side,
            forward=fut_ltp,
        )
        delta = round(float(g.delta), 4)
        gamma = round(float(g.gamma), 6)
        theta_day = round(float(g.theta_per_day), 2)
        vega_pct = round(float(g.vega_per_pct), 2)

    # Trailing 60s causal option mid expansion prior to t_entry
    opt_pre_60s_exp_rs = None
    idx_60 = bisect.bisect_right(o_ts, t_entry - 60.0) - 1
    if idx_60 >= 0 and (t_entry - 60.0 - float(o_ts[idx_60])) <= 30.0:
        _, _, pb0, pa0, *_ = o_rows[idx_60]
        if pb0 > 0.0 and pa0 >= pb0:
            opt_pre_60s_exp_rs = round((float(ask_ex) - 0.5 * (pb0 + pa0)) * qty, 2)

    # Causal 2m pre-entry IV change
    iv_pre_change_2m = None
    idx_2m = bisect.bisect_right(o_ts, t_entry - 120.0) - 1
    if iv_now is not None and idx_2m >= 0 and (t_entry - 120.0 - float(o_ts[idx_2m])) <= 30.0:
        _, _, pb2, pa2, *_ = o_rows[idx_2m]
        if pb2 > 0.0 and pa2 >= pb2:
            if_2 = bisect.bisect_right(fut_times, t_entry - 120.0) - 1
            f_2 = float(fut_prices[if_2]) if (if_2 >= 0 and (t_entry - 120.0 - float(fut_times[if_2])) <= 60.0) else fut_ltp
            tau_2 = max(MIN_T, tau_years + 120.0 / SECONDS_PER_YEAR)
            iv_2 = GreeksCalculator.implied_volatility(
                market_price=0.5 * (pb2 + pa2),
                spot=f_2 * math.exp(-RISK_FREE_RATE * tau_2),
                strike=target_strike,
                time_to_expiry_years=tau_2,
                option_type=side,
                risk_free_rate=RISK_FREE_RATE,
                forward=f_2,
            )
            if iv_2 is not None:
                iv_pre_change_2m = round(iv_now - iv_2, 6)

    fut_pts_needed = delta_gamma_pts_needed_500(
        option_pts_needed=option_pts_needed_500,
        delta=delta,
        gamma=gamma,
    )

    return {
        "available": True,
        "unavailable_reason": "",
        "strike_bucket": bucket,
        "option_type": side,
        "atm_strike": atm_strike,
        "strike": target_strike,
        "option_symbol": sym,
        "quote_age_sec": round(quote_age, 2),
        "ask_exec": round(float(ask_ex), 4),
        "bid_exec": round(float(bid_ex), 4),
        "mid0": round(mid0, 4),
        "spread_pts": round(spread_pts, 4),
        "spread_rs": round(spread_pts * qty, 2),
        "spread_pct_500": round((spread_pts * qty) / 500.0, 4),
        "capital_outlay_rs": round(outlay, 2),
        "l1_ask_qty": round(l1_ask_q, 1),
        "l5_ask_qty": round(l5_ask_q, 1),
        "volume": round(vol, 0),
        "oi": round(oi, 0),
        "exact_rt_friction": exact_rt_friction,
        "option_pts_needed_500": option_pts_needed_500,
        "fut_pts_needed_500": fut_pts_needed,
        "iv_entry": round(iv_now, 6) if iv_now is not None else None,
        "iv_pre_change_2m": iv_pre_change_2m,
        "delta": delta,
        "gamma": gamma,
        "theta_per_day": theta_day,
        "vega_per_pct": vega_pct,
        "opt_pre_60s_exp_rs": opt_pre_60s_exp_rs,
    }


def resolve_structural_confirmation_entry(
    *,
    t_setup: float,
    d_sign: int,
    edge_level: float,
    atr_5m: float,
    atr_mult: float,
    fut_times: Sequence[float],
    fut_prices: Sequence[float],
    fut_vwaps: Sequence[float],
    session_end_ts: float,
    confirm_window_sec: float = 180.0,
) -> tuple[dict[str, Any] | None, str | None]:
    """Find causal momentum confirmation >= `atr_mult * atr_5m` from setup onset/anchor.

    Enforces Control A (structural acceptance): at confirmation `t_confirm`, futures MUST
    remain outside `edge_level` in trade direction (`d_sign * (F - edge_level) > 0`).
    Returns `(entry_info, rejection_reason)`.
    """
    if not fut_times or t_setup >= session_end_ts:
        return None, "MISSING_FUTURES_STREAM"
    i0 = bisect.bisect_left(fut_times, t_setup)
    if i0 >= len(fut_times):
        return None, "NO_FUTURE_TICKS_AFTER_SETUP"

    atr_use = max(float(atr_5m), 1.0)
    f0 = float(fut_prices[i0])

    # Causal onset anchor within [t_setup, t_setup + 45s]
    i_end_onset = bisect.bisect_right(fut_times, min(t_setup + 45.0, session_end_ts))
    t_anc = float(fut_times[i0])
    f_anc = f0
    for k in range(i0, i_end_onset):
        fk = float(fut_prices[k])
        dist = d_sign * (fk - edge_level)
        if -0.10 * atr_use <= dist <= 0.35 * atr_use:
            t_anc = float(fut_times[k])
            f_anc = fk
            break

    i_anc = bisect.bisect_right(fut_times, t_anc)
    i_end_conf = bisect.bisect_right(fut_times, min(t_anc + confirm_window_sec, session_end_ts))
    need_dist = float(atr_mult) * atr_use

    for k in range(i_anc, i_end_conf):
        tk = float(fut_times[k])
        fk = float(fut_prices[k])
        if d_sign * (fk - f_anc) < need_dist:
            continue
        # Control A: Futures must still be outside broken range at confirmation timestamp!
        move_from_edge = d_sign * (fk - edge_level)
        if move_from_edge <= 0.0:
            return None, "REJECTED_CONTROL_A_REENTERED_RANGE"
        vw_k = float(fut_vwaps[k]) if fut_vwaps[k] > 0.0 else fk
        z_dir = d_sign * (fk - vw_k) / atr_use
        return {
            "t_entry": round(tk, 3),
            "t_onset_anchor": round(t_anc, 3),
            "delay_from_setup_sec": round(tk - t_setup, 3),
            "fut_ltp": round(fk, 4),
            "vwap_fut": round(vw_k, 4),
            "z_dir": round(z_dir, 4),
            "move_from_edge_pts": round(move_from_edge, 2),
            "move_from_anchor_pts": round(d_sign * (fk - f_anc), 2),
        }, None

    return None, "NO_CONFIRMATION_WITHIN_180S"


def evaluate_refinement_entry(
    *,
    t0: float,
    d_sign: int,
    fut_ltp0: float,
    edge_level: float,
    atr_5m: float,
    strike_info: dict[str, Any],
    target_expiry: str,
    opt_times: Sequence[float],
    opt_rows: Sequence[tuple[float, float, float, float, float, float, float, float]],
    fut_times: Sequence[float],
    fut_prices: Sequence[float],
    session_end_ts: float,
    fee_cache: dict[tuple[int, float], float] | None = None,
    qty: int = QTY_NIFTY,
) -> dict[str, Any] | None:
    """Deep adverse-excursion, 4-way competing event, IV/spread shift, and failure attribution audit."""
    if not strike_info.get("available"):
        return None
    ask0 = float(strike_info["ask_exec"])
    bid0_exec = float(strike_info["bid_exec"])
    spread0 = float(strike_info["spread_pts"])
    strike_px = float(strike_info["strike"])
    side = str(strike_info["option_type"])
    buy_fee = float(TradingCalcy.calculate_fo_leg_fees(ask0, qty, "BUY", "OPT")["total_friction"])
    cache = fee_cache if fee_cache is not None else {}

    def _sell_fee(px: float) -> float:
        key = (qty, round(px, 2))
        v = cache.get(key)
        if v is None:
            v = float(TradingCalcy.calculate_fo_leg_fees(px, qty, "SELL", "OPT")["total_friction"])
            cache[key] = v
        return v

    def _net_at(bid_px: float) -> float:
        return (bid_px - ask0) * qty - (buy_fee + _sell_fee(bid_px))

    i_start = bisect.bisect_right(opt_times, t0)
    i_end_eod = bisect.bisect_right(opt_times, session_end_ts)
    if i_end_eod <= i_start:
        return None

    # Pre-scan option ticks in [t0, min(t0+120s, session_end)] + up to 300s/EOD for secondary context
    i_end_120 = bisect.bisect_right(opt_times, min(t0 + 120.0, session_end_ts))
    mae_by_h: dict[int, float | None] = {10: None, 20: None, 30: None, 60: None, 120: None}
    mfe_120: float | None = None
    opt_bid_min_120: float | None = None

    first_n250_dt: float | None = None
    first_n500_dt: float | None = None
    first_n750_dt: float | None = None
    first_p500_dt: float | None = None
    first_adverse_barrier = "NONE"
    min_before_500_120: float = 0.0
    mae_before_500_winners_120: float | None = None

    # 30s, 60s, 120s competing-event tracking: (+500 before -250), (+500 before -500)
    b250_status: dict[int, str] = {30: "PENDING", 60: "PENDING", 120: "PENDING"}
    b500_status: dict[int, str] = {30: "PENDING", 60: "PENDING", 120: "PENDING"}
    # Exhaustive 4-way partition within 120s: track whether -250 touched before +500
    touched_n250_120 = False
    touched_n500_120 = False
    four_way_120: str | None = None

    for k in range(i_start, i_end_120):
        dt = float(opt_times[k]) - t0
        bid_k = float(opt_rows[k][0])
        pnl = _net_at(bid_k)
        opt_bid_min_120 = bid_k if opt_bid_min_120 is None or bid_k < opt_bid_min_120 else opt_bid_min_120
        mfe_120 = pnl if mfe_120 is None or pnl > mfe_120 else mfe_120

        for h in (10, 20, 30, 60, 120):
            if dt <= float(h):
                cur = mae_by_h[h]
                mae_by_h[h] = pnl if cur is None or pnl < cur else cur

        if first_n250_dt is None and pnl <= -250.0:
            first_n250_dt = round(dt, 3)
        if first_n500_dt is None and pnl <= -500.0:
            first_n500_dt = round(dt, 3)
        if first_n750_dt is None and pnl <= -750.0:
            first_n750_dt = round(dt, 3)

        if first_p500_dt is None:
            if pnl >= 500.0:
                first_p500_dt = round(dt, 3)
                mae_before_500_winners_120 = round(min_before_500_120, 2)
            elif pnl < min_before_500_120:
                min_before_500_120 = pnl

        if four_way_120 is None:
            if pnl <= -500.0:
                touched_n500_120 = True
                four_way_120 = "N500_BEFORE_P500"
            elif pnl >= 500.0:
                four_way_120 = "P500_AFTER_N250_BEFORE_N500" if touched_n250_120 else "P500_BEFORE_N250"
            elif pnl <= -250.0:
                touched_n250_120 = True

        for h in (30, 60, 120):
            if dt <= float(h):
                if b250_status[h] == "PENDING":
                    if pnl <= -250.0:
                        b250_status[h] = "LOSS"
                    elif pnl >= 500.0:
                        b250_status[h] = "WIN"
                if b500_status[h] == "PENDING":
                    if pnl <= -500.0:
                        b500_status[h] = "LOSS"
                    elif pnl >= 500.0:
                        b500_status[h] = "WIN"

    if four_way_120 is None:
        four_way_120 = "NEITHER_BARRIER_REACHED"

    if first_n750_dt is not None and (first_n500_dt is None or first_n750_dt < first_n500_dt):
        first_adverse_barrier = "-750"
    elif first_n500_dt is not None and (first_p500_dt is None or first_n500_dt < first_p500_dt):
        first_adverse_barrier = "-500"
    elif first_n250_dt is not None and (first_p500_dt is None or first_n250_dt < first_p500_dt):
        first_adverse_barrier = "-250"
    elif first_p500_dt is not None:
        first_adverse_barrier = "+500"
    else:
        first_adverse_barrier = "TIMEOUT"

    # Also check 300s time_to_500 for cross-comparison with Stage-1 scorecard
    t500_300s = first_p500_dt
    if t500_300s is None:
        i_end_300 = bisect.bisect_right(opt_times, min(t0 + 300.0, session_end_ts))
        for k in range(i_end_120, i_end_300):
            if _net_at(float(opt_rows[k][0])) >= 500.0:
                t500_300s = round(float(opt_times[k]) - t0, 3)
                break

    def _opt_row_at(sec: float) -> tuple[float, float, float, float] | None:
        th = min(t0 + sec, session_end_ts)
        if (t0 + sec) > session_end_ts:
            return None
        j = bisect.bisect_left(opt_times, th)
        if j < len(opt_times) and opt_times[j] <= session_end_ts:
            r = opt_rows[j]
            return float(r[0]), float(r[2]), float(r[3]), float(opt_times[j])
        return None

    def _fut_at(sec: float) -> float | None:
        th = min(t0 + sec, session_end_ts)
        if (t0 + sec) > session_end_ts:
            return None
        j = bisect.bisect_left(fut_times, th)
        if j < len(fut_prices) and fut_times[j] <= session_end_ts:
            return float(fut_prices[j])
        return None

    net_marks: dict[int, float | None] = {}
    spread_marks: dict[int, float | None] = {}
    for sec in (30, 60, 120, 300):
        row_h = _opt_row_at(float(sec))
        if row_h is not None:
            bid_h, b0_h, a0_h, _ = row_h
            net_marks[sec] = round(_net_at(bid_h), 2)
            spread_marks[sec] = round(max(0.0, a0_h - b0_h), 4)
        else:
            net_marks[sec] = None
            spread_marks[sec] = None

    # Futures MFE / MAE & range re-entry within 120s and 30s
    if_0 = bisect.bisect_right(fut_times, t0)
    if_30 = bisect.bisect_right(fut_times, min(t0 + 30.0, session_end_ts))
    if_120 = bisect.bisect_right(fut_times, min(t0 + 120.0, session_end_ts))
    fut_moves_120 = [d_sign * (float(fut_prices[k]) - fut_ltp0) for k in range(if_0, if_120)]
    fut_mae_120 = round(min(fut_moves_120), 2) if fut_moves_120 else None
    fut_mfe_120 = round(max(fut_moves_120), 2) if fut_moves_120 else None

    min_edge_dist_30 = min([d_sign * (float(fut_prices[k]) - edge_level) for k in range(if_0, if_30)], default=1.0)
    min_edge_dist_120 = min([d_sign * (float(fut_prices[k]) - edge_level) for k in range(if_0, if_120)], default=1.0)
    failed_back_inside_30s = min_edge_dist_30 < -0.10
    failed_back_inside_120s = min_edge_dist_120 < -0.10

    f_60 = _fut_at(60.0)
    f_120 = _fut_at(120.0)
    fut_pts_60s = round(d_sign * (f_60 - fut_ltp0), 2) if f_60 is not None else None
    fut_pts_120s = round(d_sign * (f_120 - fut_ltp0), 2) if f_120 is not None else None
    level_remained_valid_120s = (d_sign * (f_120 - edge_level) > 0.0) if f_120 is not None else None

    # Post-entry causal IV change at 60s and 120s
    exp_dt = datetime.strptime(target_expiry, "%Y-%m-%d").replace(hour=15, minute=30, tzinfo=IST)

    def _iv_after(sec: float, f_px: float | None) -> float | None:
        r_h = _opt_row_at(sec)
        if r_h is None or f_px is None or strike_info.get("iv_entry") is None:
            return None
        _, b0_h, a0_h, t_h = r_h
        if b0_h <= 0.0 or a0_h < b0_h:
            return None
        tau_h = max(MIN_T, (exp_dt.timestamp() - t_h) / SECONDS_PER_YEAR)
        return GreeksCalculator.implied_volatility(
            market_price=0.5 * (b0_h + a0_h),
            spot=f_px * math.exp(-RISK_FREE_RATE * tau_h),
            strike=strike_px,
            time_to_expiry_years=tau_h,
            option_type=side,
            risk_free_rate=RISK_FREE_RATE,
            forward=f_px,
        )

    iv_60 = _iv_after(60.0, f_60)
    iv_120 = _iv_after(120.0, f_120)
    iv_entry = strike_info.get("iv_entry")
    iv_chg_60 = round(iv_60 - iv_entry, 6) if (iv_60 is not None and iv_entry is not None) else None
    iv_chg_120 = round(iv_120 - iv_entry, 6) if (iv_120 is not None and iv_entry is not None) else None

    spread_chg_60 = (
        round(spread_marks[60] - spread0, 4) if spread_marks.get(60) is not None else None
    )
    opt_bid_mae_120_pts = (
        round(opt_bid_min_120 - ask0, 2) if opt_bid_min_120 is not None else None
    )

    return {
        "mae_10s": round(mae_by_h[10], 2) if mae_by_h[10] is not None else None,
        "mae_20s": round(mae_by_h[20], 2) if mae_by_h[20] is not None else None,
        "mae_30s": round(mae_by_h[30], 2) if mae_by_h[30] is not None else None,
        "mae_60s": round(mae_by_h[60], 2) if mae_by_h[60] is not None else None,
        "mae_120s_all": round(mae_by_h[120], 2) if mae_by_h[120] is not None else None,
        "mfe_120s_all": round(mfe_120, 2) if mfe_120 is not None else None,
        "mae_before_500_winners_120s": mae_before_500_winners_120,
        "mae_non_winners_120s": (
            round(mae_by_h[120], 2) if (first_p500_dt is None and mae_by_h[120] is not None) else None
        ),
        "reached_500_30s": first_p500_dt is not None and first_p500_dt <= 30.0,
        "reached_500_60s": first_p500_dt is not None and first_p500_dt <= 60.0,
        "reached_500_120s": first_p500_dt is not None and first_p500_dt <= 120.0,
        "reached_500_300s": t500_300s is not None,
        "time_to_500_120s_sec": first_p500_dt,
        "time_to_500_300s_sec": t500_300s,
        "first_event_120s": four_way_120,
        "first_adverse_barrier": first_adverse_barrier,
        "time_to_first_n250_sec": first_n250_dt,
        "time_to_first_n500_sec": first_n500_dt,
        "time_to_first_n750_sec": first_n750_dt,
        "p500_before_n250_30s": b250_status[30] == "WIN",
        "p500_before_n250_60s": b250_status[60] == "WIN",
        "p500_before_n250_120s": b250_status[120] == "WIN",
        "p500_before_n500_30s": b500_status[30] == "WIN",
        "p500_before_n500_60s": b500_status[60] == "WIN",
        "p500_before_n500_120s": b500_status[120] == "WIN",
        "n500_before_p500_30s": b500_status[30] == "LOSS",
        "n500_before_p500_60s": b500_status[60] == "LOSS",
        "n500_before_p500_120s": b500_status[120] == "LOSS",
        "timeout_30s": b500_status[30] == "PENDING",
        "timeout_60s": b500_status[60] == "PENDING",
        "timeout_120s": b500_status[120] == "PENDING",
        "net_30s": net_marks[30],
        "net_60s": net_marks[60],
        "net_120s": net_marks[120],
        "net_300s": net_marks[300],
        "fut_pts_60s": fut_pts_60s,
        "fut_pts_120s": fut_pts_120s,
        "fut_mae_120s": fut_mae_120,
        "fut_mfe_120s": fut_mfe_120,
        "opt_bid_mae_120s_pts": opt_bid_mae_120_pts,
        "spread_30s_pts": spread_marks[30],
        "spread_60s_pts": spread_marks[60],
        "spread_120s_pts": spread_marks[120],
        "spread_change_60s_pts": spread_chg_60,
        "iv_60s": round(iv_60, 6) if iv_60 is not None else None,
        "iv_120s": round(iv_120, 6) if iv_120 is not None else None,
        "iv_change_after_60s": iv_chg_60,
        "iv_change_after_120s": iv_chg_120,
        "level_remained_valid_120s": level_remained_valid_120s,
        "failed_back_inside_30s": failed_back_inside_30s,
        "failed_back_inside_120s": failed_back_inside_120s,
    }


def classify_failure_reason(row: dict[str, Any]) -> str:
    """Assign primary causal failure taxonomy label (Section 5)."""
    if row.get("p500_before_n500_120s"):
        return "WIN_P500_BEFORE_N500"
    if row.get("failed_back_inside_120s"):
        return "FALSE_BREAK_REENTRY"
    z_dir = row.get("z_dir")
    if z_dir is not None and float(z_dir) < 0.0:
        return "VWAP_CONFLICT"
    sp_rs = float(row.get("spread_rs") or 0.0)
    sp_chg_60 = float(row.get("spread_change_60s_pts") or 0.0) * float(row.get("qty") or QTY_NIFTY)
    if sp_rs >= 100.0 or sp_chg_60 >= 30.0:
        return "SPREAD_DETERIORATION"
    opt_exp = row.get("opt_pre_60s_exp_rs")
    if opt_exp is not None and float(opt_exp) >= 200.0:
        return "OPTION_ALREADY_EXPANDED"
    atr = max(float(row.get("atr_5m") or 1.0), 1.0)
    mv_comp = float(row.get("move_from_edge_pts") or 0.0)
    if mv_comp >= 0.70 * atr:
        return "LATE_CONFIRMATION"
    fut_120 = row.get("fut_pts_120s")
    iv_chg = row.get("iv_change_after_120s")
    if fut_120 is not None and float(fut_120) >= 0.0 and iv_chg is not None and float(iv_chg) <= -0.005:
        return "IV_REVERSAL"
    fut_mae = row.get("fut_mae_120s")
    if fut_mae is not None and float(fut_mae) <= -0.50 * atr:
        return "STRUCTURE_INVALIDATED"
    if row.get("level_remained_valid_120s") is True:
        return "LOW_FOLLOW_THROUGH"
    return "OTHER"
