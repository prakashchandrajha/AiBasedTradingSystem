#!/usr/bin/env python3
"""Tests & empirical tape benchmark verification for P3 Bayesian flow_predictor."""
from __future__ import annotations

import glob
import math
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from execution.analytics.flow_predictor import (
    absorption_efficiency,
    benchmark_combiners_on_tape,
    combine_alpha_eb,
    eod_halt_taper,
    fit_eb_ridge,
    generals_coherence_entropy,
    leave_sector_out_vasicek_excess,
    open_anchored_return,
    pooled_diurnal_rvol,
    predict_eb_ridge,
    predict_flow_alpha,
    read_dhan_stream_flow_features,
)
from execution.analytics.options_analytics import OptionStrikeData
from execution.data.live_kite_feed import LiveMarketSnapshot
from execution.data.tape import TapeRecorder
from tests.test_ai_trader_system import _make_test_cockpit, _patch_runtime_paths

IST = ZoneInfo("Asia/Kolkata")


def test_open_anchored_return_and_pooled_diurnal_rvol() -> None:
    # Intraday return ignores previous close overnight gaps completely.
    assert open_anchored_return(25400.0, None) == 0.0
    assert open_anchored_return(25400.0, 25000.0) == pytest.approx(math.log(25400.0 / 25000.0), abs=1e-9)
    assert open_anchored_return(25100.0, None, prev_spot=25000.0) == pytest.approx(math.log(25100.0 / 25000.0), abs=1e-9)

    assert pooled_diurnal_rvol(500.0, 1000.0, elapsed_bar_frac=0.5) == pytest.approx(1.0, abs=1e-4)
    assert pooled_diurnal_rvol(1500.0, 1000.0, elapsed_bar_frac=0.5) > 2.0


def test_leave_sector_out_vasicek_and_generals_rh_entropy() -> None:
    # 1. Equal peer moves yield near-zero idiosyncratic excess; outlier leader stays positive.
    eq = leave_sector_out_vasicek_excess(0.01, [0.01, 0.01, 0.01], benchmark_return=0.01)
    lead = leave_sector_out_vasicek_excess(0.025, [0.004, 0.006, 0.005], benchmark_return=0.002)
    assert abs(eq["r_idio"]) < 1e-6
    assert lead["r_idio"] > 0.015

    # 2. Generals coherence-entropy separates broad rally vs 1-stock spike vs 4-up/4-down clash.
    broad = generals_coherence_entropy([1.2, 1.1, 1.3, 1.0, 1.2, 1.1, 1.2, 1.1])
    spike = generals_coherence_entropy([6.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
    clash = generals_coherence_entropy([1.2, 1.2, 1.2, 1.2, -1.2, -1.2, -1.2, -1.2])
    assert broad["rh_signal"] > 0.9 * broad["weighted_return"]
    assert abs(spike["rh_signal"]) < 0.25 * spike["weighted_return"]
    assert abs(clash["rh_signal"]) < 1e-6


def test_dhan_stream_cks_ofi_reuse_and_continuous_absorption() -> None:
    pb = [{"price": 25000.0, "quantity": 100}]
    pa = [{"price": 25001.0, "quantity": 200}]
    cb = [{"price": 25000.0, "quantity": 350}]
    ca = [{"price": 25001.0, "quantity": 150}]
    feats = read_dhan_stream_flow_features(None, spot_delta_pts=2.0, prev_bids=pb, prev_asks=pa, cur_bids=cb, cur_asks=ca)
    assert feats["cks_ofi_norm"] is not None and feats["cks_ofi_norm"] > 0.0
    # Absorption efficiency stays continuous and finite even below 0.15 (never zeroed arbitrarily)
    eff = absorption_efficiency(1.0, 50.0)
    assert 0.0 < eff < 0.15


def test_eb_ridge_vs_combine_alpha_and_eod_gate() -> None:
    rng = np.random.default_rng(11)
    X = rng.normal(size=(120, 4))
    y = 0.20 * X[:, 0] + 0.10 * X[:, 1] + rng.normal(scale=1.0, size=120)
    mod = fit_eb_ridge(X, y)
    p_hi = predict_eb_ridge([2.0, 1.0, 0.0, 0.0], mod)
    assert p_hi["p_up_unclipped"] > 0.50 and p_hi["mu_pred"] > 0.0

    # Zero magic 0.15*s_conf2: conflicting non-predictive orthogonal signals leave variance invariant across equal norm
    assert eod_halt_taper(30.0, is_halted=False) == 1.0
    assert 0.0 < eod_halt_taper(5.0, is_halted=False) < 0.5
    assert eod_halt_taper(30.0, is_halted=True) == 0.0

    # Without gate_passed=True, effective_alpha_drift MUST remain strictly 0.0 while surfacing shadow diagnostics
    res_off = predict_flow_alpha(
        direction="CE",
        spot=25400.0,
        session_open=25320.0,
        generals_changes_pct=[0.8, 0.7, 0.9, 0.6, 0.8, 0.7, 0.8, 0.6],
        l1_imb=0.35,
        minutes_to_flat=60.0,
        gate_passed=False,
    )
    assert res_off["effective_alpha_drift"] == 0.0
    assert res_off["shadow_only"] is True
    assert res_off["shadow_alpha_drift"] > 0.0

    res_on = predict_flow_alpha(
        direction="CE",
        spot=25400.0,
        session_open=25320.0,
        generals_changes_pct=[0.8, 0.7, 0.9, 0.6, 0.8, 0.7, 0.8, 0.6],
        l1_imb=0.35,
        minutes_to_flat=5.0,
        gate_passed=True,
    )
    assert res_on["effective_alpha_drift"] == pytest.approx(res_off["shadow_alpha_drift"] * (5.0 / 15.0), abs=1e-3)

    ca = combine_alpha_eb([0.03, 0.03, 0.03], [1e-4, 1e-4, 1e-4], [1.0, 1.0, 1.0])
    assert 0.0 < ca <= 0.045


def test_tape_flow_benchmark_and_cockpit_shadow_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dbs = sorted(glob.glob(str(Path(__file__).resolve().parent.parent / "execution" / "runtime" / "tape" / "tape_*.db")))
    if not dbs:
        syn_dir = tmp_path / "syn_days"
        base_dt = datetime(2026, 12, 10, 9, 20, tzinfo=IST)
        for d in range(4):
            rec = TapeRecorder(syn_dir, flush_every=100)
            t0 = (base_dt + timedelta(days=d)).timestamp()
            for b in range(24):
                rec.tick("NIFTY", ts=t0 + b * 300.0, spot=25000.0 + b * 2.0, oi=1000000 + b * 1000, l1_imb=0.1)
            rec.close()
        dbs = sorted(glob.glob(str(syn_dir / "tape_*.db")))

    bench = benchmark_combiners_on_tape(dbs, symbol="NIFTY", horizon_steps=(1, 3))
    assert "H=1" in bench and "H=3" in bench
    # <20 days MUST keep alpha_drift gate closed even when some folds correlate positively.
    assert bench["H=1"]["gate_passed"] is False

    cp_dir = tmp_path / "cp"
    cp_dir.mkdir(parents=True, exist_ok=True)
    _patch_runtime_paths(monkeypatch, cp_dir)
    market_dt = datetime(2026, 12, 23, 10, 30, tzinfo=IST)
    cp = _make_test_cockpit(cp_dir, now_dt=market_dt)
    cp._mc_engine = None
    snap = LiveMarketSnapshot(
        symbol="NIFTY",
        spot_symbol="NSE:NIFTY 50",
        spot_price=25400.0,
        vwap_live=25360.0,
        prev_close=25320.0,
        lot_size=65,
        strike_step=50.0,
        expiry="2026-12-29",
        chain=[OptionStrikeData(strike=25400.0, call_oi=1_000_000, put_oi=1_200_000, call_ltp=140.0, call_bid=139.5, call_ask=140.5, call_delta=0.5)],
        contract_map={(25400.0, "CE"): "NIFTY26DEC25400CE"},
        price_history=[25350.0 + i for i in range(45)],
        volume_history=[10000] * 45,
        fetched_at=market_dt.timestamp(),
    )
    bars = [{"date": f"2026-12-23T10:{i:02d}:00+05:30", "open": 25390.0, "high": 25405.0, "low": 25385.0, "close": 25400.0, "volume": 10000} for i in range(20)]
    setup = cp.analyze_symbol_setup("NIFTY", snapshot=snap, hist_bars=bars, breadth_row={"spot_l1_imb": 0.28})
    assert setup is not None
    assert setup["flow_predictor_shadow"]["effective_alpha_drift"] == 0.0
    assert setup["flow_predictor_shadow"]["shadow_only"] is True
