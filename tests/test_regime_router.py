#!/usr/bin/env python3
"""Fail-closed IVR routing tests.

`strategy.yaml` routes regimes on an IV percentile, but no IV percentile is computed anywhere in
this repository. These tests pin what a MISSING measurement must do: it is UNKNOWN, and every
IV-dependent regime becomes STAND_ASIDE. A missing IVR must never pick a strategy.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(PROJECT_ROOT.parent), str(PROJECT_ROOT), str(PROJECT_ROOT / "execution")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from execution.core.regime_router import (  # noqa: E402
    IV_DEPENDENT_REGIMES,
    STAND_ASIDE_STRUCTURE,
    UNKNOWN,
    resolve_ivr_percentile,
    route_regime,
)


def test_missing_ivr_is_unknown_and_iv_dependent_regimes_stand_aside() -> None:
    # 1. No history at all, a short history, and a history of junk values are all UNKNOWN.
    assert resolve_ivr_percentile(None) is None
    assert resolve_ivr_percentile([]) is None
    assert resolve_ivr_percentile([14.0, 15.0, 16.0]) is None  # below MIN_IVR_HISTORY
    assert resolve_ivr_percentile(["n/a"] * 80) is None

    # 2. EVERY IV-dependent regime must stand aside when the IVR is unknown.
    for regime in IV_DEPENDENT_REGIMES:
        res = route_regime(regime, ivr_percentile=None, proposed_structure="NAKED_LONG_CALL")
        assert res["stand_aside"] is True
        assert res["structure"] == STAND_ASIDE_STRUCTURE
        assert res["reason_code"] == "IVR_UNKNOWN"
        assert res["ivr"] == UNKNOWN

    # 3. An unconfigured regime is not routed either.
    unknown_regime = route_regime("E_SOMETHING_NEW", ivr_percentile=55.0)
    assert unknown_regime["stand_aside"] is True
    assert unknown_regime["reason_code"] == "UNKNOWN_REGIME"

    # 4. A rangebound pin stands aside regardless of the IVR.
    pin = route_regime("D_RANGEBOUND_PIN", ivr_percentile=10.0)
    assert pin["stand_aside"] is True and pin["reason_code"] == "RANGEBOUND_STAND_ASIDE"


def test_a_known_ivr_allows_the_iv_dependent_routing() -> None:
    history = [14.0] * 40 + [30.0] * 40 + [45.0]
    ivr = resolve_ivr_percentile(history)
    assert ivr is not None and 0.0 <= ivr <= 100.0

    low = route_regime("A_BULLISH_GAMMA", ivr_percentile=25.0, proposed_structure="NAKED_LONG_CALL")
    assert low["stand_aside"] is False
    assert low["structure"] == "NAKED_LONG_CALL"
    assert low["reason_code"] == "IVR_KNOWN"
    assert low["ivr"] == "25.0"

    high = route_regime("B_BULLISH_HIGH_IV", ivr_percentile=72.0, proposed_structure="BULL_CALL_DEBIT_SPREAD")
    assert high["stand_aside"] is False and high["structure"] == "BULL_CALL_DEBIT_SPREAD"


def test_a_zero_ivr_is_not_mistaken_for_a_missing_one() -> None:
    # 0 is a real measurement (lowest volatility in the window) and must not be UNKNOWN.
    res = route_regime("A_BULLISH_GAMMA", ivr_percentile=0.0, proposed_structure="NAKED_LONG_CALL")
    assert res["stand_aside"] is False
    assert res["ivr"] == "0.0"
    assert res["reason_code"] == "IVR_KNOWN"
