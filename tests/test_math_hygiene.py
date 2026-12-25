#!/usr/bin/env python3
"""Tests for Commit E: measured ATR->sigma helper (0.72), IV staleness metadata, pulse horizon label, entry_context_json."""
from __future__ import annotations

import json
import math
from datetime import date, datetime
from pathlib import Path

import pytest

from execution.analytics import position_math
from execution.cockpit import cio_helper, trader_cockpit
from execution.cockpit.trader_cockpit import IST
from execution.core.trading_policy import get_trading_policy
from execution.data.dhan_feed import DhanFeed
from execution.trade.broker_execution import PaperExecutionBroker
from execution.trade.paper_ledger import AIPaperLedger


def test_measured_sigma_helper_replaces_1_2533_bug() -> None:
    assert position_math.ATR_TO_SIGMA_MEASURED == pytest.approx(0.72, abs=1e-6)
    assert position_math.spot_sigma_15m_from_atr(42.0) == pytest.approx(42.0 * 0.72, abs=1e-6)
    ann = position_math.described_sigma_annual(42.0, 25400.0)
    expected = ((42.0 * 0.72) * math.sqrt(25.0) / 25400.0) * math.sqrt(252.0)
    assert ann == pytest.approx(expected, rel=1e-6)


def test_dhan_iv_cache_meta_reports_staleness(tmp_path: Path) -> None:
    df = DhanFeed(client_id="111", access_token="tok", iv_cache_dir=tmp_path)
    p = tmp_path / "NIFTY_iv_history.json"
    p.write_text(
        json.dumps({"symbol": "NIFTY", "sessions": 2, "daily_iv": {"2026-12-19": 0.14, "2026-12-20": 0.15}}),
        encoding="utf-8",
    )
    stale_meta = df.get_iv_cache_meta("NIFTY", today=date(2026, 12, 25), max_age_days=3)
    assert stale_meta["sessions"] == 2
    assert stale_meta["last_date"] == "2026-12-20"
    assert stale_meta["age_days"] == 5
    assert stale_meta["stale"] is True

    fresh_meta = df.get_iv_cache_meta("NIFTY", today=date(2026, 12, 22), max_age_days=3)
    assert fresh_meta["stale"] is False


def test_pulse_hides_default_375m_ev_and_shows_short_horizon() -> None:
    base_rep = {
        "session": {"hhmm_ist": "10:00", "phase": "MORNING_FLOW", "expiry_regime": "NORMAL", "eod_square_off_hhmm": "15:25", "is_expiry_day": False},
        "telemetry_macro": {"india_vix": 13.5, "pulse_fresh": False, "dhan_ofi_status": "OFI_OFFLINE"},
        "six_generals": {"regime": "NEUTRAL", "weighted_avg_chg_pct": 0.0, "above_vwap_count": "4/8"},
        "market_breadth": {"advances": 100, "declines": 100, "ad_ratio": 1.0},
        "pnl": {"today_realized_pnl_inr": 0.0, "total_unrealized_pnl_inr": 0.0, "combined_daily_pnl_inr": 0.0, "cooldown_half_limit_inr": -1250.0, "daily_loss_limit_inr": 2500.0, "remaining_budget_inr": 20000.0},
        "armed_triggers": [],
        "recent_alerts": [],
        "unread_alerts": 0,
        "open_trades": [{
            "trade_id": 1, "symbol": "NIFTY27JAN25400CE", "direction": "CE", "lots": 1, "quantity": 65,
            "entry_price": 140.0, "live_mark": 142.0, "unrealized_pnl_inr": 130.0, "unrealized_pct": 1.4,
            "stop_loss": 120.0, "target": 180.0, "live_spot": 25400.0, "spot_stop_loss": 25350.0,
            "minutes_open": 5, "trailing_guidance": {}, "setup_snapshot": {},
            "position_math": {
                "status": "OK", "horizon_minutes": 375.0, "ev_hold_inr": -180.0,
                "p_first_required": 0.45, "p_first_target": 0.40, "conviction_gap_pct": -5.0,
                "theta_burn_inr_per_hour": 12.0, "theta_budget_minutes": 60.0,
                "one_sigma_option_move_pts": 10.0, "stop_distance_in_noise_units": 2.0,
                "distance_to_target_atr": 1.5, "r_multiple_open": 0.1,
            },
        }],
    }
    txt_long = cio_helper._format_pulse_text(base_rep)
    assert "EV@0drift" not in txt_long
    assert "OFI_Z=OFI_OFFLINE" in txt_long

    base_rep["open_trades"][0]["position_math"]["horizon_minutes"] = 90.0
    txt_short = cio_helper._format_pulse_text(base_rep)
    assert "EV@0drift(90m)=" in txt_short


def test_authorize_entry_populates_enriched_entry_context_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trader_cockpit, "ALERTS_LOG_PATH", tmp_path / "alerts.jsonl")
    monkeypatch.setattr(trader_cockpit, "SAFE_MODE_PATH", tmp_path / "safe.json")
    monkeypatch.setattr(trader_cockpit, "RECONCILIATION_REQUIRED_PATH", tmp_path / "rec.json")
    monkeypatch.setattr(trader_cockpit, "BRIEFING_CACHE_PATH", tmp_path / "briefing.json")
    (tmp_path / "briefing.json").write_text(
        json.dumps({"telemetry_macro": {"dhan_ofi_status": "OFI_OFFLINE"}}), encoding="utf-8"
    )

    class _Feed:
        def get_symbol_meta(self, sym: str):
            return {"symbol": sym, "lot_size": 65, "expiry": "2027-01-25", "dte_days": 20}

        def fetch_spot_ltps(self, syms):
            return {s: 25400.0 for s in syms}

        def fetch_contract_quotes(self, syms):
            return {c: {"bid": 139.8, "ask": 140.0, "ltp": 140.0, "spread_pct": 0.14} for c in syms}

        def fetch_historical_5m_bars(self, sym, days=2, use_cache=True):
            return []

    class _Tel:
        def get_open_symbols(self):
            return []

        def read_pulse(self):
            return None

    led = AIPaperLedger(tmp_path / "ctx.db")
    cp = trader_cockpit.TraderCockpit(
        feed=_Feed(),  # type: ignore[arg-type]
        ledger=led,
        broker=PaperExecutionBroker(led),
        telemetry_engine=_Tel(),  # type: ignore[arg-type]
        policy=get_trading_policy(),
    )
    cp._current_ist = lambda: datetime(2026, 12, 24, 10, 15, tzinfo=IST)  # type: ignore[method-assign]
    cp._get_mc_engine = lambda: None  # type: ignore[method-assign]

    res = cp.authorize_entry(
        symbol="NIFTY", direction="CE", contract="NIFTY27JAN25400CE",
        lots=1, stop_loss_option=115.0, spot_stop_loss=25350.0,
        thesis="Breakout above VWAP with strong sector flow; invalidation below 25350.",
    )
    assert res["status"] == "OPENED_TRADE"
    row = led.get_open_trades()[0]
    ctx = json.loads(row["entry_context_json"])
    assert ctx["ofi_status"] == "OFI_OFFLINE"
    assert ctx["phase"] == "MORNING_FLOW"
    assert ctx["thesis_chars"] >= 40
    assert ctx["max_risk_inr"] == 1625.0
