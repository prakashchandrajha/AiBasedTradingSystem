"""test_module_desk.py — Test suite for Gate 1 Desk Telemetry, Freshness & Fee Engine."""
from __future__ import annotations

import json
from pathlib import Path
import pytest
import sys
import time

# Ensure AiBasedTradingSystem is discoverable
AI_SYS = Path(__file__).resolve().parents[2]
if str(AI_SYS) not in sys.path:
    sys.path.insert(0, str(AI_SYS))

from modules.desk import (
    DeskTelemetryEngine,
    DeskPulse,
    FrictionEstimate,
    DeskPermissionResult,
)


@pytest.fixture
def tmp_pulse_dir(tmp_path: Path):
    return tmp_path


def create_pulse_file(path: Path, age_offset: float = 0.0, vix: float = 14.5, regime: str = "NORMAL", open_symbols: list[str] = None):
    now = time.time()
    data = {
        "timestamp": now - age_offset,
        "nifty_ltp": 24200.50,
        "banknifty_ltp": 51900.25,
        "india_vix": vix,
        "macro_regime": regime,
        "macro_confidence": 0.40,
        "open_desk_symbols": open_symbols or [],
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)
    return now


def test_read_pulse_fresh(tmp_pulse_dir):
    pulse_file = tmp_pulse_dir / "pulse.json"
    now = create_pulse_file(pulse_file, age_offset=2.5, vix=14.2, regime="NORMAL")

    engine = DeskTelemetryEngine(pulse_path=pulse_file, max_pulse_age_seconds=15.0)
    pulse = engine.read_pulse(now_timestamp=now)

    assert pulse is not None
    assert pulse.is_fresh is True
    assert pulse.age_seconds == pytest.approx(2.5, 0.1)
    assert pulse.india_vix == 14.2
    assert pulse.vix_regime == "NORMAL_EXPANSION"
    assert pulse.is_vix_viable is True


def test_read_pulse_stale_fail_close(tmp_pulse_dir):
    pulse_file = tmp_pulse_dir / "pulse.json"
    now = create_pulse_file(pulse_file, age_offset=22.0, vix=15.0)

    engine = DeskTelemetryEngine(pulse_path=pulse_file, max_pulse_age_seconds=15.0)
    pulse = engine.read_pulse(now_timestamp=now)

    assert pulse.is_fresh is False
    assert pulse.age_seconds >= 15.0

    res = engine.evaluate_permission("INFY", "CE", now_timestamp=now)
    assert res.permitted is False
    assert res.status == "STALE_PULSE_LOCKOUT"


def test_missing_pulse_file_failsafe(tmp_pulse_dir):
    non_existent = tmp_pulse_dir / "does_not_exist.json"
    engine = DeskTelemetryEngine(pulse_path=non_existent, max_pulse_age_seconds=15.0)

    pulse = engine.read_pulse()
    assert pulse.is_fresh is False

    res = engine.evaluate_permission("TCS", "PE")
    assert res.permitted is False
    assert res.status == "STALE_PULSE_LOCKOUT"


def test_vix_floor_and_ceiling_veto(tmp_pulse_dir):
    pulse_file = tmp_pulse_dir / "pulse.json"

    # 1. VIX too low (< 10.5)
    now = create_pulse_file(pulse_file, age_offset=1.0, vix=9.8)
    engine = DeskTelemetryEngine(pulse_path=pulse_file, min_vix=10.5, max_vix=28.0)
    res_low = engine.evaluate_permission("INFY", "CE", now_timestamp=now)
    assert res_low.permitted is False
    assert res_low.status == "VIX_TOO_LOW_VETO"
    assert res_low.pulse.vix_regime == "COMPRESSED_LOW_VOL"

    # 2. VIX too high (> 28.0)
    now = create_pulse_file(pulse_file, age_offset=1.0, vix=31.5)
    res_high = engine.evaluate_permission("INFY", "PE", now_timestamp=now)
    assert res_high.permitted is False
    assert res_high.status == "VIX_TAIL_RISK_LOCKOUT"
    assert res_high.pulse.vix_regime == "EXTREME_TAIL_RISK"


def test_desk_collision_mutex(tmp_pulse_dir):
    pulse_file = tmp_pulse_dir / "pulse.json"
    now = create_pulse_file(pulse_file, age_offset=1.0, vix=15.0, open_symbols=["RELIANCE", "AXISBANK"])
    engine = DeskTelemetryEngine(pulse_path=pulse_file)

    # Collision symbol rejected
    res_col = engine.evaluate_permission("RELIANCE", "CE", now_timestamp=now)
    assert res_col.permitted is False
    assert res_col.status == "DESK_COLLISION_VETO"

    # Non-collision symbol permitted
    res_ok = engine.evaluate_permission("INFY", "PE", now_timestamp=now)
    assert res_ok.permitted is True
    assert res_ok.status == "PERMITTED"


def test_macro_tide_alignment(tmp_pulse_dir):
    pulse_file = tmp_pulse_dir / "pulse.json"
    now = create_pulse_file(pulse_file, age_offset=1.0, vix=16.0, regime="BEARISH_LIQUIDATION")
    engine = DeskTelemetryEngine(pulse_path=pulse_file)

    # PE in BEARISH_LIQUIDATION permitted
    res_pe = engine.evaluate_permission("INFY", "PE", candidate_conviction=-0.80, now_timestamp=now)
    assert res_pe.permitted is True
    assert res_pe.status == "PERMITTED"

    # Normal CE in BEARISH_LIQUIDATION blocked
    res_ce_blocked = engine.evaluate_permission("INFY", "CE", candidate_conviction=0.30, now_timestamp=now)
    assert res_ce_blocked.permitted is False
    assert res_ce_blocked.status == "MACRO_TIDE_CONFLICT"

    # High-conviction counter-trend CE permitted (>= 0.75)
    res_ce_high = engine.evaluate_permission("ITC", "CE", candidate_conviction=0.85, now_timestamp=now)
    assert res_ce_high.permitted is True
    assert res_ce_high.status == "PERMITTED"


def test_exact_friction_ledger_math():
    engine = DeskTelemetryEngine()
    # Buying 500 qty at ₹100, selling at ₹120
    # Buy turnover = 50,000, Sell turnover = 60,000, Gross = 110,000
    friction = engine.calculate_friction(entry_price=100.0, exit_price=120.0, qty=500, direction="BUY")

    assert friction.brokerage == 40.0
    # STT = 0.1% on 60,000 = 60.0
    assert friction.stt == 60.0
    # Exchange charges = 0.0505% on 110,000 = 55.55
    assert friction.exchange_charges == 55.55
    # Stamp duty = 0.003% on 50,000 = 1.50
    assert friction.stamp_duty == 1.50
    # SEBI = 110,000 * 0.000001 = 0.11
    assert friction.sebi_charges == 0.11
    # GST = 18% on (40.0 + 55.55 + 0.11 = 95.66) = 17.22
    assert friction.gst == 17.22
    # Total friction = 40 + 60 + 55.55 + 0.11 + 1.50 + 17.22 = 174.38
    assert friction.total_friction == pytest.approx(174.38, 0.05)
    # Friction per share = 174.38 / 500 = 0.349
    assert friction.friction_per_share == pytest.approx(0.349, 0.01)
    # Breakeven = 100 + 0.35 = 100.35
    assert friction.breakeven_exit_price == pytest.approx(100.35, 0.02)
    # 3x hurdle = 0.35 * 3 = 1.05 pts
    assert friction.hurdle_3x_pts == pytest.approx(1.05, 0.02)
