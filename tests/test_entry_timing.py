#!/usr/bin/env python3
"""Tests & corpus calibration verification for P4 entry_timing & cockpit shadow wiring."""
from __future__ import annotations

import csv
import glob
import math
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from execution.analytics.entry_timing import (
    DEFAULT_RECLAIM_J,
    MIN_MIDQUOTE_VR_TICKS,
    best_confirm_polls,
    calibrate_entry_timing_on_corpus,
    estimate_ou_kappa_pooled,
    evaluate_entry_timing_shadow,
    mills,
    pullback_depth,
    survive_probs,
    variance_ratio_midquote,
)
from execution.analytics.options_analytics import OptionStrikeData
from execution.data.live_kite_feed import LiveMarketSnapshot
from execution.data.tape import TapeRecorder
from tests.test_ai_trader_system import _make_test_cockpit, _patch_runtime_paths

IST = ZoneInfo("Asia/Kolkata")


def test_variance_ratio_midquote_min_ticks_and_outlier_guard() -> None:
    short = [25400.0 + ((-1) ** i) * 1.5 for i in range(MIN_MIDQUOTE_VR_TICKS - 1)]
    r_short = variance_ratio_midquote(short, q=12)
    assert r_short["status"] == "insufficient_ticks"
    assert r_short["vr"] is None

    rng = np.random.default_rng(7)
    walk = 25400.0 + np.cumsum(rng.normal(0.0, 2.5, size=120))
    # Inject a single 4.3% glitch spike like tape_2026-12-24 and verify VR stays finite/bounded
    walk_with_glitch = walk.tolist()
    walk_with_glitch[60] = walk_with_glitch[59] * 1.043
    r_ok = variance_ratio_midquote(walk_with_glitch, q=12)
    assert r_ok["status"] == "ok"
    assert r_ok["vr"] is not None
    assert 0.2 <= float(r_ok["vr"]) <= 3.0


def test_estimate_ou_kappa_pooled_on_mean_reverting_series() -> None:
    rng = np.random.default_rng(19)
    series_list = []
    for _ in range(5):
        x = 0.0
        px = []
        for _t in range(120):
            # Ornstein-Uhlenbeck in log-deviation around 25400 -> negative first-difference AC(1)
            x = 0.65 * x + float(rng.normal(0.0, 0.001))
            px.append(25400.0 * math.exp(x))
        series_list.append(px)
    res = estimate_ou_kappa_pooled(series_list, dt_minutes=5.0)
    assert res["status"] == "ok"
    assert res["n_obs"] >= 400
    assert res["ac1"] < 0.0
    assert res["kappa_per_min"] > 0.0
    assert res["half_life_min"] is not None and res["half_life_min"] > 0.0


def test_pullback_depth_and_spitzer_monotonicity() -> None:
    # Strong expected edge (g0 / sigma >= sqrt(pi/2)) -> enter immediately (0.0 pullback)
    assert mills(0.0) == pytest.approx(math.sqrt(math.pi / 2.0), rel=1e-6)
    assert pullback_depth(expected_move_net_cost_pts=20.0, sigma_wait_pts=10.0) == 0.0

    # Modest edge relative to wait sigma -> wait for finite positive pullback
    d_mod = pullback_depth(expected_move_net_cost_pts=4.0, sigma_wait_pts=10.0)
    assert d_mod > 0.0

    # Spitzer survival probabilities must decrease monotonically with confirm polls
    probs = survive_probs(theta=0.12, n_polls=6)
    assert len(probs) == 7
    assert probs[0] == 1.0
    assert all(probs[i] >= probs[i + 1] > 0.0 for i in range(6))

    # Higher drift cost favors fewer confirmation polls or earlier entry
    k_lo_cost, ev_lo = best_confirm_polls(0.60, gain_pts=15.0, loss_pts=10.0, theta1=0.15, theta0=-0.05, drift_cost_per_poll=0.2)
    k_hi_cost, ev_hi = best_confirm_polls(0.60, gain_pts=15.0, loss_pts=10.0, theta1=0.15, theta0=-0.05, drift_cost_per_poll=4.0)
    assert k_lo_cost is not None and ev_lo > 0.0
    assert k_hi_cost is None or k_hi_cost <= k_lo_cost
    assert ev_hi <= ev_lo

    # Negative edge should stand aside (None, 0.0)
    k_bad, ev_bad = best_confirm_polls(0.10, gain_pts=5.0, loss_pts=20.0, theta1=0.05, theta0=0.05, drift_cost_per_poll=1.0)
    assert k_bad is None and ev_bad == 0.0


def test_evaluate_entry_timing_shadow_defaults() -> None:
    mid = [25400.0 + ((-1) ** i) * 2.0 + 0.3 * i for i in range(45)]
    out = evaluate_entry_timing_shadow(
        spot=25413.5,
        prices_midquote=mid,
        atr_5m=12.0,
        wait_minutes=2.0,
        expected_move_pts=18.0,
        cost_pts=2.0,
    )
    assert out["shadow_only"] is True
    assert out["reclaim_jumps_j"] == DEFAULT_RECLAIM_J == 0
    assert out["vr_midquote"]["status"] == "ok"
    assert out["active_confirm_polls"] == 2
    assert out["timing_hint"] in ("enter_now", "wait_pullback")


def test_calibrate_entry_timing_on_corpus(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parent.parent
    dbs = sorted(glob.glob(str(root / "execution" / "runtime" / "tape" / "tape_*.db")))
    csv_p = root / "execution" / "runtime" / "nifty_5m.csv"

    if not dbs:
        syn_dir = tmp_path / "syn_tape"
        base_dt = datetime(2026, 12, 10, 9, 20, tzinfo=IST)
        rng = np.random.default_rng(23)
        rec = TapeRecorder(syn_dir, flush_every=500)
        t0 = base_dt.timestamp()
        p = 25400.0
        for b in range(420):
            p += float(rng.normal(0.0, 2.0))
            rec.tick("NIFTY", ts=t0 + b * 4.0, spot=p, oi=1_000_000, l1_imb=0.1)
        rec.close()
        dbs = sorted(glob.glob(str(syn_dir / "tape_*.db")))

    csv_arg = str(csv_p) if csv_p.exists() else None
    if csv_arg is None:
        syn_csv = tmp_path / "nifty_5m.csv"
        with open(syn_csv, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["date", "close"])
            px = 25400.0
            for i in range(60):
                px = 25400.0 + 0.5 * (px - 25400.0) + ((-1) ** i) * 8.0
                w.writerow([f"2026-12-10T09:{20 + (i % 40):02d}:00+05:30", round(px, 2)])
        csv_arg = str(syn_csv)

    cal = calibrate_entry_timing_on_corpus(dbs, csv_path=csv_arg, symbol="NIFTY")
    assert cal["reclaim_jumps_j"] == 0
    assert cal["vr_1m_4s"] is not None
    assert cal["csv_pooled_ou"] is not None and cal["csv_pooled_ou"]["status"] == "ok"
    assert set(cal["spitzer_confirm_counterfactuals"].keys()) == {"2", "3", "4", "5"}


def test_cockpit_setup_surfaces_p4_shadows_and_overpay_rupees(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cp_dir = tmp_path / "cp_p4"
    cp_dir.mkdir(parents=True, exist_ok=True)
    _patch_runtime_paths(monkeypatch, cp_dir)
    market_dt = datetime(2026, 12, 23, 10, 30, tzinfo=IST)
    cp = _make_test_cockpit(cp_dir, now_dt=market_dt)
    cp._mc_engine = None
    cp._mc_engine_attempted = True

    price_hist = [25360.0 + i * 0.9 + ((-1) ** i) * 1.2 for i in range(45)]
    snap = LiveMarketSnapshot(
        symbol="NIFTY",
        spot_symbol="NSE:NIFTY 50",
        spot_price=25405.0,
        vwap_live=25370.0,
        prev_close=25330.0,
        lot_size=65,
        strike_step=50.0,
        expiry="2026-12-29",
        chain=[
            OptionStrikeData(
                strike=25400.0,
                call_oi=1_000_000,
                put_oi=1_250_000,
                call_ltp=142.0,
                call_bid=141.5,
                call_ask=142.5,
                call_delta=0.52,
                put_ltp=138.0,
                put_bid=137.5,
                put_ask=138.5,
                put_delta=-0.48,
            )
        ],
        contract_map={(25400.0, "CE"): "NIFTY26DEC25400CE", (25400.0, "PE"): "NIFTY26DEC25400PE"},
        price_history=price_hist,
        volume_history=[10000] * 45,
        fetched_at=market_dt.timestamp(),
    )
    bars = [
        {"date": f"2026-12-23T10:{i:02d}:00+05:30", "open": 25390.0, "high": 25408.0, "low": 25385.0, "close": 25405.0, "volume": 10000}
        for i in range(20)
    ]
    setup = cp.analyze_symbol_setup("NIFTY", snapshot=snap, hist_bars=bars, breadth_row={"spot_l1_imb": 0.28})
    assert setup is not None
    assert setup["entry_placement"] is not None
    assert setup["entry_placement"]["control"] == "RANK_PENALTY_ONLY"
    assert setup["entry_placement"]["overpay_inr_per_lot"] is not None
    assert setup["entry_timing_shadow"] is not None
    assert setup["entry_timing_shadow"]["shadow_only"] is True
    assert setup["entry_timing_shadow"]["reclaim_jumps_j"] == 0
    assert setup["entry_timing_shadow"]["vr_midquote"]["status"] == "ok"
    assert setup["remaining_edge_shadow"] is not None
    assert setup["remaining_edge_shadow"]["shadow_only"] is True
    assert setup["remaining_edge_shadow"]["fitted_oos"] is False
    assert "remaining_edge_inr" in setup["remaining_edge_shadow"]
    assert isinstance(setup["score_strike_grid_shadow"], list) and len(setup["score_strike_grid_shadow"]) >= 1
    assert setup["score_strike_grid_shadow"][0]["shadow_only"] is True
    assert "j_score_inr" in setup["score_strike_grid_shadow"][0]

    # Bearish PE setup must use put theta (smaller magnitude by risk-free carry than call theta)
    bear_hist = [25460.0 - i * 0.9 + ((-1) ** i) * 1.2 for i in range(45)]
    bear_snap = LiveMarketSnapshot(
        symbol="NIFTY",
        spot_symbol="NSE:NIFTY 50",
        spot_price=25400.0,
        vwap_live=25430.0,
        prev_close=25450.0,
        lot_size=65,
        strike_step=50.0,
        expiry="2026-12-29",
        chain=[
            OptionStrikeData(
                strike=25200.0,
                call_oi=200_000,
                put_oi=2_500_000,
                call_ltp=240.0,
                call_bid=239.0,
                call_ask=241.0,
                call_delta=0.78,
                call_iv=0.14,
                put_ltp=55.0,
                put_bid=54.5,
                put_ask=55.5,
                put_delta=-0.22,
                put_iv=0.14,
            ),
            OptionStrikeData(
                strike=25400.0,
                call_oi=2_300_000,
                put_oi=900_000,
                call_ltp=125.0,
                call_bid=124.5,
                call_ask=125.5,
                call_delta=0.45,
                call_iv=0.14,
                put_ltp=150.0,
                put_bid=149.5,
                put_ask=150.5,
                put_delta=-0.55,
                put_iv=0.14,
            ),
        ],
        contract_map={
            (25200.0, "CE"): "NIFTY26DEC25200CE",
            (25200.0, "PE"): "NIFTY26DEC25200PE",
            (25400.0, "CE"): "NIFTY26DEC25400CE",
            (25400.0, "PE"): "NIFTY26DEC25400PE",
        },
        price_history=bear_hist,
        volume_history=[10000] * 45,
        fetched_at=market_dt.timestamp(),
    )
    bear_bars = [
        {"date": f"2026-12-23T10:{i:02d}:00+05:30", "open": 25420.0, "high": 25425.0, "low": 25398.0, "close": 25400.0, "volume": 10000}
        for i in range(20)
    ]
    bear_setup = cp.analyze_symbol_setup("NIFTY", snapshot=bear_snap, hist_bars=bear_bars, breadth_row={"spot_l1_imb": -0.35})
    assert bear_setup is not None and bear_setup["bias"] == "PE"
    from execution.analytics.greeks_gex import FrontierAnalyticsEngine
    from execution.analytics.offline_edge import remaining_edge_shadow as _re_fn

    eff_dte_pe = max(0.02, float(bear_setup["effective_dte_days"]))
    top_rec = bear_setup["contracts"]["recommended"][0]
    top_k = float(top_rec["strike"])
    gk_pe = FrontierAnalyticsEngine.calculate_greeks(25400.0, top_k, eff_dte_pe, iv=float(top_rec["iv"] or 0.14))
    r_rf = 0.053
    disc_carry = r_rf * math.exp(-r_rf * (eff_dte_pe / 365.0)) / 365.0
    put_th_expected = round(float(gk_pe.theta_call) + disc_carry * top_k, 2)
    exp_m = max(bear_setup["atr_5m"] * 1.5, bear_setup["atr_15m"])
    pw = (bear_setup.get("sensibull") or {}).get("put_wall")
    w_room = max(0.0, 25400.0 - float(pw)) if pw else exp_m * 2.0
    sess_m = float(cp.policy.get_session_minutes(market_dt.date()))
    re_put = _re_fn(
        expected_move_pts=exp_m,
        wall_room_pts=w_room,
        dt_exec_s=10.0,
        tau_s=180.0,
        delta=float(top_rec["delta"]),
        gamma=float(gk_pe.gamma),
        theta_day=put_th_expected,
        hold_minutes=20.0,
        overpay_pts=float(bear_setup["entry_placement"]["overpay_pts"] or 0.0),
        quantity=65,
        rt_friction_inr=float(top_rec["friction_1lot_inr"]),
        session_minutes=sess_m,
    )
    re_call = _re_fn(
        expected_move_pts=exp_m,
        wall_room_pts=w_room,
        dt_exec_s=10.0,
        tau_s=180.0,
        delta=float(top_rec["delta"]),
        gamma=float(gk_pe.gamma),
        theta_day=float(gk_pe.theta_call),
        hold_minutes=20.0,
        overpay_pts=float(bear_setup["entry_placement"]["overpay_pts"] or 0.0),
        quantity=65,
        rt_friction_inr=float(top_rec["friction_1lot_inr"]),
        session_minutes=sess_m,
    )
    assert bear_setup["remaining_edge_shadow"]["remaining_edge_inr"] == re_put["remaining_edge_inr"]
    assert bear_setup["remaining_edge_shadow"]["remaining_edge_inr"] > re_call["remaining_edge_inr"]

    insp_txt = cp._format_symbol_inspection(bear_setup)
    assert "ShadowAnalytics:" in insp_txt
    assert "RE=₹" in insp_txt and "FlowP_up=" in insp_txt and "Timing=" in insp_txt
    assert "StrikeGrid(shadow):" in insp_txt
    assert "/lot" in insp_txt

    from execution.cockpit.cio_helper import _compact_setup_row, _format_radar_text

    row = _compact_setup_row(bear_setup)
    assert row["remaining_edge_inr"] == re_put["remaining_edge_inr"]
    assert row["timing_hint"] == bear_setup["entry_timing_shadow"]["timing_hint"]
    radar_txt = _format_radar_text({
        "session": {}, "telemetry_macro": {}, "six_generals": {}, "market_breadth": {}, "sector_heatmap": {},
        "candidates": [row],
    })
    assert "RE=₹" in radar_txt and "Timing=" in radar_txt


