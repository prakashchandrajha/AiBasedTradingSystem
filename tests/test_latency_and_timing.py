#!/usr/bin/env python3
"""Tests for zero-RTT trigger execution, parallel briefing prefetch, two-stage reclaim triggers, and stagnation/breakeven timing."""
from __future__ import annotations

import dataclasses
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List
from zoneinfo import ZoneInfo

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXECUTION_DIR = PROJECT_ROOT / "execution"
for _p in (str(PROJECT_ROOT), str(EXECUTION_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import execution.trade.armed_triggers as armed_triggers
import execution.trade.guardian as guardian
from execution.core.trading_policy import get_trading_policy
from tests.test_ai_trader_system import _FakeFeed, _authorize, _make_test_cockpit, _patch_runtime_paths

IST = ZoneInfo("Asia/Kolkata")


def test_reclaim_trigger_blocks_falling_knife_and_fires_on_bounce(tmp_path: Path) -> None:
    tpath = tmp_path / "triggers.json"
    bad = armed_triggers.arm_trigger(
        symbol="NIFTY",
        direction="CE",
        spot_condition="GTE",
        spot_trigger=25390.0,
        reclaim_from_spot=25400.0,  # invalid for GTE: must be strictly below spot_trigger
        contract="NIFTY26DEC25400CE",
        trigger_path=tpath,
    )
    assert bad["status"] == "REJECTED"
    assert "INVALID_RECLAIM_LEVEL" in bad["reason"]

    ok = armed_triggers.arm_trigger(
        symbol="NIFTY",
        direction="CE",
        spot_condition="GTE",
        spot_trigger=25390.0,
        reclaim_from_spot=25375.0,
        confirm_polls=2,
        contract="NIFTY26DEC25400CE",
        stop_loss_option=95.0,
        spot_stop_loss=25350.0,
        target_option=150.0,
        trigger_path=tpath,
        now_ts=1000.0,
    )
    assert ok["status"] == "ARMED"
    assert ok["trigger"]["status_reason"] == "WAITING_RECLAIM_TOUCH"

    fired: List[Dict[str, Any]] = []
    q = {"NIFTY26DEC25400CE": {"bid": 119.5, "ask": 120.0, "ltp": 119.8}}

    def _exec(**kw: Any) -> Dict[str, Any]:
        fired.append(kw)
        return {"status": "OPENED_TRADE", "trade_id": 101}

    # 1. Spot above trigger BEFORE touching reclaim support -> MUST NOT fire early!
    e1 = armed_triggers.evaluate_triggers_against_quotes({"NIFTY": 25405.0}, q, _exec, now_ts=1004.0, trigger_path=tpath)
    assert fired == [] and e1 == []

    # 2. Spot dumps through support (falling knife) -> arms reclaim, still MUST NOT buy!
    e2 = armed_triggers.evaluate_triggers_against_quotes({"NIFTY": 25372.0}, q, _exec, now_ts=1008.0, trigger_path=tpath)
    assert any(x["event"] == "RECLAIM_ARMED" for x in e2)
    e3 = armed_triggers.evaluate_triggers_against_quotes({"NIFTY": 25340.0}, q, _exec, now_ts=1012.0, trigger_path=tpath)
    assert fired == [] and e3 == []

    # 3. Buyers absorb & reclaim 25390 across 2 confirmation polls -> fires right on bounce!
    e4 = armed_triggers.evaluate_triggers_against_quotes({"NIFTY": 25391.0}, q, _exec, now_ts=1016.0, trigger_path=tpath)
    assert any(x["event"] == "WAITING_BARRIER_CONFIRM" for x in e4)
    assert fired == []

    e5 = armed_triggers.evaluate_triggers_against_quotes({"NIFTY": 25393.0}, q, _exec, now_ts=1020.0, trigger_path=tpath)
    assert len(fired) == 1
    assert any(x["event"] == "EXECUTED" for x in e5)


def test_guardian_trigger_reuses_prefetched_quotes_and_spot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    tpath = tmp_path / "triggers.json"
    market_dt = datetime(2026, 12, 23, 10, 30, tzinfo=IST)
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt)
    cockpit._mc_engine = None

    counts = {"quotes": 0, "spots": 0}
    orig_q = cockpit.feed.fetch_contract_quotes
    orig_s = cockpit.feed.fetch_spot_ltps

    def _cnt_q(syms: List[str]) -> Dict[str, Dict[str, Any]]:
        counts["quotes"] += 1
        return orig_q(syms)

    def _cnt_s(syms: List[str]) -> Dict[str, float]:
        counts["spots"] += 1
        return orig_s(syms)

    monkeypatch.setattr(cockpit.feed, "fetch_contract_quotes", _cnt_q)
    monkeypatch.setattr(cockpit.feed, "fetch_spot_ltps", _cnt_s)

    cockpit.feed.spot_ltps["NIFTY"] = 24520.0
    armed_triggers.arm_trigger(
        symbol="NIFTY",
        direction="CE",
        spot_condition="GTE",
        spot_trigger=24510.0,
        confirm_polls=1,
        contract="NIFTY26DEC24500CE",
        lots=1,
        stop_loss_option=90.0,
        spot_stop_loss=24470.0,
        target_option=145.0,
        thesis="Breakout above VWAP with aligned sector flow and invalidation below 24470.",
        trigger_path=tpath,
        now_ts=market_dt.timestamp(),
    )

    res = guardian.run_guardian_cycle(cockpit, now_ist=market_dt, trigger_path=tpath)
    assert any(ev.get("event") == "EXECUTED" for ev in res["trigger_events"])
    assert counts["quotes"] == 1
    assert counts["spots"] == 1


def test_build_briefing_prefetches_snapshots_in_parallel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 12, 23, 10, 30, tzinfo=IST)
    syms = ["RELIANCE", "INFY", "TCS", "HDFCBANK", "ICICIBANK", "SBIN"]

    class _SlowParallelFeed(_FakeFeed):
        def __init__(self) -> None:
            super().__init__(universe=syms)
            self._threads: set[str] = set()
            self._lock = threading.Lock()
            for s in syms:
                self.spot_ltps[s] = 1500.0

        def fetch_spot_and_option_chain(self, symbol: str, num_strikes: int = 6):
            with self._lock:
                self._threads.add(threading.current_thread().name)
            time.sleep(0.10)
            return super().fetch_spot_and_option_chain(symbol, num_strikes=num_strikes)

    feed = _SlowParallelFeed()
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt, feed=feed)
    cockpit._mc_engine = None
    # Force fallback spot quotes cleanly for extra symbols in fake breadth
    t0 = time.monotonic()
    brief = cockpit.build_briefing(top_n=6, force_refresh=True, include_indices=False)
    elapsed = time.monotonic() - t0

    assert brief["status"] == "OK"
    assert len(feed._threads) >= 2  # actually dispatched concurrently
    # 6 x 0.10s sequential would be >= 0.60s alone; 4-worker parallel cuts RTT roughly in half
    assert elapsed < 0.48, f"Expected parallel Stage-2 prefetch <0.48s, took {elapsed:.3f}s"


def test_guardian_breakeven_unlocks_on_calm_atr_and_emits_stagnation_warning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    tpath = tmp_path / "triggers.json"
    guardian._STAGNATION_ALERTED.clear()
    market_dt = datetime(2026, 12, 23, 10, 0, tzinfo=IST)

    pol = dataclasses.replace(
        get_trading_policy(),
        demat_budget_inr=25000.0,
        max_position_deployment_inr=25000.0,
        max_single_trade_risk_inr=3000.0,
        guardian_auto_trail_enabled=True,
        guardian_auto_trail_breakeven=True,
        guardian_profit_lock_tiers=((0.15, 0.04), (0.25, 0.12)),
        max_stagnation_minutes=45.0,
    )
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt, policy=pol)
    cockpit._mc_engine = None
    cockpit.feed.spot_ltps["NIFTY"] = 25400.0
    # Very calm ~6pt 5m bars (~10pt 15m ATR -> ~5-6pt option cushion on Rs 200 option = +3%)
    cockpit.feed.fetch_spot_atr_15m = lambda _s, days=5: (25400.0, 10.0)  # type: ignore[method-assign]
    cockpit.feed.contract_quotes["NIFTY26DEC25400CE"] = {
        "bid": 199.5, "ask": 200.0, "ltp": 200.0, "mark": 199.5,
    }

    ent = _authorize(
        cockpit, "NIFTY", "CE", "NIFTY26DEC25400CE",
        lots=1, stop_loss_option=175.0, spot_stop_loss=25360.0, target_option=250.0, now_ist=market_dt,
    )
    assert ent["status"] == "OPENED_TRADE", ent
    tid = int(ent["trade_id"])

    # 1. Early +8% wiggle (216 vs 200) must NOT move initial SL prematurely (< 15% tier gate protects runners from chop)
    cockpit.feed.contract_quotes["NIFTY26DEC25400CE"].update({"bid": 216.0, "ask": 216.5, "ltp": 216.0, "mark": 216.0})
    r0 = guardian.run_guardian_cycle(cockpit, now_ist=market_dt + timedelta(minutes=5), trigger_path=tpath)
    assert r0["trailed_stops"] == []
    assert float(cockpit.ledger.get_open_trades()[0]["stop_loss"]) == 175.0

    # 2. +16% push (232 vs 200) clears both +15% tier AND ATR cushion; graduated trail walks 175->203.5 > entry 200 immediately!
    cockpit.feed.contract_quotes["NIFTY26DEC25400CE"].update({"bid": 232.0, "ask": 232.5, "ltp": 232.0, "mark": 232.0})
    r1 = guardian.run_guardian_cycle(cockpit, now_ist=market_dt + timedelta(minutes=10), trigger_path=tpath)
    assert r1["trailed_stops"], "Expected +16% gain with calm ATR cushion to unlock breakeven"
    new_sl = float(cockpit.ledger.get_open_trades()[0]["stop_loss"])
    assert new_sl > 200.0

    # Simulate stagnant second trade open 46m with peak gain +4% (<15%) -> one-time STAGNATION_WARNING alert
    cockpit.ledger.close_trade(tid, 216.0, "Done")
    cockpit.feed.contract_quotes["NIFTY26DEC25400CE"].update({"bid": 208.0, "ask": 208.5, "ltp": 208.0, "mark": 208.0})
    tid2 = cockpit.ledger.open_trade(
        "NIFTY", "NIFTY26DEC25400CE", "CE", 200.0, 175.0, 250.0,
        lots=1, lot_size=65, entry_ts=market_dt.isoformat(),
    )
    from execution.cockpit.trader_cockpit import check_alerts

    guardian.run_guardian_cycle(cockpit, now_ist=market_dt + timedelta(minutes=46), trigger_path=tpath)
    alerts = check_alerts(mark_read=True).get("alerts") or []
    stag_alerts = [
        a for a in alerts
        if a.get("code") == "STAGNATION_WARNING" and (a.get("details") or {}).get("trade_id") == tid2
    ]
    assert len(stag_alerts) == 1

    # Next cycle does not spam duplicate STAGNATION_WARNING
    guardian.run_guardian_cycle(cockpit, now_ist=market_dt + timedelta(minutes=47), trigger_path=tpath)
    alerts2 = [a for a in (check_alerts(mark_read=True).get("alerts") or []) if a.get("unread")]
    assert not any(a.get("code") == "STAGNATION_WARNING" for a in alerts2)


def test_authorize_entry_preserves_zero_drift_ev_and_cached_walls(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import json

    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 12, 23, 10, 30, tzinfo=IST)
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt)
    cockpit.feed.spot_ltps["NIFTY"] = 24500.0
    cockpit.feed.contract_quotes["NIFTY26DEC24500CE"] = {
        "bid": 109.5, "ask": 110.5, "ltp": 110.0, "mark": 110.0,
    }

    (tmp_path / "cockpit_briefing.json").write_text(
        json.dumps({
            "six_generals": {"weighted_avg_chg_pct": 0.45, "delta_15m_pct": 0.18},
            "market_breadth": {"ad_ratio": 1.6},
            "telemetry_macro": {"dhan_fut_depth_imb": 0.25, "dhan_ofi_status": "OK"},
            "all_finalists": [{
                "symbol": "NIFTY",
                "vwap": 24440.0,
                "sensibull": {"call_wall": 24700.0, "put_wall": 24350.0},
                "technicals": {"spot_l1_imb": 0.25},
            }],
        }),
        encoding="utf-8",
    )

    calls: List[Dict[str, Any]] = []

    class _DualSim:
        class cfg:
            eod_bar = 72

        def simulate(self, **kwargs: Any) -> Dict[str, Any]:
            calls.append(kwargs)
            drift = float(kwargs.get("alpha_drift") or 0.0)
            return {
                "expected_value_inr": 210.0 if drift > 0.0 else -65.0,
                "p_win_target": 0.58 if drift > 0.0 else 0.46,
                "p_loss_hard_stop": 0.30,
                "p_intrabar_wick_stop": 0.06,
                "cvar5_inr": -1100.0,
                "profit_factor": 1.4,
                "gpu_execution_ms": 2.0,
            }

    sim = _DualSim()
    cockpit._mc_engine = sim
    cockpit._mc_engines = {75: sim, 78: sim}

    res = _authorize(
        cockpit,
        "NIFTY",
        "CE",
        "NIFTY26DEC24500CE",
        lots=1,
        stop_loss_option=90.0,
        spot_stop_loss=24450.0,
        target_option=150.0,
        now_ist=market_dt,
    )
    assert res["status"] == "OPENED_TRADE", res
    assert len(calls) == 2
    assert calls[0]["vwap"] == 24440.0
    assert calls[0]["alpha_drift"] == 0.0
    assert calls[1]["alpha_drift"] > 0.002
    assert calls[0]["call_wall"] == 24700.0
    assert calls[0]["put_wall"] == 24350.0
    assert calls[0]["call_oi_density"] == 1.0
    assert calls[0]["put_oi_density"] == 1.0
    assert res["monte_carlo"]["ev_0drift_inr"] == -65.0
    assert res["monte_carlo"]["expected_value_inr"] == 210.0

    row = cockpit.ledger.get_open_trades()[0]
    ctx = json.loads(row["entry_context_json"])
    assert ctx["vwap"] == 24440.0
    assert ctx["mc_ev_0drift_inr"] == -65.0
    assert ctx["mc_ev_inr"] == 210.0


def test_armed_exit_validation_target_and_spot_barrier_execution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import json
    import mcp_server
    import execution.trade.armed_exits as armed_exits

    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 12, 23, 10, 15, tzinfo=IST)
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt)
    epath = tmp_path / "armed_exits.json"
    monkeypatch.setattr(armed_exits, "DEFAULT_EXITS_PATH", epath)

    # Validation checks before any open position exists
    assert "OPEN_TRADE_NOT_FOUND" in armed_exits.arm_exit(999, target_option=150.0, exit_path=epath, ledger=cockpit.ledger)["reason"]

    tid1 = cockpit.ledger.open_trade(
        "NIFTY", "NIFTY26DEC25450PE", "PE", 140.0, 108.0, 175.0,
        lots=1, lot_size=65, entry_ts=market_dt.isoformat(),
    )
    assert "INVALID_EXIT_CONDITION" in armed_exits.arm_exit(tid1, exit_path=epath, ledger=cockpit.ledger)["reason"]
    assert "INVALID_EXIT_TARGET" in armed_exits.arm_exit(tid1, target_option=139.0, exit_path=epath, ledger=cockpit.ledger)["reason"]
    assert "INVALID_GIVEBACK_PCT" in armed_exits.arm_exit(tid1, activate_profit_inr=900.0, giveback_pct=0.95, exit_path=epath, ledger=cockpit.ledger)["reason"]
    assert "PARTIAL_REQUIRES_MULTI_LOT" in armed_exits.arm_exit(tid1, action="PARTIAL_BOOK", target_option=160.0, exit_path=epath, ledger=cockpit.ledger)["reason"]
    assert "INVALID_TRAIL_SL" in armed_exits.arm_exit(tid1, action="TRAIL_SL", spot_condition="GTE", spot_target=25400.0, new_sl=105.0, exit_path=epath, ledger=cockpit.ledger)["reason"]

    # Arm BOTH a target rule (BOOK_PROFIT @ 156.0) AND a secondary VWAP abort rule on tid1
    r_tgt = armed_exits.arm_exit(
        tid1, action="BOOK_PROFIT", target_option=156.0, exit_path=epath, ledger=cockpit.ledger, reason="Grab +1k spike"
    )
    assert r_tgt["status"] == "ARMED_EXIT"
    r_abort = armed_exits.arm_exit(
        tid1, action="EXIT", spot_condition="GTE", spot_target=25445.0, confirm_polls=2, exit_path=epath, ledger=cockpit.ledger
    )
    assert r_abort["status"] == "ARMED_EXIT"

    # Below target -> still open
    cockpit.feed.spot_ltps["NIFTY"] = 25390.0
    cockpit.feed.contract_quotes["NIFTY26DEC25450PE"] = {"bid": 150.0, "ask": 150.5, "ltp": 150.2}
    s1 = guardian.run_guardian_cycle(cockpit, now_ist=market_dt + timedelta(seconds=4), exit_path=epath)
    assert len(cockpit.ledger.get_open_trades()) == 1
    assert s1["active_exits_checked"] == 2

    # Spike to 156.20 -> Guardian books profit inside 1 poll & supersedes remaining abort rule on tid1
    cockpit.feed.contract_quotes["NIFTY26DEC25450PE"] = {"bid": 156.20, "ask": 156.60, "ltp": 156.40}
    s2 = guardian.run_guardian_cycle(cockpit, now_ist=market_dt + timedelta(seconds=8), exit_path=epath)
    assert len(cockpit.ledger.get_open_trades()) == 0
    assert s2["exit_rule_events"][0]["event"] == "EXIT_RULE_EXECUTED"
    assert s2["exit_rule_events"][0]["rule_code"] == "EXIT_RULE_TARGET_OPTION_HIT"
    assert armed_exits.list_exits(active_only=True, exit_path=epath) == []
    all_rules = armed_exits.list_exits(active_only=False, exit_path=epath)
    abort_row = next(r for r in all_rules if r["exit_id"] == r_abort["exit_rule"]["exit_id"])
    assert abort_row["status_reason"] == "SUPERSEDED_BY_CLOSE"

    # Now test 2-poll spot abort + MCP wrapper integration
    tid2 = cockpit.ledger.open_trade(
        "NIFTY", "NIFTY26DEC25450PE", "PE", 140.0, 108.0, 175.0,
        lots=1, lot_size=65, entry_ts=market_dt.isoformat(),
    )
    monkeypatch.setattr(mcp_server, "_active_cockpit", lambda: cockpit)
    mcp_res = json.loads(
        mcp_server.arm_exit(
            trade_id=tid2, action="EXIT", spot_condition="GTE", spot_target=25445.0, confirm_polls=2, reason="VWAP break abort"
        )
    )
    assert mcp_res["status"] == "ARMED_EXIT"
    assert len(json.loads(mcp_server.list_exits(active_only=True))) == 1
    assert len(cockpit.get_portfolio_status()["armed_exits"]) == 1
    import execution.cockpit.session_context as session_context
    sc = session_context.collect_state_card(cockpit=cockpit, now_ist=market_dt)
    assert len(sc["armed_exits"]) == 1
    assert "arm_exit" in sc["allowed_actions"]

    # Poll 1 across barrier -> WAITING_EXIT_CONFIRM (does not exit on 1-tick wick)
    cockpit.feed.spot_ltps["NIFTY"] = 25446.0
    cockpit.feed.contract_quotes["NIFTY26DEC25450PE"] = {"bid": 135.0, "ask": 135.4, "ltp": 135.2}
    guardian.run_guardian_cycle(cockpit, now_ist=market_dt + timedelta(seconds=12), exit_path=epath)
    assert len(cockpit.ledger.get_open_trades()) == 1

    # Poll 2 sustained -> executes EXIT cleanly
    cockpit.feed.spot_ltps["NIFTY"] = 25447.0
    s3 = guardian.run_guardian_cycle(cockpit, now_ist=market_dt + timedelta(seconds=16), exit_path=epath)
    assert len(cockpit.ledger.get_open_trades()) == 0
    assert s3["exit_rule_events"][-1]["rule_code"] == "EXIT_RULE_SPOT_BARRIER_HIT"

    # Also verify cancel_exit cleanly on an open position
    tid3 = cockpit.ledger.open_trade(
        "NIFTY", "NIFTY26DEC25450CE", "CE", 140.0, 108.0, 175.0,
        lots=1, lot_size=65, entry_ts=market_dt.isoformat(),
    )
    json.loads(mcp_server.arm_exit(trade_id=tid3, target_option=160.0))
    c_res = json.loads(mcp_server.cancel_exit(trade_id=tid3))
    assert c_res["status"] == "CANCELLED"
    assert c_res["count"] == 1


def test_armed_exit_giveback_lock_scale_invariant_and_inflection_alerts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import execution.trade.armed_exits as armed_exits
    from execution.cockpit.trader_cockpit import check_alerts

    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 12, 23, 10, 30, tzinfo=IST)
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt)
    epath = tmp_path / "armed_exits.json"
    monkeypatch.setattr(armed_exits, "DEFAULT_EXITS_PATH", epath)

    # 2 lots (130 qty) @ 140.0
    tid = cockpit.ledger.open_trade(
        "NIFTY", "NIFTY26DEC25450CE", "CE", 140.0, 108.0, 195.0,
        lots=2, lot_size=65, entry_ts=market_dt.isoformat(),
    )
    cockpit.feed.spot_ltps["NIFTY"] = 25420.0
    cockpit.feed.contract_quotes["NIFTY26DEC25450CE"] = {"bid": 140.0, "ask": 140.5, "ltp": 140.2}

    # Giveback activates ONLY after +900 profit; once armed allows max 40% giveback from peak
    r_gb = armed_exits.arm_exit(
        tid,
        action="BOOK_PROFIT",
        activate_profit_inr=900.0,
        giveback_pct=0.40,
        floor_profit_inr=450.0,
        exit_path=epath,
        ledger=cockpit.ledger,
    )
    assert r_gb["status"] == "ARMED_EXIT"

    # Normal early dip (-4% -> 134) and small push (+5% -> 145 = +650 < 900) stay DORMANT
    for px in (134.0, 145.0):
        cockpit.feed.contract_quotes["NIFTY26DEC25450CE"] = {"bid": px, "ask": px + 0.4, "ltp": px + 0.2}
        guardian.run_guardian_cycle(cockpit, now_ist=market_dt + timedelta(seconds=4), exit_path=epath)
        assert len(cockpit.ledger.get_open_trades()) == 1
    assert armed_exits.list_exits(active_only=True, exit_path=epath)[0]["_giveback_armed"] is False

    # Push to 152.0 (+12 pts/share = +1,560 >= 900) -> arms giveback + emits PROFIT_MILESTONE_REACHED (+750 & +1500)
    cockpit.feed.contract_quotes["NIFTY26DEC25450CE"] = {"bid": 152.0, "ask": 152.5, "ltp": 152.2}
    s_arm = guardian.run_guardian_cycle(cockpit, now_ist=market_dt + timedelta(seconds=8), exit_path=epath)
    assert armed_exits.list_exits(active_only=True, exit_path=epath)[0]["_giveback_armed"] is True
    assert any(e["event"] == "EXIT_GIVEBACK_ARMED" for e in s_arm["exit_rule_events"])
    alerts_ms = check_alerts(mark_read=True).get("alerts") or []
    assert any(a.get("code") == "PROFIT_MILESTONE_REACHED" for a in alerts_ms)

    # Partial book 1 lot -> qty halves 130->65 while mark stays 152.0 (+12 pts); MUST NOT falsely fire on qty change!
    p_res = cockpit.manage_position(tid, "PARTIAL_BOOK", exit_lots=1, reason="Book half into resistance")
    assert p_res["status"] == "PARTIAL_BOOKED"
    guardian.run_guardian_cycle(cockpit, now_ist=market_dt + timedelta(seconds=12), exit_path=epath)
    assert len(cockpit.ledger.get_open_trades()) == 1

    # Now runner pulls back >=40% of +12 pts peak -> 146.50 (+6.50 <= 12*0.60=7.20) -> locks green BOOK_PROFIT + warns!
    cockpit.feed.contract_quotes["NIFTY26DEC25450CE"] = {"bid": 146.5, "ask": 147.0, "ltp": 146.8}
    s_lock = guardian.run_guardian_cycle(cockpit, now_ist=market_dt + timedelta(seconds=16), exit_path=epath)
    assert len(cockpit.ledger.get_open_trades()) == 0
    assert s_lock["exit_rule_events"][-1]["rule_code"] == "EXIT_RULE_GIVEBACK_LOCK"
    alerts_gb = check_alerts(mark_read=True).get("alerts") or []
    assert any(a.get("code") == "PROFIT_GIVEBACK_WARN" for a in alerts_gb)


def test_arm_trigger_auto_arms_exit_plan_on_fill_and_books_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import execution.trade.armed_exits as armed_exits
    from execution.cockpit.trader_cockpit import check_alerts

    _patch_runtime_paths(monkeypatch, tmp_path)
    tpath = tmp_path / "triggers.json"
    epath = tmp_path / "exits.json"
    monkeypatch.setattr(armed_exits, "DEFAULT_EXITS_PATH", epath)
    monkeypatch.setattr(armed_triggers, "DEFAULT_TRIGGERS_PATH", tpath)

    real_policy = get_trading_policy()
    assert len(real_policy.guardian_profit_lock_tiers) == 7
    assert real_policy.guardian_profit_lock_tiers[-1] == (1.0, 0.8)

    market_dt = datetime(2026, 12, 23, 9, 46, tzinfo=IST)
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt)
    cockpit._mc_engine = None

    # Invalid exit_plan fails closed at arm_trigger() time
    bad = armed_triggers.arm_trigger(
        symbol="NIFTY",
        direction="PE",
        spot_condition="LTE",
        spot_trigger=25395.0,
        contract="NIFTY26DEC25450PE",
        arm_target_exit=True,  # missing target_option
        trigger_path=tpath,
    )
    assert bad["status"] == "REJECTED"
    assert "INVALID_EXIT_TARGET" in bad["reason"]

    ok = armed_triggers.arm_trigger(
        symbol="NIFTY",
        direction="PE",
        spot_condition="LTE",
        spot_trigger=25395.0,
        contract="NIFTY26DEC25450PE",
        lots=1,
        max_ask_price=142.0,
        stop_loss_option=108.0,
        spot_stop_loss=25448.0,
        target_option=190.0,
        arm_target_exit=True,
        exit_giveback_activate_inr=900.0,
        exit_giveback_pct=0.35,
        exit_giveback_floor_inr=450.0,
        thesis=(
            "SETUP: Put wall break; EVIDENCE: Generals BEARISH 2/8 below VWAP; "
            "INVALIDATION: spot >= 25448.0; TARGET: 190.0 (+50pt); RISK: 2080 INR; HOLD: <= 60m."
        ),
        trigger_path=tpath,
        now_ts=market_dt.timestamp(),
    )
    assert ok["status"] == "ARMED"
    assert ok["trigger"]["exit_plan"]["arm_target_exit"] is True

    # Cycle 1: spot crosses trigger -> opens trade AND auto-arms exit rule immediately
    cockpit.feed.spot_ltps["NIFTY"] = 25393.0
    cockpit.feed.contract_quotes["NIFTY26DEC25450PE"] = {"bid": 139.6, "ask": 140.0, "ltp": 139.8}
    s1 = guardian.run_guardian_cycle(cockpit, now_ist=market_dt, trigger_path=tpath, exit_path=epath)
    assert len(cockpit.ledger.get_open_trades()) == 1
    assert s1["trigger_events"][0]["event"] == "EXECUTED"
    assert s1["trigger_events"][0]["armed_exit"]["status"] == "ARMED_EXIT"
    assert len(armed_exits.list_exits(active_only=True, exit_path=epath, now_ts=market_dt.timestamp())) == 1
    alerts_auto = check_alerts(mark_read=True).get("alerts") or []
    assert any(a.get("code") == "AUTO_EXIT_ARMED_ON_FILL" for a in alerts_auto)

    # Cycle 2: early normal dip to 134 stays open (anti-fear: does not choke opening noise)
    cockpit.feed.spot_ltps["NIFTY"] = 25402.0
    cockpit.feed.contract_quotes["NIFTY26DEC25450PE"] = {"bid": 134.0, "ask": 134.4, "ltp": 134.2}
    guardian.run_guardian_cycle(cockpit, now_ist=market_dt + timedelta(seconds=20), trigger_path=tpath, exit_path=epath)
    assert len(cockpit.ledger.get_open_trades()) == 1

    # Cycle 3: move reaches 190.2 -> Guardian automatically books full profit at target inside 4s cycle
    cockpit.feed.spot_ltps["NIFTY"] = 25310.0
    cockpit.feed.contract_quotes["NIFTY26DEC25450PE"] = {"bid": 190.2, "ask": 190.8, "ltp": 190.5}
    s3 = guardian.run_guardian_cycle(cockpit, now_ist=market_dt + timedelta(minutes=12), trigger_path=tpath, exit_path=epath)
    assert len(cockpit.ledger.get_open_trades()) == 0
    assert s3["exit_rule_events"][-1]["event"] == "EXIT_RULE_EXECUTED"
    assert s3["exit_rule_events"][-1]["rule_code"] == "EXIT_RULE_TARGET_OPTION_HIT"
    closed_row = cockpit.ledger.get_all_trades()[0]
    assert float(closed_row["net_pnl"]) > 3100.0
