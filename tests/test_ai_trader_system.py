#!/usr/bin/env python3
"""
End-to-end offline tests for the Master/Slave AI Trader architecture:
- modules/desk 2026 friction + DeskBridge fallback + multi-table collision detection
- modules/varuma verified official NSE MCP helpers
- screener_bridge (:8776 HTTP queue + fundamental/news risk scoring)
- armed_triggers (CE/PE barrier triggers, ask/short-bid slippage veto, TTL expiry)
- trader_cockpit (CAS clock, Stage1->Stage2 COILED_READY briefing, inspect_symbol,
  authorize_entry safety vetoes + vertical spreads, manage_position, log_stand_aside)
- guardian (Option SL, Spot SL, E-5 delivery protection, CAS EOD square-off, triggers)
- mcp_server (FastMCP tool registration & tool calls via async API)
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import threading
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXECUTION_DIR = PROJECT_ROOT / "execution"
REPO_ROOT = PROJECT_ROOT.parent
for _p in (str(REPO_ROOT), str(PROJECT_ROOT), str(EXECUTION_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import armed_triggers
from broker_execution import PaperExecutionBroker
import guardian
from live_kite_feed import LiveMarketSnapshot
import mcp_server
from options_analytics import OptionStrikeData
from paper_ledger import AIPaperLedger
import screener_bridge
import trader_cockpit
from trader_cockpit import TraderCockpit
from trading_policy import TradingPolicy, get_trading_policy

from modules.desk.engine import DeskTelemetryEngine
from modules.varuma.engine import NseOfficialMcpClient, VarumaCandidate, VarumaSelectionResult

IST = ZoneInfo("Asia/Kolkata")


# ==============================================================================
# Fixtures & Fakes
# ==============================================================================

class _FakeBridge:
    def __init__(self, pulse: Optional[Dict[str, Any]] = None, open_positions: Optional[List[Dict[str, Any]]] = None) -> None:
        self._pulse = pulse or {
            "status": "OK",
            "timestamp": time.time(),
            "india_vix": 14.2,
            "nifty_ltp": 24500.0,
            "banknifty_ltp": 52100.0,
            "macro_regime": "BULLISH_SQUEEZE",
            "macro_confidence": 0.72,
            "daily_regime": {"regime": "EXPANSION"},
            "frontier": {"net_gex": 12.5},
            "journal": {"aggressor_imb_z": 1.4},
        }
        self._open_positions = open_positions or []
        self.reader = None

    def get_market_pulse(self) -> Dict[str, Any]:
        return dict(self._pulse)

    def get_open_positions(self) -> List[Dict[str, Any]]:
        return list(self._open_positions)

    def get_daily_regime(self) -> Dict[str, Any]:
        return {"regime": "TREND_UP", "vix": 14.2}

    def get_morning_intel(self) -> Dict[str, Any]:
        return {"bias": "MILD_BULLISH", "fii_net_cr": 850.0}


class _FakeFeed:
    def __init__(
        self,
        universe: Optional[List[str]] = None,
        expiry: str = "2026-12-31",
        lot_size: int = 250,
    ) -> None:
        self._universe = universe or ["RELIANCE", "INFY"]
        self.expiry = expiry
        self.lot_size = lot_size
        self.spot_ltps: Dict[str, float] = {"RELIANCE": 1300.0, "INFY": 1600.0, "NIFTY": 24500.0, "BANKNIFTY": 52100.0}
        self.contract_quotes: Dict[str, Dict[str, Any]] = {
            "RELIANCE26DEC1300CE": {"ltp": 42.0, "bid": 41.8, "ask": 42.2, "mark": 42.0, "oi": 500000, "volume": 12000},
            "RELIANCE26DEC1320CE": {"ltp": 29.0, "bid": 28.8, "ask": 29.2, "mark": 29.0, "oi": 600000, "volume": 15000},
            "INFY26DEC1600PE": {"ltp": 36.0, "bid": 35.8, "ask": 36.2, "mark": 36.0, "oi": 450000, "volume": 9000},
            "NIFTY26DEC24500CE": {"ltp": 110.0, "bid": 109.5, "ask": 110.5, "mark": 110.0, "oi": 2000000, "volume": 500000},
        }

    def get_full_fno_universe(self, include_indices: bool = False) -> List[str]:
        return list(self._universe)

    def get_symbol_meta(self, symbol: str) -> Dict[str, Any]:
        sym = symbol.upper()
        is_idx = sym in ("NIFTY", "BANKNIFTY")
        return {
            "symbol": sym,
            "spot_symbol": f"NSE:{sym}",
            "spot_token": 1001,
            "expiry": self.expiry,
            "dte_days": 10,
            "lot_size": 75 if sym == "NIFTY" else self.lot_size,
            "strike_step": 50.0 if sym == "NIFTY" else 20.0,
        }

    def fetch_live_market_breadth(self, universe: List[str]) -> Dict[str, Any]:
        return {
            "status": "LIVE_KITE_BATCH",
            "advances": 135,
            "declines": 65,
            "unchanged": 24,
            "ad_ratio": 2.08,
            "indices": {
                "NIFTY 50": {"ltp": 24500.0, "prev_close": 24410.0, "chg_pct": 0.37},
                "NIFTY BANK": {"ltp": 52100.0, "prev_close": 51900.0, "chg_pct": 0.39},
                "INDIA VIX": {"ltp": 14.2, "prev_close": 14.5, "chg_pct": -2.07},
            },
            "stock_moves": [
                {"symbol": "RELIANCE", "ltp": 1300.0, "prev_close": 1295.0, "chg_pct": 0.39, "vwap": 1299.5, "above_vwap": True, "volume": 250000, "turnover_cr": 32.5, "spot_l1_imb": 0.42},
                {"symbol": "INFY", "ltp": 1600.0, "prev_close": 1598.0, "chg_pct": 0.13, "vwap": 1600.0, "above_vwap": True, "volume": 120000, "turnover_cr": 19.2, "spot_l1_imb": 0.12},
            ],
        }

    def fetch_spot_and_option_chain(self, symbol: str, num_strikes: int = 6) -> Optional[LiveMarketSnapshot]:
        sym = symbol.upper()
        spot = self.spot_ltps.get(sym, 1300.0)
        step = 50.0 if sym == "NIFTY" else 20.0
        base = round(spot / step) * step
        # Create tightly coiled 45-bar equilibrium series (Ribbon W <= 0.35 ATR, Z_VWAP <= 1.2)
        prices = [spot + ((i % 4 - 1.5) * 0.15) for i in range(44)] + [spot]
        highs = [p + 1.0 for p in prices]
        lows = [p - 1.0 for p in prices]
        vols = [5000] * len(prices)

        chain = []
        cmap = {}
        for k_idx in range(-2, 4):
            strike = base + (k_idx * step)
            c_sym = f"{sym}26DEC{int(strike)}CE"
            p_sym = f"{sym}26DEC{int(strike)}PE"
            cmap[(strike, "CE")] = c_sym
            cmap[(strike, "PE")] = p_sym
            call_oi = 1200000 if k_idx == 2 else (200000 + abs(k_idx) * 20000)
            put_oi = 1400000 if k_idx == -2 else (220000 + abs(k_idx) * 20000)
            c_chg = -15000 if k_idx in (0, 1) else 5000
            p_chg = 25000 if k_idx in (-1, 0) else 3000
            chain.append(
                OptionStrikeData(
                    strike=strike,
                    call_oi=call_oi,
                    put_oi=put_oi,
                    call_ltp=max(5.0, 42.0 - k_idx * 10.0),
                    put_ltp=max(5.0, 40.0 + k_idx * 10.0),
                    call_change_oi=c_chg,
                    put_change_oi=p_chg,
                    call_volume=25000,
                    put_volume=24000,
                    call_bid=max(4.8, 41.8 - k_idx * 10.0),
                    call_ask=max(5.2, 42.2 - k_idx * 10.0),
                    put_bid=max(4.8, 39.8 + k_idx * 10.0),
                    put_ask=max(5.2, 40.2 + k_idx * 10.0),
                )
            )

        return LiveMarketSnapshot(
            symbol=sym,
            spot_symbol=f"NSE:{sym}",
            spot_price=spot,
            vwap_live=spot,
            prev_close=spot - 4.0,
            lot_size=75 if sym == "NIFTY" else self.lot_size,
            strike_step=step,
            expiry=self.expiry,
            chain=chain,
            contract_map=cmap,
            price_history=prices,
            volume_history=vols,
            fetched_at=time.time(),
            high_history=highs,
            low_history=lows,
        )

    def fetch_historical_5m_bars(self, symbol: str, days: int = 15, use_cache: bool = True) -> List[Dict[str, Any]]:
        return []

    def fetch_contract_quotes(self, tradingsymbols: List[str]) -> Dict[str, Dict[str, Any]]:
        return {s: dict(self.contract_quotes[s]) for s in tradingsymbols if s in self.contract_quotes}

    def fetch_spot_ltps(self, underlyings: List[str]) -> Dict[str, float]:
        return {u: self.spot_ltps[u] for u in underlyings if u in self.spot_ltps}


class _FakeVaruma:
    def scan(self, allow_live_call_auction: bool = False) -> VarumaSelectionResult:
        c = VarumaCandidate(
            symbol="RELIANCE",
            direction="CE",
            ltp=1300.0,
            prev_close=1295.0,
            gap_pct=0.39,
            delivery_pct=62.5,
            delivery_value_cr=480.0,
            ato_value_cr=3.2,
            conviction_score=82.0,
        )
        return VarumaSelectionResult(
            status="SUCCESS",
            trade_date="2026-11-30",
            regime="BULLISH",
            total_universe_scanned=100,
            eligible_count=1,
            top_candidates=[c],
            formatted_report="RELIANCE CE 82.0",
        )


class _FakeNseMcp:
    def get_open_bell(self) -> Dict[str, Any]:
        return {"status": "OPEN", "breadth": "POSITIVE"}

    def get_call_auction(self, limit: int = 30) -> Dict[str, Any]:
        return {"stocks": ["RELIANCE"]}

    def get_index_movers(self) -> Dict[str, Any]:
        return {"gainers": [{"index": "NIFTY ENERGY", "pctChange": 1.2}]}

    def get_live_indices(self, group: str = "sectoral") -> Dict[str, Any]:
        return {"data": [{"index": "NIFTY ENERGY", "percentChange": 1.2}]}

    def get_market_movers(self, index_name: str = "", limit: int = 15) -> Dict[str, Any]:
        return {"gainers": ["RELIANCE"]}

    def get_market_mood(self) -> Dict[str, Any]:
        return {"mood": "RISK_ON"}

    def get_stock_quote(self, symbol: str) -> Dict[str, Any]:
        return {"symbol": symbol, "lastPrice": 1300.0}

    def get_stock_vs_index(self, symbol: str) -> Dict[str, Any]:
        return {"symbol": symbol, "outperformance_pct": 1.4}

    def get_volume_analysis(self, symbol: str, days: int = 20) -> Dict[str, Any]:
        return {"symbol": symbol, "avg_delivery_pct": 61.2}

    def get_corporate_actions(self, symbol: str) -> Dict[str, Any]:
        return {"actions": []}

    def get_52w_range(self, symbol: str) -> Dict[str, Any]:
        return {"high52": 1450.0, "low52": 1150.0}


def _patch_runtime_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(trader_cockpit, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(trader_cockpit, "BRIEFING_CACHE_PATH", tmp_path / "cockpit_briefing.json")
    monkeypatch.setattr(trader_cockpit, "MORNING_PREP_PATH", tmp_path / "morning_prep.json")
    monkeypatch.setattr(trader_cockpit, "NSE_MOVERS_CACHE_PATH", tmp_path / "nse_movers_cache.json")
    monkeypatch.setattr(trader_cockpit, "ALERTS_LOG_PATH", tmp_path / "alerts.jsonl")
    monkeypatch.setattr(trader_cockpit, "ALERTS_CURSOR_PATH", tmp_path / "alerts_cursor.json")
    monkeypatch.setattr(armed_triggers, "DEFAULT_TRIGGERS_PATH", tmp_path / "armed_triggers.json")
    monkeypatch.setattr(screener_bridge, "DEFAULT_INTEL_PATH", tmp_path / "screener_intelligence.json")
    monkeypatch.setattr(guardian, "HEARTBEAT_PATH", tmp_path / "guardian_heartbeat.json")


def _make_test_cockpit(
    tmp_path: Path,
    now_dt: Optional[datetime] = None,
    bridge: Optional[_FakeBridge] = None,
    feed: Optional[_FakeFeed] = None,
    policy: Optional[TradingPolicy] = None,
) -> TraderCockpit:
    pol = policy or get_trading_policy()
    br = bridge or _FakeBridge()
    fd = feed or _FakeFeed()
    led = AIPaperLedger(db_path=tmp_path / "test_ledger.db")
    broker = PaperExecutionBroker(ledger=led, feed=fd)
    desk_eng = DeskTelemetryEngine(
        pulse_path=None,
        master_db_path=tmp_path / "no_desk.db",
        max_pulse_age_seconds=15.0,
        bridge=br,
    )
    # Prevent reading real /dev/shm pulse in isolated unit test
    desk_eng.DEFAULT_SHM_LOCATIONS = [tmp_path / "missing_shm.json"]
    desk_eng.DEFAULT_MASTER_DB_PATHS = [tmp_path / "missing_master.db"]
    return TraderCockpit(
        policy=pol,
        ledger=led,
        feed=fd,
        broker=broker,
        bridge=br,
        desk_engine=desk_eng,
        varuma=_FakeVaruma(),
        nse_mcp=_FakeNseMcp(),
        desk_solver=None,
        now_fn=(lambda: now_dt) if now_dt else None,
    )


# ==============================================================================
# 1. modules/desk & modules/varuma Extensions
# ==============================================================================

def test_desk_2026_friction_bridge_fallback_and_paper_trades_collision(tmp_path: Path) -> None:
    db_path = tmp_path / "smart.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE paper_trades (ticker TEXT, status TEXT)")
    conn.execute("INSERT INTO paper_trades VALUES ('HDFCBANK', 'OPEN')")
    conn.commit()
    conn.close()

    bridge = _FakeBridge(open_positions=[{"underlying": "ICICIBANK"}])
    eng = DeskTelemetryEngine(
        pulse_path=None,
        master_db_path=db_path,
        max_pulse_age_seconds=15.0,
        bridge=bridge,
    )
    eng.DEFAULT_SHM_LOCATIONS = [tmp_path / "absent.json"]

    # Calculate April 2026 friction: 0.15% STT sell, 0.03553% NSE txn, Rs 40 brokerage
    f26 = eng.calculate_friction_2026(100.0, 120.0, 500)
    assert f26.brokerage == 40.0
    assert f26.stt == round(60000.0 * 0.0015, 2)  # 90.0
    assert f26.exchange_charges == round(110000.0 * 0.0003553, 2)

    pulse = eng.read_pulse(now_timestamp=bridge._pulse["timestamp"] + 1.0)
    assert pulse.is_fresh is True
    assert pulse.nifty_ltp == 24500.0
    assert set(pulse.open_desk_symbols) == {"HDFCBANK", "ICICIBANK"}

    # Explicit non-existent pulse_path override MUST still fail closed (no bridge fallback)
    eng_strict = DeskTelemetryEngine(pulse_path=tmp_path / "does_not_exist.json", bridge=bridge)
    eng_strict.DEFAULT_SHM_LOCATIONS = [tmp_path / "absent.json"]
    assert eng_strict.read_pulse().is_fresh is False


def test_varuma_expanded_nse_mcp_client_methods(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[tuple] = []
    client = NseOfficialMcpClient()

    def _fake_call(url: str, tool: str, args: Dict[str, Any]) -> Dict[str, Any]:
        calls.append((url, tool, args))
        return {"ok": True, "tool": tool}

    monkeypatch.setattr(client, "call_tool", _fake_call)
    client.get_call_auction(limit=50, symbol_filter="REL")
    client.get_live_indices(group="sectoral", name_filter="IT")
    client.get_market_movers(index_name="NIFTY", limit=10)
    client.get_index_movers(date="today", period="1D", n=12, scope="equity")
    client.get_stock_vs_index("infy", index_name="Nifty IT", months=3)
    client.get_volume_analysis("tcs", days=20)
    client.get_corporate_actions("reliance")
    client.get_volatility("sbin", days=30)
    client.get_market_mood()

    names = [t for _, t, _ in calls]
    assert "cm_get_call_auction_stocks" in names
    assert "cm_get_live_indices" in names
    assert "nse_get_market_movers" in names
    assert "get_index_movers" in names
    assert "get_stock_vs_index" in names
    assert "get_volume_analysis" in names
    assert "get_corporate_actions" in names
    assert "get_volatility" in names
    assert "get_market_mood" in names


# ==============================================================================
# 2. Screener Bridge (:8776) HTTP Queue & Scoring
# ==============================================================================

def test_screener_bridge_http_roundtrip_and_risk_scoring(tmp_path: Path) -> None:
    intel_path = tmp_path / "screener_intel.json"
    srv = screener_bridge.start_screener_server(host="127.0.0.1", port=0, intel_path=intel_path, blocking=False)
    port = srv.actual_port
    try:
        # Mock Chrome Extension background worker polling /jobs/next & posting /jobs/{id}/result
        stop_flag = threading.Event()

        def _fake_extension() -> None:
            while not stop_flag.is_set():
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/jobs/next", timeout=1.0) as resp:
                        if resp.status == 204:
                            time.sleep(0.03)
                            continue
                        job = json.loads(resp.read().decode())["job"]
                    res_payload = {
                        "result": {
                            "job_id": job["id"],
                            "job_type": job["job_type"],
                            "symbol": job["symbol"],
                            "url": job["url"],
                            "title": f"{job['symbol']} Ltd - Screener",
                            "ratios": {"ROCE": "24.5%", "Debt to equity": "0.18", "Sales growth": "21%", "Profit growth": "28%", "Pledged percentage": "0%"},
                            "announcements": [{"title": "Company announces major order win and capacity expansion"}],
                            "raw_text": "Strong quarterly growth",
                        }
                    }
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/jobs/{job['id']}/result",
                        data=json.dumps(res_payload).encode(),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    urllib.request.urlopen(req, timeout=2.0).read()
                except Exception:
                    time.sleep(0.03)

        th = threading.Thread(target=_fake_extension, daemon=True)
        th.start()
        # Give extension thread one poll to register extension_connected=True
        time.sleep(0.12)

        res = screener_bridge.query_company("BEL", host="127.0.0.1", port=port, timeout_s=5.0, intel_path=intel_path)
        stop_flag.set()
        th.join(timeout=1.0)

        assert res["source"] == "LIVE_SCREENER_EXTENSION"
        snap = res["company_snapshot"]
        assert snap["symbol"] == "BEL"
        assert snap["bot_score"] >= 75.0
        assert snap["risk_bucket"] == "LOW_RISK"
        assert intel_path.exists()

        # Verify toxic regulatory filing flags as BLOCKED
        toxic = screener_bridge.score_company_capture(
            "TOXIC",
            {
                "ratios": {"Pledged percentage": "62%", "Debt to equity": "2.4"},
                "announcements": ["SEBI forensic audit and promoter pledge invoked"],
            },
        )
        assert toxic["risk_bucket"] == "BLOCKED"
        assert toxic["position_size_multiplier"] == 0.0
    finally:
        srv.stop()


# ==============================================================================
# 3. Armed Spot-Barrier Triggers
# ==============================================================================

def test_armed_triggers_ce_pe_slippage_and_ttl(tmp_path: Path) -> None:
    tpath = tmp_path / "triggers.json"
    t0 = 1_800_000_000.0

    # 1. Arm CE >= 1305 with max_ask 43.0
    r1 = armed_triggers.arm_trigger(
        symbol="RELIANCE",
        direction="CE",
        spot_condition="GTE",
        spot_trigger=1305.0,
        contract="RELIANCE26DEC1300CE",
        lots=1,
        max_ask_price=43.0,
        stop_loss_option=34.0,
        spot_stop_loss=1295.0,
        ttl_minutes=30.0,
        trigger_path=tpath,
        now_ts=t0,
    )
    assert r1["status"] == "ARMED"
    tid1 = r1["trigger"]["trigger_id"]

    # Spot crossed 1306 BUT ask is 46.0 > 43.0 -> ASK_SLIPPAGE_VETO, must stay ARMED!
    executed: List[Dict[str, Any]] = []

    def _exec(**kwargs: Any) -> Dict[str, Any]:
        executed.append(kwargs)
        return {"status": "OPENED_TRADE", "trade_id": 101}

    evs1 = armed_triggers.evaluate_triggers_against_quotes(
        spot_ltps={"RELIANCE": 1306.0},
        contract_quotes={"RELIANCE26DEC1300CE": {"ask": 46.0, "bid": 45.0, "ltp": 45.5}},
        entry_executor=_exec,
        now_ts=t0 + 60.0,
        trigger_path=tpath,
    )
    assert any(e["event"] == "ASK_SLIPPAGE_VETO" for e in evs1)
    assert executed == []
    assert len(armed_triggers.list_triggers(active_only=True, trigger_path=tpath)) == 1

    # Ask normalizes to 42.5 <= 43.0 -> executes!
    evs2 = armed_triggers.evaluate_triggers_against_quotes(
        spot_ltps={"RELIANCE": 1306.0},
        contract_quotes={"RELIANCE26DEC1300CE": {"ask": 42.5, "bid": 42.1, "ltp": 42.3}},
        entry_executor=_exec,
        now_ts=t0 + 120.0,
        trigger_path=tpath,
    )
    assert any(e["event"] == "EXECUTED" and e["trade_id"] == 101 for e in evs2)
    assert len(executed) == 1
    assert len(armed_triggers.list_triggers(active_only=True, trigger_path=tpath)) == 0

    # 2. Arm PE <= 1595, then test TTL expiration
    r2 = armed_triggers.arm_trigger(
        symbol="INFY",
        direction="PE",
        spot_condition="LTE",
        spot_trigger=1595.0,
        contract="INFY26DEC1600PE",
        lots=1,
        max_ask_price=38.0,
        stop_loss_option=28.0,
        ttl_minutes=5.0,
        trigger_path=tpath,
        now_ts=t0,
    )
    evs_exp = armed_triggers.evaluate_triggers_against_quotes(
        spot_ltps={"INFY": 1605.0},
        contract_quotes={"INFY26DEC1600PE": {"ask": 34.0}},
        entry_executor=_exec,
        now_ts=t0 + 600.0,
        trigger_path=tpath,
    )
    assert any(e["trigger_id"] == r2["trigger"]["trigger_id"] and e["event"] == "EXPIRED" for e in evs_exp)

    # 3. Cancel remaining active trigger
    r3 = armed_triggers.arm_trigger(
        symbol="RELIANCE", direction="CE", spot_condition="GTE", spot_trigger=1320.0,
        contract="RELIANCE26DEC1320CE", trigger_path=tpath, now_ts=t0,
    )
    c_res = armed_triggers.cancel_trigger(trigger_id=r3["trigger"]["trigger_id"], trigger_path=tpath)
    assert c_res["count"] == 1


# ==============================================================================
# 4. TraderCockpit (Clock CAS, Briefing, Safety, Spreads, Manage, Stand Aside)
# ==============================================================================

def test_cas_session_clock_cutover_and_premarket() -> None:
    pol = get_trading_policy()
    # Pre-Dec 7 2026 -> 15:15 square-off, 15:30 close
    pre_cas = datetime(2026, 11, 30, 10, 30, tzinfo=IST)
    c_pre = trader_cockpit.evaluate_session_clock(pol, now_ist=pre_cas)
    assert c_pre["entries_allowed"] is True
    assert c_pre["eod_square_off_hhmm"] == "15:15"
    assert c_pre["market_close_hhmm"] == "15:30"

    # Post-Dec 7 2026 normal day -> 15:25 square-off, 15:45 F&O close
    post_cas_wed = datetime(2026, 12, 9, 10, 30, tzinfo=IST)
    c_post = trader_cockpit.evaluate_session_clock(pol, now_ist=post_cas_wed)
    assert c_post["cas_regime_active"] is True
    assert c_post["eod_square_off_hhmm"] == "15:25"
    assert c_post["market_close_hhmm"] == "15:45"

    # Post-Dec 7 2026 expiry day (Tuesday Dec 8) -> 15:20 square-off
    post_cas_tue = datetime(2026, 12, 8, 10, 30, tzinfo=IST)
    c_exp = trader_cockpit.evaluate_session_clock(pol, now_ist=post_cas_tue)
    assert c_exp["is_expiry_day"] is True
    assert c_exp["eod_square_off_hhmm"] == "15:20"


def test_cockpit_briefing_coiled_ready_and_trade_lifecycle(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 11, 30, 10, 15, tzinfo=IST)  # Monday active trading window
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt)

    # 1. Briefing classifies tightly coiled bars into COILED_READY & returns formatted text
    briefing = cockpit.build_briefing(top_n=4, force_refresh=True)
    assert briefing["status"] == "OK"
    assert any(c["symbol"] == "RELIANCE" for c in briefing["coiled_ready"])
    assert "COILED_READY" in briefing["formatted_text"]

    # Second call within TTL hits cache without re-scanning
    cached_b = cockpit.build_briefing(force_refresh=False, max_cache_age_s=60.0)
    assert cached_b["cache_hit"] is True

    # 2. Inspect symbol provides barriers + contracts + GEX + Sensibull
    insp = cockpit.inspect_symbol("RELIANCE")
    assert insp["status"] == "OK"
    assert insp["spot_barriers"]["ce_trigger"] > insp["spot"]
    assert len(insp["contracts"]["recommended"]) >= 1

    # 3. Safety vetoes: invalid SL & excessive risk (> 3500)
    rej_sl = cockpit.authorize_entry("RELIANCE", "CE", "RELIANCE26DEC1300CE", lots=1, stop_loss_option=45.0)
    assert rej_sl["status"] == "REJECTED" and "INVALID_OPTION_SL" in rej_sl["reason"]

    # lot=250 * risk(42.2 - 20.0 = 22.2) = 5550 > 3500
    rej_risk = cockpit.authorize_entry("RELIANCE", "CE", "RELIANCE26DEC1300CE", lots=1, stop_loss_option=20.0)
    assert rej_risk["status"] == "REJECTED" and "EXCEEDS_MAX_TRADE_RISK" in rej_risk["reason"]

    # 4. E-4 physical delivery ban on single stock (expiry 2 trading days out)
    cockpit.feed.expiry = "2026-12-02"
    rej_deliv = cockpit.authorize_entry("RELIANCE", "CE", "RELIANCE26DEC1300CE", lots=1, stop_loss_option=34.0)
    assert rej_deliv["status"] == "REJECTED" and "PHYSICAL_DELIVERY_BAN" in rej_deliv["reason"]
    cockpit.feed.expiry = "2026-12-31"

    # 5. Valid Master vertical debit spread entry (long 1300CE ask=42.2, short 1320CE bid=28.8 -> net 13.4, SL=9.0, 2 lots = 500*(13.4-9.0)=2200 <= 3500)
    ent = cockpit.authorize_entry(
        symbol="RELIANCE",
        direction="CE",
        contract="RELIANCE26DEC1300CE",
        short_contract="RELIANCE26DEC1320CE",
        lots=2,
        stop_loss_option=9.0,
        spot_stop_loss=1292.0,
        thesis="Coiled spring breakout with 1320CE cap",
    )
    assert ent["status"] == "OPENED_TRADE"
    tid = ent["trade_id"]

    # 6. Desk collision veto if Desk holds INFY
    cockpit.bridge._open_positions = [{"underlying": "INFY"}]
    rej_col = cockpit.authorize_entry("INFY", "PE", "INFY26DEC1600PE", lots=1, stop_loss_option=28.0)
    assert rej_col["status"] == "REJECTED" and "DESK_COLLISION" in rej_col["reason"]

    # 7. Manage position: TRAIL_SL -> PARTIAL_BOOK -> BOOK_PROFIT
    cockpit.feed.contract_quotes["RELIANCE26DEC1300CE"]["mark"] = 50.0
    cockpit.feed.contract_quotes["RELIANCE26DEC1300CE"]["bid"] = 49.8
    cockpit.feed.contract_quotes["RELIANCE26DEC1320CE"]["ask"] = 31.0
    cockpit.feed.contract_quotes["RELIANCE26DEC1320CE"]["mark"] = 31.0  # spread mark = 19.0

    tr_res = cockpit.manage_position(tid, "TRAIL_SL", new_sl=12.5, reason="Lock gains")
    assert tr_res["status"] == "SL_UPDATED"

    pb_res = cockpit.manage_position(tid, "PARTIAL_BOOK", exit_lots=1, reason="Book half at +40%")
    assert pb_res["status"] == "PARTIAL_BOOKED"
    assert pb_res["remaining_lots"] == 1

    sa_res = cockpit.log_stand_aside("Waiting for mid-day chop to resolve", symbol="INFY")
    assert sa_res["status"] == "LOGGED_STAND_ASIDE"

    port = cockpit.get_portfolio_status()
    assert len(port["open_trades"]) == 1
    assert port["today_realized_pnl_inr"] != 0.0

    bk_res = cockpit.manage_position(tid, "BOOK_PROFIT", reason="Target reached")
    assert bk_res["status"] == "CLOSED"


# ==============================================================================
# 5. Guardian Daemon (Hard Option SL, Spot SL, E-5 Delivery, EOD, Trigger Dispatch)
# ==============================================================================

def test_guardian_enforces_sl_delivery_eod_and_armed_trigger_without_auto_entry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 11, 30, 10, 30, tzinfo=IST)
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt)
    tpath = tmp_path / "armed_triggers.json"

    # With NO armed trigger and NO open trade -> Guardian takes ZERO entries!
    s0 = guardian.run_guardian_cycle(cockpit, now_ist=market_dt, trigger_path=tpath)
    assert s0["exits"] == []
    assert cockpit.ledger.get_open_trades() == []

    # Open a trade, then trip Hard Spot SL
    ent = cockpit.authorize_entry("RELIANCE", "CE", "RELIANCE26DEC1300CE", lots=1, stop_loss_option=34.0, spot_stop_loss=1295.0)
    assert ent["status"] == "OPENED_TRADE"
    cockpit.feed.spot_ltps["RELIANCE"] = 1294.0
    s1 = guardian.run_guardian_cycle(cockpit, now_ist=market_dt, trigger_path=tpath)
    assert any(e["rule"] == "HARD_SPOT_SL" for e in s1["exits"])
    assert cockpit.ledger.get_open_trades() == []

    # Arm INFY PE trigger and verify Guardian fires it on spot breach
    cockpit.feed.spot_ltps["RELIANCE"] = 1300.0
    armed_triggers.arm_trigger(
        symbol="INFY", direction="PE", spot_condition="LTE", spot_trigger=1595.0,
        contract="INFY26DEC1600PE", lots=1, max_ask_price=37.0, stop_loss_option=28.0,
        trigger_path=tpath, now_ts=market_dt.timestamp(),
    )
    cockpit.feed.spot_ltps["INFY"] = 1594.0
    s2 = guardian.run_guardian_cycle(cockpit, now_ist=market_dt, trigger_path=tpath)
    assert any(ev["event"] == "EXECUTED" for ev in s2["trigger_events"])
    assert len(cockpit.ledger.get_open_trades()) == 1

    # CAS EOD square-off at 15:16 IST pre-Dec-7 closes open trade
    eod_dt = datetime(2026, 11, 30, 15, 16, tzinfo=IST)
    s3 = guardian.run_guardian_cycle(cockpit, now_ist=eod_dt, trigger_path=tpath)
    assert any(e["rule"] == "HARD_EOD_SQUARE_OFF" for e in s3["exits"])
    assert cockpit.ledger.get_open_trades() == []

    # Verify Guardian E-5 forced delivery protection >= 15:10 IST
    cockpit_e5 = _make_test_cockpit(tmp_path, now_dt=market_dt)
    cockpit_e5.feed.expiry = "2026-12-07"  # 5 trading days from Mon Nov 30 (Dec 1,2,3,4,7)
    ent2 = cockpit_e5.authorize_entry("RELIANCE", "CE", "RELIANCE26DEC1300CE", lots=1, stop_loss_option=34.0)
    assert ent2["status"] == "OPENED_TRADE"
    e5_dt = datetime(2026, 11, 30, 15, 11, tzinfo=IST)
    s4 = guardian.run_guardian_cycle(cockpit_e5, now_ist=e5_dt, trigger_path=tpath)
    assert any(e["rule"] == "HARD_DELIVERY_EXIT" for e in s4["exits"])

    alerts_res = trader_cockpit.check_alerts(mark_read=True)
    assert alerts_res["total_count"] >= 3


# ==============================================================================
# 6. Slim FastMCP Server Tool Registration & Invocation
# ==============================================================================

def test_mcp_server_registers_all_trader_tools_and_executes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 11, 30, 10, 15, tzinfo=IST)
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt)
    mcp_server.set_cockpit(cockpit)

    async def _verify() -> None:
        tools = await mcp_server.mcp.list_tools()
        tool_names = {t.name for t in tools}
        expected = {
            "get_trading_authority",
            "get_morning_prep",
            "get_briefing",
            "inspect_symbol",
            "query_screener",
            "authorize_entry",
            "arm_trigger",
            "cancel_trigger",
            "list_triggers",
            "manage_position",
            "log_stand_aside",
            "get_portfolio",
            "check_alerts",
            "nse_query",
        }
        assert expected.issubset(tool_names)

        auth_res = await mcp_server.mcp.call_tool("get_trading_authority", {})
        text = "".join(c.text for c in auth_res.content if hasattr(c, "text"))
        parsed = json.loads(text)
        assert parsed["execution_authority_mode"] == "EXTERNAL_CIO_ONLY"
        assert parsed["master_trader"] == "IDE_AGENT_SOLE_TRADER"

        brief_res = await mcp_server.mcp.call_tool("get_briefing", {"top_n": 3, "force_refresh": True})
        b_json = json.loads("".join(c.text for c in brief_res.content if hasattr(c, "text")))
        assert b_json["status"] == "OK"

    try:
        asyncio.run(_verify())
    finally:
        mcp_server.set_cockpit(None)


def test_live_broker_buys_ce_pe_and_briefing_surfaces_desk_macro_and_nse_query(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from broker_execution import LiveKiteExecutionBroker

    _patch_runtime_paths(monkeypatch, tmp_path)
    placed_orders: List[Dict[str, Any]] = []

    class _FakeKite:
        VARIETY_REGULAR = "regular"
        EXCHANGE_NFO = "NFO"
        PRODUCT_NRML = "NRML"
        ORDER_TYPE_LIMIT = "LIMIT"
        ORDER_TYPE_MARKET = "MARKET"

        def place_order(self, **kwargs: Any) -> str:
            placed_orders.append(kwargs)
            return f"OID_{len(placed_orders)}"

        def order_history(self, oid: str) -> List[Dict[str, Any]]:
            return [{"status": "COMPLETE", "average_price": 42.2}]

    market_dt = datetime(2026, 11, 30, 10, 15, tzinfo=IST)
    bridge = _FakeBridge(
        pulse={
            "status": "OK",
            "timestamp": time.time(),
            "india_vix": 14.2,
            "nifty_ltp": 24500.0,
            "banknifty_ltp": 52100.0,
            "macro_regime": "BULLISH_SQUEEZE",
            "macro_confidence": 0.78,
            "macro_tide": {
                "NIFTY": {
                    "fut_ofi_z": 1.65,
                    "aggressor_imb_z": 1.25,
                    "basis": 45.0,
                    "vwap_bps": 12.0,
                    "velocity_persistence": 0.8,
                    "z_vecm_bnf": 0.4,
                }
            },
            "recent_scanner_bursts": [{"symbol": "NIFTY", "burst": "UP"}],
        }
    )
    fd = _FakeFeed()
    led = AIPaperLedger(db_path=tmp_path / "live_test.db")
    live_broker = LiveKiteExecutionBroker(ledger=led, feed=fd, policy=get_trading_policy())
    monkeypatch.setattr(live_broker, "_get_kite", lambda: _FakeKite())

    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt, bridge=bridge, feed=fd)
    cockpit.broker = live_broker
    cockpit.ledger = led

    ent = cockpit.authorize_entry("RELIANCE", "CE", "RELIANCE26DEC1300CE", lots=1, stop_loss_option=34.0)
    assert ent["status"] == "OPENED_TRADE"
    assert ent["venue"] == "LIVE"
    assert placed_orders[0]["transaction_type"] == "BUY"

    brief = cockpit.build_briefing(top_n=3, force_refresh=True)
    assert brief["desk_macro"]["nifty_fut_ofi_z"] == 1.65
    assert brief["desk_macro"]["nifty_aggressor_imb_z"] == 1.25
    assert brief["desk_macro"]["recent_scanner_bursts"] == [{"symbol": "NIFTY", "burst": "UP"}]

    # Verify popup.js POST /jobs + GET /jobs compatibility
    srv = screener_bridge.start_screener_server(host="127.0.0.1", port=0, intel_path=tmp_path / "pop.json")
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{srv.actual_port}/jobs",
            data=json.dumps({"job": {"id": "pop_1", "job_type": "screen", "query": "ROCE > 20"}}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        post_resp = json.loads(urllib.request.urlopen(req, timeout=2.0).read().decode())
        assert post_resp["job_id"] == "pop_1"
        jobs_resp = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{srv.actual_port}/jobs", timeout=2.0).read().decode())
        assert any(j["job_id"] == "pop_1" for j in jobs_resp["jobs"])
    finally:
        srv.stop()

    # Verify call_any_tool SSE parsing and server routing
    c_mcp = NseOfficialMcpClient()
    called: List[str] = []
    monkeypatch.setattr(c_mcp, "call_tool", lambda u, t, a: called.append(f"{u}|{t}") or {"ok": True})
    assert c_mcp.call_any_tool("get_stock_history", {"symbol": "INFY"})["ok"] is True
    assert c_mcp.call_any_tool("cm_get_live_gainers")["ok"] is True
    assert any(c.endswith("bhavcopy/cm/mcp|get_stock_history") for c in called)
    assert any(c.endswith("cmmkt/mcp|cm_get_live_gainers") for c in called)

