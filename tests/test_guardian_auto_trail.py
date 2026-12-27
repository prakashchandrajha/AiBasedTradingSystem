#!/usr/bin/env python3
"""Tests for Guardian async briefing, quote fallback, and protective auto-trailing."""
from __future__ import annotations

import dataclasses
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXECUTION_DIR = PROJECT_ROOT / "execution"
for _p in (str(PROJECT_ROOT), str(EXECUTION_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import execution.trade.guardian as guardian
from execution.core.trading_policy import get_trading_policy
from tests.test_ai_trader_system import _authorize, _make_test_cockpit, _patch_runtime_paths

IST = ZoneInfo("Asia/Kolkata")


def test_guardian_auto_trail_locks_trade20_peak_and_profits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reproduces Trade #20 economics: early wiggle is untouched; +21%..+39% locks profit cleanly."""
    _patch_runtime_paths(monkeypatch, tmp_path)
    tpath = tmp_path / "armed_triggers.json"
    market_dt = datetime(2026, 12, 23, 12, 28, tzinfo=IST)

    pol = dataclasses.replace(
        get_trading_policy(),
        demat_budget_inr=25000.0,
        max_position_deployment_inr=25000.0,
        max_single_trade_risk_inr=4500.0,
        daily_loss_limit_inr=6000.0,
        guardian_auto_trail_enabled=True,
        guardian_auto_trail_breakeven=True,
        guardian_auto_trail_friction_bps=35.0,
        guardian_auto_trail_chandelier=True,
        guardian_profit_lock_tiers=((0.15, 0.04), (0.22, 0.10), (0.30, 0.18), (0.40, 0.28)),
    )
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt, policy=pol)
    cockpit._mc_engine = None
    cockpit.feed.spot_ltps["NIFTY"] = 25390.0
    # Provide realistic ~18pt 5m bars (~28pt 15m ATR on NIFTY 25400, matching Dec 23 session)
    bars_5m = [
        {"date": (market_dt - timedelta(minutes=5 * (20 - i))).isoformat(), "open": 25385.0, "high": 25395.0, "low": 25377.0, "close": 25390.0, "volume": 10000}
        for i in range(20)
    ]
    cockpit.feed.fetch_historical_5m_bars = lambda *_a, **_k: bars_5m  # type: ignore[assignment]

    # Inject realistic NIFTY26DEC25450CE quote near ₹137.85
    cockpit.feed.contract_quotes["NIFTY26DEC25450CE"] = {
        "bid": 137.50,
        "ask": 137.85,
        "ltp": 137.70,
        "mark": 137.70,
    }
    ent = _authorize(
        cockpit,
        "NIFTY",
        "CE",
        "NIFTY26DEC25450CE",
        lots=2,
        stop_loss_option=109.50,
        spot_stop_loss=25330.0,
        now_ist=market_dt,
    )
    assert ent["status"] == "OPENED_TRADE", ent
    tid = int(ent["trade_id"])

    # 1. Early minor wiggle (+8% = 148.90) must NOT move initial SL prematurely
    cockpit.feed.contract_quotes["NIFTY26DEC25450CE"].update({"bid": 148.70, "ask": 149.10, "mark": 148.90, "ltp": 148.90})
    r1 = guardian.run_guardian_cycle(cockpit, now_ist=market_dt + timedelta(minutes=2), trigger_path=tpath)
    assert r1["trailed_stops"] == []
    assert float(cockpit.ledger.get_open_trades()[0]["stop_loss"]) == 109.50

    # 2. Climbs to +22% (168.50) then +39.7% Peak (192.60) over consecutive Guardian polls
    last_marks: Dict[int, tuple[float, Optional[float]]] = {}
    for step, px in enumerate((168.50, 178.00, 186.00, 192.60, 192.60, 192.60), start=1):
        cockpit.feed.contract_quotes["NIFTY26DEC25450CE"].update(
            {"bid": px - 0.15, "ask": px + 0.15, "mark": px, "ltp": px}
        )
        guardian.run_guardian_cycle(
            cockpit,
            now_ist=market_dt + timedelta(minutes=10 + step),
            trigger_path=tpath,
            last_known_marks=last_marks,
        )

    open_now = cockpit.ledger.get_open_trades()
    assert len(open_now) == 1
    trailed_sl = float(open_now[0]["stop_loss"])
    assert trailed_sl >= 162.65, f"Expected profit lock >= 162.65 at peak 192.60, got {trailed_sl}"

    # 3. Afternoon fade back down: Guardian exits at trailed SL (locking profit!)
    cockpit.feed.contract_quotes["NIFTY26DEC25450CE"].update(
        {"bid": trailed_sl - 0.25, "ask": trailed_sl + 0.05, "mark": trailed_sl - 0.10, "ltp": trailed_sl - 0.10}
    )
    r_exit = guardian.run_guardian_cycle(
        cockpit,
        now_ist=market_dt + timedelta(hours=2, minutes=10),
        trigger_path=tpath,
        last_known_marks=last_marks,
    )
    assert any(e["rule"] == "HARD_OPTION_SL" for e in r_exit["exits"])
    assert cockpit.ledger.get_open_trades() == []

    closed_row = next(t for t in cockpit.ledger.get_all_trades() if int(t["trade_id"]) == tid)
    assert float(closed_row["net_pnl"]) > 2500.0, f"Expected locked net profit > 2500, got {closed_row['net_pnl']}"


def test_guardian_missing_quote_uses_last_known_mark_at_eod(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When live quotes drop at 15:25 EOD, Guardian uses last known mark instead of entry_price."""
    _patch_runtime_paths(monkeypatch, tmp_path)
    tpath = tmp_path / "armed_triggers.json"
    market_dt = datetime(2026, 12, 23, 14, 15, tzinfo=IST)

    pol = dataclasses.replace(
        get_trading_policy(),
        demat_budget_inr=25000.0,
        max_position_deployment_inr=25000.0,
        max_single_trade_risk_inr=2500.0,
        guardian_auto_trail_enabled=False,
    )
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt, policy=pol)
    cockpit._mc_engine = None
    cockpit.feed.spot_ltps["NIFTY"] = 25390.0
    cockpit.feed.contract_quotes["NIFTY26DEC25450CE"] = {"bid": 139.8, "ask": 140.0, "ltp": 140.0, "mark": 140.0}

    ent = _authorize(
        cockpit, "NIFTY", "CE", "NIFTY26DEC25450CE", lots=1, stop_loss_option=110.0, now_ist=market_dt
    )
    assert ent["status"] == "OPENED_TRADE"
    tid = int(ent["trade_id"])

    last_marks: Dict[int, tuple[float, Optional[float]]] = {}
    cockpit.feed.contract_quotes["NIFTY26DEC25450CE"].update({"bid": 184.8, "ask": 185.2, "mark": 185.0, "ltp": 185.0})
    guardian.run_guardian_cycle(cockpit, now_ist=market_dt + timedelta(minutes=15), trigger_path=tpath, last_known_marks=last_marks)
    assert last_marks[tid][0] == 185.0

    # Drop live quote completely right at EOD 15:26 IST
    cockpit.feed.contract_quotes.pop("NIFTY26DEC25450CE", None)
    eod_dt = datetime(2026, 12, 23, 15, 26, tzinfo=IST)
    r_eod = guardian.run_guardian_cycle(cockpit, now_ist=eod_dt, trigger_path=tpath, last_known_marks=last_marks)
    assert any(e["rule"] == "HARD_EOD_SQUARE_OFF" for e in r_eod["exits"])
    closed_row = next(t for t in cockpit.ledger.get_all_trades() if int(t["trade_id"]) == tid)
    assert float(closed_row["exit_price"]) == 185.0


def test_guardian_async_briefing_never_blocks_loop_heartbeat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Periodic briefing rebuild runs on background worker thread so Guardian heartbeat stays < 1s."""
    _patch_runtime_paths(monkeypatch, tmp_path)
    cockpit = _make_test_cockpit(tmp_path, now_dt=datetime(2026, 12, 23, 11, 0, tzinfo=IST))
    cockpit._mc_engine = None

    started = threading.Event()
    release = threading.Event()
    worker_threads: List[str] = []

    def _slow_briefing(*_a: Any, **_k: Any) -> Dict[str, Any]:
        worker_threads.append(threading.current_thread().name)
        started.set()
        release.wait(timeout=2.0)
        return {"status": "OK"}

    monkeypatch.setattr(cockpit, "build_briefing", _slow_briefing)
    monkeypatch.setattr(guardian, "get_cockpit", lambda: cockpit)
    monkeypatch.setattr("execution.core.reconciler.reconcile_positions", lambda *_a, **_k: {"status": "CONSISTENT", "source": "TEST", "mismatches": []})

    cycles = 0
    cycle_times: List[float] = []
    orig_cycle = guardian.run_guardian_cycle

    def _counting_cycle(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        nonlocal cycles
        res = orig_cycle(*args, **kwargs)
        cycles += 1
        cycle_times.append(time.monotonic())
        if cycles >= 2:
            assert started.is_set(), "Background briefing should have started concurrently"
            assert not release.is_set()
            release.set()
            # Trigger graceful loop termination
            raise KeyboardInterrupt
        return res

    monkeypatch.setattr(guardian, "run_guardian_cycle", _counting_cycle)
    orig_sleep = time.sleep
    monkeypatch.setattr(guardian.time, "sleep", lambda _s: orig_sleep(0.05))

    t0 = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        guardian.run_guardian_loop(
            poll_seconds=1.0,
            briefing_interval_seconds=5.0,
            enable_screener_server=False,
            once=False,
        )
    assert started.wait(timeout=1.0), "Async briefing thread was not started"
    assert cycles >= 2
    assert any(name == "guardian-briefing-refresh" for name in worker_threads)
    # Two cycles + startup must complete far faster than blocking on a slow briefing
    assert (cycle_times[-1] - t0) < 0.5
