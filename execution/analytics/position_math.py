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
) -> Dict[str, Any]:
    """Hold-vs-exit arithmetic for one open position.

    Barriers are the trade's own order levels (premium target and premium stop, or the explicit
    spot stop), converted to spot levels. EV is expressed *incrementally from the current mark*
    so it can be compared with "exit now", which is worth exactly zero incrementally:

        EV_hold = p_first*(target - mark) - (1 - p_first)*(mark - stop) - theta_to_horizon

    `p_first_required` is the break-even version of p_first: the directional conviction needed
    for holding to beat exiting. Under a driftless null they are equal, which is precisely why
    premium buying without an edge is negative EV once theta is charged.

    HORIZON, not expiry: this book force-flattens every day (hard EOD square-off), so a barrier
    must be touched before that, and theta is only paid until then. `dte_days` still sets the
    option's life for pricing/greeks; `horizon_minutes` sets the decision window.
    """
    is_ce = "PE" not in str(direction or "CE").upper()
    option_type = "CE" if is_ce else "PE"
    qty = max(1, int(quantity))
    t_years = max(0.02, float(dte_days or 0.02)) / 365.0
    # Decision window = time left before the mandatory flat, not the option's whole life.
    sess_min = max(60.0, float(session_minutes or SESSION_MINUTES))
    horizon = max(1.0, float(horizon_minutes or sess_min))
    t_horizon = horizon / (sess_min * TRADING_DAYS_PER_YEAR)

    if mark <= 0 or entry_price <= 0 or stop_loss <= 0 or target <= 0 or spot <= 0 or strike <= 0:
        return {"status": "UNAVAILABLE", "reason": "NON_POSITIVE_INPUT"}
    if target <= mark or stop_loss >= mark:
        # The order level is already through the market print; no decision maths left to do.
        return {
            "status": "UNAVAILABLE",
            "reason": "BARRIER_THROUGH_MARK",
            "note": "target <= mark or stop >= mark; handle as an exit/trail, not as a hold decision",
        }

    # --- live greeks (signed), with the short leg netted off for a vertical ---
    from execution.analytics.greeks_gex import FrontierAnalyticsEngine  # local: avoids import cycles

    iv_long = FrontierAnalyticsEngine.solve_effective_iv(
        market_price=mark + (float(short_mark) if short_mark else 0.0),
        spot=spot,
        strike=strike,
        dte=max(0.02, float(dte_days or 0.02)),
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
    if short_strike:
        iv_short = FrontierAnalyticsEngine.solve_effective_iv(
            market_price=float(short_mark or 0.0),
            spot=spot,
            strike=float(short_strike),
            dte=max(0.02, float(dte_days or 0.02)),
            option_type=option_type,
            default_iv=iv_long,
        ) or iv_long
        g_short = bs_greeks(spot, float(short_strike), t_years, iv_short, option_type)
        delta_net -= g_short["delta"]
        gamma_net -= g_short["gamma"]
        theta_net_day -= g_short["theta_day"]
        vega_net_pt -= g_short["vega_pt"]

    # --- barriers in spot space ---
    upper: Optional[float]
    lower: Optional[float]
    if short_strike:
        # A vertical's net premium is near-linear in spot; use |net delta| for directional shifts.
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
    # Under monotone option pricing (target > mark > stop_loss) with consistent IV, true
    # spot barriers MUST bracket current spot: upper > spot > lower (CE), upper < spot < lower
    # (PE). Same-side barriers only arise when DEFAULT_IV fallback misprices the mark.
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

    sig_sq = sigma_annual * math.sqrt(t_horizon)
    a_log = math.log(float(upper) / spot)
    b_log = math.log(float(lower) / spot)
    a_dist = abs(a_log) / sig_sq
    b_dist = abs(b_log) / sig_sq
    pa, pb = two_barrier_probs(a_dist, b_dist)
    p_hit = pa + pb
    pn = max(0.0, 1.0 - p_hit)
    if p_hit > 1e-12:
        p_first = max(0.0, min(1.0, pa / p_hit))
    elif (a_dist + b_dist) > 0:
        p_first = max(0.0, min(1.0, b_dist / (a_dist + b_dist)))
    else:
        p_first = 0.5

    horizon_days = t_horizon * TRADING_DAYS_PER_YEAR
    # Only negative theta is a cost; a net-credit vertical can decay in our favour.
    theta_cost_per_share = abs(min(0.0, theta_net_day)) * horizon_days
    theta_cost_inr = round(theta_cost_per_share * qty, 2)

    # Paths that touch neither barrier before EOD stay inside (lower, upper) and offset the
    # barrier-hit skew under Doob's optional stopping theorem: E[ln(S_neither/S)] * pn = -(pa*a_log + pb*b_log).
    val_neither_ps = 0.0
    if pn > 1e-6:
        neither_log = -(pa * a_log + pb * b_log) / pn
        s_neither = spot * math.exp(neither_log)
        if short_strike:
            val_neither_ps = delta_net * (s_neither - spot)
        else:
            val_neither_ps = bs_price(s_neither, strike, t_years, iv_long, option_type) - mark

    ev_per_share = (
        p_hit * (p_first * (target - mark) - (1.0 - p_first) * (mark - stop_loss))
        + pn * val_neither_ps
        - theta_cost_per_share
    )
    ev_hold_inr = round(ev_per_share * qty, 2)
    denom = max(1e-6, target - stop_loss)
    if p_hit > 1e-9:
        p_required = max(
            0.0,
            min(1.0, (p_hit * (mark - stop_loss) + theta_cost_per_share - pn * val_neither_ps) / (p_hit * denom)),
        )
    else:
        p_required = 1.0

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
        "assumption": "driftless GBM; barriers must be touched before the mandatory flat; theta charged to the flat; friction excluded",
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
    # NOTE ON READING ev_hold_inr: with symmetric barriers a driftless process is exactly
    # indifferent gross of theta (gambler's ruin), so this number is normally slightly negative
    # and says "here is the edge you must supply", NOT "sell". The actionable comparison is
    # p_first_target vs p_first_required; the gap is the conviction the position needs.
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
