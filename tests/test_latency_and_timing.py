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
    cockpit._mc_engine_attempted = True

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
    cockpit._mc_engine_attempted = True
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
    cockpit._mc_engine_attempted = True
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

    # Default policy (heuristic_flow_drift_enabled=False): zero-drift MC only, cached walls preserved
    assert bool(getattr(cockpit.policy, "heuristic_flow_drift_enabled", False)) is False
    res0 = _authorize(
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
    assert res0["status"] == "OPENED_TRADE", res0
    assert len(calls) == 1
    assert calls[0]["vwap"] == 24440.0
    assert calls[0]["alpha_drift"] == 0.0
    assert calls[0]["call_wall"] == 24700.0
    assert calls[0]["put_wall"] == 24350.0
    assert calls[0]["call_oi_density"] == 1.0
    assert calls[0]["put_oi_density"] == 1.0
    assert res0["monte_carlo"]["ev_0drift_inr"] == -65.0
    assert res0["monte_carlo"]["expected_value_inr"] == -65.0
    assert res0["monte_carlo"]["alpha_drift_used"] == 0.0

    # Opt-in heuristic_flow_drift_enabled=True exercises dual-pass while preserving ev_0drift_inr
    cockpit.ledger.close_trade(int(res0["trade_id"]), 110.0, "Reset before dual-pass test")
    calls.clear()
    cockpit.policy = dataclasses.replace(cockpit.policy, heuristic_flow_drift_enabled=True)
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
    assert calls[0]["alpha_drift"] == 0.0
    assert calls[1]["alpha_drift"] > 0.002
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
    cockpit._mc_engine_attempted = True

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


def test_authorize_entry_atomic_exit_plan_validation_and_fill_arming(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import json
    import mcp_server
    import execution.trade.armed_exits as armed_exits
    from execution.cockpit.trader_cockpit import check_alerts

    _patch_runtime_paths(monkeypatch, tmp_path)
    epath = tmp_path / "exits.json"
    monkeypatch.setattr(armed_exits, "DEFAULT_EXITS_PATH", epath)

    market_dt = datetime(2026, 12, 23, 10, 15, tzinfo=IST)
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt)
    cockpit._mc_engine = None
    cockpit._mc_engine_attempted = True
    cockpit.feed.spot_ltps["NIFTY"] = 25450.0
    cockpit.feed.contract_quotes["NIFTY26DEC25450CE"] = {"bid": 139.5, "ask": 140.0, "ltp": 139.8}

    mcp_server.set_cockpit(cockpit)
    try:
        thesis = (
            "SETUP: Breakout; EVIDENCE: 6/8 Generals + flow aligned; "
            "INVALIDATION: spot <= 25395; TARGET: 185.0 (+45pt); RISK: 2080 INR; HOLD: <= 45m."
        )
        # 1. Fails closed BEFORE placing order when target_option <= live ask
        bad = json.loads(
            mcp_server.authorize_entry(
                symbol="NIFTY",
                direction="CE",
                contract="NIFTY26DEC25450CE",
                lots=1,
                stop_loss_option=108.0,
                spot_stop_loss=25395.0,
                target_option=139.5,
                arm_target_exit=True,
                thesis=thesis,
            )
        )
        assert bad["status"] == "REJECTED"
        assert "INVALID_EXIT_TARGET" in bad["reason"]
        assert cockpit.ledger.get_open_trades() == []

        # 2. Valid atomic exit_plan opens AND arms Guardian exit rule on fill
        ok = json.loads(
            mcp_server.authorize_entry(
                symbol="NIFTY",
                direction="CE",
                contract="NIFTY26DEC25450CE",
                lots=1,
                stop_loss_option=108.0,
                spot_stop_loss=25395.0,
                target_option=185.0,
                arm_target_exit=True,
                exit_giveback_activate_inr=900.0,
                exit_giveback_pct=0.35,
                exit_giveback_floor_inr=450.0,
                thesis=thesis,
            )
        )
        assert ok["status"] == "OPENED_TRADE"
        assert ok["armed_exit"]["status"] == "ARMED_EXIT"
        rules = armed_exits.list_exits(active_only=True, exit_path=epath, now_ts=market_dt.timestamp())
        assert len(rules) == 1 and rules[0]["trade_id"] == ok["trade_id"]
        alerts = check_alerts(mark_read=True).get("alerts") or []
        assert any(a.get("code") == "AUTO_EXIT_ARMED_ON_FILL" for a in alerts)

        # 3. Spike hits target_option -> Guardian closes in 4s loop
        cockpit.feed.contract_quotes["NIFTY26DEC25450CE"] = {"bid": 185.4, "ask": 185.9, "ltp": 185.6}
        ev = guardian.run_guardian_cycle(cockpit, now_ist=market_dt + timedelta(seconds=12), exit_path=epath)
        assert cockpit.ledger.get_open_trades() == []
        assert ev["exit_rule_events"][-1]["rule_code"] == "EXIT_RULE_TARGET_OPTION_HIT"
    finally:
        mcp_server.set_cockpit(None)


def test_mcp_pulse_and_radar_reuse_warm_cache_with_pro_movers_and_kite_sector_indices(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import json
    import mcp_server
    import execution.cockpit.trader_cockpit as tc

    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 12, 23, 10, 20, tzinfo=IST)
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt)
    cockpit._mc_engine = None
    cockpit._mc_engine_attempted = True
    cockpit.ledger.open_trade(
        "NIFTY", "NIFTY26DEC25450CE", "CE", 140.0, 108.0, 185.0,
        lots=1, lot_size=65, entry_ts=market_dt.isoformat(),
    )

    class _DhanMoversStub:
        def fetch_market_movers(self, category: str = "PRICE_GAINERS", universe: str = "FNO_STOCKS", limit: int = 5):
            if category == "PRICE_GAINERS":
                return [{"tradingSymbol": "INFY", "changePercent": 2.45, "ltp": 1910.0, "tradedValue": 850_00_00_000.0}]
            return [{"tradingSymbol": "TATASTEEL", "changePercent": -1.85, "ltp": 145.0, "tradedValue": 420_00_00_000.0}]

    cockpit.dhan_feed = _DhanMoversStub()  # type: ignore[assignment]
    orig_breadth = cockpit.feed.fetch_live_market_breadth

    def _breadth_with_sector_indices(universe: List[str]) -> Dict[str, Any]:
        b = orig_breadth(universe)
        b.setdefault("indices", {})["NIFTY IT"] = {"ltp": 42150.0, "prev_close": 41500.0, "chg_pct": 1.57}
        b["top_turnover"] = [{"symbol": "RELIANCE", "chg_pct": 0.9, "turnover_cr": 980.0}]
        return b

    monkeypatch.setattr(cockpit.feed, "fetch_live_market_breadth", _breadth_with_sector_indices)
    brief = cockpit.build_briefing(top_n=4, force_refresh=True)
    assert brief["sector_heatmap"]["IT"]["avg_chg_pct"] == 1.57
    assert brief["sector_heatmap"]["IT"]["source"] == "KITE_INDEX"
    assert brief["dhan_movers"]["gainers"][0]["symbol"] == "INFY"
    assert brief["top_turnover"][0]["symbol"] == "RELIANCE"

    # Simulate Guardian cache ~18s old (> old 12s limit, inside 25s limit) + forbid heavy universe rescan
    cached = json.loads((tmp_path / "cockpit_briefing.json").read_text(encoding="utf-8"))
    cached["generated_ts"] = time.time() - 18.0
    (tmp_path / "cockpit_briefing.json").write_text(json.dumps(cached), encoding="utf-8")
    monkeypatch.setattr(
        cockpit.feed,
        "fetch_live_market_breadth",
        lambda _u: (_ for _ in ()).throw(RuntimeError("cache should avoid full scan")),
    )
    monkeypatch.setattr(tc, "ALERTS_LOG_PATH", tmp_path / "alerts.jsonl")

    mcp_server.set_cockpit(cockpit)
    try:
        radar_txt = mcp_server.get_compact_radar()
        assert "cache=True" in radar_txt
        assert "ProMovers:" in radar_txt and "INFY(+2.45%" in radar_txt
        pulse_txt = mcp_server.get_trade_pulse()
        assert "Trade #" in pulse_txt and "NIFTY26DEC25450CE" in pulse_txt
    finally:
        mcp_server.set_cockpit(None)


def test_inspect_symbol_parallel_nse_mcp_execution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 12, 23, 10, 30, tzinfo=IST)
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt)
    cockpit._mc_engine = None
    cockpit._mc_engine_attempted = True

    def _slow(val: Any):
        def _fn(**_kw: Any) -> Any:
            time.sleep(0.15)
            return val
        return _fn

    cockpit.nse_mcp.get_stock_quote = _slow({"lastPrice": 1410.0})  # type: ignore[method-assign]
    cockpit.nse_mcp.get_stock_vs_index = _slow({"outperformancePct": 1.2})  # type: ignore[method-assign]
    cockpit.nse_mcp.get_volume_analysis = _slow({"spikeRatio": 1.8})  # type: ignore[method-assign]
    cockpit.nse_mcp.get_corporate_actions = _slow([])  # type: ignore[method-assign]
    cockpit.nse_mcp.get_52w_range = _slow({"high52": 1600.0})  # type: ignore[method-assign]

    t0 = time.monotonic()
    res = cockpit.inspect_symbol("RELIANCE", query_nse_mcp=True)
    elapsed = time.monotonic() - t0
    assert res["status"] == "OK"
    assert res["nse_mcp"]["quote"]["lastPrice"] == 1410.0
    assert res["nse_mcp"]["range_52w"]["high52"] == 1600.0
    assert elapsed < 0.55  # 5 serial calls would take >= 0.75s


def test_guardian_enforces_1455_zero_dte_mandatory_flat_only_on_expiring_contracts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from execution.cockpit.trader_cockpit import check_alerts

    _patch_runtime_paths(monkeypatch, tmp_path)
    # 2026-12-22 is a weekly NIFTY expiry Tuesday in execution/market_calendar.yaml
    exp_dt = datetime(2026, 12, 22, 14, 56, tzinfo=IST)
    cockpit = _make_test_cockpit(tmp_path, now_dt=exp_dt)
    cockpit.feed.spot_ltps["NIFTY"] = 25500.0
    cockpit.feed.spot_ltps["BANKNIFTY"] = 52000.0
    cockpit.feed.contract_quotes["NIFTY26D2225450CE"] = {"bid": 95.0, "ask": 95.5, "ltp": 95.2}
    cockpit.feed.contract_quotes["BANKNIFTY26DEC52000CE"] = {"bid": 410.0, "ask": 412.0, "ltp": 411.0}

    assert get_trading_policy().zero_dte_mandatory_flat == (14, 55)

    tid_0dte = cockpit.ledger.open_trade(
        "NIFTY", "NIFTY26D2225450CE", "CE", 80.0, 60.0, 140.0,
        lots=1, lot_size=65, entry_ts="2026-12-22T10:10:00+05:30",
    )
    tid_monthly = cockpit.ledger.open_trade(
        "BANKNIFTY", "BANKNIFTY26DEC52000CE", "CE", 390.0, 320.0, 520.0,
        lots=1, lot_size=30, entry_ts="2026-12-22T10:15:00+05:30",
    )

    ev = guardian.run_guardian_cycle(cockpit, now_ist=exp_dt)
    open_ids = [t["trade_id"] for t in cockpit.ledger.get_open_trades()]
    assert tid_0dte not in open_ids
    assert tid_monthly in open_ids  # Monthly Dec contract (exp 2026-12-29) stays open until EOD
    assert any(x["trade_id"] == tid_0dte and x["rule"] == "EXPIRY_DAY_FLAT_1455" for x in ev["exits"])
    alerts = check_alerts(mark_read=True).get("alerts") or []
    assert any(a.get("code") == "EXPIRY_DAY_FLAT_1455" and a.get("level") == "CRITICAL" for a in alerts)


def test_build_briefing_skips_mc_on_non_actionable_stocks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 12, 23, 10, 30, tzinfo=IST)
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt)
    cockpit._mc_engine = None
    cockpit._mc_engine_attempted = True
    orig_fetch = cockpit.feed.fetch_spot_and_option_chain

    def _fetch_wrap(symbol: str, num_strikes: int = 6):
        snap = orig_fetch(symbol, num_strikes=num_strikes)
        if snap is not None and snap.symbol == "RELIANCE":
            snap.prev_close = round(snap.spot_price * 0.96, 2)  # +4.17% -> OVEREXTENDED
        return snap

    monkeypatch.setattr(cockpit.feed, "fetch_spot_and_option_chain", _fetch_wrap)
    mc_syms: List[str] = []

    def _spy_mc(snap, **_kw):
        mc_syms.append(snap.symbol)
        return {"status": "OK", "expected_value_inr": 10.0, "ev_0drift_inr": 10.0, "p_win_target": 50.0}

    monkeypatch.setattr(cockpit, "_run_option_monte_carlo", _spy_mc)
    brief = cockpit.build_briefing(top_n=4, force_refresh=True, include_indices=True)
    assert brief["status"] == "OK"
    by_sym = {s["symbol"]: s for s in (brief.get("all_finalists") or [])}
    assert by_sym["RELIANCE"]["setup_type"] == "OVEREXTENDED"
    assert by_sym["RELIANCE"]["monte_carlo"] is None
    assert "RELIANCE" not in mc_syms
    assert "NIFTY" in mc_syms and "INFY" in mc_syms


def test_stage1_prioritizes_coiled_bottom_accumulation_over_chase(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    cp = _make_test_cockpit(tmp_path, now_dt=datetime(2026, 12, 23, 10, 30, tzinfo=IST))
    cp._mc_engine = None
    cp._mc_engine_attempted = True
    breadth = {
        "stock_moves": [
            {"symbol": "COILPRO", "ltp": 1001.0, "vwap": 1000.0, "chg_pct": 0.10, "turnover_cr": 40.0, "spot_l1_imb": 0.35},
            {"symbol": "MIDRUN", "ltp": 1014.0, "vwap": 1005.0, "chg_pct": 1.40, "turnover_cr": 40.0, "spot_l1_imb": 0.15},
            {"symbol": "LATECHASE", "ltp": 1028.0, "vwap": 1010.0, "chg_pct": 2.80, "turnover_cr": 40.0, "spot_l1_imb": 0.10},
        ]
    }
    picked = cp._select_stage1_finalists(breadth, varuma_symbols=[], telemetry_open=[], max_finalists=3)
    assert [p["symbol"] for p in picked] == ["COILPRO", "MIDRUN", "LATECHASE"]


def test_armed_exit_retries_transient_failure_and_warns_below_charges(tmp_path: Path) -> None:
    import execution.trade.armed_exits as armed_exits
    from execution.trade.paper_ledger import AIPaperLedger

    ledger = AIPaperLedger(tmp_path / "exit_retry.db")
    tid = ledger.open_trade(
        underlying="NIFTY",
        symbol="NIFTY26DEC25500CE",
        direction="CE",
        entry_price=100.0,
        stop_loss=85.0,
        target=130.0,
        lots=1,
        lot_size=65,
        thesis="Transient retry and charge floor warning test",
    )
    armed_warn = armed_exits.arm_exit(
        trade_id=tid,
        action="EXIT",
        reason="Charge floor warning check",
        exit_path=tmp_path / "exits_warn.json",
        ledger=ledger,
        activate_profit_inr=200.0,
        floor_profit_inr=20.0,
    )
    assert armed_warn["status"] == "ARMED_EXIT"
    assert armed_warn.get("warning")

    epath = tmp_path / "exits.json"
    armed = armed_exits.arm_exit(
        trade_id=tid,
        action="EXIT",
        reason="Target profit lock",
        exit_path=epath,
        ledger=ledger,
        target_option=104.0,
    )
    assert armed["status"] == "ARMED_EXIT"

    calls = {"n": 0}

    def _flaky_exec(**_kw: Any) -> Dict[str, Any]:
        calls["n"] += 1
        if calls["n"] < 3:
            return {"status": "LIVE_EXIT_REJECTED", "error": "TRANSIENT_BROKER_TIMEOUT"}
        return {"status": "CLOSED", "net_pnl": 100.0}

    t1 = armed_exits.evaluate_exits_against_quotes(
        open_trades=ledger.get_open_trades(),
        spot_ltps={"NIFTY": 25500.0},
        contract_quotes={"NIFTY26DEC25500CE": {"ltp": 105.0, "mark": 105.0}},
        exit_executor=_flaky_exec,
        exit_path=epath,
    )
    assert len(t1) == 1 and t1[0]["status"] == "ARMED" and t1[0]["rearmed"] is True

    t2 = armed_exits.evaluate_exits_against_quotes(
        open_trades=ledger.get_open_trades(),
        spot_ltps={"NIFTY": 25500.0},
        contract_quotes={"NIFTY26DEC25500CE": {"ltp": 105.0, "mark": 105.0}},
        exit_executor=_flaky_exec,
        exit_path=epath,
    )
    assert len(t2) == 1 and t2[0]["status"] == "ARMED" and t2[0]["rearmed"] is True

    t3 = armed_exits.evaluate_exits_against_quotes(
        open_trades=ledger.get_open_trades(),
        spot_ltps={"NIFTY": 25500.0},
        contract_quotes={"NIFTY26DEC25500CE": {"ltp": 105.0, "mark": 105.0}},
        exit_executor=_flaky_exec,
        exit_path=epath,
    )
    assert len(t3) == 1 and t3[0]["status"] == "EXECUTED" and t3[0]["event"] == "EXIT_RULE_EXECUTED"

    # Non-retryable error marks REJECTED immediately on 1st attempt
    epath2 = tmp_path / "exits_nonretry.json"
    armed_exits.arm_exit(
        trade_id=tid,
        action="EXIT",
        reason="Target exit",
        exit_path=epath2,
        ledger=ledger,
        target_option=104.0,
    )
    t_nr = armed_exits.evaluate_exits_against_quotes(
        open_trades=ledger.get_open_trades(),
        spot_ltps={"NIFTY": 25500.0},
        contract_quotes={"NIFTY26DEC25500CE": {"ltp": 105.0, "mark": 105.0}},
        exit_executor=lambda **_kw: {"status": "OPEN_TRADE_NOT_FOUND", "reason": "OPEN_TRADE_NOT_FOUND"},
        exit_path=epath2,
    )
    assert len(t_nr) == 1 and t_nr[0]["status"] == "REJECTED"


def test_wave2_armed_exits_quote_outage_partial_fill_holiday_eod_and_daemon_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import fcntl
    import execution.trade.armed_exits as armed_exits

    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 12, 23, 10, 30, tzinfo=IST)
    cockpit = _make_test_cockpit(tmp_path / "ae", now_dt=market_dt)
    epath = tmp_path / "w2_exits.json"

    tid = cockpit.ledger.open_trade(
        "NIFTY", "NIFTY26DEC25450CE", "CE", 100.0, 80.0, 160.0,
        lots=2, lot_size=65, entry_ts=market_dt.isoformat(),
    )
    cockpit.feed.spot_ltps["NIFTY"] = 25450.0
    cockpit.feed.contract_quotes["NIFTY26DEC25450CE"] = {"bid": 120.0, "ask": 120.5, "ltp": 120.2}
    r_gb = armed_exits.arm_exit(
        tid, action="BOOK_PROFIT", activate_profit_inr=650.0, giveback_pct=0.40,
        exit_path=epath, ledger=cockpit.ledger,
    )
    assert r_gb["status"] == "ARMED_EXIT"

    # Arms giveback cleanly at +1,300 (+10 pts)
    ev_arm = armed_exits.evaluate_exits_against_quotes(
        cockpit.ledger.get_open_trades(), {"NIFTY": 25460.0},
        {"NIFTY26DEC25450CE": {"bid": 120.0, "ask": 120.5, "ltp": 120.2}},
        lambda **_k: {"status": "CLOSED"}, exit_path=epath, ledger=cockpit.ledger,
    )
    assert any(e["event"] == "EXIT_GIVEBACK_ARMED" for e in ev_arm)

    # Empty contract_quotes + no last_known_marks must NOT trigger GIVEBACK_LOCK on entry_price fallback
    closed_calls = {"n": 0}
    ev_outage = armed_exits.evaluate_exits_against_quotes(
        cockpit.ledger.get_open_trades(), {"NIFTY": 25460.0}, {},
        lambda **_k: (closed_calls.__setitem__("n", closed_calls["n"] + 1) or {"status": "CLOSED"}),
        exit_path=epath, ledger=cockpit.ledger,
    )
    assert closed_calls["n"] == 0 and ev_outage == []

    # PARTIAL_EXIT_FILL on full EXIT/BOOK_PROFIT keeps rule ARMED for remaining lots
    ev_part = armed_exits.evaluate_exits_against_quotes(
        cockpit.ledger.get_open_trades(), {"NIFTY": 25452.0},
        {"NIFTY26DEC25450CE": {"bid": 102.0, "ask": 102.5, "ltp": 102.2}},
        lambda **_k: {"status": "PARTIAL_BOOKED", "reason": "PARTIAL_EXIT_FILL", "closed_lots": 1},
        exit_path=epath, ledger=cockpit.ledger,
    )
    assert ev_part[0]["status"] == "ARMED" and ev_part[0]["rearmed"] is True
    assert len(armed_exits.list_exits(active_only=True, exit_path=epath)) == 1

    # Partial book + Trail same trade passes fresh runner lots into subsequent executor (ledger guard)
    epath_stale = tmp_path / "stale_exits.json"
    armed_exits.arm_exit(
        tid, action="PARTIAL_BOOK", exit_lots=1, target_option=110.0,
        exit_path=epath_stale, ledger=cockpit.ledger,
    )
    armed_exits.arm_exit(
        tid, action="TRAIL_SL", new_sl=105.0, target_option=110.0,
        exit_path=epath_stale, ledger=cockpit.ledger,
    )
    seen_lots: List[int] = []
    def _dual_exec(**kw: Any) -> Dict[str, Any]:
        t_arg = kw["trade"]
        seen_lots.append(int(t_arg["lots"]))
        if kw["action"] == "PARTIAL_BOOK":
            cockpit.ledger.partial_close_trade(int(t_arg["trade_id"]), 1, float(kw["mark"]), "PART")
            return {"status": "PARTIAL_BOOKED", "closed_lots": 1}
        return {"status": "SL_UPDATED", "new_sl": kw["new_sl"]}
    armed_exits.evaluate_exits_against_quotes(
        cockpit.ledger.get_open_trades(), {"NIFTY": 25465.0},
        {"NIFTY26DEC25450CE": {"bid": 122.0, "ask": 122.5, "ltp": 122.2}},
        _dual_exec, exit_path=epath_stale, ledger=cockpit.ledger,
    )
    assert seen_lots == [2, 1]

    # Holiday 2026-12-25 15:25 IST skips Guardian Step 1 EOD square-off & Jan stock isn't exited in Dec
    hol_dt = datetime(2026, 12, 25, 15, 25, tzinfo=IST)
    cp_hol = _make_test_cockpit(tmp_path / "hol", now_dt=hol_dt)
    cp_hol.feed.spot_ltps["RELIANCE"] = 1300.0
    cp_hol.feed.contract_quotes["RELIANCE27JAN1300CE"] = {"bid": 44.0, "ask": 44.5, "ltp": 44.2}
    cp_hol.ledger.open_trade(
        "RELIANCE", "RELIANCE27JAN1300CE", "CE", 42.0, 34.0, 60.0,
        lots=1, lot_size=250, entry_ts="2026-12-24T10:00:00+05:30",
    )
    hol_res = guardian.run_guardian_cycle(cp_hol, now_ist=hol_dt)
    assert hol_res["exits"] == [] and len(cp_hol.ledger.get_open_trades()) == 1

    # Guardian daemon singleton lock blocks duplicate daemons cleanly
    hb_path = tmp_path / "daemon_hb.json"
    monkeypatch.setattr(guardian, "HEARTBEAT_PATH", hb_path)
    lock_path = hb_path.with_name("guardian_daemon.lock")
    with open(lock_path, "a+", encoding="utf-8") as hold_fh:
        fcntl.flock(hold_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            monkeypatch.setattr(guardian.time, "sleep", lambda _s: None)
            guardian.run_guardian_loop(once=False, enable_screener_server=False, enable_depth_stream=False)
        finally:
            fcntl.flock(hold_fh.fileno(), fcntl.LOCK_UN)
    assert any("Duplicate Guardian daemon" in line for line in (tmp_path / "alerts.jsonl").read_text(encoding="utf-8").splitlines())


def test_coiled_atr_excludes_overnight_gap_and_snapshot_preserves_timestamps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from execution.cockpit.trader_cockpit import _snapshot_to_bars
    from execution.data.live_kite_feed import LiveMarketSnapshot
    from modules.coiled_ema.engine import CandleBar, CoiledEmaEngine

    bars: List[CandleBar] = []
    # Previous session ending at 25000.0
    for i in range(30):
        bars.append(CandleBar(
            timestamp=f"2026-12-28T{13 + i // 12:02d}:{(i % 12) * 5:02d}:00+05:30",
            open=25000.0, high=25005.0, low=24995.0, close=25000.0, volume=1000,
        ))
    # +300pt overnight gap opening cleanly at 25300.0 with calm 10pt intraday ranges
    for j in range(14):
        bars.append(CandleBar(
            timestamp=f"2026-12-29T{9 + (15 + j * 5) // 60:02d}:{(15 + j * 5) % 60:02d}:00+05:30",
            open=25300.0, high=25305.0, low=25295.0, close=25300.0, volume=1000,
        ))
    atr_gap_safe = CoiledEmaEngine.calculate_atr(bars, period=14)
    assert atr_gap_safe == pytest.approx(10.0, abs=0.5)

    snap = LiveMarketSnapshot(
        symbol="NIFTY",
        spot_symbol="NSE:NIFTY 50",
        spot_price=25300.0,
        vwap_live=25300.0,
        prev_close=25000.0,
        lot_size=65,
        strike_step=50.0,
        expiry="2026-12-30",
        chain=[],
        contract_map={},
        price_history=[b.close for b in bars],
        volume_history=[b.volume for b in bars],
        fetched_at=time.time(),
        high_history=[b.high for b in bars],
        low_history=[b.low for b in bars],
        bar_timestamps=[b.timestamp for b in bars],
    )
    snap_bars = _snapshot_to_bars(snap)
    assert snap_bars[30].timestamp.startswith("2026-12-29T09:15")
    assert CoiledEmaEngine.calculate_atr(snap_bars, period=14) == pytest.approx(10.0, abs=0.5)


def test_5m_cache_boundary_sibling_reuse_and_parallel_nse_sector_movers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import datetime as _dt
    import json
    import os
    from execution.data import live_kite_feed as lkf_mod

    # 1. Cross-5m candle boundary expires (>=5s old); within-bucket stays fresh
    assert lkf_mod.LiveKiteFeed._is_bar_cache_fresh(cached_ts=295.0, now_ts=302.0, ttl_s=60.0) is False
    assert lkf_mod.LiveKiteFeed._is_bar_cache_fresh(cached_ts=299.0, now_ts=302.0, ttl_s=60.0) is True
    assert lkf_mod.LiveKiteFeed._is_bar_cache_fresh(cached_ts=305.0, now_ts=340.0, ttl_s=60.0) is True

    # 2. fetch_historical_5m_bars(days=2) reuses fresh 15d sibling file without hitting Kite again
    fake_ai = tmp_path / "exec_ai"
    hist_dir = fake_ai / "runtime" / "history_cache"
    hist_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(lkf_mod, "AI_DIR", fake_ai)
    today_str = _dt.datetime.now(IST).strftime("%Y-%m-%d")
    yesterday_str = (_dt.datetime.now(IST) - _dt.timedelta(days=1)).strftime("%Y-%m-%d")
    old_str = (_dt.datetime.now(IST) - _dt.timedelta(days=10)).strftime("%Y-%m-%d")
    sample_15d = [
        {"date": f"{old_str}T10:00:00+05:30", "open": 1000.0, "high": 1005.0, "low": 995.0, "close": 1002.0, "volume": 100},
        {"date": f"{yesterday_str}T15:20:00+05:30", "open": 1410.0, "high": 1415.0, "low": 1408.0, "close": 1412.0, "volume": 200},
        {"date": f"{today_str}T09:20:00+05:30", "open": 1420.0, "high": 1426.0, "low": 1418.0, "close": 1425.0, "volume": 300},
    ]
    sup_file = hist_dir / f"MFSL_15d_{today_str}.json"
    sup_file.write_text(json.dumps(sample_15d), encoding="utf-8")
    now_bucket_mid = (int(time.time()) // 300) * 300 + 5
    os.utime(sup_file, (now_bucket_mid, now_bucket_mid))
    monkeypatch.setattr(lkf_mod.time, "time", lambda: float(now_bucket_mid + 2))

    class _CountingKite:
        def __init__(self) -> None:
            self.calls = 0

        def historical_data(self, *_a: Any, **_kw: Any) -> List[Dict[str, Any]]:
            self.calls += 1
            return []

    feed = lkf_mod.LiveKiteFeed(bridge=object())
    fake_kite = _CountingKite()
    monkeypatch.setattr(feed, "_ensure_kite", lambda: fake_kite)
    monkeypatch.setattr(feed, "get_symbol_meta", lambda _s: {"symbol": "MFSL", "spot_token": 12345})
    sliced = feed.fetch_historical_5m_bars("MFSL", days=2, use_cache=True)
    assert fake_kite.calls == 0
    assert len(sliced) == 2 and all(b["date"][:10] >= yesterday_str for b in sliced)

    # 3. _get_cached_nse_sector_movers dispatches all 3 calls concurrently
    _patch_runtime_paths(monkeypatch, tmp_path)
    cp = _make_test_cockpit(tmp_path / "nse_conc", now_dt=datetime(2026, 12, 29, 10, 0, tzinfo=IST))
    cp.nse_mcp.get_index_movers = lambda: (time.sleep(0.12) or {"gainers": []})  # type: ignore[method-assign]
    cp.nse_mcp.get_live_indices = lambda **_k: (time.sleep(0.12) or {"indices": []})  # type: ignore[method-assign]
    cp.nse_mcp.get_market_movers = lambda **_k: (time.sleep(0.12) or {"movers": []})  # type: ignore[method-assign]
    t0 = time.monotonic()
    res = cp._get_cached_nse_sector_movers(ttl_seconds=0.0, force=True)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.28, f"Expected concurrent NSE calls <0.28s, took {elapsed:.3f}s"
    assert res["index_movers"] == {"gainers": []} and res["live_indices"] == {"indices": []}

