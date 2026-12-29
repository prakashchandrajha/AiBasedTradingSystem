"""test_module_sensibull.py — Test suite for Sensibull Derivatives Analytics Engine."""
from __future__ import annotations

from pathlib import Path
import pytest
import sys

# Ensure AiBasedTradingSystem and modules are discoverable
AI_SYS = Path(__file__).resolve().parents[2]
if str(AI_SYS) not in sys.path:
    sys.path.insert(0, str(AI_SYS))

from modules.sensibull import (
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


def _make_surface_chain(spot: float, *, ce_shift: float = 0.0, pe_shift: float = 0.0, ce_oi_add: int = 0, pe_oi_add: int = 0, wall_doi: int = 0, wall_div: float = 0.0, iv_base: float = 0.16):
    strikes = [25250, 25300, 25350, 25400, 25450, 25500, 25550]
    out = []
    for k in strikes:
        # Linear delta + mild gamma approx around 25400
        ds = spot - 25400.0
        ce_delta = max(0.15, min(0.85, 0.50 - (k - 25400.0) / 500.0))
        pe_delta = ce_delta - 1.0
        gamma = 0.0012
        theta_d = -18.0
        ce_ltp = max(1.0, 120.0 + (25400.0 - k) * 0.50 + ce_delta * ds + 0.5 * gamma * ds * ds + ce_shift)
        pe_ltp = max(1.0, 120.0 + (k - 25400.0) * 0.50 + pe_delta * ds + 0.5 * gamma * ds * ds + pe_shift)
        is_cwall = (k == 25550)
        is_pwall = (k == 25250)
        out.append(
            OptionStrikeData(
                strike=float(k),
                call_oi=(50000 if is_cwall else 10000) + (wall_doi if is_cwall else ce_oi_add),
                put_oi=(60000 if is_pwall else 10000) + (pe_oi_add if not is_pwall else 0),
                call_ltp=round(ce_ltp, 2),
                put_ltp=round(pe_ltp, 2),
                call_bid=round(ce_ltp - 0.15, 2),
                call_ask=round(ce_ltp + 0.15, 2),
                put_bid=round(pe_ltp - 0.15, 2),
                put_ask=round(pe_ltp + 0.15, 2),
                call_iv=iv_base + (wall_div if is_cwall else 0.0),
                put_iv=iv_base,
                call_delta=round(ce_delta, 3),
                put_delta=round(pe_delta, 3),
                call_gamma=gamma,
                put_gamma=gamma,
                call_theta_day=theta_d,
                put_theta_day=theta_d,
                call_bid_qty=650,
                call_ask_qty=325,
                put_bid_qty=325,
                put_ask_qty=650,
                call_prev_close=0.0,  # verify prev_close=0 bug stays dead!
                put_prev_close=0.0,
            )
        )
    return out


def test_cold_start_returns_unknown_and_ignores_prev_close_zero(engine):
    engine.reset_symbol("NIFTY")
    r1 = engine.analyze("NIFTY", 25400.0, _make_surface_chain(25400.0), lot_size=65, atr_5m=20.0, spot_px_chg=50.0, now_ts=1000.0)
    assert r1.sample_count == 1
    assert r1.ce_state == "UNKNOWN"
    assert r1.pe_state == "UNKNOWN"
    assert r1.ce_rolling_state == "UNKNOWN"
    assert r1.ewma_delta_flow is None
    assert r1.wall_dynamics["call_wall"]["status"] == "UNKNOWN"

    r2 = engine.analyze("NIFTY", 25410.0, _make_surface_chain(25410.0, ce_oi_add=500), lot_size=65, atr_5m=20.0, spot_px_chg=60.0, now_ts=1060.0)
    assert r2.sample_count == 2
    assert r2.ce_rolling_state == "UNKNOWN"
    assert r2.ewma_delta_flow is None


def test_rolling_atm3_second_order_residual_and_wall_defense_unwind(engine):
    engine.reset_symbol("NIFTY")
    # t=0, t=60s, t=120s, t=360s: genuine call buying (+3.0 residual across ATM±3, OI climbing)
    engine.analyze("NIFTY", 25400.0, _make_surface_chain(25400.0), lot_size=65, atr_5m=20.0, now_ts=1000.0)
    engine.analyze("NIFTY", 25410.0, _make_surface_chain(25410.0, ce_shift=1.5, ce_oi_add=500, wall_doi=400, wall_div=-0.002), lot_size=65, atr_5m=20.0, now_ts=1060.0)
    r3 = engine.analyze("NIFTY", 25420.0, _make_surface_chain(25420.0, ce_shift=3.2, ce_oi_add=1100, wall_doi=900, wall_div=-0.004), lot_size=65, atr_5m=20.0, now_ts=1120.0)
    assert r3.sample_count == 3
    assert r3.ce_rolling_state == "LONG_BUILDUP"
    assert r3.rolling_windows["1m"]["status"] == "OK"
    assert r3.rolling_windows["1m"]["strikes_used"] >= 5
    assert r3.rolling_windows["1m"]["ce_residual"] > 1.0
    assert r3.wall_dynamics["call_wall"]["status"] == "DEFENDING"
    assert r3.ewma_delta_flow is not None and r3.ewma_delta_flow > 0

    # At t=420s: 5m window activates and Call Wall unwinds (-1200 OI into upward spot move)
    r4 = engine.analyze("NIFTY", 25435.0, _make_surface_chain(25435.0, ce_shift=4.0, ce_oi_add=1600, wall_doi=-1200, wall_div=0.003), lot_size=65, atr_5m=20.0, now_ts=1420.0)
    assert r4.rolling_windows["5m"]["status"] == "OK"
    assert r4.wall_dynamics["call_wall"]["status"] == "UNWINDING"
    assert r4.wall_dynamics["call_wall"]["depth_ratio"] == 2.0

    # Tiny single-tick reversal noise keeps previous LONG_BUILDUP state under EWMA hysteresis
    r5 = engine.analyze("NIFTY", 25434.0, _make_surface_chain(25434.0, ce_shift=3.8, ce_oi_add=1580, wall_doi=-1180), lot_size=65, atr_5m=20.0, now_ts=1424.0)
    assert r5.ce_rolling_state == "LONG_BUILDUP"
    assert r5.raw_observations["source_mode"] == "ROLLING_EWMA_ATM3"

    engine.reset_symbol("NIFTY")
    r_reset = engine.analyze("NIFTY", 25400.0, _make_surface_chain(25400.0), lot_size=65, atr_5m=20.0, now_ts=2000.0)
    assert r_reset.sample_count == 1
    assert r_reset.ce_rolling_state == "UNKNOWN"


def test_classify_positioning_proxy_second_order_gamma_theta(engine):
    # Pure gamma/theta move must yield zero residual -> AMBIGUOUS_THETA_DECAY when OI < tol
    ds = 20.0
    delta = 0.50
    gamma = 0.002
    theta_d = -20.0
    dt_days = 1.0 / 25.0  # 15 minutes
    exact_dltp = delta * ds + 0.5 * gamma * ds * ds + theta_d * dt_days
    ce_s, _, _, _ = engine.classify_positioning_proxy(
        ce_oi_chg=10, pe_oi_chg=0, ce_px_chg=exact_dltp, pe_px_chg=0.0,
        spot_px_chg=ds, ce_delta=delta, lot_size=65,
        ce_gamma=gamma, ce_theta_day=theta_d, dt_days=dt_days,
    )
    assert ce_s == "AMBIGUOUS_THETA_DECAY"


def test_unwinding_wall_bypasses_tight_headroom_while_defending_stays_vetoed(engine):
    def _bear_chain(spot: float, *, pwall_doi: int, pe_shift: float = 0.0, pe_oi_add: int = 0):
        out = []
        for s in _make_surface_chain(spot, pe_shift=pe_shift, pe_oi_add=pe_oi_add):
            if s.strike == 25250.0:
                s.put_oi = 60000 + pwall_doi
            out.append(s)
        return out

    engine.reset_symbol("NIFTY")
    # Build rolling bearish flow heading into tight PutWall at 25250 (spot 25262, ATR 20 => 0.60 ATR < 0.80)
    engine.analyze("NIFTY", 25340.0, _bear_chain(25340.0, pwall_doi=0), lot_size=65, atr_5m=20.0, now_ts=1000.0)
    engine.analyze("NIFTY", 25300.0, _bear_chain(25300.0, pwall_doi=800, pe_shift=2.0, pe_oi_add=600), lot_size=65, atr_5m=20.0, now_ts=1060.0)
    res_defend = engine.analyze("NIFTY", 25262.0, _bear_chain(25262.0, pwall_doi=1500, pe_shift=3.5, pe_oi_add=1200), lot_size=65, atr_5m=20.0, now_ts=1120.0)
    assert res_defend.put_wall_headroom_atr == 0.48
    assert res_defend.wall_dynamics["put_wall"]["status"] == "DEFENDING"
    assert res_defend.is_viable_pe is False

    # Same tight 0.48 ATR headroom when PutWall actively UNWINDS with confirming bearish flow -> viable PE breakout
    engine.reset_symbol("NIFTY")
    engine.analyze("NIFTY", 25340.0, _bear_chain(25340.0, pwall_doi=0), lot_size=65, atr_5m=20.0, now_ts=2000.0)
    engine.analyze("NIFTY", 25300.0, _bear_chain(25300.0, pwall_doi=-800, pe_shift=2.0, pe_oi_add=600), lot_size=65, atr_5m=20.0, now_ts=2060.0)
    res_unwind = engine.analyze("NIFTY", 25262.0, _bear_chain(25262.0, pwall_doi=-1600, pe_shift=3.5, pe_oi_add=1200), lot_size=65, atr_5m=20.0, now_ts=2120.0)
    assert res_unwind.put_wall_headroom_atr == 0.48
    assert res_unwind.net_inferred_delta_flow < 0
    assert res_unwind.wall_dynamics["put_wall"]["status"] == "UNWINDING"
    assert res_unwind.is_viable_pe is True
    assert res_unwind.wall_dynamics["put_wall"].get("breakout_bypass") is True
    assert res_unwind.raw_observations.get("put_wall_unwinding_bypass") is True

