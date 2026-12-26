#!/usr/bin/env python3
"""Unit tests for execution/position_math.py — the hold-vs-exit arithmetic.

These test the maths directly (no feed, no ledger, no GPU): greeks, barrier inversion,
first-passage probabilities, hold EV, theta budget and book-risk aggregation.
"""
from __future__ import annotations

import math
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXECUTION_DIR = PROJECT_ROOT / "execution"
REPO_ROOT = PROJECT_ROOT.parent
for _p in (str(REPO_ROOT), str(PROJECT_ROOT), str(EXECUTION_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import execution.analytics.position_math as pm


# ---------------------------------------------------------------------------
# Black-Scholes building blocks
# ---------------------------------------------------------------------------

def test_bs_price_monotone_and_put_call_order() -> None:
    t = 2.0 / 365.0
    ce_atm = pm.bs_price(25000, 25000, t, 0.14, "CE")
    pe_atm = pm.bs_price(25000, 25000, t, 0.14, "PE")
    assert ce_atm > 0 and pe_atm > 0
    # Put-call parity at the ATM strike: C - P = S - K*exp(-rT), not zero when r > 0.
    parity = 25000.0 - 25000.0 * math.exp(-pm.R_RATE * t)
    assert abs((ce_atm - pe_atm) - parity) < 0.05

    # Call value rises with spot, put value falls.
    assert pm.bs_price(25100, 25000, t, 0.14, "CE") > ce_atm
    assert pm.bs_price(25100, 25000, t, 0.14, "PE") < pe_atm
    # Premium rises with IV.
    assert pm.bs_price(25000, 25000, t, 0.30, "CE") > ce_atm
    # Degenerate input never raises.
    assert pm.bs_price(0, 25000, t, 0.14, "CE") == 0.0


def test_spot_for_premium_inverts_price() -> None:
    t = 2.0 / 365.0
    for opt in ("CE", "PE"):
        target_px = pm.bs_price(25060 if opt == "CE" else 24940, 25000, t, 0.15, opt)
        spot = pm.spot_for_premium(target_px, 25000, t, 0.15, opt)
        assert spot is not None
        round_trip = pm.bs_price(spot, 25000, t, 0.15, opt)
        assert abs(round_trip - target_px) < 0.05, (opt, spot, round_trip, target_px)


def test_greeks_signs_and_units() -> None:
    g_ce = pm.bs_greeks(25000, 25000, 2.0 / 365.0, 0.14, "CE")
    g_pe = pm.bs_greeks(25000, 25000, 2.0 / 365.0, 0.14, "PE")
    assert 0.0 < g_ce["delta"] < 1.0
    assert -1.0 < g_pe["delta"] < 0.0
    assert g_ce["gamma"] > 0 and g_pe["gamma"] > 0
    assert g_ce["theta_day"] < 0 and g_pe["theta_day"] < 0
    # Theta parity: d(C-P)/dT = rK*exp(-rT), i.e. theta_put - theta_call = rK*exp(-rT)/365.
    carry_per_day = pm.R_RATE * 25000.0 * math.exp(-pm.R_RATE * (2.0 / 365.0)) / 365.0
    assert abs((g_pe["theta_day"] - g_ce["theta_day"]) - carry_per_day) < 1e-6
    assert g_ce["vega_pt"] > 0


def test_one_sigma_move_is_not_delta_only() -> None:
    t = 1.0 / 365.0
    m = pm.one_sigma_option_move_pts(25000, 25000, t, 0.14, 45.0, "CE")
    assert m["delta_pts"] > 0
    assert m["gamma_pts"] > 0, "gamma term must contribute for an ATM short-dated strike"
    # one_sigma_pts is now the exact BSM adverse move (gamma helps on adverse moves for a
    # long option), so it is smaller than the delta-only Taylor term.
    assert 0.0 < m["one_sigma_pts"] < m["delta_pts"]
    # Shorter life -> higher gamma -> relatively larger second-order share.
    m_short = pm.one_sigma_option_move_pts(25000, 25000, 1.0 / 365.0, 0.14, 45.0, "CE")
    m_long = pm.one_sigma_option_move_pts(25000, 25000, 10.0 / 365.0, 0.14, 45.0, "CE")
    assert (m_short["gamma_pts"] / m_short["one_sigma_pts"]) > (
        m_long["gamma_pts"] / m_long["one_sigma_pts"]
    )


# ---------------------------------------------------------------------------
# First passage
# ---------------------------------------------------------------------------

def test_first_passage_limits_and_symmetry() -> None:
    sigma, t = 0.20, 2.0 / 365.0
    assert pm.first_passage_prob(25000, 25000, sigma, t) == 1.0
    near = pm.first_passage_prob(25000, 25010, sigma, t)
    far = pm.first_passage_prob(25000, 26500, sigma, t)
    assert 0.0 < far < near < 1.0
    # Log-symmetric percentages give the same touch probability up or down (the model is
    # lognormal, so equal point distances are NOT symmetric).
    up = pm.first_passage_prob(25000, 25000 * 1.01, sigma, t)
    dn = pm.first_passage_prob(25000, 25000 / 1.01, sigma, t)
    assert abs(up - dn) < 1e-9
    # More time -> more chance to touch.
    assert pm.first_passage_prob(25000, 26000, sigma, 10.0 / 365.0) > pm.first_passage_prob(
        25000, 26000, sigma, 1.0 / 365.0
    )


def test_p_first_recovers_gambler_ruin_for_symmetric_barriers() -> None:
    sigma, t = 0.20, 5.0 / 365.0
    p = pm._p_first(25000.0, 25250.0, 24750.0, sigma, t)
    assert abs(p - 0.5) < 0.02
    # A nearer target than stop is more likely to be touched first.
    p_near_target = pm._p_first(25000.0, 25050.0, 24500.0, sigma, t)
    assert p_near_target > 0.5


# ---------------------------------------------------------------------------
# Hold-vs-exit arithmetic
# ---------------------------------------------------------------------------

def test_analyze_position_ce_barriers_and_outputs() -> None:
    out = pm.analyze_position(
        direction="CE",
        entry_price=100.0,
        mark=110.0,
        stop_loss=85.0,
        target=150.0,
        quantity=75,
        spot=25000.0,
        strike=25000.0,
        dte_days=2.0,
        atr_15m=40.0,
    )
    assert out["status"] == "OK", out
    assert out["target_spot_barrier"] > 25000.0
    assert out["stop_spot_barrier"] < 25000.0
    assert 0.0 <= out["p_first_target"] <= 1.0
    assert 0.0 <= out["p_first_required"] <= 1.0
    assert isinstance(out["ev_hold_inr"], float)
    assert out["theta_burn_inr_per_hour"] > 0
    assert out["theta_budget_minutes"] is not None and out["theta_budget_minutes"] > 0
    assert out["stop_distance_in_noise_units"] is not None
    assert out["r_multiple_open"] > 0
    assert isinstance(out["conviction_gap_pct"], float)
    assert out["delta"] > 0


def test_analyze_position_pe_barriers_are_mirrored() -> None:
    out = pm.analyze_position(
        direction="PE",
        entry_price=100.0,
        mark=110.0,
        stop_loss=85.0,
        target=150.0,
        quantity=75,
        spot=25000.0,
        strike=25000.0,
        dte_days=2.0,
        atr_15m=40.0,
    )
    assert out["status"] == "OK", out
    assert out["target_spot_barrier"] < 25000.0
    assert out["stop_spot_barrier"] > 25000.0
    assert out["delta"] < 0
    # PE must not collapse to the 0.5 null (the old CE-only guard bug).
    assert out["p_first_target"] != 0.5, out["p_first_target"]
    assert 0.0 < out["p_first_target"] < 1.0


def test_analyze_position_theta_cost_hurts_holding() -> None:
    common = dict(
        direction="CE",
        entry_price=100.0,
        mark=110.0,
        stop_loss=85.0,
        target=150.0,
        quantity=75,
        spot=25000.0,
        strike=25000.0,
    )
    short_life = pm.analyze_position(dte_days=1.0, atr_15m=40.0, **common)
    long_life = pm.analyze_position(dte_days=10.0, atr_15m=40.0, **common)
    assert short_life["theta_burn_inr_per_hour"] > long_life["theta_burn_inr_per_hour"]

    # The decision window is separate from the option's life: same trade, less time before the
    # mandatory flat -> less chance of touching target in time and less theta paid.
    base = dict(common, dte_days=2.0, atr_15m=40.0)
    in_one_hour = pm.analyze_position(horizon_minutes=60.0, **base)
    in_five_hours = pm.analyze_position(horizon_minutes=300.0, **base)
    assert in_one_hour["horizon_minutes"] == 60.0
    assert in_one_hour["p_touch_target"] < in_five_hours["p_touch_target"]
    assert in_one_hour["theta_cost_to_flat_inr"] < in_five_hours["theta_cost_to_flat_inr"]


def test_analyze_position_rejects_levels_through_mark() -> None:
    out = pm.analyze_position(
        direction="CE",
        entry_price=100.0,
        mark=160.0,
        stop_loss=85.0,
        target=150.0,
        quantity=75,
        spot=25000.0,
        strike=25000.0,
        dte_days=2.0,
        atr_15m=40.0,
    )
    assert out["status"] == "UNAVAILABLE"
    assert out["reason"] == "BARRIER_THROUGH_MARK"


def test_analyze_position_supports_vertical() -> None:
    out_ce = pm.analyze_position(
        direction="CE",
        entry_price=40.0,
        mark=45.0,
        stop_loss=25.0,
        target=75.0,
        quantity=150,
        spot=25000.0,
        strike=25000.0,
        short_strike=25100.0,
        short_mark=62.0,
        dte_days=4.0,
        atr_15m=40.0,
    )
    assert out_ce["status"] == "OK", out_ce
    assert out_ce["target_spot_barrier"] > 25000.0

    # PE vertical spreads have negative net_delta and must still solve target < spot < stop.
    out_pe = pm.analyze_position(
        direction="PE",
        entry_price=40.0,
        mark=45.0,
        stop_loss=25.0,
        target=75.0,
        quantity=150,
        spot=25000.0,
        strike=25000.0,
        short_strike=24900.0,
        short_mark=25.0,
        dte_days=4.0,
        atr_15m=40.0,
    )
    assert out_pe["status"] == "OK", out_pe
    assert out_pe["delta"] < 0
    assert out_pe["target_spot_barrier"] < 25000.0 < out_pe["stop_spot_barrier"]
    assert 0.0 < out_pe["p_first_target"] < 1.0


def test_analyze_position_rejects_wrong_side_iv_fallback_and_breached_spot_stop() -> None:
    # Degenerate low mark forces DEFAULT_IV=0.14 fallback so both BSM barriers fall below spot for CE.
    bad_iv = pm.analyze_position(
        direction="CE",
        entry_price=15.0,
        mark=15.0,
        stop_loss=10.0,
        target=25.0,
        quantity=65,
        spot=25000.0,
        strike=25000.0,
        dte_days=2.0,
        atr_15m=40.0,
    )
    assert bad_iv["status"] == "UNAVAILABLE"
    assert bad_iv["reason"] == "BARRIER_ON_WRONG_SIDE"

    # A spot stop already crossed by current spot must report BARRIER_THROUGH_MARK, not override silently.
    breached_ss = pm.analyze_position(
        direction="CE",
        entry_price=100.0,
        mark=110.0,
        stop_loss=85.0,
        target=150.0,
        quantity=65,
        spot=25000.0,
        strike=25000.0,
        dte_days=2.0,
        atr_15m=40.0,
        spot_stop=25010.0,
    )
    assert breached_ss["status"] == "UNAVAILABLE"
    assert breached_ss["reason"] == "BARRIER_THROUGH_MARK"


def test_two_barrier_probs_and_short_horizon_ev_no_phantom_edge() -> None:
    # Jacobi-theta small-w limit recovers exact gambler's ruin without series truncation.
    pa_small, pb_small = pm.two_barrier_probs(0.05, 0.15)
    assert abs(pa_small - 0.75) < 1e-9 and abs(pb_small - 0.25) < 1e-9
    pa_sym, pb_sym = pm.two_barrier_probs(1.0, 1.0)
    assert abs(pa_sym - pb_sym) < 1e-12 and 0.30 < pa_sym < 0.33

    # Tight target + wide stop close to EOD must NOT fabricate positive EV@0drift by ignoring non-touch paths.
    mark = round(pm.bs_price(25000.0, 25000.0, 2.0 / 365.0, 0.14, "CE"), 2)
    out = pm.analyze_position(
        direction="CE",
        entry_price=mark,
        mark=mark,
        stop_loss=round(mark - 37.0, 2),
        target=round(mark + 13.0, 2),
        quantity=65,
        spot=25000.0,
        strike=25000.0,
        dte_days=2.0,
        atr_15m=40.0,
        horizon_minutes=15.0,
    )
    assert out["status"] == "OK"
    assert out["ev_hold_inr"] < 0.0
    assert out["p_first_target"] <= out["p_first_required"]


# ---------------------------------------------------------------------------
# Book aggregation
# ---------------------------------------------------------------------------

def test_open_risk_and_leg_exposure() -> None:
    trade = {"entry_price": 110.0, "stop_loss": 85.0, "quantity": 75}
    assert pm.open_risk_inr(trade) == 1875.0
    # A trailed stop reduces the remaining risk.
    trailed = dict(trade, stop_loss=100.0)
    assert pm.open_risk_inr(trailed) == 750.0
    assert pm.open_risk_inr({"entry_price": 100.0, "stop_loss": 120.0, "quantity": 75}) == 0.0

    long_leg = pm.leg_exposure(
        spot=25000, strike=25000, t_years=2 / 365, iv=0.14, option_type="CE", quantity=75, side=1
    )
    short_leg = pm.leg_exposure(
        spot=25000, strike=25100, t_years=2 / 365, iv=0.14, option_type="CE", quantity=75, side=-1
    )
    assert long_leg["delta"] > 0
    assert short_leg["delta"] < 0
    assert long_leg["theta_inr_per_day"] < 0
    assert short_leg["theta_inr_per_day"] > 0, "the short hedge leg earns the decay"
    net_delta = long_leg["delta"] + short_leg["delta"]
    assert 0 < net_delta < long_leg["delta"]


def test_cas_2_session_minutes_and_spread_elm_margin() -> None:
    import pytest

    common = dict(
        direction="CE",
        entry_price=100.0,
        mark=110.0,
        stop_loss=85.0,
        target=150.0,
        quantity=75,
        spot=25000.0,
        strike=25000.0,
        dte_days=2.0,
        atr_15m=40.0,
        horizon_minutes=120.0,
    )
    m_375 = pm.analyze_position(**common, session_minutes=375.0)
    m_390 = pm.analyze_position(**common, session_minutes=390.0)
    assert m_390["session_minutes"] == 390.0
    assert m_390["theta_burn_inr_per_hour"] < m_375["theta_burn_inr_per_hour"]

    norm = pm.estimate_spread_margin_inr(
        spot=24500.0, quantity=75, net_debit=80.0, is_expiry_day=False, is_index=True
    )
    exp = pm.estimate_spread_margin_inr(
        spot=24500.0, quantity=75, net_debit=80.0, is_expiry_day=True, is_index=True
    )
    assert norm["expiry_elm_surcharge_inr"] == 0.0
    assert norm["total_required_inr"] == pytest.approx(6000.0 + 36750.0)
    assert exp["expiry_elm_surcharge_inr"] == pytest.approx(36750.0)
    assert exp["total_required_inr"] > 60_000.0  # Breaches ₹60k demat cap on 0-DTE index expiry


def test_session_vrp_0dte_calendar_trap() -> None:
    from datetime import datetime
    from execution.analytics.greeks_gex import IST, compute_session_vrp

    at_open = datetime(2026, 12, 8, 9, 15, tzinfo=IST)
    vrp = compute_session_vrp(
        atm_iv=0.22,
        realized_vol_annual=0.14,  # 14%/sqrt(252) ~ 0.88% daily move vs 0.22*sqrt(0.2604/365) ~ 0.59% IV move!
        t_days=0,
        now_ist=at_open,
        session_minutes=375.0,
    )
    assert vrp["session_vrp_regime"] == "CHEAP_IV_BELOW_RV"
    assert vrp["session_vrp_ratio"] < 0.85
    assert vrp["breakeven_iv_pct"] > 22.0


def test_moving_barrier_martingales_speed_and_spot_stop() -> None:
    import time

    cases = [
        ("0DTE-mid", 25500.0, 25500.0, 120.0 / 375.0, 85.0 / 375.0, 0.14, "CE", 0.30, 0.30),
        ("0DTE-late", 25500.0, 25500.0, 45.0 / 375.0, 30.0 / 375.0, 0.14, "CE", 0.30, 0.30),
        ("0DTE-tight", 25500.0, 25500.0, 120.0 / 375.0, 85.0 / 375.0, 0.14, "CE", 0.15, 0.15),
        ("0DTE-PE", 25500.0, 25500.0, 120.0 / 375.0, 85.0 / 375.0, 0.14, "PE", 0.30, 0.30),
        ("2DTE-mid", 25500.0, 25500.0, 2.0, 85.0 / 375.0, 0.14, "CE", 0.30, 0.30),
        ("2DTE-wide", 25500.0, 25500.0, 2.0, 45.0 / 375.0, 0.14, "CE", 0.40, 0.40),
    ]
    for nm, spot, strike, dte, h_days, iv, opt, tp, sp in cases:
        sig_s = iv * math.sqrt(252.0 / 365.0)
        atr = (sig_s / math.sqrt(252.0 * 25.0) * spot) / pm.ATR_TO_SIGMA_MEASURED
        mark = round(pm.bs_price(spot, strike, dte / 365.0, iv, opt), 2)
        res = pm.analyze_position(
            direction=opt,
            entry_price=mark,
            mark=mark,
            stop_loss=round(mark * (1.0 - sp), 2),
            target=round(mark * (1.0 + tp), 2),
            quantity=65,
            spot=spot,
            strike=strike,
            dte_days=dte,
            atr_15m=atr,
            horizon_minutes=h_days * 375.0,
            mu_annual=pm.R_RATE * (252.0 / 365.0),
            poll_seconds=0.0,
            charge_friction=False,
        )
        assert res["status"] == "OK", (nm, res)
        assert abs(res["ev_hold_inr"] / 65.0) < 0.25, (nm, res["ev_hold_inr"] / 65.0)
        assert abs((res["p_target"] + res["p_stop"] + res["p_flat"]) - 1.0) < 1e-3

    # Direct moving-barrier solver latency budget (< 0.15 ms avg)
    t0 = time.perf_counter()
    for _ in range(30):
        pm._solve_moving_barrier_hold_ev(
            s0=25500.0, strike=25500.0, tau_exp=2.0 / 365.0,
            d_tau=(85.0 / 375.0) / 365.0, t_flat=(85.0 / 375.0) / 252.0,
            iv_long=0.14, sig_s=0.14 * math.sqrt(252.0 / 365.0),
            mark=110.0, target=143.0, stop_loss=77.0, spread_pts=0.5, qty=65,
            is_call=True, upper0=25560.0, lower0=25440.0, delta_net=0.5,
        )
    avg_ms = ((time.perf_counter() - t0) * 1000.0) / 30.0
    assert avg_ms < 0.15, f"moving-barrier solver too slow: {avg_ms:.4f} ms"

    # spot_stop CN fallback preserves martingale conservation too
    m_2d = round(pm.bs_price(25500.0, 25500.0, 2.0 / 365.0, 0.14, "CE"), 2)
    sig_s = 0.14 * math.sqrt(252.0 / 365.0)
    atr_eq = (sig_s / math.sqrt(252.0 * 25.0) * 25500.0) / pm.ATR_TO_SIGMA_MEASURED
    ss_res = pm.analyze_position(
        direction="CE", entry_price=m_2d, mark=m_2d,
        stop_loss=round(m_2d * 0.5, 2), target=round(m_2d * 1.3, 2),
        quantity=65, spot=25500.0, strike=25500.0, dte_days=2.0, atr_15m=atr_eq,
        horizon_minutes=85.0, spot_stop=25420.0,
        mu_annual=pm.R_RATE * (252.0 / 365.0), poll_seconds=0.0, charge_friction=False,
    )
    assert ss_res["status"] == "OK" and abs(ss_res["ev_hold_inr"] / 65.0) < 0.25


def test_convexity_monotonicity_friction_cancellation_and_settle_tau() -> None:
    m_2d = round(pm.bs_price(25500.0, 25500.0, 2.0 / 365.0, 0.14, "CE"), 2)
    atr_hi = (0.18 / math.sqrt(252.0 * 25.0) * 25500.0) / pm.ATR_TO_SIGMA_MEASURED
    atr_lo = (0.10 / math.sqrt(252.0 * 25.0) * 25500.0) / pm.ATR_TO_SIGMA_MEASURED
    hi = pm.analyze_position(
        direction="CE", entry_price=m_2d, mark=m_2d,
        stop_loss=round(m_2d * 0.7, 2), target=round(m_2d * 1.3, 2),
        quantity=65, spot=25500.0, strike=25500.0, dte_days=2.0, atr_15m=atr_hi,
        horizon_minutes=85.0, charge_friction=False,
    )
    lo = pm.analyze_position(
        direction="CE", entry_price=m_2d, mark=m_2d,
        stop_loss=round(m_2d * 0.7, 2), target=round(m_2d * 1.3, 2),
        quantity=65, spot=25500.0, strike=25500.0, dte_days=2.0, atr_15m=atr_lo,
        horizon_minutes=85.0, charge_friction=False,
    )
    assert hi["ev_hold_inr"] > 0.0 > lo["ev_hold_inr"]

    # Sunk ₹23.60 fixed brokerage cancels: ev_target_hit diff matches proportional variable charges (~19.2bps), not ₹23.60
    no_poll = pm.analyze_position(
        direction="CE", entry_price=m_2d, mark=m_2d,
        stop_loss=round(m_2d * 0.7, 2), target=round(m_2d * 1.3, 2),
        quantity=65, spot=25500.0, strike=25500.0, dte_days=2.0, atr_15m=45.0,
        horizon_minutes=85.0, poll_seconds=0.0, charge_friction=True,
    )
    with_poll = pm.analyze_position(
        direction="CE", entry_price=m_2d, mark=m_2d,
        stop_loss=round(m_2d * 0.7, 2), target=round(m_2d * 1.3, 2),
        quantity=65, spot=25500.0, strike=25500.0, dte_days=2.0, atr_15m=45.0,
        horizon_minutes=85.0, poll_seconds=4.0, charge_friction=True,
    )
    # 4s BGK overshoot lowers stop EV ONLY while resting target fill stays invariant
    assert with_poll["ev_target_hit_inr"] == no_poll["ev_target_hit_inr"]
    assert with_poll["ev_stop_hit_inr"] < no_poll["ev_stop_hit_inr"]
    assert (pm.net_sell_unit_2026(100.0, 65) - pm.net_sell_unit_2026(50.0, 65)) > 49.5

    # settle_tau_minutes linear shift pre-window & cubic taper inside last 30m
    assert pm.settle_tau_minutes(120.0, 30.0) == 100.0
    assert pm.settle_tau_minutes(30.0, 30.0) == 10.0
    assert abs(pm.settle_tau_minutes(15.0, 30.0) - 1.25) < 1e-9


