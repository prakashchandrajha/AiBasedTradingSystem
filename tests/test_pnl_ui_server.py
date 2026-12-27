from __future__ import annotations

from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

import pytest

from execution.cockpit.pnl_ui_server import DEFAULT_DIST_DIR, PnlUiBridge, PnlUiHttpServer
from execution.cockpit.trader_cockpit import TraderCockpit
from execution.core.trading_policy import get_trading_policy
from execution.trade.paper_ledger import AIPaperLedger

IST = ZoneInfo("Asia/Kolkata")


class _MockFeed:
    def __init__(self, quotes: dict[str, dict[str, float]]) -> None:
        self.quotes = quotes
        self.calls = 0

    def fetch_contract_quotes(self, symbols: list[str]) -> dict[str, dict[str, float]]:
        self.calls += 1
        return {s: dict(self.quotes[s]) for s in symbols if s in self.quotes}


def _make_cockpit(tmp_path: Path, quotes: dict[str, dict[str, float]]) -> tuple[TraderCockpit, _MockFeed]:
    pol = replace(get_trading_policy(), target_venue="PAPER", spread_entry_enabled=True)
    ledger = AIPaperLedger(tmp_path / "ui_test.db")
    feed = _MockFeed(quotes)
    cp = TraderCockpit(
        policy=pol,
        ledger=ledger,
        feed=feed,
        now_fn=lambda: datetime(2026, 12, 28, 10, 30, tzinfo=IST),
    )
    return cp, feed


def test_pnl_ui_bridge_net_pnl_matches_ledger_and_executes_book_profit_and_exit(
    tmp_path: Path,
) -> None:
    cp, feed = _make_cockpit(
        tmp_path,
        {"NIFTY26DEC25500CE": {"ltp": 131.5, "bid": 131.0, "ask": 132.0, "mark": 131.0}},
    )
    tid1 = cp.ledger.open_trade(
        underlying="NIFTY",
        symbol="NIFTY26DEC25500CE",
        direction="BUY_CE",
        entry_price=110.0,
        stop_loss=95.0,
        target=155.0,
        lots=1,
        lot_size=65,
        thesis="UI net PnL test",
        source_tag="PAPER",
        entry_ts="2026-12-28T10:15:00+05:30",
    )

    bridge = PnlUiBridge(
        cockpit=cp,
        quote_cache_ttl_s=10.0,
        heartbeat_path=tmp_path / "missing_hb.json",
    )
    st1 = bridge.get_state()
    assert st1["has_open_trade"] is True
    assert st1["quote_live"] is True
    assert st1["venue"] == "PAPER"
    t_row = st1["open_trades"][0]
    assert t_row["trade_id"] == tid1
    assert t_row["live_mark"] == 131.0
    assert t_row["gross_pnl_inr"] == pytest.approx((131.0 - 110.0) * 65, abs=0.01)
    assert t_row["charges_inr"] > 45.0
    expected_net = round(t_row["gross_pnl_inr"] - t_row["charges_inr"], 2)
    assert t_row["net_pnl_inr"] == pytest.approx(expected_net, abs=0.01)
    assert st1["open_net_pnl_inr"] == pytest.approx(expected_net, abs=0.01)

    # Quote cache throttles rapid consecutive polls inside TTL
    st1_cached = bridge.get_state()
    assert st1_cached["open_net_pnl_inr"] == st1["open_net_pnl_inr"]
    assert feed.calls == 1

    # Book profit closes via TraderCockpit.manage_position and realizes exact same net PnL
    code, act_res = bridge.execute_action("BOOK_PROFIT", trade_id=tid1)
    assert code == 200
    assert act_res["ok"] is True
    assert act_res["result"]["status"] == "CLOSED"
    assert act_res["result"]["net_pnl"] == pytest.approx(expected_net, abs=0.01)
    assert act_res["state"]["has_open_trade"] is False
    assert act_res["state"]["today_realized_net_pnl_inr"] == pytest.approx(expected_net, abs=0.01)

    # Second click when already flat safely reports flat without error
    code2, flat_res = bridge.execute_action("EXIT")
    assert code2 == 200
    assert flat_res["ok"] is False
    assert flat_res["outcome"] == "flat"


def test_pnl_ui_http_server_routes_action_and_rejects_unsupported(tmp_path: Path) -> None:
    cp, feed = _make_cockpit(
        tmp_path,
        {"NIFTY26DEC25500PE": {"ltp": 98.0, "bid": 97.5, "ask": 98.5, "mark": 97.5}},
    )
    tid = cp.ledger.open_trade(
        underlying="NIFTY",
        symbol="NIFTY26DEC25500PE",
        direction="BUY_PE",
        entry_price=105.0,
        stop_loss=88.0,
        target=135.0,
        lots=1,
        lot_size=65,
        thesis="UI HTTP exit test",
        source_tag="PAPER",
        entry_ts="2026-12-28T10:15:00+05:30",
    )

    bridge = PnlUiBridge(cockpit=cp, quote_cache_ttl_s=0.0)
    srv = PnlUiHttpServer(host="127.0.0.1", port=0, bridge=bridge, dist_dir=DEFAULT_DIST_DIR)
    srv.start(blocking=False)
    base_url = f"http://127.0.0.1:{srv.actual_port}"
    try:
        with urllib.request.urlopen(f"{base_url}/api/state", timeout=3) as resp:
            st = json.loads(resp.read().decode("utf-8"))
        assert st["has_open_trade"] is True
        assert st["open_net_pnl_inr"] < 0.0  # -7.5 * 65 minus charges

        if (DEFAULT_DIST_DIR / "index.html").is_file():
            with urllib.request.urlopen(f"{base_url}/", timeout=3) as resp:
                html = resp.read().decode("utf-8")
            assert "<div id=\"root\"></div>" in html

        # Unsupported action returns 400
        bad_req = urllib.request.Request(
            f"{base_url}/api/action",
            data=json.dumps({"action": "TRAIL_SL"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(bad_req, timeout=3)
        assert exc_info.value.code == 400

        # Stale/offline quote keeps fallback cleanly flagged without crashing
        feed.quotes.clear()
        with urllib.request.urlopen(f"{base_url}/api/state", timeout=3) as resp:
            stale_st = json.loads(resp.read().decode("utf-8"))
        assert stale_st["quote_live"] is False
        assert stale_st["open_trades"][0]["live_mark"] == 97.5

        # Restore quote and execute EXIT via HTTP POST
        feed.quotes["NIFTY26DEC25500PE"] = {"ltp": 97.5, "bid": 97.5, "ask": 98.0, "mark": 97.5}
        ok_req = urllib.request.Request(
            f"{base_url}/api/action",
            data=json.dumps({"action": "EXIT", "trade_id": tid}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(ok_req, timeout=3) as resp:
            ex_res = json.loads(resp.read().decode("utf-8"))
        assert ex_res["ok"] is True
        assert ex_res["action"] == "EXIT"
        assert ex_res["state"]["has_open_trade"] is False
        assert cp.ledger.get_open_trades() == []
    finally:
        srv.stop()


def test_pnl_ui_blocks_cross_origin_csrf_and_zero_bid_quote_live(tmp_path: Path) -> None:
    cp, _ = _make_cockpit(
        tmp_path,
        {"NIFTY26DEC25500PE": {"ltp": 0.0, "bid": 0.0, "ask": 100.0, "mark": 0.0}},
    )
    tid = cp.ledger.open_trade(
        underlying="NIFTY",
        symbol="NIFTY26DEC25500PE",
        direction="PE",
        entry_price=105.0,
        stop_loss=85.0,
        target=150.0,
        lots=1,
        lot_size=65,
        thesis="UI CSRF and quote_live regression test",
        entry_ts="2026-12-28T10:15:00+05:30",
    )

    bridge = PnlUiBridge(cockpit=cp, quote_cache_ttl_s=0.0)
    srv = PnlUiHttpServer(host="127.0.0.1", port=0, bridge=bridge, dist_dir=DEFAULT_DIST_DIR)
    srv.start(blocking=False)
    try:
        base_url = f"http://127.0.0.1:{srv.actual_port}"
        with urllib.request.urlopen(f"{base_url}/api/state", timeout=3) as resp:
            st = json.loads(resp.read().decode("utf-8"))
        assert st["has_open_trade"] is True
        assert st["quote_live"] is False

        evil_origin_req = urllib.request.Request(
            f"{base_url}/api/action",
            data=json.dumps({"action": "EXIT", "trade_id": tid}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_origin:
            urllib.request.urlopen(evil_origin_req, timeout=3)
        assert exc_origin.value.code == 403

        evil_referer_req = urllib.request.Request(
            f"{base_url}/api/action",
            data=json.dumps({"action": "EXIT", "trade_id": tid}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Referer": "https://evil.example/csrf.html"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_ref:
            urllib.request.urlopen(evil_referer_req, timeout=3)
        assert exc_ref.value.code == 403

        ok_req = urllib.request.Request(
            f"{base_url}/api/action",
            data=json.dumps({"action": "EXIT", "trade_id": tid}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Origin": f"http://localhost:{srv.actual_port}"},
            method="POST",
        )
        with urllib.request.urlopen(ok_req, timeout=3) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        assert res["ok"] is True
        assert cp.ledger.get_open_trades() == []

        # Non-integer trade_id returns clean 400 JSON instead of unhandled 500
        bad_tid_req = urllib.request.Request(
            f"{base_url}/api/action",
            data=json.dumps({"action": "EXIT", "trade_id": "abc"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Origin": f"http://localhost:{srv.actual_port}"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_bad:
            urllib.request.urlopen(bad_tid_req, timeout=3)
        assert exc_bad.value.code == 400
    finally:
        srv.stop()

    # PARTIAL_BOOKED action maps outcome='partial_booked' in execute_action
    tid2 = cp.ledger.open_trade(
        underlying="NIFTY", symbol="NIFTY26DEC25500CE", direction="BUY_CE",
        entry_price=100.0, stop_loss=80.0, target=160.0, lots=2, lot_size=65,
        thesis="Partial outcome test", source_tag="PAPER", entry_ts="2026-12-28T11:00:00+05:30",
    )
    cp.feed.quotes["NIFTY26DEC25500CE"] = {"ltp": 130.0, "bid": 129.5, "ask": 130.5, "mark": 129.5}
    cp.manage_position_orig = cp.manage_position  # type: ignore[attr-defined]
    cp.manage_position = lambda *_a, **_k: {"status": "PARTIAL_BOOKED", "closed_lots": 1}  # type: ignore[method-assign]
    code_p, res_p = bridge.execute_action("EXIT", trade_id=tid2)
    assert code_p == 200 and res_p["outcome"] == "partial_booked"
