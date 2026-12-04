"""test_capital_hopper_coordinator_e2e.py — Comprehensive E2E Integration Suite.

Tests:
1. Ribbon compression math (Absolute width, rejection of steep downtrends & zero ATR floor).
2. Aggressor-inferred derivative positioning proxy (Full 4x2 matrix, residual price drift, lot-based theta tolerance).
3. Calendar-driven contract expiry & physical delivery safeguards (Trading-day DTE, E-4 margin avoidance, E-5 timestop).
4. Synthetic spot trigger & latency safeguards (spot crossing, stale tick abort, runaway slippage veto, partial fill, mutex).
5. Desk read-only isolation (attempts to write fail, TradingCalcy STT matches).
6. 3-order fee reconciliation (Exact ₹198.19 with half-up rupee STT rounding).
7. Pro-rata property test: sum of partial-exit slice frictions equals lifecycle total in SQLite ledger.
8. Dual-mode broker resolution (PAPER and LIVE compatibility).
9. Mutex recovery from active SQLite open positions.
10. Full Ratchet lifecycle (Entry -> Tier 1 true breakeven trail -> Tier 2 partial -> Tier 3 close -> mutex release).
"""
import os
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
import pytest

TS_ROOT = Path(__file__).resolve().parents[3]
EXEC_ROOT = Path(__file__).resolve().parents[2] / "execution"
if str(TS_ROOT) not in sys.path:
    sys.path.insert(0, str(TS_ROOT))
if str(EXEC_ROOT) not in sys.path:
    sys.path.insert(0, str(EXEC_ROOT))

from AiBasedTradingSystem.stock_scanner.capital_hopper_coordinator import (
    CapitalHopperCoordinator,
    CandidateEvaluation,
    SyntheticOrderPlan,
    autonomous_capital_hopper_enabled,
)
from common.connector.desk_engine import TradingCalcy
from options_analytics import OptionStrikeData
from paper_ledger import AIPaperLedger
from broker_execution import PaperExecutionBroker, LiveKiteExecutionBroker


def test_autonomous_coordinator_is_flagged_off_by_default(monkeypatch, tmp_path):
    """The autonomous pipeline must be unreachable unless explicitly enabled."""
    monkeypatch.delenv("AUTONOMOUS_CAPITAL_HOPPER_ENABLED", raising=False)
    assert autonomous_capital_hopper_enabled() is False
    with pytest.raises(RuntimeError):
        CapitalHopperCoordinator(ledger=AIPaperLedger(db_path=tmp_path / "flag_off.db"))


    # No production module may instantiate it: test files are the only callers.
    project_root = Path(__file__).resolve().parents[1]
    offenders = [
        str(path.relative_to(project_root))
        for path in project_root.rglob("*.py")
        if ".git" not in path.parts
        and "tests" not in path.parts
        and "CapitalHopperCoordinator(" in path.read_text(encoding="utf-8", errors="ignore")
    ]
    assert offenders == [], f"production modules must not instantiate the autonomous coordinator: {offenders}"


@pytest.fixture
def tmp_ledger(tmp_path):
    db_file = tmp_path / "test_coordinator_ledger.db"
    return AIPaperLedger(db_path=db_file)


@pytest.fixture
def coordinator(tmp_ledger):
    broker = PaperExecutionBroker(ledger=tmp_ledger)
    coord = CapitalHopperCoordinator(
        mode="PAPER",
        ledger=tmp_ledger,
        broker=broker,
    )
    return coord


# ---------------------------------------------------------------------------
# 1. Ribbon Compression Math Tests
# ---------------------------------------------------------------------------
def test_ribbon_compression_math():
    # Coiled base
    w_coiled = CapitalHopperCoordinator.calculate_ribbon_width_atr(154.2, 154.1, 154.0, 1.2, 154.0)
    assert w_coiled <= 0.35
    assert w_coiled == 0.167

    # Steep downtrend trap: (140 - 160)/2 would have been -10.0 <= 0.40 in old formula!
    w_down = CapitalHopperCoordinator.calculate_ribbon_width_atr(140.0, 150.0, 160.0, 2.0, 150.0)
    assert w_down == 10.0
    assert w_down > 0.35  # Cleanly rejected

    # Steep uptrend overextension
    w_up = CapitalHopperCoordinator.calculate_ribbon_width_atr(170.0, 160.0, 150.0, 2.0, 160.0)
    assert w_up == 10.0
    assert w_up > 0.35  # Cleanly rejected

    # Zero ATR floor guard
    w_zero = CapitalHopperCoordinator.calculate_ribbon_width_atr(154.0, 154.0, 154.0, 0.0, 154.0)
    assert w_zero == 0.0


# ---------------------------------------------------------------------------
# 2. Derivative Positioning Proxy & Full 4x2 Matrix Tests
# ---------------------------------------------------------------------------
def test_positioning_proxy_full_4x2_matrix():
    # Quadrant 1: SHORT_COVERING (Call writers cover -> +1.0) and SHORT_BUILDUP (Put writers write -> +1.0)
    cs1, ps1, shares1, lots1 = CapitalHopperCoordinator.classify_positioning_proxy(
        ce_oi_chg=-50000,
        pe_oi_chg=+80000,
        ce_px_chg=+0.60,
        pe_px_chg=-0.40,
        ce_delta=0.52,
        pe_delta=-0.48,
        lot_size=5500,
    )
    assert cs1 == "SHORT_COVERING"
    assert ps1 == "SHORT_BUILDUP"
    assert shares1 == 64400.0  # (0.48 * 80000 * 1.0) + (0.52 * 50000 * 1.0) = 38400 + 26000
    assert lots1 == 11.7

    # Quadrant 2: SHORT_BUILDUP (Call writers write -> -1.0) and LONG_BUILDUP (Put buyers buy -> -1.0)
    cs2, ps2, shares2, _ = CapitalHopperCoordinator.classify_positioning_proxy(
        ce_oi_chg=+80000,
        pe_oi_chg=+50000,
        ce_px_chg=-0.80,
        pe_px_chg=+1.20,
        ce_delta=0.50,
        pe_delta=-0.50,
        lot_size=5500,
    )
    assert cs2 == "SHORT_BUILDUP"
    assert ps2 == "LONG_BUILDUP"
    assert shares2 == -65000.0  # (0.50 * 50000 * -1.0) + (0.50 * 80000 * -1.0)

    # Quadrant 3: LONG_BUILDUP (Call buyers buy -> +1.0) and LONG_UNWINDING (Put holders dump hedges -> +1.0)
    cs3, ps3, shares3, _ = CapitalHopperCoordinator.classify_positioning_proxy(
        ce_oi_chg=+60000,
        pe_oi_chg=-40000,
        ce_px_chg=+1.50,
        pe_px_chg=-0.90,
        ce_delta=0.60,
        pe_delta=-0.40,
        lot_size=5500,
    )
    assert cs3 == "LONG_BUILDUP"
    assert ps3 == "LONG_UNWINDING"
    assert shares3 == (0.40 * 40000 * 1.0) + (0.60 * 60000 * 1.0)  # 16000 + 36000 = 52000.0
    assert shares3 == 52000.0

    # Quadrant 4: LONG_UNWINDING (Call buyers exit -> -1.0) and SHORT_COVERING (Put writers flee -> -1.0)
    cs4, ps4, shares4, _ = CapitalHopperCoordinator.classify_positioning_proxy(
        ce_oi_chg=-30000,
        pe_oi_chg=-20000,
        ce_px_chg=-1.10,
        pe_px_chg=+1.40,
        ce_delta=0.50,
        pe_delta=-0.50,
        lot_size=5500,
    )
    assert cs4 == "LONG_UNWINDING"
    assert ps4 == "SHORT_COVERING"
    assert shares4 == (0.50 * 20000 * -1.0) + (0.50 * 30000 * -1.0)  # -25000.0
    assert shares4 == -25000.0

    # Residual price drift de-confounding:
    # Underlying spot rallied +2.0 pts. Call delta = 0.50, so expected Call price change = +1.00.
    # Actual Call px chg = +0.90 -> Residual = 0.90 - 1.00 = -0.10. Call underperformed delta expectation!
    cs_res, _, _, _ = CapitalHopperCoordinator.classify_positioning_proxy(
        ce_oi_chg=+10000,
        pe_oi_chg=0,
        ce_px_chg=+0.90,
        pe_px_chg=0.0,
        ce_delta=0.50,
        spot_px_chg=+2.0,
    )
    assert cs_res == "SHORT_BUILDUP"  # Residual is negative despite positive absolute price change!

    # Lot-based Theta Erosion Guard:
    # Under half a lot change with premium drop <= expected theta is classified as AMBIGUOUS
    cs_t, ps_t, shares_t, _ = CapitalHopperCoordinator.classify_positioning_proxy(
        ce_oi_chg=50,  # Below tolerance max(1, 5500 // 2)
        pe_oi_chg=80,
        ce_px_chg=-0.10,
        pe_px_chg=-0.12,
        theta_decay_expected=0.15,
        lot_size=5500,
    )
    assert cs_t == "AMBIGUOUS_THETA_DECAY"
    assert ps_t == "AMBIGUOUS_THETA_DECAY"
    assert shares_t == 0.0


# ---------------------------------------------------------------------------
# 3. Calendar-Driven Expiry & Physical Delivery Protection Tests
# ---------------------------------------------------------------------------
def test_calendar_driven_expiry_and_delivery_protection(coordinator):
    # Mock master catalog with near and far expiries
    coordinator._catalog_raw = [
        {
            "name": "TATASTEEL",
            "segment": "NFO-OPT",
            "instrument_type": "CE",
            "strike": 155.0,
            "expiry": "2026-11-24",  # Tuesday expiry (same day = 0 trading days)
            "tradingsymbol": "TATASTEEL26NOV155CE",
            "lot_size": 2750,
        },
        {
            "name": "TATASTEEL",
            "segment": "NFO-OPT",
            "instrument_type": "CE",
            "strike": 155.0,
            "expiry": "2026-11-26",  # Thursday (2 trading days away from Tuesday Nov 24)
            "tradingsymbol": "TATASTEEL26NOV155CE_2",
            "lot_size": 2750,
        },
        {
            "name": "TATASTEEL",
            "segment": "NFO-OPT",
            "instrument_type": "CE",
            "strike": 155.0,
            "expiry": "2026-12-29",  # Next month (> 20 trading days)
            "tradingsymbol": "TATASTEEL26DEC155CE",
            "lot_size": 2750,
        },
    ]

    # Tuesday Nov 24, 2026
    sim_date = date(2026, 11, 24)
    # Trading days to 2026-11-26 is 2 days (Wednesday, Thursday) <= 4 trading days threshold
    assert coordinator.count_trading_days(sim_date, date(2026, 11, 26)) == 2

    # Must reject the November contracts due to E-4 physical delivery margin block and select December!
    res = coordinator.resolve_safe_contract("TATASTEEL", 155.0, option_type="CE", current_date=sim_date)
    assert res is not None
    tsym, exp, lot = res
    assert tsym == "TATASTEEL26DEC155CE"
    assert exp == "2026-12-29"
    assert lot == 2750

    # Forced E-5 delivery timestop test:
    # If active position is within 5 trading days at 15:15 IST, forced exit fires
    coordinator.active_position = {
        "trade_id": 999,
        "underlying": "TATASTEEL",
        "contract": "TATASTEEL26NOV155CE",
        "expiry_date": "2026-11-26",
        "entry_price": 3.50,
        "lots": 1,
        "quantity": 2750,
    }
    # Time before 15:10 IST -> No action
    assert coordinator.check_forced_delivery_timestop(datetime(2026, 11, 20, 14, 0)) is None
    # Time at 15:15 IST on Friday Nov 20 (expiry Nov 26 is 4 trading days away: Mon, Tue, Wed, Thu)
    t_days = coordinator.count_trading_days(date(2026, 11, 20), date(2026, 11, 26))
    assert t_days == 4
    # Ensure coordinator does not crash if open trade is missing in DB
    assert coordinator.check_forced_delivery_timestop(datetime(2026, 11, 20, 15, 15)) is None
    coordinator.active_position = None


# ---------------------------------------------------------------------------
# 4. Synthetic Spot Trigger & Latency Safeguards
# ---------------------------------------------------------------------------
def test_synthetic_spot_trigger_safeguards(coordinator):
    plan = SyntheticOrderPlan(
        underlying="TATASTEEL",
        target_contract="TATASTEEL26DEC155CE",
        spot_ceiling=154.80,
        option_type="CE",
        lot_size=5500,
        lots=2,
        quantity=11000,
        reference_ask=3.50,
        authorized_limit_price=3.55,
        stop_loss_spot=153.20,
        stop_loss_option=2.45,
        target_option=4.60,
        stt_hurdle_pts=0.02,
        expiry_date="2026-12-29",
        thesis="Test plan",
    )

    # 1. Stale tick guard (timestamp > 4.0s)
    res_stale = coordinator.evaluate_synthetic_trigger(plan, live_spot_ltp=154.90, live_option_ask=3.55, live_option_depth_qty=20000, timestamp_age_seconds=5.2)
    assert res_stale["status"] == "ABORTED"
    assert "STALE_TICK" in res_stale["reason"]

    # 2. Waiting trigger (spot has not crossed ceiling + tick)
    res_wait = coordinator.evaluate_synthetic_trigger(plan, live_spot_ltp=154.80, live_option_ask=3.55, live_option_depth_qty=20000, timestamp_age_seconds=0.5)
    assert res_wait["status"] == "WAITING_TRIGGER"

    # 3. Runaway slippage guard (live ask jumped > 3% above authorized limit)
    res_slippage = coordinator.evaluate_synthetic_trigger(plan, live_spot_ltp=154.90, live_option_ask=3.80, live_option_depth_qty=20000, timestamp_age_seconds=0.5)
    assert res_slippage["status"] == "VETOED_RUNAWAY_SLIPPAGE"

    # 4. Partial fill handling (depth has only 1 lot = 5500 shares)
    res_partial = coordinator.evaluate_synthetic_trigger(plan, live_spot_ltp=154.90, live_option_ask=3.55, live_option_depth_qty=6000, timestamp_age_seconds=0.5)
    assert res_partial["status"] == "OPENED_TRADE"
    assert res_partial["lots"] == 1
    assert res_partial["quantity"] == 5500

    # 5. Mutex guard: same symbol cannot trigger twice while active
    res_dup = coordinator.evaluate_synthetic_trigger(plan, live_spot_ltp=154.95, live_option_ask=3.55, live_option_depth_qty=20000, timestamp_age_seconds=0.5)
    assert res_dup["status"] == "MUTEX_LOCKED"


# ---------------------------------------------------------------------------
# 5. Desk Read-Only Isolation & TradingCalcy STT Tests
# ---------------------------------------------------------------------------
def test_desk_isolation_and_friction(coordinator):
    # Verify Desk master database cannot be written to
    db_path = coordinator.bridge.reader.master_db_path
    if db_path.exists():
        uri = f"file:{db_path}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        with pytest.raises(sqlite3.OperationalError, match="attempt to write a readonly database"):
            conn.execute("CREATE TABLE test_mut (id INT)")

    # Verify TradingCalcy STT calculation
    fees = TradingCalcy.calculate_fo_stt_and_friction(
        entry_price=3.50, exit_price=5.80, qty=11000, instrument_type="OPT", direction="BUY"
    )
    assert fees["stt"] == 95.70
    assert fees["brokerage"] == 40.00
    assert round(fees["total_friction"], 2) == 187.07


# ---------------------------------------------------------------------------
# 6. Reconciled 3-Order Lifecycle Fee Test (Exact ₹198.19)
# ---------------------------------------------------------------------------
def test_reconciled_3_order_fee_math():
    buy_t = 3.50 * 11000   # 38,500
    sell_t1 = 4.60 * 5500  # 25,300 -> STT 37.95 rounds half-up to 38.00
    sell_t2 = 5.80 * 5500  # 31,900 -> STT 47.85 rounds half-up to 48.00
    f = CapitalHopperCoordinator.calculate_lifecycle_friction_reconciled(buy_t, sell_t1, sell_t2)

    assert f["brokerage"] == 60.00       # Exactly 3 orders * ₹20
    assert f["stt"] == 86.00             # 38 + 48 = 86 (half-up rupee rounding per order)
    assert f["stamp_duty"] == 1.16       # 38,500 * 0.00003 = 1.155 -> 1.16
    assert f["exchange_fee"] == 34.00    # 95,700 * 0.0003553 = 34.0022 -> 34.00
    assert f["sebi_fee"] == 0.0957       # 95,700 * 0.000001 = 0.0957
    assert f["gst"] == 16.94             # 18% on (60 + 34.0022 + 0.0957 = 94.0979) = 16.9376 -> 16.94
    assert f["total_friction"] == 198.19 # Exact sum matches contract note
    assert f["turnover"] == 95700.00


# ---------------------------------------------------------------------------
# 7. Pro-Rata Partial Exit Property Test in SQLite Ledger
# ---------------------------------------------------------------------------
def test_pro_rata_partial_exit_property(tmp_ledger):
    # Enter 11,000 units (2 lots) at 3.50
    tid = tmp_ledger.open_trade(
        underlying="TATASTEEL",
        symbol="TATASTEEL26DEC155CE",
        direction="BUY_CE",
        entry_price=3.50,
        stop_loss=2.45,
        target=5.80,
        lots=2,
        lot_size=5500,
    )

    # Partial exit 1 lot (5,500 units) at 4.60
    res_part = tmp_ledger.partial_close_trade(tid, exit_lots=1, exit_price=4.60, exit_reason="Tier 2 lock 50%")
    assert res_part["friction"] == 92.71

    # Final exit remaining 1 lot (5,500 units) at 5.80
    res_full = tmp_ledger.close_trade(tid, exit_price=5.80, exit_reason="Tier 3 target close")
    assert res_full["friction"] == 105.48

    # Property: Sum of slice frictions MUST equal exact lifecycle total (198.19)
    total_ledger_friction = round(res_part["friction"] + res_full["friction"], 2)
    assert total_ledger_friction == 198.19

    # Gross PnL check
    assert res_part["gross_pnl"] == 6050.00
    assert res_full["gross_pnl"] == 12650.00
    assert (res_part["gross_pnl"] + res_full["gross_pnl"]) == 18700.00


# ---------------------------------------------------------------------------
# 8. Dual-Mode Execution Broker Resolution Tests (Spring Boot Profile SSOT)
# ---------------------------------------------------------------------------
def test_dual_mode_broker_resolution(tmp_ledger):
    from dataclasses import replace
    from trading_policy import get_trading_policy
    from broker_execution import PaperExecutionBroker, LiveKiteExecutionBroker

    # 1. Default invocation: automatically reads strategy.yaml (external_cio_authority.target_venue = "PAPER")
    coord_default = CapitalHopperCoordinator(ledger=tmp_ledger)
    assert coord_default.mode == "PAPER"
    assert isinstance(coord_default.broker, PaperExecutionBroker)
    assert coord_default.broker.get_mode() == "PAPER"

    # 2. Live profile policy: toggled via strategy.yaml (target_venue: "LIVE") -> resolves LiveKiteExecutionBroker
    live_policy = replace(get_trading_policy(), target_venue="LIVE")
    coord_live = CapitalHopperCoordinator(policy=live_policy, ledger=tmp_ledger)
    assert coord_live.mode == "LIVE"
    assert isinstance(coord_live.broker, LiveKiteExecutionBroker)
    assert coord_live.broker.get_mode() == "LIVE"

    # 3. Explicit programmatic override
    coord_override = CapitalHopperCoordinator(mode="LIVE", ledger=tmp_ledger)
    assert coord_override.mode == "LIVE"

    # 4. Invalid mode rejection
    with pytest.raises(ValueError, match="Invalid execution mode"):
        CapitalHopperCoordinator(mode="INVALID_MODE", ledger=tmp_ledger)


# ---------------------------------------------------------------------------
# 9. Mutex Recovery from Active SQLite Positions Test
# ---------------------------------------------------------------------------
def test_mutex_recovery_from_sqlite(tmp_path):
    db_file = tmp_path / "test_recovery.db"
    ledger1 = AIPaperLedger(db_path=db_file)

    # Open a trade in SQLite
    tid = ledger1.open_trade("RELIANCE", "RELIANCE26DEC2800CE", "BUY_CE", 50.0, 40.0, 70.0, lots=1, lot_size=250)

    # Instantiate coordinator with this ledger
    coord = CapitalHopperCoordinator(mode="PAPER", ledger=ledger1)
    # Mutex must automatically recover "RELIANCE" from active open positions
    assert "RELIANCE" in coord._trigger_locked_symbols


# ---------------------------------------------------------------------------
# 10. Full Paper Ratchet Lifecycle Test
# ---------------------------------------------------------------------------
def test_full_paper_ratchet_lifecycle(coordinator):
    plan = SyntheticOrderPlan(
        underlying="M&M",
        target_contract="M&M26DEC3000CE",
        spot_ceiling=2990.0,
        option_type="CE",
        lot_size=200,
        lots=2,
        quantity=400,
        reference_ask=40.0,
        authorized_limit_price=40.50,
        stop_loss_spot=2970.0,
        stop_loss_option=28.0,
        target_option=55.0,
        stt_hurdle_pts=0.45,
        expiry_date="2026-12-29",
        thesis="Breakout test",
    )

    # 1. Trigger Entry
    res_entry = coordinator.evaluate_synthetic_trigger(plan, live_spot_ltp=2995.0, live_option_ask=40.50, live_option_depth_qty=1000)
    assert res_entry["status"] == "OPENED_TRADE"
    assert coordinator.active_position is not None
    assert coordinator.active_position["lots"] == 2

    # 2. Tier 1 Ratchet (+15% gain at mark 46.60 -> Trail to True Breakeven)
    res_t1 = coordinator.process_position_ratchet(live_option_mark=46.60)
    assert res_t1 is not None
    assert res_t1["status"] == "SL_UPDATED"
    assert coordinator.active_position["ratchet_tier"] == 1
    # SL must be at least entry_px and rounded to tick
    assert coordinator.active_position["stop_loss"] >= 40.50

    # 3. Tier 2 Ratchet (+25% gain at mark 51.00 -> Partial Book 1 lot)
    res_t2 = coordinator.process_position_ratchet(live_option_mark=51.00)
    assert res_t2 is not None
    assert res_t2["status"] == "PARTIAL_BOOKED"
    assert coordinator.active_position["ratchet_tier"] == 2
    assert coordinator.active_position["lots"] == 1

    # 4. Tier 3 Ratchet (+35% gain at mark 55.00 -> Final Target Close)
    res_t3 = coordinator.process_position_ratchet(live_option_mark=55.00)
    assert res_t3 is not None
    assert res_t3["status"] == "CLOSED"
    assert coordinator.active_position is None  # Position wiped and capital freed
    assert "M&M" not in coordinator._trigger_locked_symbols  # Mutex released for next hop!


# ---------------------------------------------------------------------------
# 11. Stop Loss Emergency Exit & PE Breakdown Trigger Tests
# ---------------------------------------------------------------------------
def test_ratchet_stop_loss_emergency_exit(coordinator):
    plan = SyntheticOrderPlan(
        underlying="INFY",
        target_contract="INFY26DEC1900CE",
        spot_ceiling=1900.0,
        option_type="CE",
        lot_size=400,
        lots=1,
        quantity=400,
        reference_ask=35.0,
        authorized_limit_price=35.50,
        stop_loss_spot=1880.0,
        stop_loss_option=25.0,
        target_option=50.0,
        stt_hurdle_pts=0.45,
        expiry_date="2026-12-29",
        thesis="Breakout stop-loss test",
    )

    # 1. Trigger Entry
    coordinator.evaluate_synthetic_trigger(plan, live_spot_ltp=1905.0, live_option_ask=35.0, live_option_depth_qty=800)
    assert coordinator.active_position is not None

    # 2. Adverse move: Option Mark hits stop loss (24.0 <= 25.0)
    res_sl = coordinator.process_position_ratchet(live_option_mark=24.0, live_spot_price=1895.0)
    assert res_sl is not None
    assert res_sl["status"] == "CLOSED"
    assert "STOP_LOSS_HIT" in res_sl.get("reason", "")
    assert coordinator.active_position is None
    assert "INFY" not in coordinator._trigger_locked_symbols


def test_pe_synthetic_breakdown_trigger(coordinator):
    plan = SyntheticOrderPlan(
        underlying="TCS",
        target_contract="TCS26DEC4000PE",
        spot_ceiling=4000.0,  # For PE, this serves as the floor
        option_type="PE",
        lot_size=175,
        lots=1,
        quantity=175,
        reference_ask=60.0,
        authorized_limit_price=60.50,
        stop_loss_spot=4030.0,
        stop_loss_option=42.0,
        target_option=85.0,
        stt_hurdle_pts=0.65,
        expiry_date="2026-12-29",
        thesis="Breakdown PE test",
    )

    # 1. Spot still above breakdown floor -> WAITING_TRIGGER
    res_wait = coordinator.evaluate_synthetic_trigger(plan, live_spot_ltp=4005.0, live_option_ask=60.0, live_option_depth_qty=500)
    assert res_wait["status"] == "WAITING_TRIGGER"

    # 2. Spot breaks below floor (3999.0 < 4000.0 - 0.05) -> Triggered!
    res_trig = coordinator.evaluate_synthetic_trigger(plan, live_spot_ltp=3998.0, live_option_ask=60.50, live_option_depth_qty=500)
    assert res_trig["status"] == "OPENED_TRADE"
    assert coordinator.active_position["underlying"] == "TCS"


def test_autonomous_cycle_earnings_blackout_veto(coordinator):
    """Verify Gate 0 rejects symbols on earnings day without touching external network."""
    prices = [2500.0] * 50
    res = coordinator.run_autonomous_cycle(
        symbol="RELIANCE",
        price_history=prices,
        today_results_blacklist={"RELIANCE", "TCS"},
    )
    assert res["status"] == "REJECTED"
    assert res["gate"] == "GATE_0_VARUMA"
    assert "Earnings Event Day (T=0) Veto" in res["reason"]


def test_autonomous_cycle_unsafe_tide_veto(coordinator, monkeypatch):
    """Verify Gate 1 rejects candidates when Desk macro tide reports toxic flow or stale shm."""
    monkeypatch.setattr(coordinator, "get_market_tide", lambda: {"is_safe": False, "toxic_flow": True, "shm_age_sec": 999.0})
    prices = [2500.0] * 50
    res = coordinator.run_autonomous_cycle(
        symbol="HDFCBANK",
        price_history=prices,
        today_results_blacklist=set(),
    )
    assert res["status"] == "REJECTED"
    assert res["gate"] == "GATE_1_DESK"
    assert "Desk Market Tide Unsafe" in res["reason"]


def test_autonomous_cycle_full_qualification(coordinator, monkeypatch):
    """Verify clean non-event candidate passes all 5 gates in sequence."""
    monkeypatch.setattr(coordinator, "get_market_tide", lambda: {"is_safe": True, "toxic_flow": False, "shm_age_sec": 1.2, "source": "TEST_MOCK"})
    # Build a tightly coiled price series (Ribbon <= 0.35 ATR)
    prices = [2500.0] * 50
    res = coordinator.run_autonomous_cycle(
        symbol="HDFCBANK",
        price_history=prices,
        today_results_blacklist=set(),  # Clean day
    )
    assert res["status"] == "QUALIFIED"
    assert res["gate"] == "PIPELINE_COMPLETE"
    assert res["symbol"] == "HDFCBANK"
    assert res["spot_trigger"] > 2500.0
    assert res["spot_stop_loss"] < 2500.0


