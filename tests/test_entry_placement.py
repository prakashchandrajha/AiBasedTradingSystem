#!/usr/bin/env python3
"""
Tests for execution/entry_placement.py — the log-only "where in the leg am I buying?" field.

Pinned invariants:
  1. SYMMETRY: CE on a path is PE on the negated path, with identical distance.
  2. SHAPE: a wide distance is LATE on a rotating day and allowed on a trend day.
  3. STALL: an extreme set on the newest bar is LATE (the push has not stopped).
  4. PREMIUM: the overpay is measured in rupees of premium, not only in spot points.
  5. FAIL-SOFT: missing data returns UNKNOWN and never raises.
  6. LOG-ONLY: the module exposes no reject/veto entry point.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
for p in (str(PROJECT_ROOT), str(PROJECT_ROOT / "execution")):
    if p not in sys.path:
        sys.path.insert(0, p)

from execution.analytics.entry_placement import (  # noqa: E402
    AT_EXTREME,
    LATE,
    LATE_SCORE_PENALTY,
    MAX_OVERPAY_PCT,
    PLACEMENT_POLICY,
    UNKNOWN,
    assess_entry_placement,
    market_shape,
    placement_score_penalty,
    placement_veto_reason,
)


def test_shape_labels():
    assert market_shape(0.62) == "TRENDING"
    assert market_shape(0.30) == "BALANCED"
    assert market_shape(0.10) == "ROTATING"
    assert market_shape(None) == "BALANCED"


def test_put_at_window_high_is_at_extreme():
    spot = 25906.6
    highs = [25900.0, 25901.0, 25904.0, 25907.8, 25906.0, 25906.6]
    res = assess_entry_placement(
        side="PE", spot=spot, price_history=highs, high_history=highs, atr=5.65, efficiency_ratio=0.15
    )
    assert res.verdict == AT_EXTREME
    assert res.extreme == 25907.8
    assert res.d_atr == pytest.approx(1.2 / 5.65, abs=1e-3)
    assert res.max_distance_atr == 0.5
    assert res.bars_since_extreme >= 1


def test_put_far_below_window_high_is_late():
    # The measured 2026-12-14 failure: entry 56 points under the window high.
    spot = 25851.8
    highs = [25900.0, 25905.0, 25907.8, 25903.0, 25880.0, 25860.0]
    res = assess_entry_placement(
        side="PE",
        spot=spot,
        price_history=highs,
        high_history=highs,
        atr=5.65,
        efficiency_ratio=0.15,
        premium=120.5,
        delta=-0.61,
    )
    assert res.verdict == LATE
    assert res.d_atr > 9.0
    assert res.overpay_pct is not None and res.overpay_pct > MAX_OVERPAY_PCT
    assert any(r.startswith("DISTANCE_") for r in res.reasons)
    # premium linearisation must land near the real 86.00 low of that contract
    assert res.premium_at_extreme == pytest.approx(86.4, abs=1.0)


def test_symmetry_ce_is_pe_on_mirrored_path():
    # Mirror = negate around 300 and swap high/low history. The distance must be identical.
    lows = [100.0, 98.0, 101.0, 104.0, 103.0, 102.0]
    highs = [300.0 - x for x in lows]
    pe = assess_entry_placement(
        side="PE", spot=101.0, price_history=highs, high_history=highs, atr=2.0, efficiency_ratio=0.2
    )
    ce = assess_entry_placement(
        side="CE", spot=300.0 - 101.0, price_history=lows, low_history=lows, atr=2.0, efficiency_ratio=0.2
    )
    assert pe.d_atr == pytest.approx(ce.d_atr, abs=1e-9)
    assert pe.bars_since_extreme == ce.bars_since_extreme


def test_trend_day_allows_wider_distance():
    highs = [25900.0, 25905.0, 25910.0, 25915.0, 25923.0, 25918.0]
    far = 25923.0 - 5.0  # 5 pts = 0.88 ATR under the high, set one bar ago
    rotating = assess_entry_placement(
        side="PE", spot=far, price_history=highs, high_history=highs, atr=5.65, efficiency_ratio=0.10
    )
    trending = assess_entry_placement(
        side="PE", spot=far, price_history=highs, high_history=highs, atr=5.65, efficiency_ratio=0.70
    )
    assert rotating.max_distance_atr == 0.5 and trending.max_distance_atr == 1.2
    assert rotating.verdict == LATE
    assert trending.verdict == AT_EXTREME


def test_extreme_on_current_bar_is_late():
    highs = [25900.0, 25901.0, 25902.0, 25903.0, 25904.0, 25910.0]
    res = assess_entry_placement(
        side="PE", spot=25910.0, price_history=highs, high_history=highs, atr=5.65, efficiency_ratio=0.1
    )
    assert res.bars_since_extreme == 0
    assert res.verdict == LATE
    assert "EXTREME_IS_CURRENT_BAR" in res.reasons


def test_missing_data_is_unknown_and_never_raises():
    assert assess_entry_placement(side="PE", spot=0.0, atr=5.0).verdict == UNKNOWN
    assert assess_entry_placement(side="PE", spot=100.0, atr=0.0).verdict == UNKNOWN
    assert assess_entry_placement(side="PE", spot=100.0, price_history=[100.0], atr=1.0).verdict == UNKNOWN
    assert assess_entry_placement(side="XX", spot=100.0, atr=1.0).verdict == UNKNOWN
    # premium unknown -> distance still measured, overpay simply absent
    res = assess_entry_placement(
        side="CE", spot=101.0, price_history=[100.0, 99.0, 100.5], atr=1.0, efficiency_ratio=0.9
    )
    assert res.overpay_pct is None
    assert res.d_atr is not None


def test_policy_is_rank_penalty_only_and_unfitted():
    assert PLACEMENT_POLICY["control"] == "RANK_PENALTY_ONLY"
    assert PLACEMENT_POLICY["veto_enabled"] is False
    assert PLACEMENT_POLICY["fitted_parameters"] == 0


def test_late_costs_score_but_never_blocks_by_default():
    highs = [25900.0, 25905.0, 25910.0, 25915.0, 25923.0, 25918.0]
    late = assess_entry_placement(
        side="PE", spot=25900.0, price_history=highs, high_history=highs, atr=2.0, efficiency_ratio=0.1
    )
    assert late.verdict == LATE
    assert placement_score_penalty(late) == LATE_SCORE_PENALTY
    # default-off: a LATE entry is ranked lower, not rejected
    assert placement_veto_reason(late) is None


def test_unknown_never_costs_score():
    unknown = assess_entry_placement(side="PE", spot=0.0, atr=5.0)
    assert unknown.verdict == UNKNOWN
    assert placement_score_penalty(unknown) == 0.0
    assert placement_score_penalty(None) == 0.0
    assert placement_veto_reason(unknown) is None


def test_veto_when_enabled_names_the_reason():
    highs = [25900.0, 25905.0, 25910.0, 25915.0, 25923.0, 25918.0]
    late = assess_entry_placement(
        side="PE", spot=25900.0, price_history=highs, high_history=highs, atr=2.0, efficiency_ratio=0.1
    )
    import execution.analytics.entry_placement as mod

    old = mod.VETO_ENABLED
    try:
        mod.VETO_ENABLED = True
        reason = mod.placement_veto_reason(late)
        assert reason is not None and reason.startswith("ENTRY_PLACEMENT_LATE:")
    finally:
        mod.VETO_ENABLED = old


def test_journal_line_format():
    res = assess_entry_placement(
        side="PE",
        spot=25906.6,
        price_history=[25900.0, 25907.8, 25906.6],
        high_history=[25900.0, 25907.8, 25906.6],
        atr=5.65,
        efficiency_ratio=0.15,
        premium=86.0,
        delta=-0.6,
    )
    line = res.format_line()
    assert line.startswith("PLACEMENT ")
    assert "d_atr=" in line and "premium_overpay=" in line


def test_overpay_rupee_and_risk_fraction_logging():
    from execution.analytics.entry_placement import PLACEMENT_POLICY

    res = assess_entry_placement(
        side="PE",
        spot=25900.0,
        price_history=[25900.0, 25912.0, 25906.0, 25900.0],
        high_history=[25900.0, 25912.0, 25906.0, 25900.0],
        atr=5.0,
        efficiency_ratio=0.15,
        premium=100.0,
        delta=-0.5,
        lot_size=65,
        max_risk_inr=2500.0,
    )
    assert res.overpay_pts is not None and res.overpay_pts == 6.0
    assert res.overpay_inr_per_lot == 390.0
    assert res.overpay_risk_frac == round(390.0 / 2500.0, 4)
    d = res.to_dict()
    assert d["overpay_pts"] == 6.0
    assert d["overpay_inr_per_lot"] == 390.0
    assert d["overpay_risk_frac"] == round(390.0 / 2500.0, 4)
    assert d["control"] == "RANK_PENALTY_ONLY"
    assert PLACEMENT_POLICY["fitted_parameters"] == 0
    assert PLACEMENT_POLICY["veto_enabled"] is False
    assert "₹390/lot" in res.format_line()
