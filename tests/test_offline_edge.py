#!/usr/bin/env python3
"""Tests for Step 3 Commit I: purged/embargoed day CV, Brier/ECE/AUC drift gate, RemainingEdge, J(K)."""
from __future__ import annotations

import numpy as np
import pytest

from execution.analytics.offline_edge import (
    brier_score,
    calibration_slope,
    clip_drift_alpha,
    drift_gate_passes_oos,
    expected_calibration_error,
    purged_embargoed_day_splits,
    remaining_edge_shadow,
    roc_auc,
    score_strike_grid,
    student_t_crit_upper,
)


def test_purged_embargoed_day_splits_prevent_leakage() -> None:
    days = [f"2026-12-{d:02d}" for d in range(1, 11) for _ in range(3)]
    splits = purged_embargoed_day_splits(days, n_folds=5, embargo_days=1)
    assert len(splits) == 5
    for tr_idx, va_idx in splits:
        tr_days = {days[i] for i in tr_idx}
        va_days = {days[i] for i in va_idx}
        assert tr_days.isdisjoint(va_days)
        # Adjacent day around validation block must be embargoed out of training
        assert len(set(days) - tr_days - va_days) >= 1


def test_student_t_crit_and_day_clustered_drift_gate() -> None:
    # Exact one-sided t_{0.95, df} checks
    assert student_t_crit_upper(1) == pytest.approx(6.31375, abs=1e-4)
    assert student_t_crit_upper(9) == pytest.approx(1.83311, abs=1e-4)
    assert student_t_crit_upper(19) == pytest.approx(1.72913, abs=1e-4)
    assert student_t_crit_upper(24) == pytest.approx(1.71088, abs=1e-4)

    # Without >=20 independent days, even perfect predictions keep alpha_drift=0.0
    y_short = [0, 0, 1, 1, 0, 1]
    p_good = [0.05, 0.08, 0.92, 0.95, 0.06, 0.94]
    p_flat_short = [0.5] * 6
    assert brier_score(y_short, p_good) < brier_score(y_short, p_flat_short)
    assert expected_calibration_error(y_short, p_good) < 0.10
    assert roc_auc(y_short, p_good) == pytest.approx(1.0, abs=1e-6)
    res_no_days = drift_gate_passes_oos(y_short, p_good, p_flat_short)
    assert res_no_days["enable_nonzero_drift"] is False
    assert res_no_days["checks"]["sufficient_days"] is False

    res_10d = drift_gate_passes_oos(
        [0, 1] * 20,
        [0.1, 0.9] * 20,
        [0.5] * 40,
        days=[f"2026-11-{1 + (i // 4):02d}" for i in range(40)],
    )
    assert res_10d["n_days"] == 10
    assert res_10d["enable_nonzero_drift"] is False

    # 25 days with realistic weak calibrated drift (AUC < 0.55!): must PASS new paired-day t-test & cal_slope > 0
    rng = np.random.default_rng(7)
    n_days, per_day = 25, 250
    days_25 = [f"2026-12-{d:02d}" for d in range(1, n_days + 1) for _ in range(per_day)]
    sig = rng.normal(0.0, 1.0, size=n_days * per_day)
    p_true = 1.0 / (1.0 + np.exp(-0.12 * sig))  # realistic weak drift: AUC ~ 0.534 (< 0.55)
    y_25 = (rng.random(size=n_days * per_day) < p_true).astype(float)
    p_zero_25 = np.full_like(p_true, 0.5)

    res_weak = drift_gate_passes_oos(y_25, p_true, p_zero_25, days=days_25)
    assert res_weak["auc_model"] is not None and res_weak["auc_model"] < 0.55
    assert res_weak["brier_t_stat"] > res_weak["brier_t_crit"]
    assert res_weak["cal_slope"] > 0.5
    assert res_weak["enable_nonzero_drift"] is True

    # Day-level outlier noise where 1 day lifts pooled point Brier slightly but 24 days are noisy -> FAILS t-test
    p_noisy = np.where(np.arange(n_days * per_day) < per_day, p_true, np.where(rng.random(n_days * per_day) > 0.5, 0.51, 0.49))
    y_noisy = np.where(np.arange(n_days * per_day) < per_day, y_25, rng.integers(0, 2, size=n_days * per_day).astype(float))
    res_noisy = drift_gate_passes_oos(y_noisy, p_noisy, p_zero_25, days=days_25)
    assert res_noisy["enable_nonzero_drift"] is False

    # Inverted calibration slope fails even if marginal variance differs
    res_inv = drift_gate_passes_oos(1.0 - y_25, p_true, p_zero_25, days=days_25)
    assert res_inv["cal_slope"] < 0.0
    assert res_inv["enable_nonzero_drift"] is False

    # Verify clip_drift_alpha caps MC alpha without distorting unclipped p_up evaluation
    assert clip_drift_alpha(0.12) == pytest.approx(0.045)
    assert clip_drift_alpha(-0.08) == pytest.approx(-0.045)
    assert calibration_slope(y_25, p_true) == pytest.approx(res_weak["cal_slope"], abs=1e-4)



def test_remaining_edge_shadow_and_multistrike_jk() -> None:
    re = remaining_edge_shadow(
        expected_move_pts=40.0,
        wall_room_pts=30.0,
        dt_exec_s=12.0,
        tau_s=180.0,
        delta=0.50,
        gamma=0.001,
        theta_day=20.0,
        hold_minutes=15.0,
        overpay_pts=1.0,
        quantity=65,
        rt_friction_inr=70.0,
    )
    assert re["shadow_only"] is True and re["fitted_oos"] is False
    assert re["m_eff_pts"] == pytest.approx(30.0, abs=1e-3)
    assert re["remaining_edge_inr"] > 800.0

    grid = score_strike_grid(
        [
            {"tradingsymbol": "ITM_CE", "ask": 240.0, "bid": 239.0, "delta": 0.72, "gamma": 0.0008, "theta_day": 18.0},
            {"tradingsymbol": "ATM_CE", "ask": 140.0, "bid": 139.6, "delta": 0.50, "gamma": 0.0014, "theta_day": 22.0},
            {"tradingsymbol": "FAR_OTM", "ask": 12.0, "bid": 11.5, "delta": 0.08, "gamma": 0.0003, "theta_day": 6.0},
            {"tradingsymbol": "TOO_EXPENSIVE", "ask": 400.0, "bid": 399.0, "delta": 0.90, "gamma": 0.0002, "theta_day": 10.0},
        ],
        expected_move_pts=35.0,
        wall_room_pts=40.0,
        lot_size=65,
        max_budget_inr=20000.0,
    )
    # TOO_EXPENSIVE (₹26k > ₹20k) excluded; ATM_CE (2 lots affordable, tight spread) beats FAR_OTM!
    syms = [r["tradingsymbol"] for r in grid]
    assert "TOO_EXPENSIVE" not in syms
    assert syms[0] == "ATM_CE"
    assert grid[0]["affordable_lots"] == 2
