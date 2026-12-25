#!/usr/bin/env python3
"""Tests for Commit D: get_state_card(), unread-first check_alerts, max_2m_rank MCP param, derived clock minutes."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path

import pytest

import mcp_server
from execution.cockpit import session_context, trader_cockpit
from execution.cockpit.trader_cockpit import IST, check_alerts
from execution.core.trading_policy import get_trading_policy
from execution.trade.broker_execution import PaperExecutionBroker
from execution.trade.paper_ledger import AIPaperLedger


def test_check_alerts_prioritizes_unread_errors_and_counts_severities(tmp_path: Path) -> None:
    ap = tmp_path / "alerts.jsonl"
    rows = [
        {"level": "INFO", "code": "OLD_READ", "message": "already read"},
        {"level": "ERROR", "code": "CRITICAL_SL", "message": "SL-L failed"},
    ] + [{"level": "WARN", "code": "NOISE", "message": f"warn {i}"} for i in range(10)]
    ap.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    (tmp_path / "alerts_cursor.json").write_text(json.dumps({"last_read_line": 1}), encoding="utf-8")

    res = check_alerts(mark_read=False, limit=4, alerts_path=ap)
    assert res["unread_count"] == 11
    assert res["unread_severity_counts"]["ERROR"] == 1
    assert res["unread_severity_counts"]["WARN"] == 10
    codes = [a["code"] for a in res["alerts"]]
    assert "CRITICAL_SL" in codes


def test_get_state_card_mcp_and_derived_clock_minutes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trader_cockpit, "ALERTS_LOG_PATH", tmp_path / "alerts.jsonl")
    monkeypatch.setattr(trader_cockpit, "BRIEFING_CACHE_PATH", tmp_path / "briefing.json")
    monkeypatch.setattr(trader_cockpit, "SAFE_MODE_PATH", tmp_path / "safe.json")
    monkeypatch.setattr(trader_cockpit, "RECONCILIATION_REQUIRED_PATH", tmp_path / "rec.json")
    monkeypatch.setattr("execution.trade.armed_triggers.DEFAULT_TRIGGERS_PATH", tmp_path / "triggers.json")

    led = AIPaperLedger(tmp_path / "sc.db")
    led.log_cio_decision(action="STAND_ASIDE", underlying="NIFTY", contract="NIFTY", reasoning="Chop test")

    class _StubDhan:
        def get_cached_iv_history(self, sym: str):
            return [0.15] * 65

        def get_iv_cache_meta(self, sym: str, today=None, max_age_days=3):
            return {"symbol": sym, "sessions": 65, "last_date": "2026-12-22", "age_days": 2, "stale": False}

    class _StubCockpit:
        policy = get_trading_policy()
        ledger = led
        broker = PaperExecutionBroker(led)
        dhan_feed = _StubDhan()

        def _current_ist(self):
            return datetime(2026, 12, 24, 14, 0, tzinfo=IST)

    mcp_server.set_cockpit(_StubCockpit())  # type: ignore[arg-type]
    try:
        tools = {t.name for t in asyncio.run(mcp_server.mcp.list_tools())}
        assert "get_state_card" in tools
        card = json.loads(mcp_server.get_state_card())
        assert card["target_venue"] == "PAPER"
        assert card["running_broker"] == "PaperExecutionBroker"
        assert card["venue_broker_mismatch"] is None
        assert card["clock_minutes"]["minutes_to_entry_cutoff"] == 40
        assert card["clock_minutes"]["minutes_to_eod_square_off"] == 85
        assert card["clock_minutes"]["zero_dte_1455_flat_implemented"] is False
        assert card["freshness"]["iv_last_date"] == "2026-12-22"
        assert card["freshness"]["ofi_status"] == "OFI_OFFLINE"
        assert len(card["last_decisions"]) == 1

        raw_arm = mcp_server.arm_trigger(
            symbol="NIFTY",
            direction="CE",
            spot_condition="GTE",
            spot_trigger=25450.0,
            contract="NIFTY27JAN25450CE",
            max_2m_rank=0.80,
            thesis="Test max_2m_rank passthrough",
        )
        arm = json.loads(raw_arm)
        assert arm["status"] == "ARMED"
        assert arm["trigger"]["max_2m_rank"] == 0.8
    finally:
        mcp_server.set_cockpit(None)
