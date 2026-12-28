#!/usr/bin/env python3
"""
execution/position_math.py — the arithmetic of an OPEN option position.

WHY THIS MODULE EXISTS
----------------------
The cockpit could already tell a CIO *where* the stops and walls are. It could not answer
the three questions a discretionary trader actually asks while sitting in a trade:

  1. "How much does waiting cost me?"            -> theta burn (₹/hour) and the minutes of
                                                   patience the current open profit buys.
  2. "How big is normal noise in MY premium?"    -> one-sigma option move from delta *and
                                                   gamma, vs the ATR the stops are based on.
  3. "Hold or exit right now?"                   -> EV of holding to the two barriers minus
                                                   theta, compared with a zero edge for exit,
                                                   plus the break-even probability of touching
                                                   target that would justify holding.

Everything here is deliberately driftless where drift cannot be measured. A driftless
first-passage probability is the honest null: it says "if nothing is trending, here is the
chance of tagging the level before expiry". A trend view has to be supplied by the CIO, and
`p_first_required` states exactly how much directional conviction is needed to beat exiting.

Conventions that match the rest of the repo
-------------------------------------------
* Premiums and strikes are in index points / rupees per share, quantity is contracts*units.
* `calculate_greeks` in greeks_gex returns theta per DAY and vega per 1 vol point; this module
  does the same so the numbers can be added together.
* All probabilities are computed on the OPTION's remaining life (`dte_days`), not on the
  intraday session, because that is the horizon over which the premium decays.
"""
from __future__ import annotations

import math
from decimal import Decimal as D, ROUND_HALF_UP
from typing import Any, Dict, List, Optional

R_RATE = 0.053
SESSION_MINUTES = 375.0
TRADING_DAYS_PER_YEAR = 252.0
BARS_15M_PER_DAY = 25.0
# Step 0 tape measurement (200 15m bars each): NIFTY std(dClose)/mean(TR)=0.726,
# BANKNIFTY=0.718, FINNIFTY=0.724 (Brownian range theory=0.627 vs old normal-E|X| bug 1.2533).
ATR_TO_SIGMA_MEASURED = 0.72
_ATR_TO_SIGMA = ATR_TO_SIGMA_MEASURED  # backward-compatible alias


def spot_sigma_15m_from_atr(atr_15m_pts: float) -> float:
    """Single source of truth converting 15m True-Range ATR into 1-sigma 15m close-to-close spot move."""
    return max(0.0, float(atr_15m_pts or 0.0)) * ATR_TO_SIGMA_MEASURED


DEFAULT_IV = 0.14


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def bs_price(spot: float, strike: float, t_years: float, iv: float, option_type: str = "CE") -> float:
    """Black-Scholes price with continuous r. Returns 0.0 on degenerate inputs."""
    if spot <= 0 or strike <= 0 or iv <= 0 or t_years <= 0:
        return 0.0
    t = max(float(t_years), 1e-6)
    sq = math.sqrt(t)
    d1 = (math.log(spot / strike) + (R_RATE + 0.5 * iv * iv) * t) / (iv * sq)
    d2 = d1 - iv * sq
    disc = math.exp(-R_RATE * t)
    if str(option_type).upper().startswith("C"):
        return max(0.0, spot * norm_cdf(d1) - strike * disc * norm_cdf(d2))
    return max(0.0, strike * disc * norm_cdf(-d2) - spot * norm_cdf(-d1))


def bs_greeks(
    spot: float,
    strike: float,
    t_years: float,
    iv: float,
    option_type: str = "CE",
) -> Dict[str, float]:
    """Signed delta, gamma, theta (₹/day) and vega (₹ per 1 vol point) for ONE unit."""
    out = {"delta": 0.0, "gamma": 0.0, "theta_day": 0.0, "vega_pt": 0.0}
    if spot <= 0 or strike <= 0 or iv <= 0 or t_years <= 0:
        return out
    t = max(float(t_years), 1e-6)
    sq = math.sqrt(t)
    is_call = str(option_type).upper().startswith("C")
    d1 = (math.log(spot / strike) + (R_RATE + 0.5 * iv * iv) * t) / (iv * sq)
    d2 = d1 - iv * sq
    disc = math.exp(-R_RATE * t)
    pdf = norm_pdf(d1)
    carry = R_RATE * strike * disc

    out["delta"] = norm_cdf(d1) if is_call else norm_cdf(d1) - 1.0
    out["gamma"] = pdf / (spot * iv * sq)
    # Theta per calendar day. The carry term changes sign between calls and puts.
    theta_year = -(spot * pdf * iv) / (2.0 * sq)
    theta_year += (-carry * norm_cdf(d2)) if is_call else (carry * norm_cdf(-d2))
    out["theta_day"] = theta_year / 365.0
    out["vega_pt"] = spot * sq * pdf / 100.0
    return out


def spot_for_premium(
    premium: float,
    strike: float,
    t_years: float,
    iv: float,
    option_type: str = "CE",
) -> Optional[float]:
    """Inverts `bs_price` for spot: the underlying level at which this option is worth `premium`.

    Used to turn an option-premium target/stop into the spot barrier the probability maths
    needs. Monotone in spot for both option types, so a bracket + bisection is exact enough
    (1e-4 of the bracket) and cannot diverge.
    """
    if premium <= 0 or strike <= 0 or iv <= 0 or t_years <= 0:
        return None
    is_call = str(option_type).upper().startswith("C")
    lo, hi = strike * 0.25, strike * 4.0
    p_lo = bs_price(lo, strike, t_years, iv, option_type)
    p_hi = bs_price(hi, strike, t_years, iv, option_type)
    # Price is monotone in spot: rising for a call, falling for a put. Clamp to the bracket
    # instead of returning None, so a target beyond the bracket still yields a usable barrier.
    if is_call:
        if p_hi < premium:
            return round(hi, 2)
        if p_lo > premium:
            return round(lo, 2)
    else:
        if p_lo < premium:
            return round(lo, 2)
        if p_hi > premium:
            return round(hi, 2)
    for _ in range(64):
        mid = 0.5 * (lo + hi)
        px = bs_price(mid, strike, t_years, iv, option_type)
        # For a call price rises with spot; for a put it falls.
        if (px < premium) == is_call:
            lo = mid
        else:
            hi = mid
    return round(0.5 * (lo + hi), 2)


def first_passage_prob(spot: float, barrier: float, sigma_annual: float, t_years: float) -> float:
    """P(spot touches `barrier` on or before `t_years`), driftless lognormal.

    Reflection principle: for dS = sigma*S*dW, P(max S_t >= U) = 2*Phi(-ln(U/S)/(sigma*sqrt(T))).
    Symmetric for a barrier below spot. This is a marginal touch probability, not a
    "which barrier comes first" probability; `_p_first` combines them for the EV.
    """
    if spot <= 0 or barrier <= 0 or sigma_annual <= 0 or t_years <= 0:
        return 0.0
    if abs(math.log(barrier / spot)) < 1e-12:
        return 1.0
    z = abs(math.log(barrier / spot)) / (sigma_annual * math.sqrt(t_years))
    return max(0.0, min(1.0, 2.0 * norm_cdf(-z)))


def two_barrier_probs(a: float, b: float) -> tuple[float, float]:
    """Exact P(W_t hits +a before -b on [0, 1]) and P(-b before +a) for standard BM W_0=0.

    Normalise log-barrier distances by sigma*sqrt(T): a = |ln(U/S)|/(sigma*sqrt(T)),
    b = |ln(L/S)|/(sigma*sqrt(T)). Uses the image-method series when w = a + b >= 0.45 and
    switches seamlessly to the absorption limit (b/w, a/w) for small w where non-exit < 1e-10.
    """
    if a <= 0.0:
        return (1.0, 0.0) if b > 0.0 else (0.5, 0.5)
    if b <= 0.0:
        return (0.0, 1.0)
    w = a + b
    if w < 0.45:
        return (b / w, a / w)
    n_terms = max(12, int(math.ceil(8.0 / (2.0 * w))) + 2)
    pa = 0.0
    pb = 0.0
    for k in range(-n_terms, n_terms + 1):
        d1 = a - 2 * k * w
        d2 = a + 2 * b - 2 * k * w
        pa += (1.0 if d1 > 0 else -1.0) * norm_cdf(-abs(d1)) - (1.0 if d2 > 0 else -1.0) * norm_cdf(-abs(d2))
        e1 = b - 2 * k * w
        e2 = b + 2 * a - 2 * k * w
        pb += (1.0 if e1 > 0 else -1.0) * norm_cdf(-abs(e1)) - (1.0 if e2 > 0 else -1.0) * norm_cdf(-abs(e2))
    pa = max(0.0, min(1.0, pa))
    pb = max(0.0, min(1.0, pb))
    tot = pa + pb
    if tot > 1.0:
        pa, pb = pa / tot, pb / tot
    return pa, pb


def _p_first(spot: float, upper: float, lower: float, sigma_annual: float, t_years: float) -> float:
    """Exact P(target touched before stop | one of them is touched by t_years), driftless lognormal."""
    if spot <= 0 or upper <= 0 or lower <= 0 or sigma_annual <= 0 or t_years <= 0:
        return 0.5
    sig_sq = sigma_annual * math.sqrt(t_years)
    a = abs(math.log(upper / spot)) / sig_sq
    b = abs(math.log(lower / spot)) / sig_sq
    pa, pb = two_barrier_probs(a, b)
    if pa + pb <= 1e-15:
        return 0.5
    return max(0.0, min(1.0, pa / (pa + pb)))


def adverse_option_move_pts(
    spot: float,
    strike: float,
    t_years: float,
    iv: float,
    spot_move_pts: float,
    option_type: str = "CE",
    *,
    delta_fallback: Optional[float] = None,
    short_strike: Optional[float] = None,
    short_iv: Optional[float] = None,
) -> float:
    """Exact BSM adverse premium drop for an unfavourable spot swing of `spot_move_pts`.

    For long options (and long-debit verticals), positive convexity cushions adverse moves,
    so exact BSM repricing avoids the wrong-sign `+0.5 * Gamma * dS^2` Taylor blow-up near 0-DTE.
    Falls back to `spot_move_pts * |delta_fallback|` only when BSM inputs are unavailable.
    """
    ds = max(0.0, float(spot_move_pts or 0.0))
    if ds <= 0.0:
        return 0.0
    if spot > 0.0 and strike > 0.0 and iv > 0.0 and t_years > 0.0:
        opt = "CE" if str(option_type).upper().startswith("C") else "PE"
        adverse_spot = max(1e-6, spot - ds) if opt == "CE" else (spot + ds)
        cur_long = bs_price(spot, strike, t_years, iv, opt)
        adv_long = bs_price(adverse_spot, strike, t_years, iv, opt)
        if short_strike is not None and float(short_strike) > 0.0:
            s_iv = float(short_iv) if (short_iv is not None and float(short_iv) > 0.0) else iv
            cur_short = bs_price(spot, float(short_strike), t_years, s_iv, opt)
            adv_short = bs_price(adverse_spot, float(short_strike), t_years, s_iv, opt)
            cur_net = cur_long - cur_short
            adv_net = adv_long - adv_short
            if cur_net > 0.0:
                return max(0.0, min(cur_net, cur_net - adv_net))
        elif cur_long > 0.0:
            return max(0.0, min(cur_long, cur_long - adv_long))
    if delta_fallback is not None:
        return ds * max(0.05, abs(float(delta_fallback)))
    return 0.0


def one_sigma_option_move_pts(
    spot: float,
    strike: float,
    t_years: float,
    iv: float,
    spot_sigma_pts: float,
    option_type: str = "CE",
) -> Dict[str, float]:
    """One-sigma premium move from a one-sigma spot move, using exact adverse BSM convexity.

    delta-only ("|Δ| x ATR") overstates adverse loss on long options (convexity helps) and can
    distort ATM / short-dated risk gates; `delta_pts`/`gamma_pts` remain exposed for telemetry.
    """
    g = bs_greeks(spot, strike, t_years, iv, option_type)
    ds = max(0.0, float(spot_sigma_pts))
    delta_pts = abs(g["delta"]) * ds
    gamma_pts = 0.5 * abs(g["gamma"]) * ds * ds
    adverse_move = adverse_option_move_pts(
        spot=spot,
        strike=strike,
        t_years=t_years,
        iv=iv,
        spot_move_pts=ds,
        option_type=option_type,
    )
    one_sigma = adverse_move if adverse_move > 0 else delta_pts
    return {
        "delta_pts": round(delta_pts, 3),
        "gamma_pts": round(gamma_pts, 3),
        "one_sigma_pts": round(one_sigma, 3),
    }


def described_sigma_annual(from_atr15_pts: float, spot: float) -> float:
    """Relative annualised sigma implied by a 15-minute True-Range ATR in points.

    sigma_15m = k * ATR_15m (measured k=0.72); 25 15-min bars per session; 252 sessions per year.
    """
    if spot <= 0 or from_atr15_pts <= 0:
        return 0.0
    sigma_15m_pts = spot_sigma_15m_from_atr(from_atr15_pts)
    sigma_daily_pts = sigma_15m_pts * math.sqrt(BARS_15M_PER_DAY)
    return (sigma_daily_pts / spot) * math.sqrt(TRADING_DAYS_PER_YEAR)


def open_risk_inr(trade: Dict[str, Any]) -> float:
    """Remaining loss at the CURRENT stop for one open trade (net debit for spreads)."""
    try:
        entry = float(trade.get("entry_price") or 0.0)
        sl = float(trade.get("stop_loss") or 0.0)
        qty = int(trade.get("quantity") or 0)
    except (TypeError, ValueError):
        return 0.0
    return round(max(0.0, entry - sl) * max(0, qty), 2)


def leg_exposure(
    *,
    spot: float,
    strike: float,
    t_years: float,
    iv: float,
    option_type: str,
    quantity: int,
    side: int = 1,
) -> Dict[str, float]:
    """Rupee greeks for one leg. `side` is +1 for a long leg, -1 for the short hedge leg."""
    g = bs_greeks(spot, strike, t_years, iv, option_type)
    qty = int(side) * int(quantity)
    return {
        "delta": round(g["delta"] * qty, 2),
        "gamma": round(g["gamma"] * qty, 6),
        "theta_inr_per_day": round(g["theta_day"] * qty, 2),
        "vega_inr_per_vol_pt": round(g["vega_pt"] * qty, 2),
        "delta_inr_per_1pct": round(g["delta"] * qty * spot * 0.01, 2),
    }


_INV_SQRT2 = 0.7071067811865475
_INV_SQRT2PI = 0.3989422804014327
_GL8_X = (
    -0.9602898564975363, -0.7966664774136267, -0.5255324099163290, -0.1834346424956498,
    0.1834346424956498, 0.5255324099163290, 0.7966664774136267, 0.9602898564975363,
)
_GL8_W = (
    0.1012285362903763, 0.2223810344533745, 0.3137066458778873, 0.3626837833783620,
    0.3626837833783620, 0.3137066458778873, 0.2223810344533745, 0.1012285362903763,
)


def _ncdf(x: float) -> float:
    return 0.5 * math.erfc(-x * _INV_SQRT2)


def settle_tau_minutes(remaining_minutes: float, settle_window_minutes: float = 30.0) -> float:
    """Effective BSM variance time (minutes) under NSE's final-30m VWAP expiry settlement."""
    rem = max(0.0, float(remaining_minutes))
    win = max(1.0, float(settle_window_minutes))
    if rem >= win:
        return rem - (2.0 / 3.0) * win
    ratio = rem / win
    return ratio * ratio * (rem / 3.0)


def net_sell_unit_2026(px: float, qty: int) -> float:
    """April 2026 NSE variable net sell proceeds per unit (sunk ₹23.60 brokerage+GST cancels in EV diff)."""
    px_v = max(0.05, float(px))
    q = max(1, int(qty))
    val = px_v * q
    stt = math.floor(0.0015 * val + 0.5)
    txn_sebi = 0.0003563 * val  # 0.03553% NSE + 0.0001% SEBI
    var_cost = stt + 1.18 * txn_sebi
    return px_v - var_cost / q


def _bs_fast(spot: float, strike: float, tau: float, iv: float, is_call: bool, r_rate: float = R_RATE) -> float:
    if tau <= 1e-10:
        return max(0.0, spot - strike) if is_call else max(0.0, strike - spot)
    v = iv * math.sqrt(tau)
    disc = math.exp(-r_rate * tau)
    d1 = (math.log(spot / strike) + (r_rate + 0.5 * iv * iv) * tau) / v
    d2 = d1 - v
    if is_call:
        return max(0.0, spot * _ncdf(d1) - strike * disc * _ncdf(d2))
    return max(0.0, strike * disc * _ncdf(-d2) - spot * _ncdf(-d1))


def _bsm_inv_spot(
    px: float,
    strike: float,
    tau: float,
    iv: float,
    is_call: bool,
    s_init: float,
    r_rate: float = R_RATE,
) -> float:
    """Fast Newton-Raphson BSM spot inversion (<12 iters, 1e-7 accuracy)."""
    if tau <= 1e-10:
        return (strike + px) if is_call else max(1e-3, strike - px)
    s = max(1e-3, float(s_init))
    v = max(1e-8, iv * math.sqrt(tau))
    for _ in range(16):
        val = _bs_fast(s, strike, tau, iv, is_call, r_rate=r_rate)
        err = val - px
        if abs(err) < 1e-7:
            break
        d1 = (math.log(s / strike) + (r_rate + 0.5 * iv * iv) * tau) / v
        delta = _ncdf(d1) if is_call else (_ncdf(d1) - 1.0)
        if abs(delta) > 1e-5:
            s_next = s - err / delta
            if 0.1 * strike <= s_next <= 4.0 * strike:
                s = s_next
                continue
        s *= 1.04 if ((err < 0.0) == is_call) else 0.96
    return max(1e-3, s)


def _solve_vertical_spot(
    net_px: float,
    k_long: float,
    k_short: float,
    tau: float,
    iv_long: float,
    iv_short: float,
    is_call: bool,
    s_init: float,
    delta_net: float,
    mark_ref: float,
    r_rate: float = R_RATE,
) -> float:
    """BSM-inverted spot barrier for a debit vertical spread (safe delta-linear fallback)."""
    def _vspread(s: float) -> float:
        return _bs_fast(s, k_long, tau, iv_long, is_call, r_rate) - _bs_fast(s, k_short, tau, iv_short, is_call, r_rate)

    lo = max(1e-3, min(k_long, k_short) * 0.5)
    hi = max(k_long, k_short) * 2.0
    v_lo, v_hi = _vspread(lo), _vspread(hi)
    if (is_call and v_lo < net_px < v_hi) or ((not is_call) and v_hi < net_px < v_lo):
        for _ in range(36):
            mid = 0.5 * (lo + hi)
            vm = _vspread(mid)
            if abs(vm - net_px) < 1e-5:
                return mid
            if (vm < net_px) == is_call:
                lo = mid
            else:
                hi = mid
        return 0.5 * (lo + hi)
    d_abs = max(0.02, abs(delta_net))
    shift = (net_px - mark_ref) / d_abs
    return max(1e-3, s_init + shift if is_call else s_init - shift)


def _cn_moving_barrier_fallback(
    *,
    s0: float,
    strike: float,
    tau_exp: float,
    d_tau: float,
    t_flat: float,
    iv_long: float,
    sig_s: float,
    v_now: float,
    target_px: float,
    stop_px: float,
    v_tgt_exit: float,
    v_stp_exit: float,
    spread_pts: float,
    qty: int,
    is_call: bool,
    spot_stop: Optional[float],
    mu_s: float,
    r_rate: float,
    charge_friction: bool,
    short_strike: Optional[float] = None,
    iv_short: Optional[float] = None,
    n_x: int = 20,
    n_t: int = 8,
) -> Dict[str, float]:
    """Implicit Thomas PDE for sharply diverging moving boundaries or mixed option+spot barriers."""
    dt_t = t_flat / n_t
    dt_tau = d_tau / n_t
    l_logs = [0.0] * (n_t + 1)
    u_logs = [0.0] * (n_t + 1)
    vl_val = [0.0] * (n_t + 1)
    vu_val = [0.0] * (n_t + 1)
    prev_l = s0 * 0.995
    prev_u = s0 * 1.005

    def _opt_px(s: float, tau: float) -> float:
        base = _bs_fast(s, strike, tau, iv_long, is_call, r_rate=r_rate)
        if short_strike:
            base -= _bs_fast(s, float(short_strike), tau, float(iv_short or iv_long), is_call, r_rate=r_rate)
        return max(0.0, base)

    for m in range(n_t + 1):
        tau_m = max(1e-8, tau_exp - m * dt_tau)
        u_px = target_px if is_call else stop_px
        l_px = stop_px if is_call else target_px
        if short_strike:
            d_net_est = abs(_bs_fast(s0 * 1.001, strike, tau_exp, iv_long, is_call, r_rate) - _bs_fast(s0 * 0.999, strike, tau_exp, iv_long, is_call, r_rate) - (_bs_fast(s0 * 1.001, float(short_strike), tau_exp, float(iv_short or iv_long), is_call, r_rate) - _bs_fast(s0 * 0.999, float(short_strike), tau_exp, float(iv_short or iv_long), is_call, r_rate))) / (0.002 * s0)
            u_m = _solve_vertical_spot(u_px, strike, float(short_strike), tau_m, iv_long, float(iv_short or iv_long), is_call, prev_u, d_net_est, _opt_px(s0, tau_m), r_rate)
            l_m = _solve_vertical_spot(l_px, strike, float(short_strike), tau_m, iv_long, float(iv_short or iv_long), is_call, prev_l, d_net_est, _opt_px(s0, tau_m), r_rate)
        else:
            u_m = _bsm_inv_spot(u_px, strike, tau_m, iv_long, is_call, prev_u, r_rate=r_rate)
            l_m = _bsm_inv_spot(l_px, strike, tau_m, iv_long, is_call, prev_l, r_rate=r_rate)

        vh_l = v_stp_exit if is_call else v_tgt_exit
        vh_u = v_tgt_exit if is_call else v_stp_exit
        if spot_stop is not None and spot_stop > 0.0:
            ss = float(spot_stop)
            if is_call and ss > l_m:
                l_m = ss
                raw_opt = max(stop_px, _opt_px(ss, tau_m))
                slip_eff = max(0.0, stop_px - v_stp_exit) if charge_friction else 0.0
                vh_l = net_sell_unit_2026(max(0.05, raw_opt - 0.5 * spread_pts - max(0.0, slip_eff - (stop_px - net_sell_unit_2026(stop_px, qty)))), qty) if charge_friction else raw_opt
            elif (not is_call) and ss < u_m:
                u_m = ss
                raw_opt = max(stop_px, _opt_px(ss, tau_m))
                vh_u = net_sell_unit_2026(max(0.05, raw_opt - 0.5 * spread_pts), qty) if charge_friction else raw_opt

        if u_m <= l_m * (1.0 + 1e-5):
            u_m = l_m * (1.0 + 1e-5)
        prev_u, prev_l = u_m, l_m
        u_logs[m] = math.log(u_m)
        l_logs[m] = math.log(max(1e-3, l_m))
        vl_val[m], vu_val[m] = vh_l, vh_u

    du = 1.0 / n_x
    n_int = n_x - 1
    tau_f = max(1e-8, tau_exp - d_tau)
    l_end = max(1e-6, u_logs[n_t] - l_logs[n_t])
    v_surv = []
    for i in range(1, n_x):
        opt_f = _opt_px(math.exp(l_logs[n_t] + (i * du) * l_end), tau_f)
        val_f = net_sell_unit_2026(max(0.05, opt_f - 0.5 * spread_pts), qty) if charge_friction else opt_f
        v_surv.append(val_f - v_now)
    v_u = [0.0] * n_int
    v_d = [0.0] * n_int
    p_u = [0.0] * n_int
    p_d = [0.0] * n_int
    p_s = [1.0] * n_int
    mu_x = mu_s - 0.5 * sig_s * sig_s
    s2 = sig_s * sig_s

    for m in range(n_t - 1, -1, -1):
        l_0 = max(1e-6, u_logs[m] - l_logs[m])
        l_1 = max(1e-6, u_logs[m + 1] - l_logs[m + 1])
        w_mid = 0.5 * (l_0 + l_1)
        dl0_dt = (l_logs[m + 1] - l_logs[m]) / dt_t
        dlw_dt = (l_1 - l_0) / dt_t
        diff_u = 0.5 * s2 / (w_mid * w_mid)
        a_diff = diff_u / (du * du)

        a_arr = [0.0] * n_int
        b_arr = [0.0] * n_int
        c_arr = [0.0] * n_int
        for i in range(n_int):
            u_i = (i + 1) * du
            drift_u = (mu_x - (dl0_dt + u_i * dlw_dt)) / w_mid
            if abs(drift_u) * du < 1.9 * diff_u:
                # Peclet < 2: second-order central differencing preserves strict M-matrix positivity
                sub = a_diff - 0.5 * drift_u / du
                sup = a_diff + 0.5 * drift_u / du
            elif drift_u >= 0.0:
                sub = a_diff
                sup = a_diff + drift_u / du
            else:
                sub = a_diff - drift_u / du
                sup = a_diff
            a_arr[i] = -dt_t * sub
            c_arr[i] = -dt_t * sup
            b_arr[i] = 1.0 + dt_t * (sub + sup)

        rhs_vs = list(v_surv)
        rhs_vu = list(v_u)
        rhs_vd = list(v_d)
        rhs_pu = list(p_u)
        rhs_pd = list(p_d)
        rhs_ps = list(p_s)

        rhs_vd[0] -= a_arr[0] * (vl_val[m] - v_now)
        rhs_pd[0] -= a_arr[0]
        rhs_vu[-1] -= c_arr[-1] * (vu_val[m] - v_now)
        rhs_pu[-1] -= c_arr[-1]

        c_p = [0.0] * n_int
        inv_b = 1.0 / b_arr[0]
        c_p[0] = c_arr[0] * inv_b
        rhs_vs[0] *= inv_b
        rhs_vu[0] *= inv_b
        rhs_vd[0] *= inv_b
        rhs_pu[0] *= inv_b
        rhs_pd[0] *= inv_b
        rhs_ps[0] *= inv_b
        for i in range(1, n_int):
            inv_d = 1.0 / (b_arr[i] - a_arr[i] * c_p[i - 1])
            c_p[i] = c_arr[i] * inv_d
            ai = a_arr[i]
            rhs_vs[i] = (rhs_vs[i] - ai * rhs_vs[i - 1]) * inv_d
            rhs_vu[i] = (rhs_vu[i] - ai * rhs_vu[i - 1]) * inv_d
            rhs_vd[i] = (rhs_vd[i] - ai * rhs_vd[i - 1]) * inv_d
            rhs_pu[i] = (rhs_pu[i] - ai * rhs_pu[i - 1]) * inv_d
            rhs_pd[i] = (rhs_pd[i] - ai * rhs_pd[i - 1]) * inv_d
            rhs_ps[i] = (rhs_ps[i] - ai * rhs_ps[i - 1]) * inv_d
        for i in range(n_int - 2, -1, -1):
            cp = c_p[i]
            rhs_vs[i] -= cp * rhs_vs[i + 1]
            rhs_vu[i] -= cp * rhs_vu[i + 1]
            rhs_vd[i] -= cp * rhs_vd[i + 1]
            rhs_pu[i] -= cp * rhs_pu[i + 1]
            rhs_pd[i] -= cp * rhs_pd[i + 1]
            rhs_ps[i] -= cp * rhs_ps[i + 1]
        v_surv, v_u, v_d, p_u, p_d, p_s = rhs_vs, rhs_vu, rhs_vd, rhs_pu, rhs_pd, rhs_ps

    u0 = (math.log(s0) - l_logs[0]) / max(1e-6, u_logs[0] - l_logs[0])
    idx_f = u0 * n_x - 1.0
    i0 = max(0, min(n_int - 2, int(math.floor(idx_f))))
    frac = max(0.0, min(1.0, idx_f - i0))

    def _interp(arr: List[float]) -> float:
        return arr[i0] * (1.0 - frac) + arr[i0 + 1] * frac

    pu_v = max(0.0, min(1.0, _interp(p_u)))
    pd_v = max(0.0, min(1.0, _interp(p_d)))
    ps_v = max(0.0, min(1.0, _interp(p_s)))
    ev_u = _interp(v_u)
    ev_d = _interp(v_d)
    ev_s = _interp(v_surv)
    return {
        "ev_hold_ps": ev_u + ev_d + ev_s,
        "ev_tgt_ps": ev_u if is_call else ev_d,
        "ev_stp_ps": ev_d if is_call else ev_u,
        "ev_surv_ps": ev_s,
        "p_target": pu_v if is_call else pd_v,
        "p_stop": pd_v if is_call else pu_v,
        "p_flat": ps_v,
        "e_tau_hold_frac": 0.5 * (pu_v + pd_v) + ps_v,
    }


def _solve_moving_barrier_hold_ev(
    *,
    s0: float,
    strike: float,
    tau_exp: float,
    d_tau: float,
    t_flat: float,
    iv_long: float,
    sig_s: float,
    mark: float,
    target: float,
    stop_loss: float,
    spread_pts: float,
    qty: int,
    is_call: bool,
    upper0: float,
    lower0: float,
    delta_net: float,
    spot_stop: Optional[float] = None,
    short_strike: Optional[float] = None,
    iv_short: Optional[float] = None,
    mu_s: float = 0.0,
    poll_sec: float = 4.0,
    r_rate: float = R_RATE,
    charge_friction: bool = True,
) -> Dict[str, float]:
    """<0.08 ms pure-Python moving-barrier hold-EV solver (Pelsser/Kunitomo + CN fallback)."""
    tau_flat = max(1e-8, tau_exp - d_tau)
    if is_call:
        u0, l0 = float(upper0), float(lower0)
    else:
        # Map spot domain monotonically: lower spot barrier -> target (for PE), upper spot barrier -> stop (for PE)
        u0, l0 = float(lower0), float(upper0)

    if short_strike:
        iv_s = float(iv_short or iv_long)
        mark_flat_ref = max(0.0, _bs_fast(s0, strike, tau_flat, iv_long, is_call, r_rate) - _bs_fast(s0, float(short_strike), tau_flat, iv_s, is_call, r_rate))
        ue = _solve_vertical_spot(
            target if is_call else stop_loss, strike, float(short_strike), tau_flat, iv_long, iv_s,
            is_call, u0, delta_net, mark_flat_ref, r_rate=r_rate,
        )
        le = _solve_vertical_spot(
            stop_loss if is_call else target, strike, float(short_strike), tau_flat, iv_long, iv_s,
            is_call, l0, delta_net, mark_flat_ref, r_rate=r_rate,
        )
    else:
        ue = _bsm_inv_spot(target if is_call else stop_loss, strike, tau_flat, iv_long, is_call, u0, r_rate=r_rate)
        le = _bsm_inv_spot(stop_loss if is_call else target, strike, tau_flat, iv_long, is_call, l0, r_rate=r_rate)

    if spot_stop is not None and spot_stop > 0.0:
        if is_call:
            le = float(spot_stop)
        else:
            ue = float(spot_stop)

    if charge_friction:
        v_now = net_sell_unit_2026(mark, qty)
        d1_0 = (math.log(s0 / strike) + (r_rate + 0.5 * iv_long * iv_long) * tau_exp) / (iv_long * math.sqrt(tau_exp))
        d_opt = _ncdf(d1_0) if is_call else (_ncdf(d1_0) - 1.0)
        d_abs = abs(delta_net) if short_strike else abs(d_opt)
        sig_c_sec = d_abs * s0 * sig_s / math.sqrt(SESSION_MINUTES * 60.0 * TRADING_DAYS_PER_YEAR)
        stp_fill = max(0.05, stop_loss - 0.5 * max(0.0, spread_pts) - 0.5826 * sig_c_sec * math.sqrt(max(0.0, poll_sec)))
        v_tgt = net_sell_unit_2026(target, qty)
        v_stp = net_sell_unit_2026(stp_fill, qty)
    else:
        v_now, v_tgt, v_stp = mark, target, stop_loss

    l_wid = max(1e-7, math.log(u0 / max(1e-6, l0)))
    x0 = min(max(math.log(s0 / max(1e-6, l0)), 1e-7), l_wid - 1e-7)
    g_u = math.log(max(1e-6, ue) / max(1e-6, u0)) / t_flat
    g_l = math.log(max(1e-6, le) / max(1e-6, l0)) / t_flat
    div_ratio = abs(g_u - g_l) * t_flat / l_wid

    if (ue <= le * (1.0 + 1e-5)) or (spot_stop is not None and float(spot_stop) > 0.0) or div_ratio > 0.45:
        out_cn = _cn_moving_barrier_fallback(
            s0=s0, strike=strike, tau_exp=tau_exp, d_tau=d_tau, t_flat=t_flat,
            iv_long=iv_long, sig_s=sig_s, v_now=v_now, target_px=target, stop_px=stop_loss,
            v_tgt_exit=v_tgt, v_stp_exit=v_stp, spread_pts=spread_pts, qty=qty,
            is_call=is_call, spot_stop=spot_stop, mu_s=mu_s, r_rate=r_rate,
            charge_friction=charge_friction, short_strike=short_strike, iv_short=iv_short,
        )
        out_cn["v_tgt_exit"] = v_tgt
        out_cn["v_stp_exit"] = v_stp
        out_cn["v_now"] = v_now
        out_cn["solver"] = "cn_pde_fallback"
        return out_cn

    g_bar = 0.5 * (g_u + g_l)
    mu_eff = (mu_s - 0.5 * sig_s * sig_s) - g_bar
    s2 = sig_s * sig_s
    st = sig_s * math.sqrt(t_flat)
    w_ratio = st / l_wid
    alpha = mu_eff / s2
    half_m2 = 0.5 * mu_eff * mu_eff / s2
    drift_dec = -half_m2 * t_flat
    pi = math.pi

    if abs(mu_eff) < 1e-12:
        p_inf_u = x0 / l_wid
    else:
        a2 = 2.0 * alpha
        if a2 * l_wid > 0.0:
            p_inf_u = (1.0 - math.exp(-a2 * x0)) / (1.0 - math.exp(-a2 * l_wid))
        else:
            p_inf_u = (math.exp(a2 * (l_wid - x0)) - math.exp(a2 * l_wid)) / (1.0 - math.exp(a2 * l_wid))
    p_inf_d = 1.0 - p_inf_u

    def _surv_opt_px(y_coord: float) -> float:
        s_term = l0 * math.exp(y_coord + g_bar * t_flat)
        px_v = _bs_fast(s_term, strike, tau_flat, iv_long, is_call, r_rate=r_rate)
        if short_strike:
            px_v -= _bs_fast(s_term, float(short_strike), tau_flat, float(iv_short or iv_long), is_call, r_rate=r_rate)
        return max(0.0, px_v)

    if w_ratio >= 0.18:
        n_max = min(60, max(6, int(math.ceil(math.sqrt(60.0) / (pi * w_ratio))) + 2))
        c_u = (s2 * pi / (l_wid * l_wid)) * math.exp(alpha * (l_wid - x0))
        c_d = (s2 * pi / (l_wid * l_wid)) * math.exp(-alpha * x0)
        rem_u = rem_d = et_u = et_d = 0.0
        for n in range(1, n_max + 1):
            npil = n * pi / l_wid
            gn = 0.5 * s2 * npil * npil + half_m2
            egt = math.exp(-gn * t_flat)
            s_d = n * math.sin(npil * x0)
            s_u = s_d if (n & 1) else -s_d
            rem_u += s_u * egt / gn
            rem_d += s_d * egt / gn
            tf = (1.0 - (1.0 + gn * t_flat) * egt) / (gn * gn)
            et_u += s_u * tf
            et_d += s_d * tf
        p_u = max(0.0, min(1.0, p_inf_u - c_u * rem_u))
        p_d = max(0.0, min(1.0, p_inf_d - c_d * rem_d))
        p_s = max(0.0, 1.0 - p_u - p_d)
        e_tau_u = (c_u * et_u / p_u) if p_u > 1e-8 else 0.5 * t_flat
        e_tau_d = (c_d * et_d / p_d) if p_d > 1e-8 else 0.5 * t_flat
        ev_surv = 0.0
        if p_s > 1e-10:
            hl = 0.5 * l_wid
            for xi, wi in zip(_GL8_X, _GL8_W):
                y = hl * (xi + 1.0)
                ss = 0.0
                for n in range(1, n_max + 1):
                    npil = n * pi / l_wid
                    ss += math.exp(-0.5 * s2 * npil * npil * t_flat) * math.sin(npil * x0) * math.sin(npil * y)
                dens = (2.0 / l_wid) * math.exp(alpha * (y - x0) + drift_dec) * ss
                if dens > 0.0:
                    opt_y = _surv_opt_px(y)
                    vy = net_sell_unit_2026(max(0.05, opt_y - 0.5 * max(0.0, spread_pts)), qty) if charge_friction else opt_y
                    ev_surv += wi * hl * dens * (vy - v_now)
    else:
        inv_st = 1.0 / st

        def _hit1(dist: float, dr: float) -> float:
            return _ncdf((-dist + dr * t_flat) * inv_st) + math.exp(max(-50.0, min(50.0, 2.0 * dr * dist / s2))) * _ncdf((-dist - dr * t_flat) * inv_st)

        p_u, p_d = _hit1(l_wid - x0, mu_eff), _hit1(x0, -mu_eff)
        p_s = max(0.0, 1.0 - p_u - p_d)
        e_tau_u = e_tau_d = 0.5 * t_flat
        ev_surv = 0.0
        if p_s > 1e-10:
            hl = 0.5 * l_wid
            cn = _INV_SQRT2PI * inv_st
            for xi, wi in zip(_GL8_X, _GL8_W):
                y = hl * (xi + 1.0)
                dens = 0.0
                for k in (-1, 0, 1):
                    z1 = (y - x0 - 2.0 * k * l_wid - mu_eff * t_flat) * inv_st
                    z2 = (y + x0 - 2.0 * k * l_wid - mu_eff * t_flat) * inv_st
                    dens += math.exp(max(-700.0, min(50.0, 2.0 * alpha * k * l_wid - 0.5 * z1 * z1))) - math.exp(max(-700.0, min(50.0, 2.0 * alpha * (k * l_wid - x0) - 0.5 * z2 * z2)))
                dens *= cn
                if dens > 0.0:
                    opt_y = _surv_opt_px(y)
                    vy = net_sell_unit_2026(max(0.05, opt_y - 0.5 * max(0.0, spread_pts)), qty) if charge_friction else opt_y
                    ev_surv += wi * hl * dens * (vy - v_now)

    v_u = v_tgt if is_call else v_stp
    v_d = v_stp if is_call else v_tgt
    ev_u = p_u * (v_u - v_now)
    ev_d = p_d * (v_d - v_now)
    e_tau_hold_frac = min(1.0, max(0.0, (p_u * e_tau_u + p_d * e_tau_d + p_s * t_flat) / t_flat))
    return {
        "ev_hold_ps": ev_u + ev_d + ev_surv,
        "ev_tgt_ps": ev_u if is_call else ev_d,
        "ev_stp_ps": ev_d if is_call else ev_u,
        "ev_surv_ps": ev_surv,
        "p_target": p_u if is_call else p_d,
        "p_stop": p_d if is_call else p_u,
        "p_flat": p_s,
        "e_tau_hold_frac": e_tau_hold_frac,
        "v_tgt_exit": v_tgt,
        "v_stp_exit": v_stp,
        "v_now": v_now,
        "solver": "pelsser" if w_ratio >= 0.18 else "kunitomo_ikeda",
    }


def analyze_position(
    *,
    direction: str,
    entry_price: float,
    mark: float,
    stop_loss: float,
    target: float,
    quantity: int,
    spot: float,
    strike: float,
    dte_days: float,
    atr_15m: float,
    horizon_minutes: float = SESSION_MINUTES,
    short_strike: Optional[float] = None,
    short_mark: Optional[float] = None,
    spot_stop: Optional[float] = None,
    max_mark_seen: Optional[float] = None,
    session_minutes: float = SESSION_MINUTES,
    spread_pts: float = 0.0,
    poll_seconds: float = 4.0,
    mu_annual: float = 0.0,
    charge_friction: bool = True,
    use_settlement_vwap: bool = False,
) -> Dict[str, Any]:
    """Hold-vs-exit arithmetic for one open position via moving-barrier PDE."""
    is_ce = "PE" not in str(direction or "CE").upper()
    option_type = "CE" if is_ce else "PE"
    qty = max(1, int(quantity))
    raw_dte = max(0.02, float(dte_days or 0.02))
    t_years = raw_dte / 365.0
    sess_min = max(60.0, float(session_minutes or SESSION_MINUTES))
    horizon = max(1.0, float(horizon_minutes or sess_min))
    horizon_days = horizon / sess_min
    t_horizon = horizon_days / TRADING_DAYS_PER_YEAR

    if mark <= 0 or entry_price <= 0 or stop_loss <= 0 or target <= 0 or spot <= 0 or strike <= 0:
        return {"status": "UNAVAILABLE", "reason": "NON_POSITIVE_INPUT"}
    if target <= mark or stop_loss >= mark:
        return {
            "status": "UNAVAILABLE",
            "reason": "BARRIER_THROUGH_MARK",
            "note": "target <= mark or stop >= mark; handle as an exit/trail, not as a hold decision",
        }

    from execution.analytics.greeks_gex import FrontierAnalyticsEngine

    iv_long = FrontierAnalyticsEngine.solve_effective_iv(
        market_price=mark + (float(short_mark) if short_mark else 0.0),
        spot=spot,
        strike=strike,
        dte=raw_dte,
        option_type=option_type,
        default_iv=0.0,
    )
    if iv_long <= 0:
        iv_long = DEFAULT_IV

    g_long = bs_greeks(spot, strike, t_years, iv_long, option_type)
    delta_net = g_long["delta"]
    gamma_net = g_long["gamma"]
    theta_net_day = g_long["theta_day"]
    vega_net_pt = g_long["vega_pt"]
    iv_short: Optional[float] = None
    if short_strike:
        iv_short = FrontierAnalyticsEngine.solve_effective_iv(
            market_price=float(short_mark or 0.0),
            spot=spot,
            strike=float(short_strike),
            dte=raw_dte,
            option_type=option_type,
            default_iv=iv_long,
        ) or iv_long
        g_short = bs_greeks(spot, float(short_strike), t_years, iv_short, option_type)
        delta_net -= g_short["delta"]
        gamma_net -= g_short["gamma"]
        theta_net_day -= g_short["theta_day"]
        vega_net_pt -= g_short["vega_pt"]

    upper: Optional[float]
    lower: Optional[float]
    if short_strike:
        if abs(delta_net) < 0.02:
            return {"status": "UNAVAILABLE", "reason": "VERTICAL_DELTA_TOO_SMALL"}
        d_abs = abs(delta_net)
        upper = round(spot + (target - mark) / d_abs, 2) if is_ce else round(spot - (target - mark) / d_abs, 2)
        lower = round(spot - (mark - stop_loss) / d_abs, 2) if is_ce else round(spot + (mark - stop_loss) / d_abs, 2)
    else:
        upper = spot_for_premium(target, strike, t_years, iv_long, option_type)
        lower = spot_for_premium(stop_loss, strike, t_years, iv_long, option_type)
    if spot_stop is not None and float(spot_stop) > 0:
        candidate = round(float(spot_stop), 2)
        if (is_ce and candidate >= spot) or ((not is_ce) and candidate <= spot):
            return {
                "status": "UNAVAILABLE",
                "reason": "BARRIER_THROUGH_MARK",
                "note": "spot_stop_loss already crossed by spot; handle as an exit/trail, not as a hold decision",
            }
        lower = candidate
    if upper is None or lower is None:
        return {"status": "UNAVAILABLE", "reason": "BARRIER_NOT_SOLVABLE"}
    if is_ce and not (float(upper) > spot > float(lower)):
        return {
            "status": "UNAVAILABLE",
            "reason": "BARRIER_ON_WRONG_SIDE",
            "note": "CE barriers do not bracket spot (upper > spot > lower required); check IV calibration",
        }
    if (not is_ce) and not (float(upper) < spot < float(lower)):
        return {
            "status": "UNAVAILABLE",
            "reason": "BARRIER_ON_WRONG_SIDE",
            "note": "PE barriers do not bracket spot (upper < spot < lower required); check IV calibration",
        }

    sigma_annual = described_sigma_annual(atr_15m, spot)
    if sigma_annual <= 0:
        return {"status": "UNAVAILABLE", "reason": "NO_ATR"}

    eff_horizon_days = min(horizon_days, raw_dte)
    t_flat = max(1e-8, eff_horizon_days / TRADING_DAYS_PER_YEAR)
    if use_settlement_vwap and 0.08 < raw_dte <= 1.0 and not short_strike:
        rem_min = raw_dte * sess_min
        flat_rem_min = max(0.0, rem_min - eff_horizon_days * sess_min)
        tau_exp_eff = max(1e-8, settle_tau_minutes(rem_min) / (sess_min * 365.0))
        tau_flat_eff = max(1e-8, settle_tau_minutes(flat_rem_min) / (sess_min * 365.0))
        d_tau = max(1e-9, tau_exp_eff - tau_flat_eff)
        iv_solve = FrontierAnalyticsEngine.solve_effective_iv(
            market_price=mark,
            spot=spot,
            strike=strike,
            dte=tau_exp_eff * 365.0,
            option_type=option_type,
            default_iv=iv_long,
        ) or iv_long
    else:
        tau_exp_eff = t_years
        d_tau = min(tau_exp_eff - 1e-8, eff_horizon_days / 365.0)
        iv_solve = iv_long

    # Re-invert initial single-leg spots under exact _bs_fast clock so boundary matches interior evolution
    if short_strike:
        u0_s, l0_s = float(upper), float(lower)
    else:
        u0_s = _bsm_inv_spot(target, strike, tau_exp_eff, iv_solve, is_ce, float(upper))
        l0_s = float(lower) if (spot_stop is not None and float(spot_stop) > 0) else _bsm_inv_spot(stop_loss, strike, tau_exp_eff, iv_solve, is_ce, float(lower))

    sol = _solve_moving_barrier_hold_ev(
        s0=spot,
        strike=strike,
        tau_exp=tau_exp_eff,
        d_tau=d_tau,
        t_flat=t_flat,
        iv_long=iv_solve,
        sig_s=sigma_annual,
        mark=mark,
        target=target,
        stop_loss=stop_loss,
        spread_pts=0.0 if spread_pts is None else float(spread_pts),
        qty=qty,
        is_call=is_ce,
        upper0=u0_s,
        lower0=l0_s,
        delta_net=delta_net,
        spot_stop=float(spot_stop) if (spot_stop is not None and float(spot_stop) > 0) else None,
        short_strike=float(short_strike) if short_strike else None,
        iv_short=iv_short,
        mu_s=0.0 if mu_annual is None else float(mu_annual),
        poll_sec=4.0 if poll_seconds is None else float(poll_seconds),
        charge_friction=bool(charge_friction),
    )

    p_tgt = float(sol["p_target"])
    p_stp = float(sol["p_stop"])
    p_flt = float(sol["p_flat"])
    p_hit = p_tgt + p_stp
    if p_hit > 1e-12:
        p_first = max(0.0, min(1.0, p_tgt / p_hit))
    else:
        sig_sq = sigma_annual * math.sqrt(t_horizon)
        a_d = abs(math.log(float(upper) / spot)) / max(1e-9, sig_sq)
        b_d = abs(math.log(float(lower) / spot)) / max(1e-9, sig_sq)
        p_first = max(0.0, min(1.0, b_d / (a_d + b_d))) if (a_d + b_d) > 0 else 0.5

    ev_ps = float(sol["ev_hold_ps"])
    ev_hold_inr = round(ev_ps * qty, 2)
    # Break-even p_first under moving barriers, friction diff & EOD survival:
    # EV = p_hit * (p_req * v_tgt + (1 - p_req) * v_stp - v_now) + ev_surv == 0
    v_tgt_u = float(sol["v_tgt_exit"])
    v_stp_u = float(sol["v_stp_exit"])
    v_now_u = float(sol["v_now"])
    ev_surv_u = float(sol["ev_surv_ps"])
    denom = max(1e-6, v_tgt_u - v_stp_u)
    if p_hit > 1e-9:
        p_required = max(
            0.0,
            min(1.0, (p_hit * (v_now_u - v_stp_u) - ev_surv_u) / (p_hit * denom)),
        )
    else:
        p_required = 1.0 if ev_ps <= 0.0 else 0.0

    # Expected conditional holding theta cost (stops exiting early do not pay full horizon theta)
    theta_cost_days = eff_horizon_days * float(sol["e_tau_hold_frac"])
    theta_cost_inr = round(abs(min(0.0, theta_net_day)) * theta_cost_days * qty, 2)
    theta_burn_hour = round(abs(min(0.0, theta_net_day)) * qty * (60.0 / sess_min), 2)
    open_profit = round((mark - entry_price) * qty, 2)
    theta_budget_min = (
        round(open_profit / theta_burn_hour * 60.0, 1) if (theta_burn_hour > 0 and open_profit > 0) else None
    )

    noise = one_sigma_option_move_pts(
        spot, strike, t_years, iv_long, spot_sigma_15m_from_atr(atr_15m), option_type
    )
    noise_pts = float(noise["one_sigma_pts"])
    risk_ps = max(0.05, entry_price - stop_loss)

    out: Dict[str, Any] = {
        "status": "OK",
        "assumption": f"moving-barrier GBM ({sol['solver']}); conditional exit theta; 4s BGK stop overshoot; sunk ₹23.60 cancelled",
        "delta": round(delta_net, 3),
        "gamma": round(gamma_net, 6),
        "theta_inr_per_day": round(theta_net_day * qty, 2),
        "vega_inr_per_vol_pt": round(vega_net_pt * qty, 2),
        "iv_used": round(iv_long, 4),
        "target_spot_barrier": round(float(upper), 2),
        "stop_spot_barrier": round(float(lower), 2),
        "distance_to_target_atr": round(abs(float(upper) - spot) / atr_15m, 2) if atr_15m > 0 else None,
        "p_touch_target": round(first_passage_prob(spot, float(upper), sigma_annual, t_horizon), 3),
        "p_touch_stop": round(first_passage_prob(spot, float(lower), sigma_annual, t_horizon), 3),
        "p_first_target": round(p_first, 3),
        "p_first_required": round(p_required, 3),
        "p_target": round(p_tgt, 4),
        "p_stop": round(p_stp, 4),
        "p_flat": round(p_flt, 4),
        "ev_target_hit_inr": round(float(sol["ev_tgt_ps"]) * qty, 2),
        "ev_stop_hit_inr": round(float(sol["ev_stp_ps"]) * qty, 2),
        "ev_survive_to_flat_inr": round(float(sol["ev_surv_ps"]) * qty, 2),
        "ev_hold_inr": ev_hold_inr,
        "horizon_minutes": round(horizon, 1),
        "session_minutes": round(sess_min, 1),
        "theta_cost_to_flat_inr": theta_cost_inr,
        "theta_burn_inr_per_hour": theta_burn_hour,
        "theta_budget_minutes": theta_budget_min,
        "one_sigma_option_move_pts": noise_pts,
        "stop_distance_in_noise_units": round((mark - stop_loss) / noise_pts, 2) if noise_pts > 0 else None,
        "r_multiple_open": round((mark - entry_price) / risk_ps, 2),
    }
    if max_mark_seen and float(max_mark_seen) > 0:
        peak = float(max_mark_seen)
        out["giveback_from_peak_pct"] = round(max(0.0, (peak - mark) / peak) * 100.0, 2)
    out["conviction_gap_pct"] = round((p_required - p_first) * 100.0, 1)
    return out


def estimate_spread_margin_inr(
    *,
    spot: float,
    quantity: int,
    net_debit: float,
    is_expiry_day: bool,
    is_index: bool = True,
) -> Dict[str, float]:
    """Conservative NSE F&O vertical debit spread margin estimate including 0-DTE ELM.

    A bull-call or bear-put debit spread combines an upfront long debit with a hedged
    short option leg. NSE imposes ~2% notional exposure margin on the hedged short leg
    plus a SEBI 2% expiry-day Extreme Loss Margin (ELM) surcharge on short index options.
    """
    spot_val = max(0.0, float(spot or 0.0))
    qty = max(1, int(quantity or 1))
    debit_val = max(0.0, float(net_debit or 0.0))
    debit_cost_inr = round(debit_val * qty, 2)
    short_exposure_margin_inr = round(spot_val * qty * 0.02, 2)
    expiry_elm_surcharge_inr = round(
        spot_val * qty * (0.02 if (is_expiry_day and is_index) else 0.0), 2
    )
    total_required_inr = round(
        debit_cost_inr + short_exposure_margin_inr + expiry_elm_surcharge_inr, 2
    )
    return {
        "debit_cost_inr": debit_cost_inr,
        "short_exposure_margin_inr": short_exposure_margin_inr,
        "expiry_elm_surcharge_inr": expiry_elm_surcharge_inr,
        "total_required_inr": total_required_inr,
    }


def summarize_book_risk(trades: List[Dict[str, Any]]) -> Dict[str, float]:
    """Total open risk at current stops, plus how much of the daily loss limit it consumes."""
    total = round(sum(open_risk_inr(t) for t in trades), 2)
    return {"open_risk_inr": total, "open_positions": len(trades)}


RATES_FO_SCHEDULE_2026 = {
    "stt_sell": D("0.0015"),
    "nse_txn": D("0.0003553"),
    "stamp_buy": D("0.00003"),
    "sebi": D("0.000001"),
    "brokerage": D("20.00"),
    "gst": D("0.18"),
}


def compute_statutory_fees_2026(
    buy_turnover: float,
    sell_turnover: float,
    order_count: int = 2,
) -> float:
    """Single source of truth for April 2026 NSE NFO option fees & taxes."""
    t_buy = D(str(max(0.0, float(buy_turnover or 0.0))))
    t_sell = D(str(max(0.0, float(sell_turnover or 0.0))))
    total_turnover = t_buy + t_sell
    r = RATES_FO_SCHEDULE_2026
    stt = (t_sell * r["stt_sell"]).quantize(D("1"), rounding=ROUND_HALF_UP)
    exch_turnover_fee = total_turnover * r["nse_txn"]
    stamp_duty = t_buy * r["stamp_buy"]
    sebi_fee = total_turnover * r["sebi"]
    brokerage = r["brokerage"] * D(str(max(1, int(order_count))))
    gst = r["gst"] * (brokerage + exch_turnover_fee + sebi_fee)
    total = stt + exch_turnover_fee + stamp_duty + sebi_fee + brokerage + gst
    return float(total.quantize(D("0.01"), rounding=ROUND_HALF_UP))


def _round_tick_05(price: float, tick: float = 0.05) -> float:
    val = max(tick, float(price or 0.0))
    return round(round(val / tick) * tick, 2)


def estimate_scalp_target_plan(
    *,
    entry_px: float,
    risk_per_share: float,
    option_atr_15m: float,
    hurdle_3x_pts: float = 0.0,
    spot: float = 0.0,
    strike: float = 0.0,
    dte_days: float = 1.0,
    iv: float = 0.14,
    direction: str = "CE",
    wall_room_pts: Optional[float] = None,
    quantity: int = 1,
    delta_fallback: float = 0.50,
    wall_harvest_frac: float = 0.85,
) -> Dict[str, Any]:
    """Computes a wall-room and ATR-scaled intraday scalp target with exact net profit after 2026 charges."""
    entry_v = max(0.05, float(entry_px or 0.05))
    risk_u = max(0.05, float(risk_per_share or 0.05))
    opt_atr = max(0.05, float(option_atr_15m or 0.05))
    hurdle = max(0.0, float(hurdle_3x_pts or 0.0))
    qty = max(1, int(quantity or 1))
    is_ce = str(direction or "CE").upper().startswith("C")
    opt_t = "CE" if is_ce else "PE"

    min_scalp_pts = max(1.25 * risk_u, 1.5 * opt_atr, hurdle, 0.05)
    runner_pts = max(2.2 * risk_u, hurdle, 0.05)

    wall_cap_pts: Optional[float] = None
    w_room: Optional[float] = None
    if wall_room_pts is not None:
        w_room = round(max(0.0, float(wall_room_pts)), 2)
        if w_room <= 0.0:
            wall_cap_pts = 0.0
        else:
            ds_wall = w_room * max(0.25, min(1.0, float(wall_harvest_frac)))
            eff_dte = max(0.02, float(dte_days or 1.0))
            t_yrs = eff_dte / 365.0
            eff_iv = float(iv or 0.0)
            if spot > 0.0 and strike > 0.0 and eff_iv > 0.0:
                cur_bs = bs_price(spot, strike, t_yrs, eff_iv, opt_t)
                wall_spot = (spot + ds_wall) if is_ce else max(1e-6, spot - ds_wall)
                wall_bs = bs_price(wall_spot, strike, t_yrs, eff_iv, opt_t)
                if cur_bs > 0.0 and wall_bs >= cur_bs:
                    wall_cap_pts = round(wall_bs - cur_bs, 2)
            if wall_cap_pts is None:
                wall_cap_pts = round(ds_wall * max(0.05, min(0.95, abs(float(delta_fallback or 0.5)))), 2)

    if wall_cap_pts is not None:
        wall_capped = bool(wall_cap_pts < min_scalp_pts)
        if wall_cap_pts <= 0.05:
            chosen_pts = min_scalp_pts
            scalp_feasible = False
            wall_boxed = True
        else:
            chosen_pts = min(min_scalp_pts, wall_cap_pts)
            scalp_feasible = bool(wall_cap_pts >= max(hurdle, risk_u, 0.10))
            wall_boxed = not scalp_feasible
    else:
        wall_capped = False
        wall_boxed = False
        scalp_feasible = True
        chosen_pts = min_scalp_pts

    scalp_target = _round_tick_05(entry_v + max(0.05, chosen_pts))
    scalp_pts = round(max(0.05, scalp_target - entry_v), 2)
    scalp_fric = compute_statutory_fees_2026(entry_v * qty, scalp_target * qty, order_count=2)
    scalp_net = round((scalp_pts * qty) - scalp_fric, 2)
    scalp_r = round(scalp_pts / risk_u, 2)
    scalp_gain_pct = round((scalp_pts / entry_v) * 100.0, 1)

    runner_target = _round_tick_05(entry_v + runner_pts)
    runner_fric = compute_statutory_fees_2026(entry_v * qty, runner_target * qty, order_count=2)
    runner_net = round(((runner_target - entry_v) * qty) - runner_fric, 2)

    # Preserve LESSONS.md rule: never suggest auto-giveback activation inside <=+15% option noise.
    giveback_activate_inr: Optional[float] = None
    if scalp_feasible and scalp_net >= 600.0:
        cand_gb = max(600.0, 0.18 * entry_v * qty, 0.55 * scalp_net)
        if cand_gb <= (0.85 * scalp_net):
            giveback_activate_inr = float(round(cand_gb, 0))

    return {
        "scalp_target": scalp_target,
        "scalp_pts": scalp_pts,
        "scalp_gain_pct": scalp_gain_pct,
        "scalp_r_multiple": scalp_r,
        "scalp_friction_inr": scalp_fric,
        "scalp_net_profit_inr": scalp_net,
        "scalp_wall_room_pts": w_room,
        "scalp_wall_cap_pts": wall_cap_pts,
        "scalp_wall_capped": wall_capped,
        "scalp_wall_boxed": wall_boxed,
        "scalp_feasible": scalp_feasible,
        "scalp_giveback_activate_inr": giveback_activate_inr,
        "runner_target": runner_target,
        "runner_net_profit_inr": runner_net,
    }
