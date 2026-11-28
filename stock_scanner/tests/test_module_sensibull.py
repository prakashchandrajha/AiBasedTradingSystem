"""test_module_sensibull.py — Test suite for Sensibull Derivatives Analytics Engine."""
from __future__ import annotations

from pathlib import Path
import pytest
import sys

# Ensure AiBasedTradingSystem and modules are discoverable
AI_SYS = Path(__file__).resolve().parents[2]
if str(AI_SYS) not in sys.path:
    sys.path.insert(0, str(AI_SYS))

from modules.module_sensibull import (
    SensibullEngine,
    OptionStrikeData,
    SensibullAnalysisResult,
)


@pytest.fixture
def engine():
    return SensibullEngine()


@pytest.fixture
def sample_chain():
    """Generates synthetic option chain around spot=1600 (step=20)."""
    strikes = [1540, 1560, 1580, 1600, 1620, 1640, 1660]
    chain = []
    for k in strikes:
        chain.append(
            OptionStrikeData(
                strike=float(k),
                call_oi=1000 if k != 1640 else 5000,   # Call Wall at 1640
                put_oi=1000 if k != 1560 else 6000,    # Put Wall at 1560
                call_ltp=max(1.0, 1600.0 - k + 25.0),
                put_ltp=max(1.0, k - 1600.0 + 25.0),
                call_change_oi=500 if k == 1600 else 0,
                put_change_oi=-300 if k == 1600 else 0,
                call_bid=24.5,
                call_ask=25.0,
                put_bid=24.5,
                put_ask=25.0,
                call_delta=0.50,
                put_delta=-0.50,
            )
        )
    return chain


def test_calculate_max_pain(engine, sample_chain):
    """Max Pain should be the strike minimizing total writer payout."""
    mp_strike, mp_weight_0dte = engine.calculate_max_pain(sample_chain, dte=0.1)
    _, mp_weight_4dte = engine.calculate_max_pain(sample_chain, dte=4.0)

    assert mp_strike in [1580.0, 1600.0, 1620.0]
    assert mp_weight_0dte == 0.95  # Hyper-pin on 0-DTE
    assert mp_weight_4dte == 0.15  # Loose pin on 4-DTE


def test_classify_positioning_proxy_residual_deconfounding(engine):
    """Call price down -2, but spot down -10 with delta 0.50 -> residual = +3 (Long Buildup)."""
    ce_state, pe_state, delta_shares, delta_lots = engine.classify_positioning_proxy(
        ce_oi_chg=1000,
        pe_oi_chg=1000,
        ce_px_chg=-2.0,       # Appears negative
        pe_px_chg=2.0,
        spot_px_chg=-10.0,     # Spot dropped by 10 points
        ce_delta=0.50,         # Expected call drop was -5.0; actual was -2.0 -> residual +3.0
        pe_delta=-0.50,
        lot_size=500,
    )
    assert ce_state == "LONG_BUILDUP"
    assert delta_shares > 0
    assert delta_lots > 0


def test_classify_positioning_proxy_theta_tolerance(engine):
    """Changes below lot_size // 2 with small residual move are treated as ambiguous theta noise."""
    ce_state, pe_state, _, _ = engine.classify_positioning_proxy(
        ce_oi_chg=50,          # Below tolerance (500 // 2 = 250)
        pe_oi_chg=50,
        ce_px_chg=-0.02,
        pe_px_chg=-0.02,
        lot_size=500,
    )
    assert ce_state == "AMBIGUOUS_THETA_DECAY"
    assert pe_state == "AMBIGUOUS_THETA_DECAY"


def test_analyze_walls_and_headroom_veto(engine, sample_chain):
    """When Call Wall headroom is < 0.80 ATR, is_viable_ce must fail-close."""
    # Spot 1635, Call Wall is 1640 (headroom = 5 pts). ATR is 10 pts -> headroom = 0.5 ATR (< 0.8)
    res_tight = engine.analyze(
        symbol="TEST",
        spot_price=1635.0,
        chain=sample_chain,
        lot_size=25,
        atr_5m=10.0,
    )
    assert res_tight.call_wall_strike == 1640.0
    assert res_tight.call_wall_headroom_atr == 0.50
    assert res_tight.is_viable_ce is False
    assert any("Insufficient Call Wall Headroom" in r for r in res_tight.veto_reasons)


def test_analyze_viable_breakout(engine, sample_chain):
    """Spot 1600, Call Wall 1640 (headroom = 40 pts). ATR is 10 pts -> headroom = 4.0 ATR (viable)."""
    # Force positive delta flow by setting positive call residual
    atm = next(s for s in sample_chain if s.strike == 1600.0)
    atm.call_change_oi = 2000
    atm.call_ltp = 35.0
    atm.call_bid = 34.8
    atm.call_ask = 35.0

    res = engine.analyze(
        symbol="TEST",
        spot_price=1600.0,
        chain=sample_chain,
        lot_size=25,
        atr_5m=10.0,
        spot_px_chg=0.0,
    )
    assert res.call_wall_headroom_atr == 4.0
    assert res.is_viable_ce is True
    assert res.call_wall_strike == 1640.0
    assert res.put_wall_strike == 1560.0
