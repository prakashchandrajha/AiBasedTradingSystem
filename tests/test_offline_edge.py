#!/usr/bin/env python3
"""Tests for Step 3 Commit I: purged/embargoed day CV, Brier/ECE/AUC drift gate, RemainingEdge, J(K)."""
from __future__ import annotations

import numpy as np
import pytest

from execution.analytics.offline_edge import (
    brier_score,
    drift_gate_passes_oos,
    expected_calibration_error,
    purged_embargoed_day_splits,
    remaining_edge_shadow,
    roc_auc,
    score_strike_grid,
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


def test_brier_ece_auc_and_zero_drift_gate() -> None:
    y = [0, 0, 1, 1, 0, 1]
    p_good = [0.05, 0.08, 0.92, 0.95, 0.06, 0.94]
    p_flat = [0.5] * 6
    assert brier_score(y, p_good) < brier_score(y, p_flat)
    assert expected_calibration_error(y, p_good) < 0.10
    assert roc_auc(y, p_good) == pytest.approx(1.0, abs=1e-6)
    res_pass = drift_gate_passes_oos(y, p_good, p_flat)
    assert res_pass["enable_nonzero_drift"] is True
    res_fail = drift_gate_passes_oos(y, p_flat, p_flat)
    assert res_fail["enable_nonzero_drift"] is False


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
