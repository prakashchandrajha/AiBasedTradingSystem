"""test_module_execution.py — Test suite for Gates 4 & 5 Execution Engine."""
from __future__ import annotations

from datetime import date
from pathlib import Path
import pytest
import sys

# Ensure AiBasedTradingSystem is discoverable
AI_SYS = Path(__file__).resolve().parents[2]
if str(AI_SYS) not in sys.path:
    sys.path.insert(0, str(AI_SYS))

from modules.execution import (
    ExecutionEngine,
    SyntheticOrderPlan,
    RatchetEvaluationResult,
    DeliveryProtectionResult,
    round_nse_tick,
)


@pytest.fixture
def engine():
    return ExecutionEngine()


def test_round_nse_tick():
    assert round_nse_tick(10.02) == 10.00
    assert round_nse_tick(10.03) == 10.05
    assert round_nse_tick(0.01) == 0.05
    assert round_nse_tick(-5.0) == 0.05


def test_synthetic_spot_trigger_ce(engine):
    plan = SyntheticOrderPlan(
        underlying="INFY",
        target_contract="INFY26NOV1800CE",
        option_type="CE",
        spot_trigger_price=1800.50,
        spot_stop_loss=1785.00,
        lot_size=400,
        lots=1,
        quantity=400,
        reference_ask=24.50,
        authorized_limit_price=24.55,
        stop_loss_option=17.00,
        target_option=32.00,
        stt_hurdle_pts=0.45,
        expiry_date="2026-11-26",
    )

    # 1. Spot below ceiling -> No trigger
    res_no = engine.evaluate_synthetic_trigger(plan, live_spot_tick=1800.25, live_option_ask=24.50)
    assert res_no is None

    # 2. Spot touches/crosses ceiling with acceptable ask -> Triggered
    res_trg = engine.evaluate_synthetic_trigger(plan, live_spot_tick=1800.55, live_option_ask=24.50)
    assert res_trg is not None
    assert res_trg["status"] == "TRIGGERED"
    assert res_trg["exec_px"] == 24.50

    # 3. Spot crosses ceiling but ask slipped past limit -> Aborted
    res_slip = engine.evaluate_synthetic_trigger(plan, live_spot_tick=1800.60, live_option_ask=25.20)
    assert res_slip is None


def test_synthetic_spot_trigger_pe(engine):
    plan = SyntheticOrderPlan(
        underlying="TCS",
        target_contract="TCS26NOV4000PE",
        option_type="PE",
        spot_trigger_price=3990.00,
        spot_stop_loss=4010.00,
        lot_size=175,
        lots=1,
        quantity=175,
        reference_ask=45.00,
        authorized_limit_price=45.05,
        stop_loss_option=31.50,
        target_option=58.50,
        stt_hurdle_pts=0.60,
        expiry_date="2026-11-26",
    )

    # Spot above floor -> No trigger
    assert engine.evaluate_synthetic_trigger(plan, live_spot_tick=3991.00, live_option_ask=45.00) is None

    # Spot breaches floor -> Triggered
    res = engine.evaluate_synthetic_trigger(plan, live_spot_tick=3989.50, live_option_ask=45.00)
    assert res is not None
    assert res["status"] == "TRIGGERED"


def test_ratchet_tier1_breakeven_lock(engine):
    trade = {
        "entry_price": 100.0,
        "sl": 85.0,
        "lots": 2,
        "direction": "CE",
    }
    # Live mark = 116.0 (+16% gain)
    res = engine.evaluate_ratchet(trade, live_mark=116.0)
    assert res.action == "TRAIL_SL"
    assert res.new_sl == 100.00
    assert res.is_terminal is False


def test_ratchet_tier2_partial_book(engine):
    trade = {
        "entry_price": 100.0,
        "sl": 100.0,
        "lots": 4,
        "remaining_lots": 4,
        "direction": "CE",
        "partial_booked": False,
    }
    # Live mark = 126.0 (+26% gain)
    res = engine.evaluate_ratchet(trade, live_mark=126.0)
    assert res.action == "PARTIAL_BOOK"
    assert res.exit_lots == 2
    assert res.new_sl == 115.00  # Trailed to +15%
    assert res.is_terminal is False


def test_ratchet_tier3_full_exit(engine):
    trade = {
        "entry_price": 100.0,
        "sl": 115.0,
        "lots": 4,
        "remaining_lots": 2,
        "direction": "CE",
        "partial_booked": True,
    }
    # Live mark = 136.0 (+36% gain)
    res = engine.evaluate_ratchet(trade, live_mark=136.0)
    assert res.action == "EXIT"
    assert res.exit_lots == 2
    assert res.is_terminal is True
    assert "FULL_TARGET_REACHED" in res.reason


def test_ratchet_emergency_stop_loss(engine):
    trade = {
        "entry_price": 100.0,
        "sl": 85.0,
        "lots": 2,
        "direction": "CE",
    }
    # Mark drops to 84.50
    res = engine.evaluate_ratchet(trade, live_mark=84.50)
    assert res.action == "EXIT"
    assert res.is_terminal is True
    assert "EMERGENCY_STOP_LOSS_HIT" in res.reason


def test_ratchet_spot_stop_loss_violation(engine):
    trade = {
        "entry_price": 100.0,
        "sl": 85.0,
        "lots": 2,
        "direction": "CE",
        "spot_stop_loss": 1000.0,
    }
    # Option mark is still 95.0, but spot collapsed to 998.0
    res = engine.evaluate_ratchet(trade, live_mark=95.0, live_spot=998.0)
    assert res.action == "EXIT"
    assert res.is_terminal is True
    assert "SPOT_STOP_LOSS_HIT" in res.reason


def test_calendar_delivery_protection(engine):
    # 1. Index options always exempt
    res_idx = engine.evaluate_delivery_protection("NIFTY", "2026-11-26", current_date=date(2026, 11, 25))
    assert res_idx.is_safe is True
    assert res_idx.action_required == "NONE"

    # 2. Stock options within E-4 cutoff
    # Monday 2026-11-23 to Thursday 2026-11-26 = 3 business days <= 4
    res_stk_close = engine.evaluate_delivery_protection("INFY", "2026-11-26", current_date=date(2026, 11, 23))
    assert res_stk_close.is_safe is False
    assert res_stk_close.action_required == "FORCE_EXIT"
    assert res_stk_close.trading_days_to_expiry == 3

    # 3. Stock options far from expiry
    # Tuesday 2026-11-10 to Thursday 2026-11-26 = 12 business days > 4
    res_stk_far = engine.evaluate_delivery_protection("INFY", "2026-11-26", current_date=date(2026, 11, 10))
    assert res_stk_far.is_safe is True
    assert res_stk_far.action_required == "NONE"
    assert res_stk_far.trading_days_to_expiry == 12
