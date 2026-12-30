#!/usr/bin/env python3
"""Regression tests for Commit B safety guards: HOLIDAY_CLOSED, VENUE_BROKER_MISMATCH, risk cap (#20/BNF), low-prem."""
from __future__ import annotations

import dataclasses
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

import pytest

from execution.cockpit import session_context, trader_cockpit
from execution.cockpit.trader_cockpit import IST, TraderCockpit, check_venue_broker_match, evaluate_session_clock
from execution.core.trading_policy import get_trading_policy
from execution.trade.broker_execution import PaperExecutionBroker
from execution.trade.dhan_execution import LiveDhanExecutionBroker
from execution.trade.paper_ledger import AIPaperLedger


class _MinimalFeed:
    def __init__(self, lot_size: int = 65, ask: float = 137.85, spot: float = 25400.0) -> None:
        self._lot_size = lot_size
        self._ask = ask
        self._spot = spot

    def get_symbol_meta(self, symbol: str) -> Dict[str, Any]:
        return {"symbol": symbol, "lot_size": self._lot_size, "expiry": "2027-01-25", "dte_days": 20}

    def fetch_spot_ltps(self, symbols: List[str]) -> Dict[str, float]:
        return {s: self._spot for s in symbols}

    def fetch_contract_quotes(self, contracts: List[str]) -> Dict[str, Dict[str, Any]]:
        bid = max(0.05, round(self._ask - 0.10, 2))
        return {
            c: {
                "bid": bid,
                "ask": self._ask,
                "ltp": self._ask,
                "spread_pct": round((self._ask - bid) / max(0.05, self._ask) * 100.0, 2),
                "depth": {"sell": [{"price": self._ask, "quantity": 10000}]},
            }
            for c in contracts
        }

    def fetch_historical_5m_bars(self, symbol: str, days: int = 2, use_cache: bool = True) -> List[Dict[str, Any]]:
        return []


class _IdleTelemetry:
    def get_open_symbols(self) -> List[str]:
        return []

    def read_pulse(self) -> Any:
        return None


def _make_cockpit(tmp_path: Path, *, policy: Any = None, feed: Any = None, now_dt: datetime) -> TraderCockpit:
    tmp_path.mkdir(parents=True, exist_ok=True)
    pol = policy or get_trading_policy()
    ledger = AIPaperLedger(tmp_path / "ledger.db")
    broker = PaperExecutionBroker(ledger=ledger)
    cp = TraderCockpit(
        feed=feed or _MinimalFeed(),  # type: ignore[arg-type]
        ledger=ledger,
        broker=broker,
        telemetry_engine=_IdleTelemetry(),  # type: ignore[arg-type]
        policy=pol,
    )
    cp._current_ist = lambda: now_dt  # type: ignore[method-assign]
    cp._get_mc_engine = lambda: None  # type: ignore[method-assign]
    return cp


def _valid_thesis() -> str:
    return "Clean institutional flow breakout above VWAP; invalidation below prior 5m swing low."


def test_holiday_closed_blocks_christmas_2026_12_25(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trader_cockpit, "ALERTS_LOG_PATH", tmp_path / "alerts.jsonl")
    monkeypatch.setattr(trader_cockpit, "SAFE_MODE_PATH", tmp_path / "safe.json")
    monkeypatch.setattr(trader_cockpit, "RECONCILIATION_REQUIRED_PATH", tmp_path / "rec.json")
    xmas = datetime(2026, 12, 25, 10, 30, tzinfo=IST)
    clock = evaluate_session_clock(get_trading_policy(), now_ist=xmas)
    assert clock["phase"] == "HOLIDAY_CLOSED"
    assert clock["entries_allowed"] is False

    ctx = session_context.build_session_context(
        clock,
        get_trading_policy(),
        heartbeat_age_s=1.0,
        watchdog_alive=True,
    )
    assert ctx["doc"] == session_context.DOC_REVIEW
    assert "authorize_entry" in ctx["forbidden_actions"]

    cp = _make_cockpit(tmp_path, now_dt=xmas)
    res = cp.authorize_entry(
        symbol="NIFTY",
        direction="CE",
        contract="NIFTY27JAN25400CE",
        lots=1,
        stop_loss_option=110.0,
        spot_stop_loss=25350.0,
        thesis=_valid_thesis(),
    )
    assert res["status"] == "REJECTED"
    assert "HOLIDAY_CLOSED" in res["reason"]


def test_venue_broker_mismatch_rejects_live_yaml_on_paper_broker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trader_cockpit, "ALERTS_LOG_PATH", tmp_path / "alerts.jsonl")
    monkeypatch.setattr(trader_cockpit, "SAFE_MODE_PATH", tmp_path / "safe.json")
    monkeypatch.setattr(trader_cockpit, "RECONCILIATION_REQUIRED_PATH", tmp_path / "rec.json")

    live_pol = dataclasses.replace(get_trading_policy(), target_venue="LIVE")
    paper_broker = PaperExecutionBroker(AIPaperLedger(tmp_path / "p.db"))
    ok, msg = check_venue_broker_match(live_pol, paper_broker)
    assert not ok and "VENUE_BROKER_MISMATCH" in msg

    paper_pol = dataclasses.replace(get_trading_policy(), target_venue="PAPER")
    dhan_broker = LiveDhanExecutionBroker(ledger=AIPaperLedger(tmp_path / "d.db"))
    ok2, msg2 = check_venue_broker_match(paper_pol, dhan_broker)
    assert not ok2 and "VENUE_BROKER_MISMATCH" in msg2

    cp = _make_cockpit(tmp_path, policy=live_pol, now_dt=datetime(2026, 12, 24, 10, 0, tzinfo=IST))
    res = cp.authorize_entry(
        symbol="NIFTY",
        direction="CE",
        contract="NIFTY27JAN25400CE",
        lots=1,
        stop_loss_option=110.0,
        spot_stop_loss=25350.0,
        thesis=_valid_thesis(),
    )
    assert res["status"] == "REJECTED"
    assert res["reason_code"] == "VENUE_BROKER_MISMATCH"


def test_trade_20_and_2lot_banknifty_exceed_max_risk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trader_cockpit, "ALERTS_LOG_PATH", tmp_path / "alerts.jsonl")
    monkeypatch.setattr(trader_cockpit, "SAFE_MODE_PATH", tmp_path / "safe.json")
    monkeypatch.setattr(trader_cockpit, "RECONCILIATION_REQUIRED_PATH", tmp_path / "rec.json")
    live_ts = datetime(2026, 12, 24, 12, 28, tzinfo=IST)

    # Trade #20 replay: 2 lots NIFTY (130 qty), entry 137.85, SL 109.50 => ₹3,685.50 risk > ₹2,625
    cp_nifty = _make_cockpit(tmp_path / "n", feed=_MinimalFeed(lot_size=65, ask=137.85, spot=25400.0), now_dt=live_ts)
    cp_nifty.policy = dataclasses.replace(cp_nifty.policy, demat_budget_inr=50000.0, daily_loss_limit_inr=10000.0)
    r20 = cp_nifty.authorize_entry(
        symbol="NIFTY",
        direction="CE",
        contract="NIFTY27JAN25450CE",
        lots=2,
        stop_loss_option=109.50,
        spot_stop_loss=25350.0,
        thesis=_valid_thesis(),
    )
    assert r20["status"] == "REJECTED"
    assert "EXCEEDS_MAX_TRADE_RISK" in r20["reason"]

    # 2-lot BANKNIFTY ATM: 60 qty × ₹50 SL = ₹3,000 > ₹2,625
    cp_bnf = _make_cockpit(tmp_path / "b", feed=_MinimalFeed(lot_size=30, ask=250.0, spot=62500.0), now_dt=live_ts)
    cp_bnf.policy = dataclasses.replace(cp_bnf.policy, demat_budget_inr=50000.0, daily_loss_limit_inr=10000.0)
    rbnf = cp_bnf.authorize_entry(
        symbol="BANKNIFTY",
        direction="CE",
        contract="BANKNIFTY27JAN62500CE",
        lots=2,
        stop_loss_option=200.0,
        spot_stop_loss=62200.0,
        thesis=_valid_thesis(),
    )
    assert rbnf["status"] == "REJECTED"
    assert "EXCEEDS_MAX_TRADE_RISK" in rbnf["reason"]


def test_low_premium_shadow_warning_and_hard_block(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    alerts_p = tmp_path / "alerts.jsonl"
    monkeypatch.setattr(trader_cockpit, "ALERTS_LOG_PATH", alerts_p)
    monkeypatch.setattr(trader_cockpit, "SAFE_MODE_PATH", tmp_path / "safe.json")
    monkeypatch.setattr(trader_cockpit, "RECONCILIATION_REQUIRED_PATH", tmp_path / "rec.json")
    live_ts = datetime(2026, 12, 24, 10, 0, tzinfo=IST)

    # Default shadow mode warns without blocking
    cp_warn = _make_cockpit(
        tmp_path / "w",
        policy=dataclasses.replace(get_trading_policy(), low_premium_hard_block=False),
        feed=_MinimalFeed(lot_size=500, ask=10.0, spot=220.0),
        now_dt=live_ts,
    )
    r_warn = cp_warn.authorize_entry(
        symbol="SWIGGY",
        direction="PE",
        contract="SWIGGY27JAN220PE",
        lots=1,
        stop_loss_option=8.0,
        spot_stop_loss=230.0,
        thesis=_valid_thesis(),
    )
    assert r_warn["status"] == "OPENED_TRADE"
    assert r_warn["low_premium_warning"]["floor_inr"] == 30.0
    assert "LOW_PREMIUM_DRAG_WARN" in alerts_p.read_text(encoding="utf-8")

    # Hard block mode rejects when owner enables flag
    cp_blk = _make_cockpit(
        tmp_path / "h",
        policy=dataclasses.replace(get_trading_policy(), low_premium_hard_block=True),
        feed=_MinimalFeed(lot_size=65, ask=18.0, spot=25400.0),
        now_dt=live_ts,
    )
    r_blk = cp_blk.authorize_entry(
        symbol="NIFTY",
        direction="PE",
        contract="NIFTY27JAN24800PE",
        lots=1,
        stop_loss_option=12.0,
        spot_stop_loss=25480.0,
        thesis=_valid_thesis(),
    )
    assert r_blk["status"] == "REJECTED"
    assert r_blk["reason_code"] == "LOW_PREMIUM_DRAG"


def test_price_source_disagreement_rejects_skew_beyond_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time
    from modules.telemetry.engine import TelemetryEngine

    alerts_p = tmp_path / "alerts.jsonl"
    monkeypatch.setattr(trader_cockpit, "ALERTS_LOG_PATH", alerts_p)
    monkeypatch.setattr(trader_cockpit, "SAFE_MODE_PATH", tmp_path / "safe.json")
    monkeypatch.setattr(trader_cockpit, "SAFE_MODE_CLEARED_PATH", tmp_path / "safe_cleared.json")
    monkeypatch.setattr(trader_cockpit, "RECONCILIATION_REQUIRED_PATH", tmp_path / "rec.json")

    class _PulseBridge:
        def __init__(self, nifty_ltp: float) -> None:
            self.nifty_ltp = nifty_ltp

        def get_market_pulse(self) -> Dict[str, Any]:
            return {
                "status": "OK",
                "timestamp": time.time(),
                "india_vix": 14.0,
                "nifty_ltp": self.nifty_ltp,
                "banknifty_ltp": 52000.0,
                "macro_regime": "NEUTRAL",
            }

    live_ts = datetime(2026, 12, 24, 10, 15, tzinfo=IST)
    bridge = _PulseBridge(nifty_ltp=25400.0)
    tel = TelemetryEngine(pulse_path=None, master_db_path=tmp_path / "none.db", max_pulse_age_seconds=15.0, bridge=bridge)
    tel.DEFAULT_SHM_LOCATIONS = [tmp_path / "no_shm.json"]
    tel.DEFAULT_MASTER_DB_PATHS = [tmp_path / "no_master.db"]

    cp = _make_cockpit(tmp_path / "skew", feed=_MinimalFeed(lot_size=65, ask=120.0, spot=25400.0), now_dt=live_ts)
    cp.telemetry_engine = tel

    # 1. Skew > 0.05% (25400 Kite vs 25430 Telemetry = 0.118% > 0.05%) -> REJECTED
    bridge.nifty_ltp = 25430.0
    rej = cp.authorize_entry(
        symbol="NIFTY", direction="CE", contract="NIFTY27JAN25400CE",
        lots=1, stop_loss_option=95.0, spot_stop_loss=25340.0, thesis=_valid_thesis(),
    )
    assert rej["status"] == "REJECTED"
    assert rej["reason_code"] == "PRICE_SOURCE_DISAGREEMENT"
    assert "PRICE_SOURCE_DISAGREEMENT" in alerts_p.read_text(encoding="utf-8")

    # 2. Explicit cross_check_spot skew on a single stock also trips PRICE_SOURCE_DISAGREEMENT
    bridge.nifty_ltp = 25400.0
    rej_stock = cp.authorize_entry(
        symbol="NIFTY", direction="CE", contract="NIFTY27JAN25400CE",
        lots=1, stop_loss_option=95.0, spot_stop_loss=25340.0,
        cross_check_spot=25380.0, thesis=_valid_thesis(),
    )
    assert rej_stock["status"] == "REJECTED"
    assert rej_stock["reason_code"] == "PRICE_SOURCE_DISAGREEMENT"

    # 3. Within 0.05% (25400 vs 25408 = 0.031% <= 0.05%) -> OPENED_TRADE
    bridge.nifty_ltp = 25408.0
    ok = cp.authorize_entry(
        symbol="NIFTY", direction="CE", contract="NIFTY27JAN25400CE",
        lots=1, stop_loss_option=95.0, spot_stop_loss=25340.0,
        cross_check_spot=25405.0, thesis=_valid_thesis(),
    )
    assert ok["status"] == "OPENED_TRADE"


def test_order_rejection_streak_latches_safe_mode_and_respects_clear_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import timedelta
    from unittest.mock import MagicMock
    from execution.core.safe_mode_control import clear_safe_mode

    alerts_p = tmp_path / "alerts.jsonl"
    sm_p = tmp_path / "safe.json"
    sm_clr_p = tmp_path / "safe_cleared.json"
    monkeypatch.setattr(trader_cockpit, "ALERTS_LOG_PATH", alerts_p)
    monkeypatch.setattr(trader_cockpit, "SAFE_MODE_PATH", sm_p)
    monkeypatch.setattr(trader_cockpit, "SAFE_MODE_CLEARED_PATH", sm_clr_p)
    monkeypatch.setattr(trader_cockpit, "RECONCILIATION_REQUIRED_PATH", tmp_path / "rec.json")

    t0 = datetime(2026, 12, 24, 10, 0, tzinfo=IST)
    pol_live = dataclasses.replace(
        get_trading_policy(),
        target_venue="LIVE",
        live_broker="dhan",
        safe_mode_exit_cooldown_minutes=2.0,
    )
    cp = _make_cockpit(tmp_path / "rej", policy=pol_live, feed=_MinimalFeed(lot_size=65, ask=120.0, spot=25400.0), now_dt=t0)
    dhan_broker = LiveDhanExecutionBroker(ledger=cp.ledger, policy=pol_live)
    monkeypatch.setattr(dhan_broker, "_get_dhan", lambda: (_ for _ in ()).throw(RuntimeError("RMS_MARGIN_REJECT")))
    cp.broker = dhan_broker

    # Old rejection 12 minutes ago must NOT contribute to a fresh burst at t0.
    trader_cockpit.append_alert("ERROR", "LIVE_ORDER_REJECTED", "old", now_ts=(t0 - timedelta(minutes=12)).timestamp())

    # 1st and 2nd rejections inside 10m window do not latch yet.
    r1 = cp.authorize_entry(
        symbol="NIFTY", direction="CE", contract="NIFTY27JAN25400CE",
        lots=1, stop_loss_option=95.0, spot_stop_loss=25340.0, thesis=_valid_thesis(), now_ist=t0,
    )
    r2 = cp.authorize_entry(
        symbol="NIFTY", direction="CE", contract="NIFTY27JAN25400CE",
        lots=1, stop_loss_option=95.0, spot_stop_loss=25340.0, thesis=_valid_thesis(), now_ist=t0 + timedelta(minutes=1),
    )
    assert r1["status"] == "LIVE_ORDER_REJECTED" and not r1.get("safe_mode_latched")
    assert r2["status"] == "LIVE_ORDER_REJECTED" and not r2.get("safe_mode_latched")
    assert not sm_p.exists()

    # 3rd rejection within 10m latches SAFE MODE immediately; 4th is blocked pre-broker.
    r3 = cp.authorize_entry(
        symbol="NIFTY", direction="CE", contract="NIFTY27JAN25400CE",
        lots=1, stop_loss_option=95.0, spot_stop_loss=25340.0, thesis=_valid_thesis(), now_ist=t0 + timedelta(minutes=2),
    )
    assert r3["status"] == "LIVE_ORDER_REJECTED" and r3.get("safe_mode_latched") is True
    assert r3["reason_code"] == "ORDER_REJECTION_STREAK"
    assert trader_cockpit.read_safe_mode(sm_p)["reason_code"] == "ORDER_REJECTION_STREAK"

    r4 = cp.authorize_entry(
        symbol="NIFTY", direction="CE", contract="NIFTY27JAN25400CE",
        lots=1, stop_loss_option=95.0, spot_stop_loss=25340.0, thesis=_valid_thesis(), now_ist=t0 + timedelta(minutes=3),
    )
    assert r4["status"] == "REJECTED" and "SAFE_MODE_ACTIVE:ORDER_REJECTION_STREAK" in r4["reason"]

    # Clearing at t0+3m (even inside the 10m window of t0 rejections) must NOT re-latch after cooldown expires.
    cp._current_ist = lambda: t0 + timedelta(minutes=3)  # type: ignore[method-assign]
    monkeypatch.setattr(dhan_broker, "get_open_positions", MagicMock(return_value=[]))
    clr = clear_safe_mode("fixed margin band in strategy", operator="vvd", cockpit=cp, safe_mode_path=sm_p, cleared_path=sm_clr_p)
    assert clr["status"] == "CLEARED"

    monkeypatch.setattr(dhan_broker, "execute_entry", lambda **_k: {"status": "OPENED_TRADE", "trade_id": 99})
    r_after_clr = cp.authorize_entry(
        symbol="NIFTY", direction="CE", contract="NIFTY27JAN25400CE",
        lots=1, stop_loss_option=95.0, spot_stop_loss=25340.0, thesis=_valid_thesis(),
        now_ist=t0 + timedelta(minutes=6),
    )
    assert r_after_clr["status"] == "OPENED_TRADE"
    assert not sm_p.exists()


def test_stop_inside_spot_noise_and_low_premium_strike_deprioritization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time
    from execution.data.live_kite_feed import LiveMarketSnapshot, OptionStrikeData
    from tests.test_ai_trader_system import _FakeFeed, _authorize, _make_test_cockpit, _patch_runtime_paths

    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 12, 29, 10, 22, tzinfo=IST)
    feed = _FakeFeed(universe=["MFSL"], lot_size=400)
    feed.spot_ltps["MFSL"] = 1428.0
    feed.contract_quotes["MFSL27JAN1440CE"] = {"ltp": 44.85, "bid": 44.60, "ask": 44.85, "mark": 44.75, "oi": 300000, "volume": 20000}

    # Build 20 x 5m bars cleanly giving ~11pt 15m ATR (two ~11pt 15m bars)
    hist_bars: List[Dict[str, Any]] = []
    for i in range(18):
        hh = 9 + (15 + i * 5) // 60
        mm = (15 + i * 5) % 60
        hist_bars.append({
            "date": f"2026-12-29T{hh:02d}:{mm:02d}:00+05:30",
            "open": 1424.0, "high": 1431.0, "low": 1420.0, "close": 1428.0, "volume": 5000,
        })
    feed.fetch_historical_5m_bars = lambda _s, days=2, use_cache=True: hist_bars  # type: ignore[method-assign]

    cp = _make_test_cockpit(tmp_path / "spot_noise", now_dt=market_dt, feed=feed)
    cp._mc_engine = None
    cp._mc_engine_attempted = True

    # Entry with #24 MFSL's tight spot_stop_loss (1423.2 = 4.8pt < 0.65 x 11.0 = 7.15pt) must be rejected
    rej = _authorize(
        cp, "MFSL", "CE", "MFSL27JAN1440CE",
        lots=1, stop_loss_option=39.5, spot_stop_loss=1423.2, now_ist=market_dt,
    )
    assert rej["status"] == "REJECTED"
    assert "STOP_INSIDE_SPOT_NOISE" in rej["reason"]

    # Clean structural spot_stop_loss >= 0.75 x ATR succeeds (15pt room >= 12.38pt floor)
    ok = _authorize(
        cp, "MFSL", "CE", "MFSL27JAN1440CE",
        lots=1, stop_loss_option=41.5, spot_stop_loss=1413.0, now_ist=market_dt,
    )
    assert ok["status"] == "OPENED_TRADE", ok

    # Affordable >= Rs 30 strike ranks above sub-Rs 30 strike even inside [0.35..0.75] delta
    snap = LiveMarketSnapshot(
        symbol="INFY",
        spot_symbol="NSE:INFY",
        spot_price=1120.0,
        vwap_live=1122.0,
        prev_close=1130.0,
        lot_size=400,
        strike_step=20.0,
        expiry="2027-01-28",
        chain=[
            OptionStrikeData(
                strike=1120.0, call_oi=200000, put_oi=350000,
                call_ltp=35.0, put_ltp=14.0, call_change_oi=1000, put_change_oi=1000,
                call_volume=10000, put_volume=20000,
                call_bid=34.8, call_ask=35.2, put_bid=13.9, put_ask=14.0,
            ),
            OptionStrikeData(
                strike=1140.0, call_oi=300000, put_oi=250000,
                call_ltp=24.0, put_ltp=36.0, call_change_oi=1000, put_change_oi=1000,
                call_volume=10000, put_volume=18000,
                call_bid=23.8, call_ask=24.2, put_bid=35.7, put_ask=36.0,
            ),
        ],
        contract_map={
            (1120.0, "PE"): "INFY27JAN1120PE",
            (1140.0, "PE"): "INFY27JAN1140PE",
        },
        price_history=[1120.0] * 10,
        volume_history=[5000] * 10,
        fetched_at=time.time(),
    )
    ranked = cp._extract_contract_candidates(snap, "PE", 1120.0, 400, atr_5m=3.0, dte_days=20.0)
    assert ranked[0]["tradingsymbol"] == "INFY27JAN1140PE"
    assert ranked[0]["low_premium_flag"] is False
    low_row = next(r for r in ranked if r["tradingsymbol"] == "INFY27JAN1120PE")
    assert low_row["low_premium_flag"] is True


def test_breadth_exhaustion_veto_blocks_climax_chasing_and_allows_pullback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json as _json
    import time
    from tests.test_ai_trader_system import _authorize, _make_test_cockpit, _patch_runtime_paths

    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 12, 17, 10, 18, tzinfo=IST)
    cp = _make_test_cockpit(tmp_path / "climax", now_dt=market_dt)
    cp._mc_engine = None
    cp._mc_engine_attempted = True
    cp.feed.spot_ltps["INFY"] = 1600.0
    cp.feed.contract_quotes["INFY26DEC1600PE"] = {"bid": 35.8, "ask": 36.2, "ltp": 36.0, "mark": 36.0}

    # 1. #15/#17 scenario: PE chased during AD=0.20 extreme sell-off while FLOW_BREAKOUT / LATE
    (tmp_path / "cockpit_briefing.json").write_text(
        _json.dumps({
            "generated_ts": time.time(),
            "six_generals": {"weighted_avg_chg_pct": -0.79},
            "market_breadth": {"ad_ratio": 0.20, "advances": 35, "declines": 175},
            "all_finalists": [{
                "symbol": "INFY",
                "setup_type": "FLOW_BREAKOUT",
                "entry_placement": {"verdict": "LATE"},
            }],
        }),
        encoding="utf-8",
    )
    rej = _authorize(
        cp, "INFY", "PE", "INFY26DEC1600PE",
        lots=1, stop_loss_option=30.0, spot_stop_loss=1615.0, now_ist=market_dt,
    )
    assert rej["status"] == "REJECTED"
    assert "BREADTH_EXHAUSTION_VETO" in rej["reason"]

    # 2. Genuine bounce pullback (EMA_PULLBACK + AT_EXTREME) is allowed cleanly
    (tmp_path / "cockpit_briefing.json").write_text(
        _json.dumps({
            "generated_ts": time.time(),
            "six_generals": {"weighted_avg_chg_pct": -0.79},
            "market_breadth": {"ad_ratio": 0.20, "advances": 35, "declines": 175},
            "all_finalists": [{
                "symbol": "INFY",
                "setup_type": "EMA_PULLBACK",
                "entry_placement": {"verdict": "AT_EXTREME"},
            }],
        }),
        encoding="utf-8",
    )
    ok = _authorize(
        cp, "INFY", "PE", "INFY26DEC1600PE",
        lots=1, stop_loss_option=30.0, spot_stop_loss=1615.0, now_ist=market_dt,
    )
    assert ok["status"] == "OPENED_TRADE", ok


def test_trap_reversal_catches_vturn_without_chop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time
    from datetime import timedelta
    from execution.data.live_kite_feed import LiveMarketSnapshot, OptionStrikeData
    from tests.test_ai_trader_system import _make_test_cockpit, _patch_runtime_paths

    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 12, 29, 10, 15, tzinfo=IST)
    cp = _make_test_cockpit(tmp_path / "trap", now_dt=market_dt)
    cp._mc_engine = None
    cp._mc_engine_attempted = True

    # Build Dec 29 10:15 style V-turn: 35 steady warmup bars near 25348 -> 7-bar rally to 25429 -> 4-bar breakdown to 25344
    start_dt = datetime(2026, 12, 28, 12, 15, tzinfo=IST)
    bars: List[Dict[str, Any]] = []
    px = 25348.0
    for i in range(35):
        ts = (start_dt + timedelta(minutes=5 * i)).isoformat()
        c = px + (1.0 if i % 2 == 0 else -1.0)
        bars.append({"date": ts, "open": px, "high": max(px, c) + 4.0, "low": min(px, c) - 4.0, "close": c, "volume": 10000})
        px = c

    morning_dt = datetime(2026, 12, 29, 9, 20, tzinfo=IST)
    closes = [25358.0, 25372.0, 25390.0, 25408.0, 25420.0, 25425.0, 25422.0, 25398.0, 25376.0, 25356.0, 25344.0]
    highs = [25364.0, 25378.0, 25396.0, 25414.0, 25424.0, 25429.0, 25427.0, 25418.0, 25396.0, 25374.0, 25360.0]
    lows = [25350.0, 25364.0, 25382.0, 25400.0, 25410.0, 25416.0, 25412.0, 25392.0, 25370.0, 25350.0, 25340.0]
    for idx, (h, l, c) in enumerate(zip(highs, lows, closes)):
        ts = (morning_dt + timedelta(minutes=5 * idx)).isoformat()
        bars.append({"date": ts, "open": px, "high": h, "low": l, "close": c, "volume": 25000})
        px = c

    spot_now = 25344.0
    snap = LiveMarketSnapshot(
        symbol="NIFTY",
        spot_symbol="NSE:NIFTY 50",
        spot_price=spot_now,
        vwap_live=25372.0,
        prev_close=25390.0,
        lot_size=65,
        strike_step=50.0,
        expiry="2027-01-05",
        chain=[
            OptionStrikeData(
                strike=25350.0, call_oi=1000000, put_oi=1000000,
                call_ltp=110.0, put_ltp=125.0, call_change_oi=50000, put_change_oi=50000,
                call_volume=80000, put_volume=95000,
                call_bid=109.5, call_ask=110.0, put_bid=124.5, put_ask=125.0,
            ),
            OptionStrikeData(
                strike=25400.0, call_oi=1000000, put_oi=1000000,
                call_ltp=82.0, put_ltp=155.0, call_change_oi=50000, put_change_oi=50000,
                call_volume=90000, put_volume=85000,
                call_bid=81.5, call_ask=82.0, put_bid=154.5, put_ask=155.0,
            ),
        ],
        contract_map={(25350.0, "PE"): "NIFTY27JAN25350PE", (25400.0, "PE"): "NIFTY27JAN25400PE"},
        price_history=[float(b["close"]) for b in bars],
        volume_history=[int(b["volume"]) for b in bars],
        fetched_at=time.time(),
    )

    # 1. Bearish breadth (AD=0.65) + V-turn across VWAP & EMA9/EMA20 -> catches TRAP_REVERSAL even while ER < 0.25
    res_trap = cp.analyze_symbol_setup(
        "NIFTY", snapshot=snap, hist_bars=bars, macro_flow_ctx={"ad_ratio": 0.65},
    )
    assert res_trap is not None
    assert res_trap["bias"] == "PE"
    assert float(res_trap["technicals"]["efficiency_ratio"]) < 0.25
    assert res_trap["setup_type"] == "TRAP_REVERSAL"
    assert float(res_trap["score"]) >= 60.0

    # 2. Neutral midday chop (AD=1.16, Dec 28 style) must NOT falsely trigger TRAP_REVERSAL
    res_chop = cp.analyze_symbol_setup(
        "NIFTY", snapshot=snap, hist_bars=bars, macro_flow_ctx={"ad_ratio": 1.16},
    )
    assert res_chop is not None
    assert res_chop["setup_type"] == "WATCH"
    assert float(res_trap["score"]) >= float(res_chop["score"]) + 20.0

    # 3. Panic climax breadth (AD=0.22) must NOT promote TRAP_REVERSAL to chase the bottom
    res_climax = cp.analyze_symbol_setup(
        "NIFTY", snapshot=snap, hist_bars=bars, macro_flow_ctx={"ad_ratio": 0.22},
    )
    assert res_climax is not None
    assert res_climax["setup_type"] == "WATCH"




