#!/usr/bin/env python3
"""Tests & 10+ day tape replay benchmark for P2 shadow dynamic_exit analytics."""
from __future__ import annotations

import dataclasses
import glob
import math
from datetime import datetime
from pathlib import Path
from typing import Any, Dict
from zoneinfo import ZoneInfo

import pytest

from execution.analytics.dynamic_exit import (
    PARTIAL_BOOK_EXTRA_FEE_INR,
    SpoofFilteredPeakTracker,
    convexity_carry_ratio,
    cusum_h,
    evaluate_dynamic_exit_shadow,
    lots_to_hold,
    replay_dynamic_vs_static_on_tape,
    spot_sigma_per_sqrt_min,
    trail_points,
)
from execution.analytics.greeks_gex import FrontierAnalyticsEngine
from execution.core.trading_policy import get_trading_policy
from tests.test_ai_trader_system import _authorize, _make_test_cockpit, _patch_runtime_paths

IST = ZoneInfo("Asia/Kolkata")


def test_convexity_carry_ratio_exact_calendar_clock_identity() -> None:
    """When realized session variance matches B76 calendar-clock IV, chi == 1.0."""
    spot = 25000.0
    strike = 25000.0
    cal_dte = 375.0 / 1440.0  # 1 session = 0.2604 calendar days
    iv_cal = 0.22
    g = FrontierAnalyticsEngine.calculate_greeks(spot, strike, cal_dte, iv=iv_cal, r=0.0, is_forward=True)
    # Matching sigma_daily_fraction / sqrt(375) == iv_cal / sqrt(365 * 1440)
    sig_sqrt_min = iv_cal / math.sqrt(365.0 * 1440.0)
    carry = convexity_carry_ratio(
        gamma=g.gamma,
        theta_per_day=g.theta_call,
        spot=spot,
        spot_vol_per_sqrt_min=sig_sqrt_min,
    )
    assert carry["chi"] == pytest.approx(1.0, abs=0.02)
    assert carry["carry_regime"] == "balanced_carry"


def test_lots_to_hold_enforces_no_1lot_partial_and_2360_fee_hurdle() -> None:
    # 1. N=1 lot: partial impossible; returns 1 when positive drift overcomes risk, else 0.
    k_hold1, u1 = lots_to_hold(5.0, 20.0, capital_inr=20000.0, n_open_lots=1, horizon_min=20.0)
    assert k_hold1 == 1 and set(u1) == {0, 1}
    k_exit1, _ = lots_to_hold(-1.0, 20.0, capital_inr=20000.0, n_open_lots=1, horizon_min=20.0)
    assert k_exit1 == 0

    # 2. N=2 lots: interior j=1 pays ₹23.60 extra brokerage+GST, collapsing partial band on short horizons.
    u_var = (200.0 ** 2) / 20000.0  # 2.0/min -> j=1 utility vs j=2: midpoint 1.5*u=3.0
    # At horizon=5m, fee/H = 4.72 > u=2.0 -> partial zone is dead; jumps 0 -> 2 directly!
    k_short_low, _ = lots_to_hold(1.9, 200.0, capital_inr=20000.0, n_open_lots=2, horizon_min=5.0)
    k_short_hi, _ = lots_to_hold(2.1, 200.0, capital_inr=20000.0, n_open_lots=2, horizon_min=5.0)
    assert k_short_low == 0 and k_short_hi == 2

    # At long horizon=60m, fee/H = 0.39 < 0.5*u -> partial j=1 beats both 0 and 2 in interior band!
    k_long_part, u2 = lots_to_hold(2.0, 200.0, capital_inr=20000.0, n_open_lots=2, horizon_min=60.0)
    assert k_long_part == 1
    assert u2[1] < (60.0 * (2.0 - 0.5 * u_var))  # ₹23.60 subtracted from j=1
    assert abs((60.0 * (2.0 - 0.5 * u_var) - PARTIAL_BOOK_EXTRA_FEE_INR) - u2[1]) < 1e-2


def test_cusum_h_and_trail_points_monotonic_and_bgk_polled() -> None:
    h_short = cusum_h(mu=0.5, sd=3.0, t_false_alarm_min=10.0)
    h_long = cusum_h(mu=0.5, sd=3.0, t_false_alarm_min=60.0)
    assert 0.0 < h_short < h_long

    t_cont = trail_points(mu_p=0.5, sd_p=3.0, t_false_alarm_min=45.0, spread=0.25, poll_sec=0.0)
    t_4s = trail_points(mu_p=0.5, sd_p=3.0, t_false_alarm_min=45.0, spread=0.25, poll_sec=4.0)
    t_min_spread = trail_points(mu_p=0.0, sd_p=3.0, t_false_alarm_min=45.0, spread=1.50, poll_sec=4.0)
    assert t_4s <= t_cont
    assert t_min_spread == 1.50


def test_spoof_filtered_peak_tracker_suppresses_1tick_spikes_but_confirms_rallies() -> None:
    tr = SpoofFilteredPeakTracker(initial_peak=120.0, max_instant_jump_pct=8.0)

    # Normal clean ticks update confirmed peak immediately
    r1 = tr.update(126.0, spread_pct=0.8)
    assert r1.confirmed_peak == 126.0 and r1.spoof_suppressed is False

    # Single-tick +16% spoof spike (or wide spread / pulled bid) is buffered, NOT confirmed
    r_spike = tr.update(147.0, spread_pct=1.2, pulled_bid_ratio=0.85)
    assert r_spike.spoof_suppressed is True
    assert r_spike.confirmed_peak == 126.0
    assert r_spike.raw_peak == 147.0

    # Immediate collapse back to 125 drops pending spoof without poisoning confirmed_peak
    r_revert = tr.update(125.0, spread_pct=1.0)
    assert r_revert.spoof_suppressed is True
    assert r_revert.confirmed_peak == 126.0

    # Real 2-poll sustained jump (>8% twice in tight book) promotes confirmed peak
    r_p1 = tr.update(140.0, spread_pct=0.9)
    assert r_p1.confirmed_peak == 126.0 and r_p1.spoof_suppressed is True
    r_p2 = tr.update(141.0, spread_pct=0.9)
    assert r_p2.confirmed_peak == 141.0 and r_p2.spoof_suppressed is False


def test_cockpit_portfolio_attaches_shadow_dynamic_exit_without_touching_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 12, 23, 11, 0, tzinfo=IST)
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt)
    cockpit._mc_engine = None
    cockpit.feed.lot_size = 65
    cockpit.feed.spot_ltps["NIFTY"] = 25400.0
    cockpit.feed.contract_quotes["NIFTY26DEC25400CE"] = {"bid": 119.5, "ask": 120.0, "ltp": 119.8, "mark": 119.8}
    bars = [
        {"date": f"2026-12-23T10:{i:02d}:00+05:30", "open": 25395.0, "high": 25408.0, "low": 25390.0, "close": 25400.0, "volume": 10000}
        for i in range(20)
    ]
    cockpit.feed.fetch_historical_5m_bars = lambda *_a, **_k: bars  # type: ignore[assignment]

    ent = _authorize(
        cockpit, "NIFTY", "CE", "NIFTY26DEC25400CE", lots=2, stop_loss_option=105.0, spot_stop_loss=25340.0, now_ist=market_dt
    )
    assert ent["status"] == "OPENED_TRADE", ent
    sl_before = float(cockpit.ledger.get_open_trades()[0]["stop_loss"])

    port = cockpit.get_portfolio_status()
    pm = port["open_trades"][0]["position_math"]
    assert pm["status"] == "OK"
    shad = pm["dynamic_exit_shadow"]
    assert shad["shadow_only"] is True
    assert shad["n_open_lots"] == 2
    assert isinstance(shad["cusum_trail_pts"], float) and shad["cusum_trail_pts"] > 0.0
    assert float(cockpit.ledger.get_open_trades()[0]["stop_loss"]) == sl_before


def test_tape_replay_verifies_regime_split_and_guardian_shadow_spoof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import execution.trade.guardian as guardian
    from execution.data.tape import TapeRecorder

    dbs = sorted(glob.glob(str(Path(__file__).resolve().parent.parent / "execution" / "runtime" / "tape" / "tape_*.db")))
    if dbs:
        rep = replay_dynamic_vs_static_on_tape(dbs, symbol="NIFTY", lots=2, lot_size=65)
        assert rep["static"]["n"] >= 100
        assert "ROTATING" in rep["by_regime"] and "BALANCED" in rep["by_regime"] and "TRENDING" in rep["by_regime"]
        # Static stays live unless dynamic beats across ALL regimes and preserves p10.
        assert rep["promote_dynamic_over_static"] is False

    # Also validate replay determinism on a self-contained synthetic 4s multi-regime tape DB
    syn_dir = tmp_path / "syn_tape"
    rec = TapeRecorder(syn_dir, flush_every=100)
    t0 = datetime(2026, 12, 23, 9, 20, tzinfo=IST).timestamp()
    for step in range(900):
        px = 25400.0 + (step * 0.08 if step > 450 else 8.0 * math.sin(step / 12.0))
        rec.tick("NIFTY", ts=t0 + step * 4.0, spot=px, vwap=25400.0, ltp=px)
    rec.close()
    syn_dbs = sorted(glob.glob(str(syn_dir / "tape_*.db")))
    assert syn_dbs
    syn_rep = replay_dynamic_vs_static_on_tape(syn_dbs, symbol="NIFTY", lots=2, lot_size=65)
    assert syn_rep["static"]["n"] >= 1

    # Guardian exposes shadow spoof_peak_events on a 1-tick spike without corrupting live exits
    gdir = tmp_path / "gspoof"
    gdir.mkdir(parents=True, exist_ok=True)
    _patch_runtime_paths(monkeypatch, gdir)
    market_dt = datetime(2026, 12, 23, 11, 5, tzinfo=IST)
    cp = _make_test_cockpit(gdir, now_dt=market_dt)
    cp._mc_engine = None
    cp.feed.lot_size = 65
    cp.feed.spot_ltps["NIFTY"] = 25400.0
    cp.feed.contract_quotes["NIFTY26DEC25400CE"] = {"bid": 139.5, "ask": 140.0, "ltp": 139.8, "mark": 139.8}
    ent = _authorize(cp, "NIFTY", "CE", "NIFTY26DEC25400CE", lots=1, stop_loss_option=110.0, now_ist=market_dt)
    assert ent["status"] == "OPENED_TRADE", ent

    cp.feed.contract_quotes["NIFTY26DEC25400CE"].update({"bid": 165.0, "ask": 165.5, "ltp": 165.0, "mark": 165.0})
    cyc = guardian.run_guardian_cycle(cp, now_ist=market_dt, trigger_path=gdir / "t.json", exit_path=gdir / "e.json")
    assert cyc["spoof_peak_events"] and cyc["spoof_peak_events"][0]["confirmed_peak"] <= 140.5

