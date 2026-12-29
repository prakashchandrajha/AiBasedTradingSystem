#!/usr/bin/env python3
"""
End-to-end offline tests for the Master/Slave AI Trader architecture:
- modules/telemetry 2026 friction + local pulse fallback + multi-table collision detection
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
import dataclasses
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

import execution.trade.armed_exits as armed_exits
import execution.trade.armed_triggers as armed_triggers
from execution.trade.broker_execution import PaperExecutionBroker
import execution.trade.guardian as guardian
from execution.data.live_kite_feed import LiveMarketSnapshot
import mcp_server
from execution.analytics.options_analytics import OptionStrikeData
import execution.trade.paper_ledger as paper_ledger
from execution.trade.paper_ledger import AIPaperLedger
import execution.tools.doc_contract as doc_contract
import execution.tools.doc_drift as doc_drift
import execution.core.reconciler as reconciler
import execution.core.safe_mode_control as safe_mode_control
import execution.data.screener_bridge as screener_bridge
import execution.cockpit.session_context as session_context
import execution.cockpit.trader_cockpit as trader_cockpit
from execution.cockpit.trader_cockpit import TraderCockpit
import execution.core.trading_calendar as trading_calendar
import execution.core.trading_policy as trading_policy
from execution.core.trading_policy import TradingPolicy, get_trading_policy

from modules.telemetry.engine import TelemetryEngine
from modules.varuma.engine import NseOfficialMcpClient, VarumaCandidate, VarumaSelectionResult

IST = ZoneInfo("Asia/Kolkata")

# The written-thesis contract is enforced at the execution boundary (fail closed). Every test that
# exercises some OTHER gate still has to satisfy it, so it supplies a real thesis here. The thesis
# gate's own tests call `cockpit.authorize_entry` directly instead of this wrapper.
VALID_THESIS = (
    "RELIANCE coiled 0.30 ATR with positive order flow above VWAP; invalidation below 1295 spot "
    "or option mark under 34.0, thesis dies on breadth reversal."
)


def _authorize(cockpit: TraderCockpit, *args: Any, thesis: str = VALID_THESIS, **kwargs: Any) -> Dict[str, Any]:
    """Calls authorize_entry with the written thesis the policy now requires by default."""
    return getattr(cockpit, "authorize_entry")(*args, thesis=thesis, **kwargs)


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
    monkeypatch.setattr(trader_cockpit, "DHAN_DEPTH_STREAM_PATH", tmp_path / "dhan_depth_stream.json")
    monkeypatch.setattr(trader_cockpit, "MORNING_PREP_PATH", tmp_path / "morning_prep.json")
    monkeypatch.setattr(trader_cockpit, "NSE_MOVERS_CACHE_PATH", tmp_path / "nse_movers_cache.json")
    monkeypatch.setattr(trader_cockpit, "ALERTS_LOG_PATH", tmp_path / "alerts.jsonl")
    monkeypatch.setattr(trader_cockpit, "ALERTS_CURSOR_PATH", tmp_path / "alerts_cursor.json")
    monkeypatch.setattr(armed_triggers, "DEFAULT_TRIGGERS_PATH", tmp_path / "armed_triggers.json")
    monkeypatch.setattr(armed_exits, "DEFAULT_EXITS_PATH", tmp_path / "armed_exits.json")
    monkeypatch.setattr(screener_bridge, "DEFAULT_INTEL_PATH", tmp_path / "screener_intelligence.json")
    monkeypatch.setattr(guardian, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(guardian, "HEARTBEAT_PATH", tmp_path / "guardian_heartbeat.json")
    monkeypatch.setattr(guardian, "SAFE_MODE_PATH", tmp_path / "safe_mode.json")
    monkeypatch.setattr(trader_cockpit, "SAFE_MODE_PATH", tmp_path / "safe_mode.json")
    monkeypatch.setattr(trader_cockpit, "SAFE_MODE_CLEARED_PATH", tmp_path / "safe_mode_cleared.json")
    monkeypatch.setattr(
        trader_cockpit, "RECONCILIATION_REQUIRED_PATH", tmp_path / "reconciliation_required.json"
    )


def _make_test_cockpit(
    tmp_path: Path,
    now_dt: Optional[datetime] = None,
    bridge: Optional[_FakeBridge] = None,
    feed: Optional[_FakeFeed] = None,
    policy: Optional[TradingPolicy] = None,
) -> TraderCockpit:
    # The harness enables spread entries and 2-lot test capacity so multi-lot spread/collision paths
    # stay exercised independently of live strategy.yaml survival tightening.
    pol = policy or dataclasses.replace(
        get_trading_policy(),
        spread_entry_enabled=True,
        max_concurrent_positions=2,
        max_single_trade_risk_inr=2500.0,
    )
    fd = feed or _FakeFeed()
    br = bridge or _FakeBridge()
    led = AIPaperLedger(db_path=tmp_path / "test_ledger.db")
    broker = PaperExecutionBroker(ledger=led, feed=fd)
    telemetry_eng = TelemetryEngine(
        pulse_path=None,
        master_db_path=tmp_path / "no_desk.db",
        max_pulse_age_seconds=15.0,
        bridge=br,
    )
    # Prevent reading real /dev/shm pulse in isolated unit test
    telemetry_eng.DEFAULT_SHM_LOCATIONS = [tmp_path / "missing_shm.json"]
    telemetry_eng.DEFAULT_MASTER_DB_PATHS = [tmp_path / "missing_master.db"]
    cp = TraderCockpit(
        policy=pol,
        ledger=led,
        feed=fd,
        broker=broker,
        bridge=br,
        telemetry_engine=telemetry_eng,
        varuma=_FakeVaruma(),
        nse_mcp=_FakeNseMcp(),
        telemetry_solver=None,
        now_fn=(lambda: now_dt) if now_dt else None,
    )
    if bridge is None:
        def _sync_pulse_from_feed() -> Dict[str, Any]:
            p = dict(br._pulse)
            spots = getattr(cp.feed, "spot_ltps", None) or {}
            if float(spots.get("NIFTY") or 0.0) > 0:
                p["nifty_ltp"] = float(spots["NIFTY"])
            if float(spots.get("BANKNIFTY") or 0.0) > 0:
                p["banknifty_ltp"] = float(spots["BANKNIFTY"])
            return p

        br.get_market_pulse = _sync_pulse_from_feed  # type: ignore[method-assign]
    return cp


# ==============================================================================
# 1. modules/telemetry & modules/varuma Extensions
# ==============================================================================

def test_desk_2026_friction_bridge_fallback_and_paper_trades_collision(tmp_path: Path) -> None:
    db_path = tmp_path / "smart.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE paper_trades (ticker TEXT, status TEXT)")
    conn.execute("INSERT INTO paper_trades VALUES ('HDFCBANK', 'OPEN')")
    conn.commit()
    conn.close()

    bridge = _FakeBridge(open_positions=[{"underlying": "ICICIBANK"}])
    eng = TelemetryEngine(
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
    assert set(pulse.open_symbols) == {"HDFCBANK", "ICICIBANK"}

    # Explicit non-existent pulse_path override MUST still fail closed (no bridge fallback)
    eng_strict = TelemetryEngine(pulse_path=tmp_path / "does_not_exist.json", bridge=bridge)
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


def test_screener_bridge_routine_sebi_filings_and_screen_staleness(tmp_path: Path) -> None:
    # 1. Routine Reg 30 / SAST / PIT statutory boilerplate + SEBI in About raw_text must NOT block
    routine = screener_bridge.score_company_capture(
        "MCX",
        {
            "ratios": {"ROCE": "71.4%", "ROE": "56.3%", "Market Cap": "₹ 97,917 Cr."},
            "announcements": [
                "Disclosure Under Regulation 30 Of The SEBI (LODR) Regulations, 2015 - Investor meet",
                "Disclosures under Reg. 29(2) of SEBI (SAST) Regulations, 2011 - Stake update",
                "Intimation under SEBI (Prohibition Of Insider Trading) Regulation, 2015 - Trading window",
                "Announcement Under Regulation 30 Of SEBI Listing Regulations - Subsidiary update",
            ],
            "raw_text": "Multi Commodity Exchange of India Ltd is regulated by SEBI in India.",
        },
    )
    assert routine["risk_bucket"] != "BLOCKED"
    assert "KW:SEBI" not in routine["risk_flags"]

    # 2. Genuine SEBI enforcement even when filed under Reg 30 or PFUTP must STILL block
    enforced = screener_bridge.score_company_capture(
        "ENFORCED",
        {
            "ratios": {"ROCE": "20%"},
            "announcements": [
                "Disclosure Under Regulation 30 Of SEBI (LODR) Regulations, 2015 - SEBI adjudication order imposes ban",
            ],
        },
    )
    assert enforced["risk_bucket"] == "BLOCKED"
    assert "KW:SEBI" in enforced["risk_flags"]

    pfutp = screener_bridge.score_company_capture(
        "PFUTPCO",
        {
            "ratios": {"ROCE": "20%"},
            "announcements": ["SEBI (PFUTP) investigation against promoters"],
        },
    )
    assert pfutp["risk_bucket"] == "BLOCKED"
    assert "KW:SEBI" in pfutp["risk_flags"]

    # 3. _href maps company names cleanly to exchange symbol
    cands = screener_bridge.score_screen_capture(
        {
            "tables": [
                {
                    "headers": ["Name", "CMP Rs.", "ROCE %"],
                    "rows": [
                        {"Name": "Multi Comm. Exc.", "ROCE %": "71.35", "_href": "/company/MCX/consolidated/"},
                    ],
                }
            ]
        }
    )
    assert [c["symbol"] for c in cands] == ["MCX"]

    # 4. Redirected /register/ screen must NOT pass stale screen_candidates as live OK, and stale timestamp flags screen_is_stale
    intel_path = tmp_path / "screener_intel.json"
    intel_path.write_text(
        json.dumps(
            {
                "timestamp": "2025-01-01T00:00:00+00:00",
                "screen_candidates": [{"symbol": "OLD", "bot_score": 80}],
                "companies": {},
            }
        ),
        encoding="utf-8",
    )
    state = screener_bridge.ScreenerBridgeState(intel_path=intel_path)
    job = state.enqueue(job_type="screen", query="ROCE > 15")
    out = state.complete_job(
        job.id,
        {"result": {"url": "https://www.screener.in/register/", "title": "Register - Screener", "tables": []}},
    )
    assert out["status"] == "EXTENSION_LOGIN_REQUIRED"
    assert out["candidate_count"] == 0
    assert out["cached_screen_stale"] is True
    loaded = screener_bridge.load_latest_screener_intel(intel_path=intel_path)
    assert loaded["screen_is_stale"] is True

    # 5. Per-company staleness + legacy KW:SEBI re-scoring (even when top-level screen timestamp is today)
    intel_mixed = tmp_path / "screener_mixed.json"
    fresh_iso = datetime.now(IST).isoformat()
    intel_mixed.write_text(
        json.dumps(
            {
                "screen_updated_at_ist": fresh_iso,
                "screen_candidates": [{"symbol": "MCX", "bot_score": 84}],
                "companies": {
                    "OLDCO": {
                        "symbol": "OLDCO",
                        "name": "Old Metals Ltd",
                        "captured_at": "2026-12-10T05:00:00Z",
                        "ratios": {"ROCE": "20%"},
                        "announcements": [
                            "Disclosures under Reg. 29(1) of SEBI (SAST) Regulations, 2011 - Stake update"
                        ],
                        "bot_score": 37.0,
                        "risk_bucket": "BLOCKED",
                        "risk_flags": ["KW:SEBI"],
                    },
                    "FRESHCO": {
                        "symbol": "FRESHCO",
                        "name": "Fresh Bank Ltd",
                        "captured_at": fresh_iso,
                        "ratios": {"ROCE": "7.2%"},
                        "announcements": [
                            "Disclosure Under Regulation 30 Of The SEBI (LODR) Regulations, 2015 - Allotment of ESOP"
                        ],
                        "bot_score": 27.0,
                        "risk_bucket": "BLOCKED",
                        "risk_flags": ["KW:SEBI"],
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    old_loaded = screener_bridge.load_latest_screener_intel(symbol="OLDCO", intel_path=intel_mixed)
    assert old_loaded["is_stale"] is False  # top-level file is fresh
    assert old_loaded["company_is_stale"] is True  # per-company captured_at is >24h old
    assert old_loaded["symbol_match"]["captured_at"] == "2026-12-10T05:00:00Z"
    assert old_loaded["symbol_match"]["risk_bucket"] != "BLOCKED"
    assert old_loaded["symbol_match"]["rescoring_applied"] is True
    assert "5-15 min" in old_loaded["symbol_match"]["lag_note"]

    fresh_loaded = screener_bridge.load_latest_screener_intel(symbol="FRESHCO", intel_path=intel_mixed)
    assert fresh_loaded["company_is_stale"] is False
    assert fresh_loaded["symbol_match"]["risk_bucket"] == "ELEVATED_RISK"
    assert "KW:SEBI" not in fresh_loaded["symbol_match"]["risk_flags"]

    live_match = screener_bridge.lookup_symbol_intel(
        "BEL", {"source": "LIVE_SCREENER_EXTENSION", "symbol": "BEL", "risk_bucket": "LOW_RISK", "captured_at": fresh_iso}
    )
    assert live_match is not None and live_match["risk_bucket"] == "LOW_RISK" and live_match["is_stale"] is False


def test_screener_direct_python_html_rss_news_and_local_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    intel_path = tmp_path / "screener_direct.json"
    monkeypatch.setattr(screener_bridge, "DEFAULT_INTEL_PATH", intel_path)
    monkeypatch.setattr(screener_bridge, "is_bridge_running", lambda **_kw: {"running": False, "extension_connected": False})
    screener_bridge._NEWS_CACHE["ts"] = 0.0
    screener_bridge._NEWS_CACHE["items"] = []

    mfsl_html = """
    <html><head><title>Max Financial Services Ltd share price | Screener</title></head><body>
      <ul id="top-ratios">
        <li><span class="name">Market Cap</span><span class="value">₹ 48,523 Cr.</span></li>
        <li><span class="name">Stock P/E</span><span class="value">263</span></li>
        <li><span class="name">ROCE</span><span class="value">2.87 %</span></li>
      </ul>
      <table class="ranges-table"><tr><th>Compounded Sales Growth</th></tr><tr><td>TTM:</td><td>18%</td></tr></table>
      <table class="ranges-table"><tr><th>Compounded Profit Growth</th></tr><tr><td>TTM:</td><td>-22%</td></tr></table>
      <section id="balance-sheet"><tbody>
        <tr><td>Equity Capital</td><td>69</td></tr>
        <tr><td>Reserves</td><td>6,679</td></tr>
        <tr><td>Borrowings +</td><td>1,350</td></tr>
      </tbody></section>
      <section id="documents"><ul class="list-links">
        <li>Annual Report 2026 from bse</li>
        <li>Closure of Trading Window 28 Dec - Q3 results</li>
      </ul></section>
      <section id="shareholding">Pledged percentage 43.7 %</section>
    </body></html>
    """
    bel_html = """
    <html><head><title>Bharat Electronics Ltd share price | Screener</title></head><body>
      <ul id="top-ratios">
        <li><span class="name">Market Cap</span><span class="value">₹ 2,15,000 Cr.</span></li>
        <li><span class="name">Stock P/E</span><span class="value">42.0</span></li>
        <li><span class="name">ROCE</span><span class="value">31.5 %</span></li>
      </ul>
      <table class="ranges-table"><tr><th>Compounded Sales Growth</th></tr><tr><td>TTM:</td><td>24%</td></tr></table>
      <table class="ranges-table"><tr><th>Compounded Profit Growth</th></tr><tr><td>TTM:</td><td>29%</td></tr></table>
      <section id="documents"><ul class="list-links">
        <li>Order win Rs 2,500 Cr defence radar contract awarded</li>
      </ul></section>
    </body></html>
    """
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>
      <item><title>SEBI imposes penalty in Max Financial matter after inquiry</title><pubDate>Tue, 29 Dec 2026 09:20:00 +0530</pubDate><link>https://example.com/1</link></item>
      <item><title>BEL bags major capacity expansion clearance</title><pubDate>Tue, 29 Dec 2026 09:21:00 +0530</pubDate><link>https://example.com/2</link></item>
    </channel></rss>"""

    def _fake_fetch(url: str, timeout_s: float = 4.0):
        if "/company/MFSL/" in url:
            return (200, url, mfsl_html)
        if "/company/BEL/" in url:
            return (200, url, bel_html)
        if "economictimes" in url or "livemint" in url:
            return (200, url, rss_xml)
        return None

    monkeypatch.setattr(screener_bridge, "_fetch_url_text", _fake_fetch)

    res_mfsl = screener_bridge.query_company("MFSL", intel_path=intel_path)
    assert res_mfsl["source"] == "DIRECT_PYTHON_SCREENER"
    snap_mfsl = res_mfsl["company_snapshot"]
    assert snap_mfsl["metrics"]["pledged_pct"] == pytest.approx(43.7, abs=0.1)
    assert snap_mfsl["metrics"]["debt_to_equity"] == pytest.approx(0.20, abs=0.02)
    assert snap_mfsl["metrics"]["sales_growth_pct"] == pytest.approx(18.0, abs=0.1)
    assert snap_mfsl["metrics"]["profit_growth_pct"] == pytest.approx(-22.0, abs=0.1)
    assert "PROMOTER_PLEDGE_43.7%" in snap_mfsl["risk_flags"]
    assert "KW:SEBI" in snap_mfsl["risk_flags"]
    assert snap_mfsl["risk_bucket"] == "BLOCKED"
    assert res_mfsl["live_news"]

    res_bel = screener_bridge.query_company("BEL", intel_path=intel_path)
    assert res_bel["company_snapshot"]["risk_bucket"] == "LOW_RISK"
    assert res_bel["company_snapshot"]["bot_score"] >= 80.0

    # Subsequent read reuses rich fresh local cache without re-scraping HTML
    monkeypatch.setattr(screener_bridge, "_fetch_url_text", lambda *_a, **_kw: None)
    cached_bel = screener_bridge.query_company("BEL", intel_path=intel_path)
    assert cached_bel["source"] == "CACHED_SCREENER_INTEL"
    assert cached_bel["company_snapshot"]["risk_bucket"] == "LOW_RISK"

    screened = screener_bridge.run_screen(intel_path=intel_path)
    local_syms = [c["symbol"] for c in screened.get("local_screen_candidates") or []]
    assert "BEL" in local_syms and "MFSL" not in local_syms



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

    # 3. Safety vetoes: invalid SL & excessive risk (above the configured max_single_trade_risk_inr)
    rej_sl = _authorize(cockpit, "RELIANCE", "CE", "RELIANCE26DEC1300CE", lots=1, stop_loss_option=45.0)
    assert rej_sl["status"] == "REJECTED" and "INVALID_OPTION_SL" in rej_sl["reason"]

    # Pick the lowest legal stop: risk (42.2 - 0.05) * 250 = 10,537.5, above the
    # per-trade cap (max_single_trade_risk_inr x 1.05), so the per-trade gate rejects first.
    rej_risk = _authorize(cockpit, "RELIANCE", "CE", "RELIANCE26DEC1300CE", lots=1, stop_loss_option=0.05)
    assert rej_risk["status"] == "REJECTED" and "EXCEEDS_MAX_TRADE_RISK" in rej_risk["reason"]

    # 4. E-4 physical delivery ban on single stock (expiry 2 trading days out)
    cockpit.feed.expiry = "2026-12-02"
    rej_deliv = _authorize(cockpit, "RELIANCE", "CE", "RELIANCE26DEC1300CE", lots=1, stop_loss_option=34.0)
    assert rej_deliv["status"] == "REJECTED" and "PHYSICAL_DELIVERY_BAN" in rej_deliv["reason"]
    cockpit.feed.expiry = "2026-12-31"

    # 5. Valid Master vertical debit spread entry (long 1300CE ask=42.2, short 1320CE bid=28.8 -> net 13.4, SL=9.0, 2 lots = 500*(13.4-9.0)=2200 <= 3500)
    ent = _authorize(cockpit, 
        symbol="RELIANCE",
        direction="CE",
        contract="RELIANCE26DEC1300CE",
        short_contract="RELIANCE26DEC1320CE",
        lots=2,
        stop_loss_option=9.0,
        spot_stop_loss=1292.0,
        thesis="Coiled spring breakout; invalidation at 1292 spot or 9.0 on the net debit",
    )
    assert ent["status"] == "OPENED_TRADE"
    tid = ent["trade_id"]

    # 6. Telemetry collision veto if Desk holds INFY
    cockpit.bridge._open_positions = [{"underlying": "INFY"}]
    rej_col = _authorize(cockpit, "INFY", "PE", "INFY26DEC1600PE", lots=1, stop_loss_option=28.0)
    assert rej_col["status"] == "REJECTED" and "TELEMETRY_COLLISION" in rej_col["reason"]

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
    # Hold-vs-exit maths and book-level risk/greeks ride along with every portfolio read.
    assert port["book_risk"]["open_risk_inr"] > 0
    assert port["book_risk"]["daily_loss_limit_inr"] > 0
    assert "net_delta_inr_per_1pct" in port["portfolio_greeks"]
    pm_row = port["open_trades"][0]["position_math"]
    assert pm_row["status"] == "OK", pm_row
    assert pm_row["target_spot_barrier"] > pm_row["stop_spot_barrier"]
    assert "theta_burn_inr_per_hour" in pm_row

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
    ent = _authorize(cockpit, "RELIANCE", "CE", "RELIANCE26DEC1300CE", lots=1, stop_loss_option=34.0, spot_stop_loss=1295.0)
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
    # The shared test ledger now carries two real losses, so the 30-min cooldown
    # correctly blocks new entries; this sub-case tests the E-5 delivery protection,
    # not the cooldown, so the override is the honest way to isolate it.
    ent2 = _authorize(cockpit_e5, 
        "RELIANCE", "CE", "RELIANCE26DEC1300CE", lots=1, stop_loss_option=34.0,
        allow_cooldown_override=True,
    )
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


def test_live_broker_buys_ce_pe_and_briefing_surfaces_telemetry_macro_and_nse_query(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from execution.trade.broker_execution import LiveKiteExecutionBroker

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
    live_pol = dataclasses.replace(get_trading_policy(), target_venue="LIVE")
    live_broker = LiveKiteExecutionBroker(ledger=led, feed=fd, policy=live_pol)
    monkeypatch.setattr(live_broker, "_get_kite", lambda: _FakeKite())

    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt, bridge=bridge, feed=fd)
    cockpit.policy = live_pol
    cockpit.broker = live_broker
    cockpit.ledger = led

    ent = _authorize(cockpit, "RELIANCE", "CE", "RELIANCE26DEC1300CE", lots=1, stop_loss_option=36.0)
    assert ent["status"] == "OPENED_TRADE"
    assert ent["venue"] == "LIVE"
    assert placed_orders[0]["transaction_type"] == "BUY"

    brief = cockpit.build_briefing(top_n=3, force_refresh=True)
    assert brief["telemetry_macro"]["nifty_fut_ofi_z"] == 1.65
    assert brief["telemetry_macro"]["nifty_aggressor_imb_z"] == 1.25
    assert brief["telemetry_macro"]["recent_scanner_bursts"] == [{"symbol": "NIFTY", "burst": "UP"}]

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


def test_atr_15m_aggregation_and_overnight_gap_isolation() -> None:
    from execution.analytics.technical_lens import TechnicalLensEngine

    # Build 6 intraday 15m candles across 2 dates separated by a +300pt overnight gap.
    # Each 5m bar spans ~4 pts (each 15m candle spans ~10 pts).
    closes: List[float] = []
    highs: List[float] = []
    lows: List[float] = []
    timestamps: List[str] = []

    for day, base in (("2026-11-27", 25500.0), ("2026-11-30", 25800.0)):
        for b in range(9):  # 3 x 15m buckets per day
            hh = 9 + (15 + b * 5) // 60
            mm = (15 + b * 5) % 60
            timestamps.append(f"{day}T{hh:02d}:{mm:02d}:00+05:30")
            sub_idx = b % 3
            c = base + (sub_idx * 2.0)
            closes.append(c)
            highs.append(c + 3.0)
            lows.append(c - 3.0)

    atr_15m = TechnicalLensEngine.calculate_atr_15m(
        closes=closes, highs=highs, lows=lows, timestamps=timestamps, period=14
    )
    # Must reflect ~10pt intraday 15m ranges, NOT the 300pt overnight gap
    assert 8.0 <= atr_15m <= 13.0


def test_atr_microstructure_and_graduated_trailing_guards(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from execution.trade.broker_execution import LiveKiteExecutionBroker

    _patch_runtime_paths(monkeypatch, tmp_path)

    class _TrailTestFeed(_FakeFeed):
        def __init__(self, atr_15m: float, spot_px: float = 25860.0) -> None:
            super().__init__(universe=["NIFTY"], expiry="2026-12-01", lot_size=65)
            self._atr_15m = atr_15m
            self.spot_ltps["NIFTY"] = spot_px
            self.contract_quotes["NIFTY26D0125800CE"] = {
                "ltp": 137.40, "bid": 136.60, "ask": 137.60, "mark": 136.60, "oi": 1000000, "volume": 100000,
            }
            self.contract_quotes["NIFTY26D0125750CE"] = {
                "ltp": 199.60, "bid": 199.20, "ask": 200.00, "mark": 199.20, "oi": 1000000, "volume": 100000,
            }
            self.contract_quotes["NIFTY26D0125900CE"] = {
                "ltp": 99.60, "bid": 99.20, "ask": 100.00, "mark": 99.20, "oi": 1000000, "volume": 100000,
            }

        def get_symbol_meta(self, symbol: str) -> Dict[str, Any]:
            return {
                "symbol": "NIFTY",
                "spot_symbol": "NSE:NIFTY 50",
                "spot_token": 256265,
                "expiry": self.expiry,
                "dte_days": 1,
                "lot_size": 65,
                "strike_step": 50.0,
            }

        def fetch_spot_atr_15m(self, symbol: str, days: int = 5) -> tuple[float, float]:
            return float(self.spot_ltps.get(symbol, 25860.0)), float(self._atr_15m)

    market_dt = datetime(2026, 11, 30, 11, 15, tzinfo=IST)

    # Scenario A: Reproduces Nov 30 Trade #2 (mark 146.55 = +6.5%, high 15m ATR = 45)
    fd_a = _TrailTestFeed(atr_15m=45.0, spot_px=25860.0)
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt, feed=fd_a)
    cockpit._mc_engine = None  # Isolate deterministic trailing validation from GPU availability
    ent = _authorize(cockpit, 
        "NIFTY", "CE", "NIFTY26D0125800CE", lots=1, stop_loss_option=105.0, spot_stop_loss=25790.0
    )
    assert ent["status"] == "OPENED_TRADE"
    tid = ent["trade_id"]

    fd_a.contract_quotes["NIFTY26D0125800CE"].update({"bid": 146.55, "ask": 147.55, "mark": 146.55, "ltp": 146.90})

    # Premature breakeven at +6.5% is blocked by ATR cushion (NOT a magic 20% rule)
    r_choke = cockpit.manage_position(tid, "TRAIL_SL", new_sl=137.60, reason="Move SL to entry")
    assert r_choke["status"] == "REJECTED"
    assert "ATR_BREAKEVEN_VETO" in r_choke["reason"]

    # Portfolio exposes exact trailing_guidance
    port = cockpit.get_portfolio_status()
    tg = port["open_trades"][0]["trailing_guidance"]
    assert tg["atr_15m"] == 45.0
    assert tg["breakeven_unlocked"] is False
    assert tg["safe_max_trail_sl"] is not None

    # Trailing inside safe ATR + graduated window succeeds
    safe_sl = tg["safe_max_trail_sl"]
    assert tg["safe_max_spot_sl"] == pytest.approx(25860.0 - 0.75 * 45.0, abs=0.05)
    r_safe = cockpit.manage_position(tid, "TRAIL_SL", new_sl=safe_sl, new_spot_sl=25810.0, reason="Trail risk safely")
    assert r_safe["status"] == "SL_UPDATED"
    assert r_safe["new_sl"] == safe_sl
    assert r_safe["new_spot_sl"] == 25810.0

    # Choking Spot SL inside 0.75x 15m ATR before +15% profit unlocks is blocked (#24 MFSL prevention)
    r_spot_choke = cockpit.manage_position(tid, "TRAIL_SL", new_spot_sl=25840.0, reason="Premature tight spot SL")
    assert r_spot_choke["status"] == "REJECTED"
    assert "ATR_CHANDELIER_VETO" in r_spot_choke["reason"]

    # Loosening Spot SL is rejected; spot SL >= live spot is rejected
    assert "INVALID_SPOT_SL" in cockpit.manage_position(tid, "TRAIL_SL", new_spot_sl=25800.0, reason="Loosen")["reason"]
    assert "INVALID_SPOT_SL" in cockpit.manage_position(tid, "TRAIL_SL", new_spot_sl=25870.0, reason="Above spot")["reason"]

    # Clean close before Scenario B
    assert cockpit.manage_position(tid, "EXIT", reason="Close scenario A")["status"] == "CLOSED"

    # Scenario B: Calm low-ATR day unlocks breakeven+profit lock at ONLY +14% gain (< 20%!)
    fd_b = _TrailTestFeed(atr_15m=16.0, spot_px=25870.0)
    cockpit.feed = fd_b
    cockpit.broker.feed = fd_b
    cockpit.bridge._pulse["nifty_ltp"] = 25870.0
    ent_b = _authorize(cockpit, "NIFTY", "CE", "NIFTY26D0125750CE", lots=1, stop_loss_option=170.0, spot_stop_loss=25800.0)
    assert ent_b["status"] == "OPENED_TRADE"
    tid_b = ent_b["trade_id"]

    # +14% gain: mark 228 vs entry 200 (below old hardcoded +20%, yet >> 1.25 * 16 * 0.65 ≈ 13)
    fd_b.contract_quotes["NIFTY26D0125750CE"].update({"bid": 228.00, "ask": 228.80, "mark": 228.00, "ltp": 228.40})

    # Jumping straight past 50% step (170 + 0.5*(228-170) = 199.0) in one step is rejected
    r_jump = cockpit.manage_position(tid_b, "TRAIL_SL", new_sl=205.0, reason="Big jump")
    assert r_jump["status"] == "REJECTED"
    assert "GRADUATED_TRAIL_VETO" in r_jump["reason"]

    # Step 1: graduated trail to 197.0
    assert cockpit.manage_position(tid_b, "TRAIL_SL", new_sl=197.0, reason="Step 1 graduated")["status"] == "SL_UPDATED"

    # Step 2: parking SL on exact entry 200.0 (inside [198.40, 201.60)) is blocked by microstructure guard
    r_exact = cockpit.manage_position(tid_b, "TRAIL_SL", new_sl=200.0, reason="Exact entry")
    assert r_exact["status"] == "REJECTED"
    assert "MICROSTRUCTURE_ENTRY_VETO" in r_exact["reason"]

    # Locking true net profit >= entry + 2*spread (202.0) succeeds at +14% gain!
    r_profit = cockpit.manage_position(tid_b, "TRAIL_SL", new_sl=202.0, reason="Lock profit past spread")["status"]
    assert r_profit == "SL_UPDATED"
    assert cockpit.manage_position(tid_b, "EXIT", reason="Close scenario B")["status"] == "CLOSED"

    # Scenario C: Volatile 0-DTE regime STILL blocks breakeven even at +22% gain when ATR cushion > +22%
    fd_c = _TrailTestFeed(atr_15m=55.0, spot_px=25900.0)
    cockpit.feed = fd_c
    cockpit.broker.feed = fd_c
    cockpit.bridge._pulse["nifty_ltp"] = 25900.0
    ent_c = _authorize(cockpit, "NIFTY", "CE", "NIFTY26D0125900CE", lots=1, stop_loss_option=70.0, spot_stop_loss=25840.0)
    assert ent_c["status"] == "OPENED_TRADE"
    tid_c = ent_c["trade_id"]

    fd_c.contract_quotes["NIFTY26D0125900CE"].update({"bid": 122.00, "ask": 122.80, "mark": 122.00, "ltp": 122.40})
    r_vol = cockpit.manage_position(tid_c, "TRAIL_SL", new_sl=102.0, reason="Too tight for 55pt ATR")
    assert r_vol["status"] == "REJECTED"
    assert "ATR_BREAKEVEN_VETO" in r_vol["reason"]

    # Explicit FORCE override works and LIVE broker shares the exact same guardrails
    assert cockpit.manage_position(tid_c, "TRAIL_SL", new_sl=102.0, reason="EOD lock FORCE")["status"] == "SL_UPDATED"

    live_broker = LiveKiteExecutionBroker(ledger=cockpit.ledger, feed=fd_c, policy=cockpit.policy)
    open_row = cockpit.ledger.get_open_trades()[0]
    # Now unlock breakeven (mark 140 >= 134.95), max_step = 121, yet new_sl=115 leaves 25 < 34.93 ATR cushion
    fd_c.contract_quotes["NIFTY26D0125900CE"].update({"bid": 140.00, "ask": 140.80, "mark": 140.00, "ltp": 140.40})
    r_live = live_broker.execute_exit(
        trade=open_row, mark=140.0, action="TRAIL_SL", reason="Tighten inside ATR", regime="EXPIRY_DAY", new_sl=115.0
    )
    assert r_live["status"] == "REJECTED"
    assert "ATR_CHANDELIER_VETO" in r_live["reason"]


def test_cio_helper_preflight_pulse_and_sl_audit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import execution.cockpit.cio_helper as cio_helper

    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 11, 30, 10, 30, tzinfo=IST)
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt)
    cockpit._mc_engine = None

    pre = cio_helper.run_preflight(cockpit=cockpit, check_cuda=False)
    assert pre["status"] == "OK"
    assert pre["authority"]["execution_authority_mode"] == "EXTERNAL_CIO_ONLY"
    assert "PREFLIGHT" in pre["formatted_text"]

    audit = cio_helper.run_sl_audit("NIFTY", "CE", spot_sl=24450.0, lots=1, cockpit=cockpit)
    assert audit["status"] == "OK"
    assert audit["spot"] == 24500.0
    assert len(audit["candidates"]) >= 1
    assert audit["vertical_spread"] is not None
    assert "SL-AUDIT NIFTY CE" in audit["formatted_text"]

    # Too-wide spot SL flags deep wipeout instead of falsely reporting OK
    bad_audit = cio_helper.run_sl_audit("RELIANCE", "CE", spot_sl=1100.0, lots=1, cockpit=cockpit)
    assert bad_audit["status"] == "OK"
    assert any(not c["sl_viable"] for c in bad_audit["candidates"])
    assert "SL_TOO_DEEP_FOR_STRIKE" in bad_audit["formatted_text"]

    ent = _authorize(cockpit, 
        "NIFTY", "CE", "NIFTY26DEC24500CE", lots=1, stop_loss_option=80.0, spot_stop_loss=24450.0
    )
    assert ent["status"] == "OPENED_TRADE"

    pulse = cio_helper.run_pulse(cockpit=cockpit, mark_read=False, force_briefing=True)
    assert pulse["status"] == "OK"
    assert len(pulse["open_trades"]) == 1
    assert pulse["open_trades"][0]["trailing_guidance"]["atr_cushion"] > 0
    assert pulse["pnl"]["combined_daily_pnl_inr"] == pulse["pnl"]["today_realized_pnl_inr"] + pulse["pnl"]["total_unrealized_pnl_inr"]
    assert "Trade #" in pulse["formatted_text"]
    assert "PulseFresh=" in pulse["formatted_text"]
    assert "Hold:" in pulse["formatted_text"]
    assert pulse["open_trades"][0]["position_math"]["status"] == "OK"


def test_combined_drawdown_zero_quote_and_spread_reconciliation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import execution.cockpit.cio_helper as cio_helper

    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 11, 30, 11, 0, tzinfo=IST)
    pol = dataclasses.replace(
        get_trading_policy(),
        demat_budget_inr=60000.0,
        max_position_deployment_inr=60000.0,
        max_concurrent_positions=3,
        max_single_trade_risk_inr=3000.0,
        daily_loss_limit_inr=6000.0,
        spread_entry_enabled=True,
    )
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt, policy=pol)
    cockpit._mc_engine = None
    tpath = tmp_path / "armed_triggers.json"

    # 1. sl-audit direction-matched vertical spread & invalid spot SL side check
    pe_audit = cio_helper.run_sl_audit("NIFTY", "PE", spot_sl=24550.0, lots=1, cockpit=cockpit)
    assert pe_audit["status"] == "OK"
    assert pe_audit["spot_sl_valid"] is True
    assert pe_audit["vertical_spread"] is not None
    assert pe_audit["vertical_spread"]["long_contract"].endswith("PE")

    inv_audit = cio_helper.run_sl_audit("NIFTY", "CE", spot_sl=24600.0, lots=1, cockpit=cockpit)
    assert inv_audit["spot_sl_valid"] is False
    assert "INVALID_SPOT_SL_SIDE" in inv_audit["formatted_text"]

    # 2. Guardian exits on genuine 0-bid spread collapse (never masks back to entry_px)
    sp = _authorize(cockpit, 
        "RELIANCE", "CE", "RELIANCE26DEC1300CE", short_contract="RELIANCE26DEC1320CE",
        lots=2, stop_loss_option=9.0, spot_stop_loss=1292.0,
    )
    assert sp["status"] == "OPENED_TRADE"
    tid_sp = sp["trade_id"]

    # Partial close (1 lot) + final close (1 lot) preserves exact 6-order brokerage (2*20 entry + 2*20 part + 2*20 final)
    cockpit.feed.contract_quotes["RELIANCE26DEC1300CE"].update({"bid": 49.0, "mark": 49.0, "ltp": 49.0})
    cockpit.feed.contract_quotes["RELIANCE26DEC1320CE"].update({"ask": 31.0, "mark": 31.0, "ltp": 31.0})
    part = cockpit.manage_position(tid_sp, "PARTIAL_BOOK", exit_lots=1, reason="Book half spread")
    assert part["status"] == "PARTIAL_BOOKED"

    cockpit.feed.contract_quotes["RELIANCE26DEC1300CE"].update({"bid": 0.0, "mark": 0.0, "ltp": 0.0})
    cockpit.feed.contract_quotes["RELIANCE26DEC1320CE"].update({"ask": 0.05, "mark": 0.05, "ltp": 0.05})
    g_res = guardian.run_guardian_cycle(cockpit, now_ist=market_dt, trigger_path=tpath)
    assert any(e["rule"] == "HARD_OPTION_SL" for e in g_res["exits"])
    assert cockpit.ledger.get_open_trades() == []

    # Exact entry_friction split check: half entry friction allocated cleanly (no double brokerage on runner)
    trades = {t["trade_id"]: t for t in cockpit.ledger.get_all_trades()}
    booked_row = trades[part["booked_trade_id"]]
    runner_row = trades[tid_sp]
    assert round(float(booked_row["entry_friction"]) + float(runner_row["entry_friction"]), 2) > 40.0
    assert abs(float(booked_row["entry_friction"]) - float(runner_row["entry_friction"])) <= 0.02

    # 3. Realized + Live Open Unrealized combined drawdown hard halt in authorize_entry
    # After RELIANCE spread net realized loss (~ -2200), add -1500 closed loss (~ -3700 realized)
    t_loss1 = cockpit.ledger.open_trade(
        "INFY", "INFY26DEC1600PE", "PE", 35.0, 20.0, 60.0,
        lots=1, lot_size=300, entry_ts=market_dt.isoformat(),
    )
    cockpit.ledger.close_trade(t_loss1, 30.0, "Loss 1", exit_ts=market_dt.isoformat())  # ~ -1560 realized -> ~ -3760 total realized (still above -6000)

    ent_open = _authorize(cockpit, "NIFTY", "CE", "NIFTY26DEC24500CE", lots=1, stop_loss_option=90.0)
    assert ent_open["status"] == "OPENED_TRADE"
    auth = cockpit.get_trading_authority()
    limit = round(-float(cockpit.policy.daily_loss_limit_inr), 2)
    realized = float(auth["budget"]["today_realized_pnl_inr"])
    # Move the mark low enough that realized + unrealized cross the configured daily halt.
    target_bid = max(0.05, round(110.5 - ((-limit - 500.0) - realized) / 75.0, 2))
    cockpit.feed.contract_quotes["NIFTY26DEC24500CE"].update({"bid": target_bid, "mark": target_bid, "ltp": target_bid})

    auth = cockpit.get_trading_authority()
    assert auth["budget"]["today_realized_pnl_inr"] > limit
    assert auth["budget"]["combined_daily_pnl_inr"] <= limit
    assert auth["budget"]["drawdown_halted"] is True

    rej_dd = _authorize(cockpit, "RELIANCE", "CE", "RELIANCE26DEC1300CE", lots=1, stop_loss_option=34.0)
    assert rej_dd["status"] == "REJECTED"
    assert "DAILY_DRAWDOWN_HARD_HALT" in rej_dd["reason"]

    # 4. Two consecutive losses within 30m triggers cooldown_active telemetry
    t_loss2 = cockpit.ledger.open_trade(
        "INFY", "INFY26DEC1600PE", "PE", 35.0, 20.0, 60.0,
        lots=1, lot_size=300, entry_ts=market_dt.isoformat(),
    )
    cockpit.ledger.close_trade(t_loss2, 30.0, "Loss 2", exit_ts=market_dt.isoformat())
    streak = cockpit.ledger.get_today_loss_streak(now_dt=market_dt)
    assert streak["consecutive_losses"] >= 2
    assert streak["cooldown_active"] is True
    pre = cio_helper.run_preflight(cockpit=cockpit, check_cuda=False)
    assert "[COOLDOWN_30M_ACTIVE]" in pre["formatted_text"]


# ==============================================================================
# 7. Priority 1 & 2 Regression Suite (Dec 2026 Audit Fixes)
# ==============================================================================

def test_desk_nested_schema_no_fake_vix_and_varuma_premarket_check(tmp_path: Path) -> None:
    from modules.telemetry.engine import TelemetryEngine
    from modules.varuma.engine import VarumaEngine

    # 1. Nested macro_tide / frontier parsing without fake 14.5 VIX
    nested_pulse = {
        "status": "OK",
        "timestamp": time.time(),
        "macro_tide": {
            "INDIA_VIX": {"ltp": 16.35},
            "NIFTY": {"spot": 25812.5},
            "BANKNIFTY": {"spot": 63510.0},
        },
        "frontier": {"regime": "BEARISH_MOMENTUM"},
        "macro_confidence": 0.81,
    }
    pfile = tmp_path / "pulse.json"
    pfile.write_text(json.dumps(nested_pulse), encoding="utf-8")
    eng_file = TelemetryEngine(pulse_path=pfile, master_db_path=tmp_path / "no.db")
    res_f = eng_file.read_pulse(now_timestamp=nested_pulse["timestamp"] + 1.0)
    assert res_f.is_fresh is True
    assert res_f.india_vix == 16.35
    assert res_f.nifty_ltp == 25812.5
    assert res_f.banknifty_ltp == 63510.0
    assert res_f.macro_regime == "BEARISH_MOMENTUM"

    # Missing VIX in file must fail closed (is_fresh=False, india_vix=0.0), NEVER fake 14.5
    pfile_bad = tmp_path / "pulse_bad.json"
    pfile_bad.write_text(json.dumps({"timestamp": time.time(), "nifty_ltp": 25000.0}), encoding="utf-8")
    eng_bad = TelemetryEngine(pulse_path=pfile_bad, master_db_path=tmp_path / "no.db")
    res_bad = eng_bad.read_pulse()
    assert res_bad.is_fresh is False
    assert res_bad.india_vix == 0.0

    # 2. Varuma find_latest_trading_date must skip tape-only dirs without nse/premarket.json
    root = tmp_path / "by_date"
    (root / "2026-12-01" / "tape").mkdir(parents=True)
    (root / "2026-11-28" / "nse").mkdir(parents=True)
    (root / "2026-11-28" / "nse" / "premarket.json").write_text("{}", encoding="utf-8")
    v = VarumaEngine(data_roots=[root], ai_runtime_dir=tmp_path / "rt")
    assert v.find_latest_trading_date() == "2026-11-28"


def test_sensibull_nuvama_directional_walls_live_iv_and_0dte(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import execution.cockpit.cio_helper as cio_helper
    from execution.analytics.greeks_gex import FrontierAnalyticsEngine, effective_dte_days
    from modules.sensibull.engine import OptionStrikeData as SOpt, SensibullEngine
    from execution.analytics.options_analytics import NuvamaOptionsEngine, OptionStrikeData as NOpt

    # 1. Sensibull + Nuvama: huge call_oi ITM below spot (25700) must NOT invert Call Wall below spot (25800)
    s_chain = [
        SOpt(strike=25700.0, call_oi=9_000_000, put_oi=300_000, call_ltp=150.0, put_ltp=25.0, call_bid=149.0, call_ask=151.0, put_bid=24.5, put_ask=25.5),
        SOpt(strike=25800.0, call_oi=500_000, put_oi=2_500_000, call_ltp=80.0, put_ltp=75.0, call_bid=79.5, call_ask=80.5, put_bid=74.5, put_ask=75.5, call_change_oi=-100000, put_change_oi=200000),
        SOpt(strike=25950.0, call_oi=3_200_000, put_oi=400_000, call_ltp=24.0, put_ltp=175.0, call_bid=23.5, call_ask=24.5, put_bid=174.0, put_ask=176.0),
    ]
    sens = SensibullEngine().analyze("NIFTY", spot_price=25800.0, chain=s_chain, lot_size=65, atr_5m=30.0, dte=0.5, spot_px_chg=10.0)
    assert sens is not None
    assert sens.call_wall_strike == 25950.0
    assert sens.put_wall_strike == 25800.0
    assert sens.call_wall_headroom_atr > 0.0

    n_chain = [
        NOpt(strike=25700.0, call_oi=9_000_000, put_oi=300_000, call_ltp=150.0, put_ltp=25.0),
        NOpt(strike=25800.0, call_oi=500_000, put_oi=2_500_000, call_ltp=80.0, put_ltp=75.0),
        NOpt(strike=25950.0, call_oi=3_200_000, put_oi=400_000, call_ltp=24.0, put_ltp=175.0),
    ]
    nuv = NuvamaOptionsEngine.analyze(underlying_price=25800.0, chain=n_chain, symbol="NIFTY", dte=0.5)
    assert nuv.call_wall_strike == 25950.0
    assert nuv.put_wall_strike == 25800.0
    assert nuv.trade_recommendation == "STAND_ASIDE"
    assert all(k["call_buildup"] == "Unavailable (No PrevClose)" for k in nuv.key_strikes)

    # 2. effective_dte_days preserves 0-DTE decay instead of converting 0 -> 1.0 or 2.0
    dt_open = datetime(2026, 12, 1, 9, 45, tzinfo=IST)
    dt_late = datetime(2026, 12, 1, 15, 0, tzinfo=IST)
    assert 0.85 <= effective_dte_days(0, now_ist=dt_open) <= 0.95
    assert 0.05 <= effective_dte_days(0, now_ist=dt_late) <= 0.12

    # 3. Live IV solver recovers elevated option IV instead of assuming 0.18
    iv_solved = FrontierAnalyticsEngine.solve_effective_iv(
        market_price=120.0, spot=25800.0, strike=25800.0, dte=1.0, option_type="CE"
    )
    assert iv_solved >= 0.20

    # 4. run_sl_audit handles 0-DTE cleanly via mocked cockpit
    _patch_runtime_paths(monkeypatch, tmp_path)
    cockpit = _make_test_cockpit(tmp_path, now_dt=dt_late)
    cockpit.feed.expiry = "2026-12-01"
    cockpit.feed.spot_ltps["NIFTY"] = 24500.0
    res_0dte = cio_helper.run_sl_audit("NIFTY", "CE", spot_sl=24450.0, lots=1, cockpit=cockpit)
    assert res_0dte["status"] == "OK"


def test_5m_cache_ttl_stage2_chop_cooldown_spread_and_mfe_mae(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from execution.data.live_kite_feed import LiveKiteFeed

    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 12, 2, 10, 30, tzinfo=IST)

    # 1. fetch_historical_5m_bars must invalidate same-day cache older than 60s
    feed = LiveKiteFeed.__new__(LiveKiteFeed)
    monkeypatch.setattr(feed, "get_symbol_meta", lambda s: {"symbol": "NIFTY", "spot_token": 256265})
    calls = {"n": 0}

    class _MockKite:
        def historical_data(self, *args: Any, **kwargs: Any) -> List[Dict[str, Any]]:
            calls["n"] += 1
            return [{"date": "2026-12-02 09:20:00", "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 1000}]

    monkeypatch.setattr(feed, "_ensure_kite", lambda: _MockKite())
    import execution.data.live_kite_feed as lkf

    fake_ai = tmp_path / "exec_dir"
    cache_dir = fake_ai / "runtime" / "history_cache"
    cache_dir.mkdir(parents=True)
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    cfile = cache_dir / f"NIFTY_15d_{today_str}.json"
    cfile.write_text('[{"date":"old"}]', encoding="utf-8")
    stale_t = time.time() - 120.0
    import os
    os.utime(cfile, (stale_t, stale_t))
    monkeypatch.setattr(lkf, "AI_DIR", fake_ai)
    fresh_bars = feed.fetch_historical_5m_bars("NIFTY", days=15, use_cache=True)
    assert calls["n"] == 1
    assert fresh_bars and fresh_bars[0]["date"] == "2026-12-02 09:20:00"
    # Second call within 60s uses cache without hitting Kite
    _ = feed.fetch_historical_5m_bars("NIFTY", days=15, use_cache=True)
    assert calls["n"] == 1

    # 2. authorize_entry enforces 2.5% default spread cap + MFE/MAE tracking + COOLDOWN_30M_ACTIVE
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt)
    cockpit._mc_engine = None
    cockpit.feed.contract_quotes["RELIANCE26DEC1300CE"].update({"bid": 40.0, "ask": 42.2, "ltp": 41.0, "mark": 40.0})
    rej_sp = _authorize(cockpit, "RELIANCE", "CE", "RELIANCE26DEC1300CE", lots=1, stop_loss_option=34.0)
    assert rej_sp["status"] == "REJECTED" and "WIDE_BID_ASK_SPREAD" in rej_sp["reason"]

    # Normalize spread, open trade, run guardian tick above & below entry, verify MFE/MAE saved
    cockpit.feed.contract_quotes["RELIANCE26DEC1300CE"].update({"bid": 41.8, "ask": 42.2, "ltp": 42.0, "mark": 42.0})
    ent = _authorize(cockpit, "RELIANCE", "CE", "RELIANCE26DEC1300CE", lots=1, stop_loss_option=34.0)
    assert ent["status"] == "OPENED_TRADE"
    tid = ent["trade_id"]

    tpath = tmp_path / "armed_triggers.json"
    cockpit.feed.contract_quotes["RELIANCE26DEC1300CE"].update({"bid": 48.0, "mark": 48.0, "ltp": 48.0})
    guardian.run_guardian_cycle(cockpit, now_ist=market_dt, trigger_path=tpath)
    cockpit.feed.contract_quotes["RELIANCE26DEC1300CE"].update({"bid": 39.0, "mark": 39.0, "ltp": 39.0})
    guardian.run_guardian_cycle(cockpit, now_ist=market_dt, trigger_path=tpath)
    row = next(r for r in cockpit.ledger.get_open_trades() if r["trade_id"] == tid)
    assert row["max_mark_seen"] == 48.0
    assert row["min_mark_seen"] == 39.0
    assert row["mfe_pct"] > 10.0
    assert row["mae_pct"] < 0.0

    # Two recent losses on same IST date -> authorize_entry rejects COOLDOWN_30M_ACTIVE
    cockpit.manage_position(tid, "EXIT", reason="Close test 1")
    # Stamp the fixture's own session clock: without it the loss lands on the real
    # wall-clock date and the 30-min cooldown is silently computed for another day.
    t2 = cockpit.ledger.open_trade(
        "INFY", "INFY26DEC1600PE", "PE", 35.0, 20.0, 60.0,
        lots=1, lot_size=300, entry_ts=market_dt.isoformat(),
    )
    cockpit.ledger.close_trade(t2, 33.0, "Loss 2", exit_ts=market_dt.isoformat())
    rej_cd = _authorize(cockpit, "RELIANCE", "CE", "RELIANCE26DEC1300CE", lots=1, stop_loss_option=34.0)
    assert rej_cd["status"] == "REJECTED" and "COOLDOWN_30M_ACTIVE" in rej_cd["reason"]

    # 3. Live wall-clock mode (now_dt=None -> _current_ist() is None) must inspect cleanly without AttributeError
    live_cockpit = _make_test_cockpit(tmp_path, now_dt=None)
    live_cockpit._mc_engine = None
    live_setup = live_cockpit.analyze_symbol_setup("RELIANCE")
    assert live_setup is not None and live_setup["effective_dte_days"] >= 0.02




def test_nse_expiry_weekday_and_structural_target_never_zero(tmp_path: Path) -> None:
    """NSE-only book: only Tuesday is an expiry day; and a one-sided thin chain must
    never emit a 0.0 structural target that reads as 'already achieved' downstream."""
    from datetime import date

    from execution.analytics.options_analytics import NuvamaOptionsEngine, OptionStrikeData as NOpt
    from execution.core.trading_policy import TradingPolicy

    # 1. NSE schedule: NIFTY weekly + all NSE monthly F&O expiry sit on Tuesday.
    assert TradingPolicy.is_expiry_day(date(2026, 12, 8)) is True   # Tuesday (weekly)
    assert TradingPolicy.is_expiry_day(date(2026, 12, 29)) is True  # last Tuesday (monthly)
    assert TradingPolicy.is_expiry_day(date(2026, 12, 31)) is False  # last Thursday: BSE, not NSE
    assert TradingPolicy.is_expiry_day(date(2026, 12, 3)) is False   # ordinary Thursday

    # 2. Spot has gapped above the entire chain -> no Call Wall above spot exists.
    #    BULLISH_FLOW still fires, so the structural target/stop must stay real prices.
    spot = 26000.0
    chain = [
        NOpt(strike=25400.0, call_oi=800_000, put_oi=200_000, call_ltp=610.0, put_ltp=10.0,
             call_change_oi=-50000, put_change_oi=0),
        NOpt(strike=25500.0, call_oi=900_000, put_oi=300_000, call_ltp=505.0, put_ltp=5.0,
             call_change_oi=-80000, put_change_oi=60000),
    ]
    res = NuvamaOptionsEngine.analyze(underlying_price=spot, chain=chain, symbol="NIFTY", dte=1.0)
    assert res.call_wall_strike == 0.0  # no strike at/above spot
    assert res.trade_recommendation == "BUY_CE"
    assert res.structural_target_index > spot
    assert res.structural_stop_index > 0.0


def test_executor_poll_grid_is_wired_into_the_mc_gate() -> None:
    """The MC stop-fill model must inherit the guardian's real poll interval.

    A polled 4 s executor cannot fill at the 5-minute bar's low. If this wiring is lost the
    gate silently reverts to an adversarial fill and overstates stop losses ~2x on 0-DTE.
    """
    from simulator.mcuda import APEXConfig
    from execution.core.trading_policy import get_trading_policy

    pol = get_trading_policy()
    assert pol.executor_poll_seconds == pytest.approx(4.0)
    assert 0.5 <= pol.executor_poll_seconds <= 300.0

    # 300 s == one bar reproduces the legacy bar-extreme fill; out-of-range must be refused.
    assert APEXConfig(executor_poll_seconds=300.0).executor_poll_seconds == 300.0
    for bad in (0.0, -1.0, 301.0):
        with pytest.raises(ValueError):
            APEXConfig(executor_poll_seconds=bad)

    # The live cockpit engine must carry the policy value, not the class default.
    import execution.cockpit.trader_cockpit as trader_cockpit

    cp = trader_cockpit.TraderCockpit.__new__(trader_cockpit.TraderCockpit)
    cp.policy = pol
    cp._mc_engine = None
    cp._mc_engine_attempted = False
    eng = cp._get_mc_engine()
    if eng is not None:
        assert eng.cfg.executor_poll_seconds == pytest.approx(pol.executor_poll_seconds)


def test_tape_selfcheck_and_guardian_records_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The 4-second tape is the only high-frequency record this system keeps.

    Locks in: (a) the offline harness verifies itself, (b) guardian actually appends to it
    without any extra API call, (c) a broken recorder never breaks the safety loop.
    """
    import execution.data.tape as tape_mod

    assert tape_mod.selfcheck(tmp_path / "selfcheck") == 0

    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 12, 2, 10, 30, tzinfo=IST)
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt)
    cockpit._mc_engine = None
    cockpit.feed.contract_quotes["RELIANCE26DEC1300CE"].update(
        {"bid": 41.8, "ask": 42.2, "ltp": 42.0, "mark": 42.0, "oi": 1_234_000}
    )
    cockpit.feed.spot_ltps["RELIANCE"] = 1_310.5
    ent = _authorize(cockpit, "RELIANCE", "CE", "RELIANCE26DEC1300CE", lots=1, stop_loss_option=34.0)
    assert ent["status"] == "OPENED_TRADE"

    rec = tape_mod.TapeRecorder(tmp_path / "tape", flush_every=1)
    # 1. Flat book must still record benchmark index spots (no missing sessions).
    cockpit.manage_position(ent["trade_id"], "EXIT", reason="Close before flat tape test")
    guardian.run_guardian_cycle(
        cockpit, now_ist=market_dt, trigger_path=tmp_path / "armed_triggers.json", tape=rec,
    )
    # 2. Re-open a single-stock trade; both RELIANCE and index spots (NIFTY) must record on every poll.
    ent2 = _authorize(cockpit, "RELIANCE", "CE", "RELIANCE26DEC1300CE", lots=1, stop_loss_option=34.0)
    assert ent2["status"] == "OPENED_TRADE"
    for i in range(1, 3):
        guardian.run_guardian_cycle(
            cockpit, now_ist=market_dt + timedelta(seconds=4 * i),
            trigger_path=tmp_path / "armed_triggers.json", tape=rec,
        )
    rec.close()

    dbs = sorted((tmp_path / "tape").glob("tape_*.db"))
    assert dbs, "guardian created no tape partition"
    back = tape_mod.load_ticks(dbs[0], "RELIANCE")
    assert back["ts"].size == 2, f"expected 2 polls recorded, got {back['ts'].size}"
    assert abs(float(back["spot"][-1]) - 1_310.5) < 1e-9
    assert float(back["ltp"][-1]) == pytest.approx(42.0)
    assert float(back["oi"][-1]) == pytest.approx(1_234_000.0)
    back_nifty = tape_mod.load_ticks(dbs[0], "NIFTY")
    assert back_nifty["ts"].size == 3, f"expected 3 NIFTY polls (1 flat + 2 during RELIANCE trade), got {back_nifty['ts'].size}"

    # A recorder whose storage is unwritable must degrade silently, not raise.
    class _BrokenTape:
        def tick(self, *a: Any, **k: Any) -> bool:
            raise RuntimeError("disk gone")

    guardian.run_guardian_cycle(
        cockpit, now_ist=market_dt, trigger_path=tmp_path / "armed_triggers.json", tape=_BrokenTape()
    )


def test_tape_drops_after_hours_rows_and_one_sided_depth(tmp_path: Path) -> None:
    """A frozen after-close book and a one-sided depth must never enter the tape.

    2026-12-04 recorded 4,971 rows after 15:30 IST (up to 17:21:56), and 3,415 `bid_qty5`
    rows against only 3,074 `ask_qty5`. Both corrupt any l1_imb score, so the recorder
    refuses them instead of writing a sample where spot could not move.
    """
    import numpy as np
    import execution.data.tape as tape_mod

    rec = tape_mod.TapeRecorder(tmp_path / "tape_hygiene", flush_every=1)
    inside = datetime(2026, 12, 2, 10, 30, tzinfo=IST).timestamp()  # Wednesday
    after_close = datetime(2026, 12, 2, 16, 15, tzinfo=IST).timestamp()
    saturday = datetime(2026, 12, 5, 10, 30, tzinfo=IST).timestamp()

    assert rec.tick("NIFTY", inside, spot=25_000.0, bid_qty5=400, ask_qty5=300) is True
    assert rec.tick("NIFTY", after_close, spot=25_000.0) is False
    assert rec.tick("NIFTY", saturday, spot=25_000.0) is False
    assert rec.errors == 0, "a policy skip is not a recorder error"
    assert rec.tick("NIFTY", inside + 4.0, spot=25_001.0, bid_qty5=400) is True
    rec.close()

    back = tape_mod.load_ticks(tmp_path / "tape_hygiene" / "tape_2026-12-02.db", "NIFTY")
    assert back["ts"].size == 2, f"only the two in-session rows are stored, got {back['ts'].size}"
    assert float(back["l1_imb"][0]) == pytest.approx((400 - 300) / 700)
    assert np.isnan(back["bid_qty5"][-1]), "one-sided depth is stored as missing, never as half a book"
    assert np.isnan(back["l1_imb"][-1]), "one-sided depth must not produce an imbalance"


def test_index_l1_depth_comes_from_the_front_month_future(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An index spot book has no traded size; its front-month future does.

    2026-12-03/04 tape rows prove the gap: stocks carry `l1_imb` on every row, NIFTY and
    BANKNIFTY on none, while those same rows still carry vwap/oi (so the snapshot reached
    the tape and only the size was missing). `NSE:NIFTY 50` is not traded, so its depth has
    zero quantity; `NIFTY26DECFUT` is the real index order book.
    """
    import numpy as np
    import sqlite3
    import execution.data.tape as tape_mod
    from execution.data.live_kite_feed import LiveKiteFeed

    class _Kite:
        def __init__(self) -> None:
            self.keys: List[str] = []

        def quote(self, keys: List[str]) -> Dict[str, Any]:
            self.keys.extend(keys)
            if any("FUT" in k for k in keys):
                return {
                    "NFO:NIFTY26DECFUT": {
                        "depth": {
                            "buy": [{"price": 25_009.9, "quantity": 400}],
                            "sell": [{"price": 25_010.1, "quantity": 300}],
                        }
                    }
                }
            return {
                "NSE:NIFTY 50": {
                    "depth": {
                        "buy": [{"price": 25_009.9, "quantity": 0}],
                        "sell": [{"price": 25_010.1, "quantity": 0}],
                    }
                }
            }

    feed = LiveKiteFeed(bridge=object())
    feed._index_futs = {"NIFTY": "NIFTY26DECFUT"}
    kite = _Kite()
    monkeypatch.setattr(feed, "_ensure_kite", lambda: kite)

    got = feed._index_fut_l1("NIFTY")
    assert got is not None
    source, bid_d, ask_d = got
    assert source == "fut:NIFTY26DECFUT"
    assert sum(q for _, q in bid_d) == 400
    assert sum(q for _, q in ask_d) == 300
    assert kite.keys == ["NFO:NIFTY26DECFUT"], "the future is quoted, never the untraded index"

    # Unknown front-month contract: no depth is invented.
    feed._index_futs = {}
    assert feed._index_fut_l1("NIFTY") is None

    inside = datetime(2026, 12, 2, 10, 30, tzinfo=IST).timestamp()  # Wednesday
    snap = LiveMarketSnapshot(
        symbol="NIFTY",
        spot_symbol="NSE:NIFTY 50",
        spot_price=25_010.0,
        vwap_live=25_000.0,
        prev_close=24_900.0,
        lot_size=65,
        strike_step=50.0,
        expiry="2026-12-29",
        chain=[],
        contract_map={},
        price_history=[25_000.0],
        volume_history=[1],
        fetched_at=inside,
        spot_bid_depth=[(25_009.9, 400)],
        spot_ask_depth=[(25_010.1, 300)],
        l1_source="fut:NIFTY26DECFUT",
    )
    rec = tape_mod.TapeRecorder(tmp_path / "tape_fut", flush_every=1)
    assert rec.record_snapshot(snap, inside) is True
    rec.close()

    db = tmp_path / "tape_fut" / "tape_2026-12-02.db"
    back = tape_mod.load_ticks(db, "NIFTY")
    assert float(back["l1_imb"][0]) == pytest.approx((400 - 300) / 700)
    assert np.isfinite(float(back["l1_imb"][0]))
    conn = sqlite3.connect(str(db))
    extra = conn.execute("select extra_json from ticks where symbol = 'NIFTY'").fetchone()[0]
    conn.close()
    assert json.loads(extra)["l1"] == "fut:NIFTY26DECFUT", "the row says which book it measured"


def test_index_fut_front_month_is_read_from_the_instruments_file(tmp_path: Path) -> None:
    """Only the nearest unexpired index future is kept, and a stock future is never an index.

    NFO-FUT also lists every stock future (~200 names), so an unfiltered map would claim an
    index book for SBIN and an expired month for NIFTY. `_index_fut_l1` only quotes
    `INDEX_SPOT_MAP` names, so the map must be built the same way.
    """
    from execution.data.live_kite_feed import LiveKiteFeed

    today = datetime.now(IST).date()
    dec = (today + timedelta(days=10)).isoformat()
    jan = (today + timedelta(days=40)).isoformat()
    nov = (today - timedelta(days=10)).isoformat()

    def _fut(name: str, tsym: str, exp: str) -> Dict[str, Any]:
        return {
            "segment": "NFO-FUT",
            "instrument_type": "FUT",
            "tradingsymbol": tsym,
            "name": name,
            "expiry": exp,
            "lot_size": 65,
        }

    blob = [
        _fut("NIFTY", "NIFTY26DECFUT", dec),
        _fut("NIFTY", "NIFTY26JANFUT", jan),
        _fut("NIFTY", "NIFTY26NOVFUT", nov),
        _fut("SBIN", "SBIN26DECFUT", dec),
        {
            "segment": "NFO-OPT",
            "instrument_type": "CE",
            "tradingsymbol": "NIFTY26DEC25000CE",
            "name": "NIFTY",
            "expiry": dec,
            "lot_size": 65,
            "strike": 25000,
        },
    ]
    inst_path = tmp_path / "instruments.json"
    inst_path.write_text(json.dumps({"raw": blob}), encoding="utf-8")

    class _Bridge:
        def get_master_instruments_path(self) -> Path:
            return inst_path

    feed = LiveKiteFeed(bridge=_Bridge())
    assert feed._ensure_instruments() is True
    assert feed._index_futs == {"NIFTY": "NIFTY26DECFUT"}, "nearest unexpired month only"
    assert "SBIN" not in feed._index_futs, "a stock future is not an index book"


def test_tape_tags_the_future_book_only_and_leaves_spot_rows_untagged(
    tmp_path: Path,
) -> None:
    """A spot row stays untagged; only a non-spot book says `{"l1": "fut:..."}`.

    `guardian._record_tape` already writes `extra_json={"opt": ...}` on the same primary key,
    so stamping `{"l1": "spot"}` on every snapshot row is noise a replacement can lose
    without telling anyone which book the row actually measured.
    """
    import sqlite3
    import execution.data.tape as tape_mod

    inside = datetime(2026, 12, 2, 10, 31, tzinfo=IST).timestamp()

    def _snap(source: str, ts: float) -> LiveMarketSnapshot:
        return LiveMarketSnapshot(
            symbol="NIFTY",
            spot_symbol="NSE:NIFTY 50",
            spot_price=25_010.0,
            vwap_live=25_000.0,
            prev_close=24_900.0,
            lot_size=65,
            strike_step=50.0,
            expiry="2026-12-29",
            chain=[],
            contract_map={},
            price_history=[25_000.0],
            volume_history=[1],
            fetched_at=ts,
            spot_bid_depth=[(25_009.9, 400)],
            spot_ask_depth=[(25_010.1, 300)],
            l1_source=source,
        )

    rec = tape_mod.TapeRecorder(tmp_path / "tape_tag", flush_every=1)
    assert rec.record_snapshot(_snap("spot", inside), inside) is True
    assert rec.record_snapshot(_snap("fut:NIFTY26DECFUT", inside + 4.0), inside + 4.0) is True
    rec.close()

    conn = sqlite3.connect(str(tmp_path / "tape_tag" / "tape_2026-12-02.db"))
    rows = conn.execute("select l1_imb, extra_json from ticks order by ts").fetchall()
    conn.close()
    assert rows[0][1] is None, "a spot book row must stay untagged"
    assert float(rows[0][0]) == pytest.approx((400 - 300) / 700), "spot depth still scores"
    assert json.loads(rows[1][1])["l1"] == "fut:NIFTY26DECFUT"


def test_tape_report_scores_only_rows_that_measured_the_feature() -> None:
    """A forward-filled copy is the same quote, not a new observation.

    `tape.build_dataset` fills `l1_imb` up to 300 s across the 4 s rows, so one 1-minute
    snapshot is scored up to 75 times and its per-day AUC is the AUC of duplicated
    plateaus. `report` must score the rows that measured the field, and say how many rows
    it left out.
    """
    import numpy as np
    import execution.data.tape as tape_mod

    ts = np.array([100.0 + 4.0 * i for i in range(10)])
    l1 = np.full(10, np.nan)
    l1[[0, 8]] = [0.4, -0.3]
    mask = tape_mod._measured_rows_mask({"ts": ts, "l1_imb": l1}, ts, "l1_imb")
    assert mask.tolist() == [
        True, False, False, False, False, False, False, False, True, False
    ], "only the rows that carried a depth quote are scored"
    # vwap is measured only when positive: a stale 0.0 is still "missing".
    vwap = np.array([0.0, 25_000.0, 25_001.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
    mask_v = tape_mod._measured_rows_mask({"ts": ts, "vwap": vwap}, ts, "vwap")
    assert mask_v.tolist() == [
        False, True, True, False, False, False, False, False, False, False
    ]


# ==============================================================================
# 7. Book-Level Risk Cap (sum of open risk vs the daily loss limit)
# ==============================================================================

def test_book_risk_cap_rejects_when_open_risk_consumes_daily_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 11, 30, 10, 15, tzinfo=IST)
    pol = dataclasses.replace(
        get_trading_policy(),
        demat_budget_inr=60000.0,
        max_position_deployment_inr=60000.0,
        max_concurrent_positions=3,
        max_single_trade_risk_inr=3000.0,
        daily_loss_limit_inr=6000.0,
        spread_entry_enabled=True,
    )
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt, policy=pol)
    cockpit._mc_engine = None

    # Rs 4,000 of live risk at the current stop on an unrelated underlying.
    cockpit.ledger.open_trade(
        "TCS", "TCS26DEC3500CE", "CE", 100.0, 80.0, 140.0,
        lots=1, lot_size=200, entry_ts=market_dt.isoformat(),
    )

    # Size the new trade above the policy remaining risk (limit - 4,000 open risk),
    # but still below the per-trade cap, so only the book-level cap can reject it.
    limit = float(cockpit.policy.daily_loss_limit_inr)
    over_book_sl = round(42.2 - (limit - 4000.0 + 500.0) / 250.0, 2)
    res = _authorize(cockpit, "RELIANCE", "CE", "RELIANCE26DEC1300CE", lots=1, stop_loss_option=over_book_sl)
    assert res["status"] == "REJECTED"
    assert "BOOK_RISK_CAP_EXCEEDED" in res["reason"]

    auth = cockpit.get_trading_authority()
    assert auth["budget"]["open_risk_inr"] == 4000.0
    assert auth["budget"]["remaining_risk_inr"] == round(limit - 4000.0, 2)


def test_gex_flip_finds_spot_zero_gamma_crossing() -> None:
    from execution.analytics.greeks_gex import FrontierAnalyticsEngine
    from execution.analytics.options_analytics import OptionStrikeData as GOpt

    # Realistic Put-below-spot / Call-above-spot OI layout: zero-gamma sits near 25020, NOT call wall 25200.
    chain = [
        GOpt(strike=24800.0, call_oi=100_000, put_oi=3_000_000, call_ltp=250.0, put_ltp=15.0),
        GOpt(strike=24900.0, call_oi=200_000, put_oi=2_500_000, call_ltp=170.0, put_ltp=35.0),
        GOpt(strike=25000.0, call_oi=1_500_000, put_oi=1_500_000, call_ltp=100.0, put_ltp=80.0),
        GOpt(strike=25100.0, call_oi=2_000_000, put_oi=400_000, call_ltp=45.0, put_ltp=140.0),
        GOpt(strike=25200.0, call_oi=3_000_000, put_oi=100_000, call_ltp=18.0, put_ltp=220.0),
    ]
    res = FrontierAnalyticsEngine.evaluate_frontier_landscape(
        "NIFTY", 25000.0, chain, dte=2.0, iv=0.14, lot_size=65, strike_step=100.0
    )
    assert 24980.0 <= res.gex_flip_strike <= 25060.0, res.gex_flip_strike


def test_cas_78_bars_mcuda_calib_load_and_spot_vol_leverage(tmp_path: Path) -> None:
    import numpy as np
    from simulator.mcuda import (
        APEXConfig,
        EnhancedAPEXOptionMonteCarlo,
        variance_profile_from_calibration_file,
    )

    calib_path = tmp_path / "calib.json"
    calib_blob = {
        "format": 1,
        "params": {"diffusion_df": 6.0, "rv_iv_ratio": 0.9},
        "vol_state": {"phi": 0.90, "nu": 0.18, "vu": 0.20},
        "spot_vol_rho": -0.60,
        "variance_profile": np.linspace(1.5, 0.8, 75).tolist(),
    }
    calib_path.write_text(json.dumps(calib_blob), encoding="utf-8")

    cfg = APEXConfig.from_calibration_file(
        calib_path,
        n_paths=400,
        use_cuda_graph=False,
        session_bars=78,
        eod_bar=74,
        executor_poll_seconds=4.0,
    )
    prof_78 = variance_profile_from_calibration_file(calib_path, n_bars=78)
    assert cfg.session_bars == 78
    assert cfg.eod_bar == 74
    assert cfg.realized_volvol == pytest.approx(0.18)
    assert cfg.realized_vol_persistence == pytest.approx(0.90)
    assert cfg.spot_realized_vol_corr == pytest.approx(-0.60)
    assert prof_78 is not None and prof_78.shape == (78,)

    sim = EnhancedAPEXOptionMonteCarlo(config=cfg, device="cpu", variance_profile=prof_78)
    # 15:15 IST = bar 72 only exists in post-CAS 78-bar non-expiry sessions
    res = sim.simulate(
        spot=24500.0,
        strike=24500.0,
        option_type="CE",
        days_to_expiry=1.0,
        iv=0.16,
        entry_bar=72,
        seed=42,
    )
    assert np.isfinite(float(res["expected_value_inr"]))
    assert 0.0 <= float(res["p_win_target"]) <= 1.0


def test_compliance_guard_ops_throttle_and_17070_exit_recovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from execution.trade.broker_execution import ComplianceGuard, LiveKiteExecutionBroker

    now_t = [100.0]
    sleeps: List[float] = []

    def _clock() -> float:
        return now_t[0]

    def _sleep(sec: float) -> None:
        sleeps.append(sec)
        now_t[0] += sec

    guard = ComplianceGuard(max_ops_per_sec=2.0, clock_fn=_clock, sleep_fn=_sleep)
    assert guard.acquire() == 0.0
    assert guard.acquire() == 0.0
    waited = guard.acquire()  # 3rd order inside 1s window must sleep past oldest timestamp
    assert waited >= 1.0
    assert guard.throttled_count == 1

    # Mock Kite where SELL LIMIT exit hits Error 17070 (outside LPP band) and must recover via MARKET exit
    placed: List[Dict[str, Any]] = []

    class _LppRejectKite:
        VARIETY_REGULAR = "regular"
        EXCHANGE_NFO = "NFO"
        PRODUCT_NRML = "NRML"
        ORDER_TYPE_LIMIT = "LIMIT"
        ORDER_TYPE_MARKET = "MARKET"

        def place_order(self, **kwargs: Any) -> str:
            placed.append(kwargs)
            if kwargs.get("order_type") == "LIMIT" and kwargs.get("transaction_type") == "SELL":
                raise RuntimeError("Error 17070: Order price is outside LPP range")
            return f"OID_{len(placed)}"

        def order_history(self, oid: str) -> List[Dict[str, Any]]:
            return [{"status": "COMPLETE", "average_price": 41.5}]

    _patch_runtime_paths(monkeypatch, tmp_path)
    led = AIPaperLedger(db_path=tmp_path / "lpp.db")
    fd = _FakeFeed()
    live = LiveKiteExecutionBroker(ledger=led, feed=fd, policy=get_trading_policy())
    monkeypatch.setattr(live, "_get_kite", lambda: _LppRejectKite())

    oid, px = live._place_protected_order(
        _LppRejectKite(),
        tradingsymbol="RELIANCE26DEC1300CE",
        trans_type="SELL",
        quantity=250,
        ref_price=42.0,
    )
    assert oid == "OID_2"
    assert px == pytest.approx(41.5)
    assert placed[0]["order_type"] == "LIMIT"
    assert placed[1]["order_type"] == "MARKET"
    assert live.compliance.lpp_recoveries == 1


def test_zero_dte_spread_elm_margin_gate_and_briefing_snapshot_tape(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import numpy as np
    import execution.trade.guardian as guardian
    import execution.data.tape as tape_mod
    import execution.cockpit.cio_helper as cio_helper

    _patch_runtime_paths(monkeypatch, tmp_path)
    exp_tue = datetime(2026, 12, 8, 10, 15, tzinfo=IST)  # Tuesday NSE NIFTY expiry -> is_expiry_day=True

    class _RichSnapshotFeed(_FakeFeed):
        def fetch_spot_and_option_chain(self, symbol: str, num_strikes: int = 6) -> Optional[LiveMarketSnapshot]:
            snap = super().fetch_spot_and_option_chain(symbol, num_strikes=num_strikes)
            if snap is None:
                return None
            snap.spot_bid_depth = [(snap.spot_price - 1.0, 2500)]
            snap.spot_ask_depth = [(snap.spot_price + 1.0, 1000)]
            snap.spot_buy_qty = 45000
            snap.spot_sell_qty = 15000
            snap.vwap_live = snap.spot_price - 5.0
            return snap

    fd = _RichSnapshotFeed(universe=["NIFTY", "RELIANCE"], expiry="2026-12-08")
    fd.contract_quotes["NIFTY26DEC24500CE"] = {"ltp": 110.0, "bid": 109.5, "ask": 110.5, "mark": 110.0, "oi": 2000000}
    fd.contract_quotes["NIFTY26DEC24550CE"] = {"ltp": 65.0, "bid": 64.5, "ask": 65.5, "mark": 65.0, "oi": 2200000}

    cockpit = _make_test_cockpit(tmp_path, now_dt=exp_tue, feed=fd)
    cockpit._mc_engine = None

    # 1. SL-Audit + Entry gate must enforce +2% 0-DTE index expiry ELM (~₹80k > ₹60k demat budget)
    audit = cio_helper.run_sl_audit("NIFTY", "CE", spot_sl=24460.0, cockpit=cockpit)
    assert audit["vertical_spread"]["within_demat_budget"] is False
    assert audit["vertical_spread"]["expiry_elm_surcharge_inr"] > 0.0
    assert "0DTE_ELM" in audit["formatted_text"]

    rej = _authorize(cockpit, 
        "NIFTY",
        "CE",
        "NIFTY26DEC24500CE",
        lots=1,
        stop_loss_option=20.0,
        short_contract="NIFTY26DEC24550CE",
        now_ist=exp_tue,
    )
    assert rej["status"] == "REJECTED"
    assert "EXCEEDS_DEMAT_BUDGET_WITH_ELM" in rej["reason"]

    # 2. Guardian briefing refresh records full L1/VWAP snapshot features and build_dataset forward-fills causally
    rec = tape_mod.TapeRecorder(tmp_path / "tape_rich", flush_every=1)
    guardian.run_guardian_cycle(
        cockpit, now_ist=exp_tue, refresh_briefing=True, trigger_path=tmp_path / "armed.json", tape=rec
    )
    for step in range(1, 20):
        guardian.run_guardian_cycle(
            cockpit,
            now_ist=exp_tue + timedelta(minutes=2 * step),
            refresh_briefing=False,
            trigger_path=tmp_path / "armed.json",
            tape=rec,
        )
    rec.close()

    dbs = sorted((tmp_path / "tape_rich").glob("tape_*.db"))
    assert dbs
    raw = tape_mod.load_ticks(dbs[0], "NIFTY")
    assert raw["ts"].size >= 20
    assert float(raw["l1_imb"][0]) > 0.0
    assert float(raw["vwap"][0]) == pytest.approx(24495.0)
    # Adjust last spot tick so labels are non-zero for build_dataset
    X, y, _ = tape_mod.build_dataset(
        {**raw, "spot": raw["spot"] + np.arange(raw["spot"].size) * 0.5},
        horizon_seconds=120.0,
        lookback=1,
    )
    assert X.shape[0] > 0
    assert float(X[-1, 0]) > 0.0  # Causal forward-fill carried snapshot l1_imb across sparse intervals
    assert abs(float(X[-1, 2])) > 0.0  # Causal forward-fill carried snapshot vwap_dist



def test_nse_call_auction_is_cached_and_scan_needs_explicit_live_permission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NSE is the exception, not the heartbeat: cache the auction call, and never poll the
    official server from a background scan that did not explicitly ask for it."""
    from modules.varuma.engine import NseOfficialMcpClient, VarumaEngine

    # 1. The official client must serve a cached auction payload inside its TTL.
    client = NseOfficialMcpClient()
    calls = {"n": 0}

    def _fake_call_tool(url, tool_name, arguments):  # noqa: ANN001
        calls["n"] += 1
        return {"stocks": [{"symbol": "SBIN"}], "n": calls["n"]}

    monkeypatch.setattr(client, "call_tool", _fake_call_tool)
    first = client.get_call_auction(limit=30)
    second = client.get_call_auction(limit=30)
    assert calls["n"] == 1, "a repeated auction read inside the TTL must not hit NSE again"
    assert first == second
    assert client.get_call_auction(limit=30, symbol_filter="SBIN") is not None
    assert calls["n"] == 2, "a different query key is a different fact"

    # 2. A blind (pre-lock, zero ATO) snapshot must NOT be completed from NSE by a
    #    background scan; only an explicit allow_live_call_auction=True may do it.
    from datetime import datetime, timedelta, timezone

    ist = timezone(timedelta(hours=5, minutes=30))
    today = datetime.now(ist).strftime("%Y-%m-%d")
    root = tmp_path / "by_date"
    (root / today / "nse").mkdir(parents=True)
    blind = {
        "pre_open": {
            "data": [
                {
                    "metadata": {"symbol": "SBIN", "lastPrice": 1122.0},
                    "detail": {
                        "preOpenMarket": {
                            "IEP": 1122.0,
                            "atoBuyQty": 0,
                            "atoSellQty": 0,
                            "totalTradedVolume": 10_000,
                        }
                    },
                }
            ]
        }
    }
    (root / today / "nse" / "premarket.json").write_text(json.dumps(blind), encoding="utf-8")

    class _SpyNse:
        def __init__(self) -> None:
            self.calls = 0

        def get_call_auction(self, limit: int = 30) -> Dict[str, Any]:
            self.calls += 1
            return {"stocks": []}

    spy = _SpyNse()
    eng = VarumaEngine(data_roots=[root], ai_runtime_dir=tmp_path / "rt", mcp_client=spy)
    eng.scan()
    assert spy.calls == 0, "a background scan must not poll the official auction book"
    eng.scan(allow_live_call_auction=True)
    assert spy.calls == 1, "an explicit request may complete the blind snapshot once"


# ==============================================================================
# 10. Written-thesis contract (P0-1a)
# ==============================================================================

def test_written_thesis_gate_rejects_empty_short_and_invalidation_free(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 11, 30, 10, 15, tzinfo=IST)
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt)
    cockpit._mc_engine = None
    args = {"symbol": "RELIANCE", "direction": "CE", "contract": "RELIANCE26DEC1300CE", "lots": 1}

    # 1. Empty / whitespace-only thesis is rejected with the typed code.
    r_empty = cockpit.authorize_entry(**args, stop_loss_option=34.0, thesis="   ")
    assert r_empty["status"] == "REJECTED"
    assert r_empty["reason_code"] == "THESIS_REQUIRED"

    # 2. Shorter than thesis_min_chars is rejected (never auto-expanded).
    r_short = cockpit.authorize_entry(**args, stop_loss_option=34.0, thesis="coiled breakout")
    assert r_short["status"] == "REJECTED"
    assert r_short["reason_code"] == "THESIS_TOO_SHORT"

    # 3. A long thesis with NO invalidation condition is rejected: the policy asks for one.
    r_no_inv = cockpit.authorize_entry(**args, thesis=VALID_THESIS)
    assert r_no_inv["status"] == "REJECTED"
    assert r_no_inv["reason_code"] == "THESIS_NO_INVALIDATION"

    # 4. A valid thesis (long enough, with an invalidation level) passes the gate.
    r_ok = cockpit.authorize_entry(**args, stop_loss_option=34.0, thesis=VALID_THESIS)
    assert r_ok["status"] == "OPENED_TRADE"

    # 5. Every rejection is written to the decision journal with its reason code.
    journal = cockpit.ledger.get_recent_cio_decisions(limit=20)
    codes = {str(d.get("reasoning", "")).split(":")[0] for d in journal}
    assert {"THESIS_REQUIRED", "THESIS_TOO_SHORT", "THESIS_NO_INVALIDATION"} <= codes
    assert not any(d.get("context_json") is None for d in journal if str(d.get("reasoning", "")).startswith("THESIS_"))


def test_thesis_flag_fails_closed_when_config_key_is_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A policy file WITHOUT require_written_thesis must still require it (fail closed).
    policy_yaml = tmp_path / "strategy.yaml"
    policy_yaml.write_text(
        "\n".join(
            [
                "external_cio_authority:",
                '  execution_mode: "EXTERNAL_CIO_ONLY"',
                '  authorized_decision_makers: ["CODEX"]',
                "  autonomous_entry_enabled: false",
                "  autonomous_management_enabled: false",
                "  direct_order_mcp_enabled: false",
                '  target_venue: "PAPER"',
                "position_sizing_and_risk:",
                "  demat_budget_inr: 60000",
                "  max_concurrent_positions: 3",
                "  tier_1_super_setup_budget_inr: 18000",
                "  max_single_trade_risk_inr: 3000",
                "  daily_drawdown_hard_halt_pct: 0.10",
                "active_trade_management:",
                "  eod_square_off_schedule:",
                '    cio_entry_cutoff: "14:40"',
                '    hard_eod_square_off: "15:15"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(trading_policy, "POLICY_PATH", policy_yaml)
    pol = get_trading_policy()
    assert pol.require_written_thesis is True
    assert pol.thesis_min_chars == 40
    assert pol.spread_entry_enabled is False

    # An explicit false is the only way to disable the gate; a missing/blank value never does.
    assert trading_policy._flag_default_true(False) is False
    assert trading_policy._flag_default_true("false") is False
    assert trading_policy._flag_default_true(None) is True
    assert trading_policy._flag_default_true("") is True


def test_spread_entries_are_blocked_by_default_and_flagged_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 11, 30, 10, 15, tzinfo=IST)
    # The REAL strategy.yaml policy: spread_entry_enabled is false.
    cockpit = _make_test_cockpit(tmp_path, policy=get_trading_policy(), now_dt=market_dt)
    cockpit._mc_engine = None
    r = cockpit.authorize_entry(
        symbol="RELIANCE",
        direction="CE",
        contract="RELIANCE26DEC1300CE",
        short_contract="RELIANCE26DEC1320CE",
        lots=2,
        stop_loss_option=9.0,
        spot_stop_loss=1292.0,
        thesis=VALID_THESIS,
    )
    assert r["status"] == "REJECTED"
    assert "SPREAD_ENTRIES_DISABLED" in r["reason"]

    # A single leg is unaffected by the spread flag.
    single = cockpit.authorize_entry(
        symbol="RELIANCE",
        direction="CE",
        contract="RELIANCE26DEC1300CE",
        lots=1,
        stop_loss_option=36.0,
        thesis=VALID_THESIS,
    )
    assert single["status"] == "OPENED_TRADE"


# ==============================================================================
# 11. Guardian supervisor (P0-4a)
# ==============================================================================

def test_guardian_survives_an_injected_cycle_exception_then_latches_safe_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    safe_path = tmp_path / "safe_mode.json"
    monkeypatch.setattr(guardian, "SAFE_MODE_PATH", safe_path)
    heartbeat = tmp_path / "guardian_heartbeat.json"
    market_dt = datetime(2026, 11, 30, 10, 15, tzinfo=IST)
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt)
    cockpit._mc_engine = None

    def _explode(*_a: Any, **_k: Any) -> Dict[str, Any]:
        raise RuntimeError("injected cycle failure")

    monkeypatch.setattr(guardian, "run_guardian_cycle", _explode)

    # 1. One injected exception is survived: the failure is counted, not fatal.
    r1 = guardian._run_guarded_cycle(
        cockpit, failures=0, refresh_briefing=False, tape=None, safe_mode_path=safe_path
    )
    assert r1["ok"] is False and r1["failures"] == 1 and r1["safe_mode"] is False
    assert safe_path.exists() is False
    # The heartbeat is still written, so an outside watchdog can see a live but unhealthy daemon.
    assert guardian.heartbeat_age_seconds(path=heartbeat) is not None

    # 2. Repeated exceptions latch SAFE MODE on the third consecutive failure.
    r2 = guardian._run_guarded_cycle(
        cockpit, failures=1, refresh_briefing=False, tape=None, safe_mode_path=safe_path
    )
    assert r2["failures"] == 2 and r2["safe_mode"] is False
    r3 = guardian._run_guarded_cycle(
        cockpit, failures=2, refresh_briefing=False, tape=None, safe_mode_path=safe_path
    )
    assert r3["failures"] == 3 and r3["safe_mode"] is True
    assert safe_path.exists() is True

    # 3. SAFE MODE blocks new entries.
    assert trader_cockpit.is_safe_mode_active() is True
    blocked = cockpit.authorize_entry(
        symbol="RELIANCE",
        direction="CE",
        contract="RELIANCE26DEC1300CE",
        lots=1,
        stop_loss_option=34.0,
        thesis=VALID_THESIS,
    )
    assert blocked["status"] == "REJECTED"
    assert "SAFE_MODE_ACTIVE" in blocked["reason"]


    # 4. A healthy cycle resets the counter and does not re-latch anything.
    monkeypatch.undo()
    _patch_runtime_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(guardian, "SAFE_MODE_PATH", tmp_path / "safe2.json")
    cockpit_ok = _make_test_cockpit(tmp_path, now_dt=market_dt)
    cockpit_ok._mc_engine = None
    ok = guardian._run_guarded_cycle(
        cockpit_ok, failures=2, refresh_briefing=False, tape=None,
        safe_mode_path=tmp_path / "safe2.json",
    )
    assert ok["ok"] is True and ok["failures"] == 0 and ok["safe_mode"] is False


def test_watchdog_restarts_guardian_on_a_stale_heartbeat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    hb = tmp_path / "guardian_heartbeat.json"

    # 1. A stale heartbeat means the daemon is dead.
    hb.write_text(json.dumps({"ts": time.time() - 60}), encoding="utf-8")
    age = guardian.heartbeat_age_seconds(path=hb)
    assert age is not None and age >= 59
    assert guardian.watchdog_should_restart(age, 15.0) is True

    restarts: List[int] = []

    def _fake_restart(poll_seconds: float = 4.0) -> int:
        restarts.append(int(poll_seconds))
        return 4242

    events = guardian.run_watchdog(
        interval_seconds=0.5,
        stale_after_seconds=15.0,
        poll_seconds=4.0,
        max_rounds=1,
        heartbeat_path=hb,
        restart_fn=_fake_restart,
    )
    assert events[0]["action"] == "RESTART" and events[0]["pid"] == 4242
    assert restarts == [4]

    # 2. A fresh heartbeat does not trigger a restart.
    hb.write_text(json.dumps({"ts": time.time()}), encoding="utf-8")
    fresh = guardian.run_watchdog(
        interval_seconds=0.5, stale_after_seconds=15.0, max_rounds=1,
        heartbeat_path=hb, restart_fn=_fake_restart,
    )
    assert fresh[0]["action"] == "OK"
    assert restarts == [4]

    # 3. A missing heartbeat also triggers a restart (never assume the daemon is alive).
    hb.unlink()
    missing = guardian.run_watchdog(
        interval_seconds=0.5, stale_after_seconds=15.0, max_rounds=1,
        heartbeat_path=hb, restart_fn=_fake_restart,
    )
    assert missing[0]["action"] == "RESTART"
    assert len(restarts) == 2

    # 4. Watchdog without injectable restart_fn must terminate pre-existing hung guardian.pid first.
    pid_p = tmp_path / "guardian.pid"
    pid_p.write_text("91001\n", encoding="utf-8")
    killed: List[int] = []
    monkeypatch.setattr(guardian, "_terminate_pid", lambda pid: killed.append(int(pid)))
    monkeypatch.setattr(guardian, "_restart_guardian", lambda poll_seconds=4.0: 91002)
    events_pid = guardian.run_watchdog(
        interval_seconds=0.5,
        stale_after_seconds=15.0,
        poll_seconds=4.0,
        max_rounds=1,
        heartbeat_path=hb,
        pid_path=pid_p,
    )
    assert events_pid[0]["action"] == "RESTART" and events_pid[0]["pid"] == 91002
    assert killed == [91001]
    assert pid_p.read_text(encoding="utf-8").strip() == "91002"


# ==============================================================================
# 12. Spread legging protocol fault injection
# ==============================================================================

def _leg_test_broker(tmp_path: Path, script: List[Dict[str, Any]]):
    from execution.trade.broker_execution import LiveKiteExecutionBroker

    class _ScriptedKite:
        VARIETY_REGULAR = "regular"
        EXCHANGE_NFO = "NFO"
        PRODUCT_NRML = "NRML"
        ORDER_TYPE_LIMIT = "LIMIT"
        ORDER_TYPE_MARKET = "MARKET"

        def __init__(self) -> None:
            self.placed: List[Dict[str, Any]] = []
            self.cancelled: List[str] = []

        def place_order(self, **kwargs: Any) -> str:
            self.placed.append(kwargs)
            return f"OID_{len(self.placed)}"

        def order_history(self, oid: str) -> List[Dict[str, Any]]:
            idx = int(str(oid).split("_")[1]) - 1
            if idx >= len(script):
                return [{"status": "OPEN", "filled_quantity": 0}]
            return [script[idx]]

        def cancel_order(self, variety: str, oid: str) -> str:
            self.cancelled.append(oid)
            return oid

    kite = _ScriptedKite()
    pol = dataclasses.replace(
        get_trading_policy(),
        spread_entry_enabled=True,
        spread_legging_window_seconds=3.0,
        spread_legging_chase_steps=2,
    )
    ledger = AIPaperLedger(db_path=tmp_path / "leg.db")
    broker = LiveKiteExecutionBroker(ledger=ledger, policy=pol)
    broker._get_kite = lambda: kite  # type: ignore[assignment]
    return broker, kite, ledger


def _leg_entry(broker: Any, **overrides: Any) -> Dict[str, Any]:
    args: Dict[str, Any] = {
        "symbol": "RELIANCE",
        "direction": "CE",
        "contract": "RELIANCE26DEC1300CE",
        "lots": 2,
        "lot_size": 250,
        "exec_px": 42.2,
        "sl": 9.0,
        "target": 20.0,
        "thesis": VALID_THESIS,
        "clock": {"now_ist": "2026-12-04T10:15:00+05:30", "expiry_regime": "NORMAL_DAY"},
        "max_risk": 2200.0,
        "ticket": 16750.0,
        "spot_stop_loss": 1292.0,
        "short_contract": "RELIANCE26DEC1320CE",
        "short_exec_px": 28.8,
    }
    args.update(overrides)
    return broker.execute_entry(**args)


def test_legging_leg2_rejected_unwinds_the_long_leg(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    broker, kite, ledger = _leg_test_broker(
        tmp_path, [{"status": "COMPLETE", "average_price": 42.2}, {"status": "REJECTED"}]
    )
    res = _leg_entry(broker)
    assert res["status"] == "LEG2_REJECTED_UNWOUND"
    # Long leg first, hedge leg second, unwind third (always SELL of the long leg).
    assert kite.placed[0]["transaction_type"] == "BUY"
    assert kite.placed[1]["transaction_type"] == "SELL"
    assert kite.placed[2]["transaction_type"] == "SELL"
    assert kite.placed[2]["tradingsymbol"] == "RELIANCE26DEC1300CE"
    assert ledger.get_open_trades() == []
    assert trader_cockpit.is_reconciliation_required() is False


def test_legging_leg2_partial_unwinds_only_the_unmatched_quantity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    broker, kite, ledger = _leg_test_broker(
        tmp_path,
        [
            {"status": "COMPLETE", "average_price": 42.2},
            {"status": "OPEN", "filled_quantity": 250},
            {"status": "REJECTED"},
        ],
    )
    res = _leg_entry(broker)
    assert res["status"] == "LEG2_PARTIAL_UNWOUND"
    assert res["filled_qty"] == 250
    assert res["unwound_qty"] == 250
    assert kite.placed[-1]["quantity"] == 250
    assert kite.placed[-1]["transaction_type"] == "SELL"
    assert ledger.get_open_trades() == []


def test_legging_timeout_between_legs_requires_no_orphan_position(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    broker, kite, ledger = _leg_test_broker(tmp_path, [])

    class _TimeoutKite:
        VARIETY_REGULAR = kite.VARIETY_REGULAR
        EXCHANGE_NFO = kite.EXCHANGE_NFO
        PRODUCT_NRML = kite.PRODUCT_NRML
        ORDER_TYPE_LIMIT = kite.ORDER_TYPE_LIMIT
        ORDER_TYPE_MARKET = kite.ORDER_TYPE_MARKET

        def __init__(self) -> None:
            self.placed: List[Dict[str, Any]] = []

        def place_order(self, **kwargs: Any) -> str:
            self.placed.append(kwargs)
            return f"OID_{len(self.placed)}"

        def order_history(self, oid: str) -> List[Dict[str, Any]]:
            if str(oid) == "OID_1":
                return [{"status": "COMPLETE", "average_price": 42.2}]
            raise TimeoutError("API timeout between the legs")

    timeout_kite = _TimeoutKite()
    broker._get_kite = lambda: timeout_kite  # type: ignore[assignment]
    res = _leg_entry(broker)
    assert res["status"] in ("LEG2_REJECTED_UNWOUND", "LEG2_RECONCILIATION_REQUIRED")
    if res["status"] == "LEG2_REJECTED_UNWOUND":
        # The long leg was sold back, and nothing was left open in the ledger.
        assert timeout_kite.placed[-1]["transaction_type"] == "SELL"
        assert timeout_kite.placed[-1]["tradingsymbol"] == "RELIANCE26DEC1300CE"
        assert ledger.get_open_trades() == []
    else:
        # The unwind could not be placed: the desk must block new entries until reconciled.
        assert trader_cockpit.is_reconciliation_required() is True


def test_paper_broker_with_a_position_method_is_still_ledger_derived(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A paper broker that exposes get_open_positions must still be labelled as derived from
    # the ledger: the capability check used to run first and mislabel the book as a feed.
    _patch_runtime_paths(monkeypatch, tmp_path)
    cockpit = _make_test_cockpit(tmp_path)
    monkeypatch.setattr(
        PaperExecutionBroker,
        "get_open_positions",
        lambda self: [{"symbol": "RELIANCE26DEC1300CE", "quantity": 250}],
        raising=False,
    )
    res = reconciler.reconcile_positions(cockpit)
    assert res["source"] == "PAPER_LEDGER_DERIVED"
    assert res["status"] == "CONSISTENT"
    assert "exchange execution" not in res["note"].lower() or "never exchange execution" in res["note"]


# ==============================================================================
# 8. SAFE MODE clearing (explicit, logged, reconciled) + entry cooldown
# ==============================================================================

def _write_latch(path: Path) -> None:
    trader_cockpit._atomic_write_json(
        path,
        {
            "reason_code": "GUARDIAN_CYCLE_FAILURES",
            "consecutive_failures": 3,
            "entered_at_ist": "2026-11-30T10:00:00+05:30",
        },
    )


def test_clear_safe_mode_requires_a_reason() -> None:
    # No reason, no clear: an unexplained re-arm is not reviewable.
    with pytest.raises(ValueError):
        safe_mode_control.clear_safe_mode("too short", cockpit=None)


def test_clear_safe_mode_refuses_an_unreconciled_book(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 11, 30, 10, 30, tzinfo=IST)
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt)
    _write_latch(tmp_path / "safe_mode.json")
    monkeypatch.setattr(
        reconciler,
        "reconcile_positions",
        lambda _co: {
            "status": "MISMATCH",
            "source": "BROKER_FEED",
            "mismatches": [{"contract": "RELIANCE26DEC1300CE", "ledger_qty": 75, "broker_qty": 0}],
        },
    )

    res = safe_mode_control.clear_safe_mode(
        "guardian cycle failed; desk and bridge restarted", cockpit=cockpit
    )
    assert res["status"] == "REFUSED"
    assert "RECONCILE_MISMATCH" in res["reason"]
    assert trader_cockpit.is_safe_mode_active() is True


def test_clear_safe_mode_logs_who_and_why_and_starts_the_entry_cooldown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 11, 30, 10, 30, tzinfo=IST)
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt)
    _write_latch(tmp_path / "safe_mode.json")

    res = safe_mode_control.clear_safe_mode(
        "three failed cycles after the feed dropped", operator="vvd", cockpit=cockpit
    )
    assert res["status"] == "CLEARED"
    assert trader_cockpit.is_safe_mode_active() is False
    assert res["cooldown"]["active"] is True
    assert res["cooldown"]["remaining_minutes"] >= 29.0

    alerts = trader_cockpit.check_alerts()
    assert any(a["code"] == "SAFE_MODE_CLEARED" for a in alerts["alerts"])
    decisions = cockpit.ledger.get_recent_cio_decisions(5)
    assert any(d["action"] == "SAFE_MODE_CLEARED" for d in decisions)

    # Entries wait out the cooldown; the block is explicit and names the remaining time.
    rej = _authorize(cockpit, "RELIANCE", "CE", "RELIANCE26DEC1300CE", lots=1, stop_loss_option=34.0)
    assert rej["status"] == "REJECTED"
    assert "SAFE_MODE_EXIT_COOLDOWN" in rej["reason"]

    # The router must agree with the gate: NORMAL/authorize_entry here would invite the
    # very order the gate rejects on the next line.
    router = session_context.build_session_context(
        trader_cockpit.evaluate_session_clock(cockpit.policy, now_ist=market_dt),
        cockpit.policy,
        heartbeat_age_s=3.0,
        watchdog_alive=True,
        cooldown_remaining_minutes=29.0,
    )
    assert router["mode"] == session_context.MODE_NO_ENTRIES
    assert router["reason"].startswith("SAFE_MODE_EXIT_COOLDOWN:")
    assert "authorize_entry" in router["forbidden_actions"]

    cockpit.now_fn = lambda: market_dt + timedelta(minutes=31)
    ent = _authorize(cockpit, "RELIANCE", "CE", "RELIANCE26DEC1300CE", lots=1, stop_loss_option=34.0)
    assert ent["status"] == "OPENED_TRADE"


def test_every_logged_decision_appends_a_readable_journal_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # `00_START_HERE.md` step 2 and `session_context.journal_path` both point an agent
    # at ai-docs/journal/YYYY-MM-DD.md; before this, nothing ever wrote that file.
    _patch_runtime_paths(monkeypatch, tmp_path)
    journal_dir = tmp_path / "journal"
    monkeypatch.setattr(paper_ledger, "JOURNAL_DIR", journal_dir)
    led = AIPaperLedger(db_path=tmp_path / "ledger.db")

    led.log_cio_decision(
        action="STAND_ASIDE",
        reasoning="no wall to trade against",
        underlying="reliance",
        context={"reason_code": "NO_FLOW_FOUND"},
    )
    led.log_cio_decision(
        action="ENTER",
        reasoning="RELIANCE coiled 0.30 ATR above VWAP, invalidation below 1295 spot",
        underlying="RELIANCE",
        trade_id=7,
    )

    day = datetime.now(IST).strftime("%Y-%m-%d")
    path = journal_dir / f"{day}.md"
    assert path.is_file()
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.startswith("0") or ln[:2].isdigit()]
    assert len(lines) == 2
    assert "| STAND_ASIDE | RELIANCE | NO_FLOW_FOUND | -" in lines[0]
    assert "| ENTER | RELIANCE | RELIANCE coiled 0.30 ATR above VWAP" in lines[1]
    assert lines[1].endswith("| 7")


def test_the_market_calendar_is_dated_and_a_stale_one_fails_preflight(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import execution.cockpit.cio_helper as cio_helper

    # strategy.yaml used to carry the expiry calendar with no date of its own, so it aged
    # silently. The calendar is now a dated file and preflight fails when it is too old.
    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 11, 30, 10, 30, tzinfo=IST)
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt)
    cockpit._mc_engine = None

    fresh = tmp_path / "fresh_calendar.yaml"
    fresh.write_text(
        'as_of: "2026-12-04"\n'
        'weekly_expiry_weekday:\n  nifty_nse: "Tuesday"\n'
        'holidays: []\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(trading_calendar, "CALENDAR_PATH", fresh)
    ok = cio_helper.run_preflight(cockpit=cockpit, check_cuda=False)
    assert ok["status"] == "OK"
    assert ok["market_calendar"]["stale"] is False

    stale = tmp_path / "stale_calendar.yaml"
    stale.write_text(
        'as_of: "2020-01-01"\n'
        'weekly_expiry_weekday:\n  nifty_nse: "Tuesday"\n'
        'holidays: []\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(trading_calendar, "CALENDAR_PATH", stale)
    old = cio_helper.run_preflight(cockpit=cockpit, check_cuda=False)
    assert old["status"] == "STALE"
    assert old["market_calendar"]["stale"] is True
    assert "Calendar:" in old["formatted_text"]


def test_an_expiry_weekday_holiday_expires_on_the_previous_trading_day() -> None:
    calendar = {
        "as_of": "2026-12-04",
        "weekly_expiry_weekday": {"nifty_nse": "Tuesday"},
        "holidays": ["2026-12-08"],
    }
    assert trading_calendar.is_expiry_day(datetime(2026, 12, 8).date(), calendar) is False
    assert trading_calendar.is_expiry_day(datetime(2026, 12, 7).date(), calendar) is True  # Monday
    assert trading_calendar.is_expiry_day(datetime(2026, 12, 1).date(), calendar) is True  # Tuesday
    assert trading_calendar.is_expiry_day(datetime(2026, 12, 9).date(), calendar) is False


def test_expiry_day_blocks_new_zero_dte_entries_after_the_cutoff(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    expiry_dt = datetime(2026, 12, 1, 14, 35, tzinfo=IST)  # Tuesday = NSE weekly expiry
    assert get_trading_policy().is_expiry_day(expiry_dt.date()) is True
    cockpit = _make_test_cockpit(tmp_path, now_dt=expiry_dt)

    rej = _authorize(cockpit, "NIFTY", "CE", "NIFTY26DEC24500CE", lots=1, stop_loss_option=80.0)
    assert rej["status"] == "REJECTED"
    assert "ZERO_DTE_ENTRY_CUTOFF" in rej["reason"]

    cockpit.now_fn = lambda: datetime(2026, 12, 1, 14, 25, tzinfo=IST)
    ent = _authorize(cockpit, "NIFTY", "CE", "NIFTY26DEC24500CE", lots=1, stop_loss_option=80.0)
    assert ent["status"] == "OPENED_TRADE"


# ==============================================================================
# 9. Phase router — four cold starts, and the doc-drift gate
# ==============================================================================

def _cold_start(now_dt: datetime, **kwargs: Any) -> Dict[str, Any]:
    policy = get_trading_policy()
    clock = trader_cockpit.evaluate_session_clock(policy, now_ist=now_dt)
    return session_context.build_session_context(clock, policy, **kwargs)


def test_cold_start_1_pre_market_flat_healthy() -> None:
    ctx = _cold_start(
        datetime(2026, 12, 2, 8, 50, tzinfo=IST), heartbeat_age_s=3.0, watchdog_alive=True
    )
    assert ctx["doc"] == session_context.DOC_PRE_MARKET
    assert ctx["mode"] == session_context.MODE_NO_ENTRIES
    assert "get_morning_prep" in ctx["allowed_actions"]
    assert "authorize_entry" in ctx["forbidden_actions"]


def test_cold_start_2_in_trade_manages_an_open_position() -> None:
    ctx = _cold_start(
        datetime(2026, 12, 2, 11, 20, tzinfo=IST),
        heartbeat_age_s=4.0,
        watchdog_alive=True,
        open_positions=1,
    )
    assert ctx["doc"] == session_context.DOC_MANAGEMENT
    assert ctx["mode"] == session_context.MODE_MANAGE_ONLY
    assert "manage_position" in ctx["allowed_actions"]
    assert "get_trade_pulse" in ctx["allowed_actions"]


def test_cold_start_3_stale_heartbeat_goes_reduce_only() -> None:
    ctx = _cold_start(
        datetime(2026, 12, 2, 11, 20, tzinfo=IST),
        heartbeat_age_s=40.0,
        watchdog_alive=False,
        open_positions=1,
    )
    assert ctx["doc"] == session_context.DOC_SAFE_MODE
    assert ctx["mode"] == session_context.MODE_REDUCE_ONLY
    assert "GUARDIAN_HEARTBEAT_STALE" in ctx["reason"]
    assert "authorize_entry" in ctx["forbidden_actions"]
    assert "arm_trigger" in ctx["forbidden_actions"]
    assert "manage_position" in ctx["allowed_actions"]


def test_cold_start_6_the_post_clear_cooldown_is_routed_as_no_entries() -> None:
    ctx = _cold_start(
        datetime(2026, 12, 2, 9, 40, tzinfo=IST),  # flat, inside the entry window
        heartbeat_age_s=3.0,
        watchdog_alive=True,
        cooldown_remaining_minutes=29.0,
    )
    assert ctx["doc"] == session_context.DOC_SAFE_MODE
    assert ctx["mode"] == session_context.MODE_NO_ENTRIES
    assert ctx["reason"] == "SAFE_MODE_EXIT_COOLDOWN:29.0m"
    assert "authorize_entry" in ctx["forbidden_actions"]
    assert "arm_trigger" in ctx["forbidden_actions"]

    # Once the cooldown is over the same state routes to selection again.
    after = _cold_start(
        datetime(2026, 12, 2, 10, 10, tzinfo=IST),
        heartbeat_age_s=3.0,
        watchdog_alive=True,
        cooldown_remaining_minutes=0.0,
    )
    assert after["doc"] == session_context.DOC_SELECTION
    assert after["mode"] == session_context.MODE_NORMAL


def test_cold_start_5_dead_watchdog_with_a_live_guardian_allows_no_entries() -> None:
    ctx = _cold_start(
        datetime(2026, 12, 2, 11, 20, tzinfo=IST),
        heartbeat_age_s=3.0,  # Guardian is alive and beating
        watchdog_alive=False,  # but nothing would restart it if it died
        open_positions=1,
    )
    assert ctx["doc"] == session_context.DOC_SAFE_MODE
    assert ctx["mode"] == session_context.MODE_NO_ENTRIES
    assert ctx["reason"] == "WATCHDOG_DEAD"
    assert "authorize_entry" in ctx["forbidden_actions"]
    assert "arm_trigger" in ctx["forbidden_actions"]
    assert "manage_position" in ctx["allowed_actions"]


def test_cold_start_4_expiry_afternoon_exits_before_the_flat() -> None:
    ctx = _cold_start(
        datetime(2026, 12, 1, 14, 50, tzinfo=IST),  # Tuesday expiry, past 14:40
        heartbeat_age_s=3.0,
        watchdog_alive=True,
        open_positions=1,
    )
    assert ctx["doc"] == session_context.DOC_MANAGEMENT
    assert ctx["mode"] == session_context.MODE_EXIT_ONLY
    assert "EXPIRY_DAY_FLAT_1455" in ctx["reason"]
    assert ctx["minutes_to_1455_flat"] == 5
    assert "authorize_entry" in ctx["forbidden_actions"]
    assert "arm_trigger" in ctx["forbidden_actions"]
    assert ctx["minutes_to_zero_dte_cutoff"] == -20


def test_router_never_returns_a_doc_that_does_not_exist() -> None:
    for doc in (
        session_context.DOC_PRE_MARKET,
        session_context.DOC_SELECTION,
        session_context.DOC_MANAGEMENT,
        session_context.DOC_FAILURES,
        session_context.DOC_REVIEW,
        session_context.DOC_SAFE_MODE,
        "00_START_HERE.md",
    ):
        assert (PROJECT_ROOT / "ai-docs" / doc).is_file(), doc
    assert (PROJECT_ROOT / "AGENTS.md").is_file()


def test_every_emitted_reason_code_is_documented() -> None:
    assert doc_drift.check() == 0


def test_ai_docs_follow_the_template_and_name_real_tools_and_files() -> None:
    # 3 of the 8 defects were doc-vs-code drift the reason-code check cannot see: a doc
    # missing a template section, a tool name that no longer exists, a path that never did.
    assert doc_contract.check() == 0


def test_the_doc_contract_flags_a_stale_tool_and_a_missing_path() -> None:
    text = "# X\n\n## Read first\n`get_imaginary_radar` then `execution/no_such_module.py`\n"
    tools = doc_contract.registered_tools()
    functions = doc_contract.repo_functions()
    assert doc_contract.unknown_tools(text, tools, functions) == ["get_imaginary_radar"]
    assert doc_contract.missing_paths(text) == ["execution/no_such_module.py"]
    missing = doc_contract.missing_sections(text)
    assert "Header" in missing and "Decision table" in missing
    # A real tool, a real internal function and a real path all pass.
    ok = "`get_session_context`, `log_cio_decision`, `execution/core/reconciler.py`"
    assert doc_contract.unknown_tools(ok, tools, functions) == []
    assert doc_contract.missing_paths(ok) == []
    # A document name written relative to ai-docs/ resolves.
    assert doc_contract.missing_paths("`04_execution_failures.md`") == []


def test_the_drift_check_sees_fstrings_and_code_constants(tmp_path: Path) -> None:
    # A reason built by an f-string and a code held in a `..._CODE` constant were both
    # invisible while only quoted literals on hint-word lines were scanned.
    src = tmp_path / "sample.py"
    src.write_text(
        'reason = f"SAFE_MODE_EXIT_COOLDOWN:{minutes}m"\n'
        'ORDER_REJECTION_CODE = "ORDER_REJECTION_STREAK"\n'
        'raise PolicyError(f"Cannot read policy: {POLICY_PATH}")\n',
        encoding="utf-8",
    )
    codes = doc_drift.collect_codes([src])
    assert "SAFE_MODE_EXIT_COOLDOWN" in codes
    assert "ORDER_REJECTION_STREAK" in codes
    assert "POLICY_PATH" not in codes  # a substituted constant is not a code


def test_the_drift_check_never_covers_a_longer_code_with_a_shorter_row() -> None:
    # Documented prefix → longer dynamic suffix is allowed (allow-list only); the reverse
    # direction used to let a truncated or misspelled emitted code pass.
    documented = {"SAFE_MODE", "SAFE_MODE_EXIT_COOLDOWN"}
    assert doc_drift._covered("SAFE_MODE", documented)
    assert doc_drift._covered("SAFE_MODE_EXIT_COOLDOWN:29.0m", documented)
    assert not doc_drift._covered("SAFE_MODE_FAILURE", documented)


def test_sniper_trigger_anti_exhaustion_spread_depth_and_confirm_polls(tmp_path: Path) -> None:
    tpath = tmp_path / "armed_triggers.json"
    t0 = 1_700_000_000.0
    arm = armed_triggers.arm_trigger(
        symbol="NIFTY",
        direction="CE",
        spot_condition="GTE",
        spot_trigger=25000.0,
        contract="NIFTY26DEC25000CE",
        lots=1,
        max_ask_price=160.0,
        stop_loss_option=110.0,
        spot_stop_loss=24940.0,
        target_option=185.0,
        max_spread_pct=2.5,
        max_2m_rank=0.75,
        confirm_polls=2,
        trigger_path=tpath,
        now_ts=t0,
    )
    assert arm["status"] == "ARMED"
    executed: List[Dict[str, Any]] = []

    def _exec(**kwargs: Any) -> Dict[str, Any]:
        executed.append(kwargs)
        return {"status": "OPENED_TRADE", "trade_id": 99}

    # Build 2m option history while spot is still below barrier: low=120, high=140
    for dt, ask in ((10, 120.0), (20, 130.0), (30, 140.0)):
        armed_triggers.evaluate_triggers_against_quotes(
            {"NIFTY": 24990.0},
            {"NIFTY26DEC25000CE": {"bid": ask - 0.5, "ask": ask, "ask_qty": 150}},
            _exec, now_ts=t0 + dt, trigger_path=tpath,
        )

    # 1st poll above barrier -> WAITING_BARRIER_CONFIRM (1/2)
    ev1 = armed_triggers.evaluate_triggers_against_quotes(
        {"NIFTY": 25005.0},
        {"NIFTY26DEC25000CE": {"bid": 139.5, "ask": 140.0, "ask_qty": 150}},
        _exec, now_ts=t0 + 40, trigger_path=tpath,
    )
    assert ev1[0]["event"] == "WAITING_BARRIER_CONFIRM"
    assert not executed

    # Zero ask depth -> SNIPER_ASK_DEPTH_VETO
    ev2 = armed_triggers.evaluate_triggers_against_quotes(
        {"NIFTY": 25006.0},
        {"NIFTY26DEC25000CE": {"bid": 135.0, "ask": 136.0, "ask_qty": 0}},
        _exec, now_ts=t0 + 45, trigger_path=tpath,
    )
    assert ev2[0]["event"] == "SNIPER_ASK_DEPTH_VETO"
    assert not executed

    # Wide spread / ask pull (5% > 2.5%) -> SNIPER_SPREAD_VETO
    ev3 = armed_triggers.evaluate_triggers_against_quotes(
        {"NIFTY": 25006.0},
        {"NIFTY26DEC25000CE": {"bid": 128.0, "ask": 135.0, "ask_qty": 100}},
        _exec, now_ts=t0 + 50, trigger_path=tpath,
    )
    assert ev3[0]["event"] == "SNIPER_SPREAD_VETO"
    assert not executed

    # Chasing spike top (ask=140 => rank_2m=1.0 > 0.75) -> SNIPER_EXHAUSTION_VETO
    ev4 = armed_triggers.evaluate_triggers_against_quotes(
        {"NIFTY": 25008.0},
        {"NIFTY26DEC25000CE": {"bid": 139.5, "ask": 140.0, "ask_qty": 100}},
        _exec, now_ts=t0 + 55, trigger_path=tpath,
    )
    assert ev4[0]["event"] == "SNIPER_EXHAUSTION_VETO"
    assert not executed

    # Pullback to ask=133.5 (rank_2m = 13.5/20 = 0.675 <= 0.75, tight spread) -> EXECUTED
    ev5 = armed_triggers.evaluate_triggers_against_quotes(
        {"NIFTY": 25009.0},
        {"NIFTY26DEC25000CE": {"bid": 133.0, "ask": 133.5, "ask_qty": 150}},
        _exec, now_ts=t0 + 60, trigger_path=tpath,
    )
    assert ev5[0]["event"] == "EXECUTED"
    assert len(executed) == 1


def test_ema_pullback_rescues_afternoon_trend_continuation_without_allowing_blowoffs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from types import SimpleNamespace

    _patch_runtime_paths(monkeypatch, tmp_path)
    cockpit = _make_test_cockpit(tmp_path, now_dt=datetime(2026, 11, 30, 13, 50, tzinfo=IST))

    # 1. Bearish afternoon trend pullback: e9 < e20 < e40, slope_20 < 0, spot hugging e9/e20
    pullback_eval = SimpleNamespace(
        ema_9=25802.0, ema_20=25818.0, ema_40=25840.0, slope_20=-2.5, is_overextended=True
    )
    assert cockpit._is_ema_pullback(
        coiled_eval=pullback_eval,
        spot_price=25805.0,
        bias="PE",
        vwap_aligned=True,
        er=0.45,
        chg_pct=-0.85,
        atr_5m=30.0,
    ) is True

    # 2. Vertical blow-off far away from 20-EMA -> False (remains OVEREXTENDED)
    assert cockpit._is_ema_pullback(
        coiled_eval=pullback_eval,
        spot_price=25740.0,
        bias="PE",
        vwap_aligned=True,
        er=0.60,
        chg_pct=-1.2,
        atr_5m=30.0,
    ) is False

    # 3. Choppy tape (ER < 0.25) -> False
    assert cockpit._is_ema_pullback(
        coiled_eval=pullback_eval,
        spot_price=25805.0,
        bias="PE",
        vwap_aligned=True,
        er=0.15,
        chg_pct=-0.85,
        atr_5m=30.0,
    ) is False

    # 3b. Clean ordered trend (ER >= 0.30) hugging EMA9 when EMA20 trails >1.25 ATR behind -> True,
    #     while noisy ER < 0.30 or overstretched >3 ATR from EMA20 stays False
    trend_e9_eval = SimpleNamespace(
        ema_9=25338.0, ema_20=25382.0, ema_40=25430.0, slope_20=-6.5, is_overextended=True
    )
    assert cockpit._is_ema_pullback(
        coiled_eval=trend_e9_eval,
        spot_price=25328.0,
        bias="PE",
        vwap_aligned=True,
        er=0.52,
        chg_pct=-0.45,
        atr_5m=20.0,
    ) is True
    assert cockpit._is_ema_pullback(
        coiled_eval=trend_e9_eval,
        spot_price=25328.0,
        bias="PE",
        vwap_aligned=True,
        er=0.27,
        chg_pct=-0.45,
        atr_5m=20.0,
    ) is False

    # 4. End-to-end analyze_symbol_setup on synthetic afternoon trend bars with a small pullback
    # Morning bars hover near 25920 (anchoring VWAP at 25895), then steady trend down,
    # followed by a gentle pullback into the 9/20 EMA.
    bars: List[Dict[str, Any]] = []
    px = 25920.0
    for i in range(45):
        if i < 15:
            px -= 1.0
        elif i < 43:
            px -= 5.0
        else:
            px += 3.0
        bars.append({
            "open": round(px + 2.0, 2),
            "high": round(px + 6.0, 2),
            "low": round(px - 6.0, 2),
            "close": round(px, 2),
            "volume": 50000 if i < 15 else 25000,
        })
    cockpit.feed.spot_ltps["NIFTY"] = px
    snap = cockpit.feed.fetch_spot_and_option_chain("NIFTY", num_strikes=6)
    snap.spot_price = px
    snap.prev_close = 25950.0
    snap.vwap_live = 25895.0
    snap.price_history = [b["close"] for b in bars]
    snap.high_history = [b["high"] for b in bars]
    snap.low_history = [b["low"] for b in bars]
    snap.volume_history = [b["volume"] for b in bars]
    setup = cockpit.analyze_symbol_setup("NIFTY", snapshot=snap, hist_bars=bars)
    assert setup is not None
    assert setup["coiled_ema"]["is_overextended"] is True
    assert setup["setup_type"] == "EMA_PULLBACK"


def test_tape_records_atm_iv_parity_and_depth_midquote(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import sqlite3
    import execution.data.tape as tape_mod
    from execution.analytics.options_analytics import OptionStrikeData as TOptionStrikeData

    _patch_runtime_paths(monkeypatch, tmp_path)
    ts0 = datetime(2026, 12, 24, 10, 30, tzinfo=IST).timestamp()

    # 1. Spot snapshot with ATM call/put IV & bids/asks persists atm_iv & f_syn parity
    rec = tape_mod.TapeRecorder(tmp_path / "tape_iv", flush_every=1)
    snap_with_iv = LiveMarketSnapshot(
        symbol="NIFTY",
        spot_symbol="NSE:NIFTY 50",
        spot_price=25505.0,
        vwap_live=25495.0,
        prev_close=25400.0,
        lot_size=65,
        strike_step=50.0,
        expiry="2026-12-29",
        chain=[
            TOptionStrikeData(
                strike=25500.0,
                call_oi=500_000,
                put_oi=600_000,
                call_ltp=111.0,
                put_ltp=100.0,
                call_bid=110.0,
                call_ask=112.0,
                put_bid=99.0,
                put_ask=101.0,
                call_iv=0.145,
                put_iv=0.155,
            )
        ],
        contract_map={},
        price_history=[25500.0],
        volume_history=[100],
        fetched_at=ts0,
        l1_source="spot",
    )
    assert rec.record_snapshot(snap_with_iv, ts0) is True
    # Kite-like snapshot with call_iv=0 still recovers atm_iv via BSM fallback
    snap_no_iv = LiveMarketSnapshot(
        symbol="NIFTY",
        spot_symbol="NSE:NIFTY 50",
        spot_price=25505.0,
        vwap_live=25495.0,
        prev_close=25400.0,
        lot_size=65,
        strike_step=50.0,
        expiry="2026-12-29",
        chain=[
            TOptionStrikeData(
                strike=25500.0,
                call_ltp=111.0,
                put_ltp=100.0,
                call_bid=110.0,
                call_ask=112.0,
                put_bid=99.0,
                put_ask=101.0,
            )
        ],
        contract_map={},
        price_history=[25500.0],
        volume_history=[100],
        fetched_at=ts0 + 4.0,
        l1_source="spot",
    )
    assert rec.record_snapshot(snap_no_iv, ts0 + 4.0) is True
    rec.close()

    conn = sqlite3.connect(str(tmp_path / "tape_iv" / "tape_2026-12-24.db"))
    rows = conn.execute("SELECT atm_strike, atm_iv, extra_json FROM ticks ORDER BY ts").fetchall()
    conn.close()
    assert len(rows) == 2
    assert rows[0][0] == 25500.0 and float(rows[0][1]) == pytest.approx(0.15, abs=1e-4)
    ex0 = json.loads(rows[0][2])
    assert ex0["f_syn"] == 25511.0
    assert rows[1][1] is not None and 0.05 <= float(rows[1][1]) <= 0.50

    # 2. guardian._record_tape includes 20-depth futures best_bid/ask & qty20 alongside spot
    dstream_p = tmp_path / "dhan_depth_stream.json"
    dstream_p.write_text(
        json.dumps(
            {
                "updated_ts": ts0,
                "symbols": {
                    "NIFTY": {
                        "ts": ts0,
                        "dhan_fut_depth_imb": 0.25,
                        "cks_ofi_norm": 0.31,
                        "pulled_bid_ratio": 0.10,
                        "pulled_ask_ratio": 0.40,
                        "iceberg_reload_score": 1.8,
                        "depth_20": {
                            "bid_qty5": 1200,
                            "ask_qty5": 900,
                            "bid_qty20": 5200,
                            "ask_qty20": 4100,
                            "best_bid": 25580.0,
                            "best_ask": 25581.5,
                            "l2_imb_5": 0.143,
                            "l2_imb_20": 0.118,
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    rec2 = tape_mod.TapeRecorder(tmp_path / "tape_d20", flush_every=1)
    guardian._record_tape(rec2, [], {}, {"NIFTY": 25505.0}, ts0, depth_stream_path=dstream_p)
    rec2.close()
    conn2 = sqlite3.connect(str(tmp_path / "tape_d20" / "tape_2026-12-24.db"))
    drow = conn2.execute("SELECT l1_imb, extra_json FROM ticks WHERE symbol='NIFTY'").fetchone()
    conn2.close()
    ex2 = json.loads(drow[1])
    assert float(drow[0]) == pytest.approx(0.25)
    assert ex2["fut_best_bid"] == 25580.0
    assert ex2["fut_best_ask"] == 25581.5
    assert ex2["bid_qty20"] == 5200 and ex2["ask_qty20"] == 4100


def test_tape_records_0dte_morning_iv_without_spike(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import sqlite3
    import execution.data.tape as tape_mod
    from execution.analytics.options_analytics import OptionStrikeData as TOptionStrikeData

    _patch_runtime_paths(monkeypatch, tmp_path)
    ts_0dte = datetime(2026, 12, 29, 9, 30, tzinfo=IST).timestamp()
    rec = tape_mod.TapeRecorder(tmp_path / "tape_0dte", flush_every=1)
    snap = LiveMarketSnapshot(
        symbol="NIFTY",
        spot_symbol="NSE:NIFTY 50",
        spot_price=25500.0,
        vwap_live=25495.0,
        prev_close=25450.0,
        lot_size=65,
        strike_step=50.0,
        expiry="2026-12-29",
        chain=[
            TOptionStrikeData(
                strike=25500.0,
                call_oi=500_000,
                put_oi=500_000,
                call_ltp=73.0,
                put_ltp=70.0,
                call_iv=0.0,
                put_iv=0.0,
            )
        ],
        contract_map={},
        price_history=[25500.0],
        volume_history=[100],
        fetched_at=ts_0dte,
        l1_source="spot",
    )
    assert rec.record_snapshot(snap, ts_0dte) is True
    rec.close()
    conn = sqlite3.connect(str(tmp_path / "tape_0dte" / "tape_2026-12-29.db"))
    row = conn.execute("SELECT atm_iv, extra_json FROM ticks WHERE symbol='NIFTY'").fetchone()
    conn.close()
    assert row is not None
    # On 0-DTE at 09:30 IST (eff_dte=0.96), ₹73 ATM call solves ~13.6% IV, NOT ~60% from broken 0.05-DTE clamp
    assert 0.10 <= float(row[0]) <= 0.20
    extra = json.loads(row[1])
    assert extra["f_syn"] == pytest.approx(25503.0)


def test_wave2_ledger_guardian_caps_and_mc_crn_regressions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    day_prev = datetime(2026, 12, 23, 14, 0, tzinfo=IST)
    day_now = datetime(2026, 12, 24, 10, 30, tzinfo=IST)
    led = AIPaperLedger(db_path=tmp_path / "wave2_led.db")

    # 1. Overnight trade opened yesterday and closed today attributes PnL to today (exit_timestamp)
    t_ovr = led.open_trade(
        "NIFTY", "NIFTY27JAN25500CE", "CE", 100.0, 75.0, 140.0,
        lots=1, lot_size=65, source_tag="LIVE_DHAN", entry_ts=day_prev.isoformat(),
    )
    led.close_trade(t_ovr, 120.0, "TP", exit_ts="2026-12-24T09:20:00+05:30")
    assert led.get_today_pnl(date_str="2026-12-23") == 0.0
    assert led.get_today_pnl(date_str="2026-12-24") > 0.0

    # 2. Chronological loss streak + partial_close_trade(exit_lots >= open_lots) + mixed UTC/IST ISO timestamps + detach_short_leg PnL
    t_old = led.open_trade(
        "NIFTY", "NIFTY26DEC25500CE", "CE", 100.0, 75.0, 140.0,
        lots=1, lot_size=65, entry_ts="2026-12-24T09:30:00+05:30",
    )
    t_new = led.open_trade(
        "BANKNIFTY", "BANKNIFTY26DEC60000CE", "CE", 200.0, 170.0, 260.0,
        lots=2, lot_size=30, entry_ts="2026-12-24T09:35:00+05:30",
    )
    # t_new closes first as a WIN at 09:40 IST (04:10 UTC), t_old closes later as a LOSS at 04:20 UTC (09:50 IST) -> streak=1!
    led.partial_close_trade(t_new, 2, 220.0, "FULL_VIA_PARTIAL", exit_ts="2026-12-24T09:40:00+05:30")
    led.close_trade(t_old, 80.0, "SL", exit_ts="2026-12-24T04:20:00+00:00")
    streak = led.get_today_loss_streak(date_str="2026-12-24", now_dt=day_now)
    assert streak["consecutive_losses"] == 1

    # detach_short_leg records realized short leg row & adjusts long leg entry_friction
    t_sp = led.open_trade(
        "RELIANCE", "RELIANCE27JAN1300CE", "CE", 14.0, 9.0, 25.0,
        lots=1, lot_size=250, short_contract="RELIANCE27JAN1320CE", short_entry_price=28.0,
        entry_ts="2026-12-24T10:00:00+05:30",
    )
    det = led.detach_short_leg(
        t_sp, new_entry_price=42.0, new_stop_loss=37.0, actual_short_exit_price=26.0,
    )
    assert det is True
    with led._get_conn() as conn:
        det_row = conn.execute(
            "SELECT * FROM ai_paper_trades WHERE exit_reason = 'SHORT_LEG_DETACHED_EXIT'"
        ).fetchone()
    assert det_row is not None and float(det_row["gross_pnl"]) == pytest.approx((28.0 - 26.0) * 250, abs=0.01)
    assert float(det_row["net_pnl"]) > 0.0

    # 3. Guardian _fill_missing_exit_quotes reconstructs spread legs cleanly without double-subtracting
    pol = dataclasses.replace(
        get_trading_policy(),
        demat_budget_inr=60000.0,
        max_position_deployment_inr=12000.0,
        max_spread_net_debit_inr=8000.0,
        max_single_trade_risk_inr=5000.0,
        spread_entry_enabled=True,
    )
    cp = _make_test_cockpit(tmp_path / "g", now_dt=day_now, policy=pol)
    t_missing = cp.ledger.open_trade(
        "RELIANCE", "RELIANCE27JAN1300CE", "CE", 13.4, 9.0, 24.0,
        lots=1, lot_size=250, short_contract="RELIANCE27JAN1320CE", short_entry_price=28.8,
        entry_ts=day_now.isoformat(),
    )
    row_m = next(t for t in cp.ledger.get_open_trades() if t["trade_id"] == t_missing)
    q_missing: Dict[str, Dict[str, Any]] = {}
    guardian._fill_missing_exit_quotes(
        cp, [row_m], q_missing, last_known_marks={t_missing: (16.0, 29.0)}, log_alert=False
    )
    resolved_net, resolved_short = guardian.resolve_trade_mark_from_quotes(row_m, q_missing)
    assert resolved_short == pytest.approx(29.0, abs=0.05)
    assert resolved_net == pytest.approx(16.0, abs=0.05)
    cp.ledger.close_trade(t_missing, 16.0, "TEST_DONE", short_exit_price=29.0, exit_ts=day_now.isoformat())

    # 4. parse_option_strike handles digit-ending underlyings & authorize_entry enforces deployment caps + CRN MC seed
    from execution.trade.broker_execution import parse_option_strike
    assert parse_option_strike("NIFTYNXT5026DEC65000CE") == 65000.0
    assert parse_option_strike("360ONE26DEC1200PE") == 1200.0

    cp.feed.contract_quotes["NIFTY27JAN25400CE"] = {"bid": 199.5, "ask": 200.0, "ltp": 199.8, "mark": 199.8}
    cp.feed.spot_ltps["NIFTY"] = 25400.0
    rej_dep = cp.authorize_entry(
        symbol="NIFTY", direction="CE", contract="NIFTY27JAN25400CE",
        lots=1, stop_loss_option=190.0, thesis=VALID_THESIS,
    )
    assert rej_dep["status"] == "REJECTED" and "EXCEEDS_DEMAT_BUDGET" in rej_dep["reason"]

    # Next-month contract RELIANCE27JAN1300CE is NOT blocked even when nearest meta expiry is Dec E-4
    cp.feed.expiry = "2026-12-28"  # inside E-4 of Dec 24
    cp.policy = dataclasses.replace(pol, max_position_deployment_inr=60000.0, max_spread_net_debit_inr=60000.0)
    cp.feed.contract_quotes["RELIANCE27JAN1300CE"] = {"bid": 41.8, "ask": 42.2, "ltp": 42.0, "mark": 42.0}
    ok_jan = _authorize(
        cp, "RELIANCE", "CE", "RELIANCE27JAN1300CE", lots=1, stop_loss_option=34.0,
    )
    assert ok_jan["status"] == "OPENED_TRADE"

    # _run_option_monte_carlo passes identical CRN seed across alpha=0 and alpha=drift
    seen_seeds: List[Any] = []
    class _SeedSpySim:
        class cfg:
            eod_bar = 72
        def simulate(self, *, seed=None, alpha_drift=0.0, **_kw):
            seen_seeds.append((alpha_drift, seed))
            return {
                "expected_value_inr": 100.0 + alpha_drift * 1000.0,
                "p_win_target": 0.5, "p_breakeven_scratch": 0.1,
                "p_loss_hard_stop": 0.4, "p_intrabar_wick_stop": 0.2,
                "cvar5_inr": -900.0, "profit_factor": 1.2, "win_loss_ratio": 1.5,
                "gpu_execution_ms": 0.5,
            }
    cp._get_mc_engine_for_dte = lambda **_k: _SeedSpySim()  # type: ignore[method-assign]
    snap = cp.feed.fetch_spot_and_option_chain("NIFTY")
    mc_out = cp._run_option_monte_carlo(
        snap=snap,
        contract_info={"strike": 25400.0, "ask": 120.0, "lot_size": 75},
        direction="CE",
        vwap=24500.0,
        call_wall=24700.0,
        put_wall=24300.0,
        atr_5m=12.0,
        t_days=10.0,
        realized_vol_annual=0.16,
        alpha_drift=0.015,
    )
    assert mc_out["status"] == "OK"
    assert len(seen_seeds) == 2
    assert seen_seeds[0][1] is not None and seen_seeds[0][1] == seen_seeds[1][1]


def test_single_stock_scan_and_inspect_roll_to_next_expiry_under_e4_ban(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When front-month single-stock expiry is inside E-4 ban, briefing/inspect roll to next expiry cleanly."""
    _patch_runtime_paths(monkeypatch, tmp_path)
    t1_dt = datetime(2026, 12, 28, 12, 30, tzinfo=IST)  # 1 trading day to 2026-12-29

    class _MultiExpiryStockFeed(_FakeFeed):
        def get_symbol_meta(self, symbol: str, target_expiry: Optional[str] = None) -> Dict[str, Any]:
            sym = symbol.upper()
            exp = target_expiry or "2026-12-29"
            lot = 75 if sym == "NIFTY" else (30 if sym == "BANKNIFTY" else 500)
            return {
                "symbol": sym,
                "spot_symbol": f"NSE:{sym}",
                "spot_token": 1001,
                "expiry": exp,
                "next_expiry": "2027-01-27",
                "all_expiries": ["2026-12-29", "2027-01-27"],
                "dte_days": 1 if exp == "2026-12-29" else 30,
                "lot_size": lot,
                "strike_step": 50.0 if sym == "NIFTY" else 20.0,
            }

        def fetch_spot_and_option_chain(
            self, symbol: str, num_strikes: int = 6, target_expiry: Optional[str] = None
        ) -> Optional[LiveMarketSnapshot]:
            snap = super().fetch_spot_and_option_chain(symbol, num_strikes=num_strikes)
            if snap is None:
                return None
            exp = target_expiry or "2026-12-29"
            tag = "26DEC" if exp == "2026-12-29" else "27JAN"
            snap.expiry = exp
            snap.lot_size = 75 if snap.symbol == "NIFTY" else (30 if snap.symbol == "BANKNIFTY" else 500)
            snap.contract_map = {
                k_dir: f"{snap.symbol}{tag}{int(k_dir[0])}{k_dir[1]}"
                for k_dir in snap.contract_map
            }
            return snap

    fd = _MultiExpiryStockFeed(universe=["RELIANCE"], expiry="2026-12-29")
    fd.contract_quotes["RELIANCE26DEC1300CE"] = {"ltp": 18.0, "bid": 17.8, "ask": 18.2, "mark": 18.0, "oi": 500000, "volume": 12000}
    fd.contract_quotes["RELIANCE27JAN1300CE"] = {"ltp": 42.0, "bid": 41.8, "ask": 42.2, "mark": 42.0, "oi": 450000, "volume": 9000}
    pol = dataclasses.replace(
        get_trading_policy(),
        demat_budget_inr=60000.0,
        max_position_deployment_inr=60000.0,
        max_single_trade_risk_inr=5000.0,
        daily_loss_limit_inr=6000.0,
    )
    cockpit = _make_test_cockpit(tmp_path, now_dt=t1_dt, feed=fd, policy=pol)
    cockpit._mc_engine = None

    briefing = cockpit.build_briefing(top_n=4, force_refresh=True)
    rel_setup = next((s for s in briefing["all_finalists"] if s["symbol"] == "RELIANCE"), None)
    assert rel_setup is not None
    assert rel_setup["expiry"] == "2027-01-27"
    assert rel_setup["delivery_blocked"] is False
    assert rel_setup["contracts"]["recommended"][0]["tradingsymbol"].startswith("RELIANCE27JAN")

    insp = cockpit.inspect_symbol("RELIANCE", query_nse_mcp=False)
    assert insp["expiry"] == "2027-01-27"
    assert insp["delivery_blocked"] is False
    assert insp["contracts"]["recommended"][0]["tradingsymbol"].startswith("RELIANCE27JAN")

    # Index NIFTY keeps front expiry (cash-settled)
    nif_insp = cockpit.inspect_symbol("NIFTY", query_nse_mcp=False)
    assert nif_insp["expiry"] == "2026-12-29"
    assert nif_insp["delivery_blocked"] is False

    # Direct authorization on Dec stock contract still rejects E-4, while rolled Jan contract opens
    rej_dec = _authorize(cockpit, "RELIANCE", "CE", "RELIANCE26DEC1300CE", lots=1, stop_loss_option=15.0, now_ist=t1_dt)
    assert rej_dec["status"] == "REJECTED" and "PHYSICAL_DELIVERY_BAN" in rej_dec["reason"]
    ok_jan = _authorize(cockpit, "RELIANCE", "CE", "RELIANCE27JAN1300CE", lots=1, stop_loss_option=34.0, now_ist=t1_dt)
    assert ok_jan["status"] == "OPENED_TRADE", ok_jan


def test_regime_d_rangebound_and_mc_ev_floor_gates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Midday flat-Generals/neutral-AD chop triggers RANGEBOUND_STAND_ASIDE; EV worse than floor rejects."""
    import json as _json

    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 12, 28, 13, 14, tzinfo=IST)
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt)
    cockpit._mc_engine = None
    cockpit._mc_engine_attempted = True
    cockpit.feed.spot_ltps["NIFTY"] = 25315.0
    cockpit.feed.contract_quotes["NIFTY26DEC25300CE"] = {"bid": 98.4, "ask": 98.6, "ltp": 98.5, "mark": 98.5}

    # 1. Fresh briefing in Regime D chop (flat Generals +0.17%, AD 1.16, LONG_GAMMA_PINNING) blocks entry
    (tmp_path / "cockpit_briefing.json").write_text(
        _json.dumps({
            "generated_ts": time.time(),
            "six_generals": {"weighted_avg_chg_pct": 0.17},
            "market_breadth": {"ad_ratio": 1.16},
            "all_finalists": [{
                "symbol": "NIFTY",
                "vwap": 25290.0,
                "gex_nuvama": {"gex_regime": "LONG_GAMMA_PINNING", "ivr_percentile": 20.0},
                "technicals": {"efficiency_ratio": 0.08},
            }],
        }),
        encoding="utf-8",
    )
    rej_pin = _authorize(
        cockpit, "NIFTY", "CE", "NIFTY26DEC25300CE",
        lots=1, stop_loss_option=82.0, spot_stop_loss=25285.0, now_ist=market_dt,
    )
    assert rej_pin["status"] == "REJECTED"
    assert "RANGEBOUND_STAND_ASIDE" in rej_pin["reason"]

    # 2. Even without LONG_GAMMA_PINNING, post-loss neutral-AD flat-Generals chop (#23 scenario) is blocked
    cockpit.ledger.open_trade("NIFTY", "NIFTY26DEC25250PE", "PE", 61.8, 39.5, 92.0, 1, 75, entry_ts=market_dt.isoformat())
    tid_loss = int(cockpit.ledger.get_open_trades()[0]["trade_id"])
    cockpit.ledger.close_trade(tid_loss, 50.0, "TEST_LOSS", exit_ts=market_dt.isoformat())
    (tmp_path / "cockpit_briefing.json").write_text(
        _json.dumps({
            "generated_ts": time.time(),
            "six_generals": {"weighted_avg_chg_pct": 0.17},
            "market_breadth": {"ad_ratio": 1.16},
            "all_finalists": [{
                "symbol": "NIFTY",
                "vwap": 25290.0,
                "gex_nuvama": {"gex_regime": "TRANSITIONAL_NEUTRAL", "ivr_percentile": 55.0},
                "technicals": {"efficiency_ratio": 0.51},
            }],
        }),
        encoding="utf-8",
    )
    rej_post_loss = _authorize(
        cockpit, "NIFTY", "CE", "NIFTY26DEC25300CE",
        lots=1, stop_loss_option=82.0, spot_stop_loss=25285.0, now_ist=market_dt,
    )
    assert rej_post_loss["status"] == "REJECTED"
    assert "RANGEBOUND_STAND_ASIDE" in rej_post_loss["reason"]

    # 3. Once broad expansion arrives (AD=1.60, Generals=+0.45%), Regime D clears and EV floor checks accurately
    (tmp_path / "cockpit_briefing.json").write_text(
        _json.dumps({
            "generated_ts": time.time(),
            "six_generals": {"weighted_avg_chg_pct": 0.45},
            "market_breadth": {"ad_ratio": 1.60},
            "all_finalists": [{"symbol": "NIFTY", "vwap": 25290.0}],
        }),
        encoding="utf-8",
    )

    class _EvSim:
        class cfg:
            eod_bar = 72
        def __init__(self, ev_val: float) -> None:
            self.ev_val = ev_val
        def simulate(self, **_kw: Any) -> Dict[str, Any]:
            return {
                "expected_value_inr": self.ev_val,
                "p_win_target": 0.25, "p_loss_hard_stop": 0.40,
                "p_intrabar_wick_stop": 0.15, "cvar5_inr": -1200.0,
                "profit_factor": 0.90, "gpu_execution_ms": 0.5,
            }

    # Risk = (98.6 - 82.0)*75 = Rs 1245 -> floor = -max(150, 0.15*1245) = -Rs 186.75
    bad_sim = _EvSim(-280.0)
    cockpit._mc_engine = bad_sim
    cockpit._mc_engines = {75: bad_sim, 78: bad_sim}
    rej_ev = _authorize(
        cockpit, "NIFTY", "CE", "NIFTY26DEC25300CE",
        lots=1, stop_loss_option=82.0, spot_stop_loss=25285.0, now_ist=market_dt,
    )
    assert rej_ev["status"] == "REJECTED"
    assert "SEVERELY_NEGATIVE_MONTE_CARLO_EV" in rej_ev["reason"]

    ok_sim = _EvSim(-65.0)
    cockpit._mc_engine = ok_sim
    cockpit._mc_engines = {75: ok_sim, 78: ok_sim}
    ok_ent = _authorize(
        cockpit, "NIFTY", "CE", "NIFTY26DEC25300CE",
        lots=1, stop_loss_option=82.0, spot_stop_loss=25285.0, now_ist=market_dt,
    )
    assert ok_ent["status"] == "OPENED_TRADE", ok_ent


def test_counter_trend_stock_veto_blocks_weak_headwind_and_allows_a_plus_catalyst(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Blocks #24 MFSL-style counter-trend single-stock entries while allowing positive-EV LOW_RISK catalysts."""
    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 12, 29, 10, 22, tzinfo=IST)
    pol = dataclasses.replace(
        get_trading_policy(),
        demat_budget_inr=25000.0,
        max_position_deployment_inr=25000.0,
        max_single_trade_risk_inr=2500.0,
    )
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt, policy=pol)
    cockpit.feed.spot_ltps["RELIANCE"] = 1300.0
    cockpit.feed.contract_quotes["RELIANCE27JAN1300CE"] = {"bid": 44.5, "ask": 44.85, "ltp": 44.7, "mark": 44.7}
    cockpit.feed.contract_quotes["RELIANCE27JAN1300PE"] = {"bid": 44.5, "ask": 44.85, "ltp": 44.7, "mark": 44.7}
    cockpit.feed.spot_ltps["NIFTY"] = 25300.0
    cockpit.feed.contract_quotes["NIFTY27JAN25300CE"] = {"bid": 98.4, "ask": 98.6, "ltp": 98.5, "mark": 98.5}

    class _Sim:
        class cfg:
            eod_bar = 72
        def __init__(self, ev_val: float) -> None:
            self.ev_val = ev_val
        def simulate(self, **_kw: Any) -> Dict[str, Any]:
            return {
                "expected_value_inr": self.ev_val,
                "p_win_target": 0.28, "p_loss_hard_stop": 0.35,
                "p_intrabar_wick_stop": 0.12, "cvar5_inr": -900.0,
                "profit_factor": 0.95, "gpu_execution_ms": 0.5,
            }

    # Bearish broad market (#24 MFSL CE conditions: AD=0.48, Generals=-0.25%, OFI_Z=-0.41, FutImb=-0.188)
    (tmp_path / "cockpit_briefing.json").write_text(
        json.dumps({
            "generated_ts": time.time(),
            "six_generals": {"weighted_avg_chg_pct": -0.25},
            "market_breadth": {"ad_ratio": 0.48},
            "telemetry_macro": {"dhan_fut_depth_imb": -0.188, "nifty_fut_ofi_z": -0.41},
        }),
        encoding="utf-8",
    )
    (tmp_path / "screener_intelligence.json").write_text(
        json.dumps({
            "screen_updated_at_ist": market_dt.isoformat(),
            "companies": {
                "RELIANCE": {
                    "symbol": "RELIANCE",
                    "captured_at": market_dt.isoformat(),
                    "bot_score": 40.0,
                    "risk_bucket": "ELEVATED_RISK",
                    "risk_flags": [],
                }
            },
        }),
        encoding="utf-8",
    )
    neg_sim = _Sim(-166.52)
    cockpit._mc_engine = neg_sim
    cockpit._mc_engines = {75: neg_sim, 78: neg_sim}

    rej = _authorize(
        cockpit, "RELIANCE", "CE", "RELIANCE27JAN1300CE",
        lots=1, stop_loss_option=39.0, spot_stop_loss=1285.0, now_ist=market_dt,
    )
    assert rej["status"] == "REJECTED"
    assert rej.get("reason_code") == "COUNTER_TREND_STOCK_VETO", rej
    assert any(
        d.get("action") == "STAND_ASIDE" and "COUNTER_TREND_STOCK_VETO" in str(d.get("reasoning", ""))
        for d in cockpit.ledger.get_recent_cio_decisions(limit=5)
    )

    # Symmetric PE into strong bull breadth (AD=1.80, Generals=+0.45%) also rejected on non-positive MC EV
    (tmp_path / "cockpit_briefing.json").write_text(
        json.dumps({
            "generated_ts": time.time(),
            "six_generals": {"weighted_avg_chg_pct": 0.45},
            "market_breadth": {"ad_ratio": 1.80},
            "telemetry_macro": {"dhan_fut_depth_imb": 0.16, "nifty_fut_ofi_z": 0.50},
        }),
        encoding="utf-8",
    )
    rej_pe = _authorize(
        cockpit, "RELIANCE", "PE", "RELIANCE27JAN1300PE",
        lots=1, stop_loss_option=39.0, spot_stop_loss=1315.0, now_ist=market_dt,
    )
    assert rej_pe["status"] == "REJECTED"
    assert rej_pe.get("reason_code") == "COUNTER_TREND_STOCK_VETO", rej_pe

    # A+ catalyst (positive MC EV + LOW_RISK Screener) under moderate pullback headwind is allowed
    (tmp_path / "cockpit_briefing.json").write_text(
        json.dumps({
            "generated_ts": time.time(),
            "six_generals": {"weighted_avg_chg_pct": -0.22},
            "market_breadth": {"ad_ratio": 0.55},
            "telemetry_macro": {"dhan_fut_depth_imb": -0.05, "nifty_fut_ofi_z": -0.15},
        }),
        encoding="utf-8",
    )
    (tmp_path / "screener_intelligence.json").write_text(
        json.dumps({
            "screen_updated_at_ist": market_dt.isoformat(),
            "companies": {
                "RELIANCE": {
                    "symbol": "RELIANCE",
                    "captured_at": market_dt.isoformat(),
                    "bot_score": 82.0,
                    "risk_bucket": "LOW_RISK",
                    "risk_flags": [],
                }
            },
        }),
        encoding="utf-8",
    )
    pos_sim = _Sim(+350.0)
    cockpit._mc_engine = pos_sim
    cockpit._mc_engines = {75: pos_sim, 78: pos_sim}
    ok_cat = _authorize(
        cockpit, "RELIANCE", "CE", "RELIANCE27JAN1300CE",
        lots=1, stop_loss_option=39.0, spot_stop_loss=1285.0, now_ist=market_dt,
    )
    assert ok_cat["status"] == "OPENED_TRADE", ok_cat


def test_scalp_target_wall_room_and_radar_pivot_ranking(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import execution.cockpit.cio_helper as cio_helper
    from execution.analytics.position_math import (
        compute_statutory_fees_2026,
        estimate_scalp_target_plan,
    )
    from execution.trade.paper_ledger import AIPaperLedger

    # 1. Exact statutory friction parity with AIPaperLedger
    assert compute_statutory_fees_2026(100.0 * 65, 125.0 * 65, order_count=2) == (
        AIPaperLedger.calculate_indian_friction(100.0, 125.0, 65, "BUY")
    )

    # 2. Ample wall room -> uses max(1.25*risk, 1.5*OptATR, hurdle_3x) & respects +15% LESSONS.md trail floor
    p_ok = estimate_scalp_target_plan(
        entry_px=100.0,
        risk_per_share=20.0,
        option_atr_15m=16.0,
        hurdle_3x_pts=3.0,
        spot=25300.0,
        strike=25300.0,
        dte_days=2.0,
        iv=0.14,
        direction="CE",
        wall_room_pts=250.0,
        quantity=65,
        delta_fallback=0.52,
    )
    assert p_ok["scalp_feasible"] is True
    assert p_ok["scalp_wall_capped"] is False
    assert p_ok["scalp_wall_boxed"] is False
    assert p_ok["scalp_target"] == 125.0
    assert p_ok["scalp_r_multiple"] == 1.25
    assert p_ok["scalp_net_profit_inr"] > 1500.0
    assert p_ok["scalp_giveback_activate_inr"] is not None
    assert p_ok["scalp_giveback_activate_inr"] >= 0.18 * 100.0 * 65

    # 3. Close wall trims target inside 85% wall room (>= 1R -> still feasible, wall_capped=True)
    p_cap = estimate_scalp_target_plan(
        entry_px=100.0,
        risk_per_share=15.0,
        option_atr_15m=14.0,
        hurdle_3x_pts=3.0,
        spot=25300.0,
        strike=25300.0,
        dte_days=2.0,
        iv=0.14,
        direction="CE",
        wall_room_pts=45.0,
        quantity=65,
        delta_fallback=0.52,
    )
    assert p_cap["scalp_wall_capped"] is True
    assert p_cap["scalp_feasible"] is True
    assert 115.0 <= p_cap["scalp_target"] < 121.0

    # 4. Zero / boxed wall headroom flags wall_boxed & infeasible without fake giveback hint
    p_box = estimate_scalp_target_plan(
        entry_px=100.0,
        risk_per_share=18.0,
        option_atr_15m=14.0,
        hurdle_3x_pts=3.0,
        spot=25300.0,
        strike=25300.0,
        dte_days=2.0,
        iv=0.14,
        direction="CE",
        wall_room_pts=10.0,
        quantity=65,
        delta_fallback=0.52,
    )
    assert p_box["scalp_wall_boxed"] is True
    assert p_box["scalp_feasible"] is False
    assert p_box["scalp_giveback_activate_inr"] is None

    # 5. run_sl_audit & inspect_symbol expose wall-aware scalp plan; run_radar puts non-LATE pivots before LATE/OVEREXTENDED
    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 11, 30, 11, 0, tzinfo=IST)
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt)
    cockpit._mc_engine = None

    audit = cio_helper.run_sl_audit("NIFTY", "CE", spot_sl=24450.0, lots=1, cockpit=cockpit)
    assert audit["status"] == "OK"
    c0 = audit["candidates"][0]
    assert c0["scalp_target"] > c0["ask"]
    assert "ScalpTgt=₹" in audit["formatted_text"]

    insp = cockpit.inspect_symbol("NIFTY", query_nse_mcp=False, include_dhan_depth=False)
    assert isinstance(insp.get("scalp_plan"), dict)
    assert "ScalpPlan:" in insp["formatted_text"]

    # Mock briefing cache to verify radar priority prefers non-LATE COILED_READY over higher-scored OVEREXTENDED/LATE
    monkeypatch.setattr(
        cockpit,
        "build_briefing",
        lambda **_k: {
            "status": "OK",
            "generated_at_ist": market_dt.isoformat(),
            "cache_hit": True,
            "session": {"hhmm_ist": "11:00", "phase": "MORNING_FLOW", "expiry_regime": "NORMAL_DAY"},
            "telemetry_macro": {"nifty_ltp": 24500.0, "banknifty_ltp": 52000.0, "india_vix": 14.0, "pulse_fresh": True},
            "six_generals": {"regime": "MILD_BULLISH_BIAS", "weighted_avg_chg_pct": 0.4, "above_vwap_count": "6/8"},
            "market_breadth": {"ad_ratio": 1.6, "advances": 130, "declines": 80},
            "money_flowing_now": {},
            "sector_heatmap": {},
            "dhan_movers": {},
            "all_finalists": [
                {
                    "symbol": "BANKNIFTY", "setup_type": "OVEREXTENDED", "bias": "CE", "score": 92.0,
                    "spot": 52000.0, "chg_pct": 0.8, "vwap": 51700.0, "atr_5m": 40.0, "atr_15m": 90.0,
                    "contracts": {"recommended": [{"tradingsymbol": "BANKNIFTY26DEC52000CE", "premium": 220.0, "spread_pct": 0.3, "hurdle_3x_pts": 5.0}]},
                    "entry_placement": {"verdict": "LATE", "d_atr": 1.8},
                },
                {
                    "symbol": "LT", "setup_type": "FLOW_BREAKOUT", "bias": "CE", "score": 90.0,
                    "spot": 4200.0, "chg_pct": 0.9, "vwap": 4180.0, "atr_5m": 5.0, "atr_15m": 10.0,
                    "contracts": {"recommended": [{"tradingsymbol": "LT26DEC4200CE", "premium": 60.0, "spread_pct": 0.4, "hurdle_3x_pts": 1.5}]},
                    "entry_placement": {"verdict": "LATE", "d_atr": 1.4},
                },
                {
                    "symbol": "NIFTY", "setup_type": "COILED_READY", "bias": "CE", "score": 78.0,
                    "spot": 24500.0, "chg_pct": 0.3, "vwap": 24485.0, "atr_5m": 15.0, "atr_15m": 30.0,
                    "contracts": {"recommended": [{"tradingsymbol": "NIFTY26DEC24500CE", "premium": 110.0, "spread_pct": 0.3, "hurdle_3x_pts": 2.5}]},
                    "scalp_plan": {"scalp_target": 132.0, "scalp_net_profit_inr": 1360.0, "scalp_r_multiple": 1.25, "scalp_wall_capped": False, "scalp_wall_boxed": False, "scalp_feasible": True},
                    "entry_placement": {"verdict": "EARLY", "d_atr": 0.25},
                },
            ],
        },
    )
    radar = cio_helper.run_radar(cockpit=cockpit, force_briefing=False)
    assert [c["symbol"] for c in radar["candidates"]][:3] == ["NIFTY", "LT", "BANKNIFTY"]
    assert "Scalp=₹132.0(+₹1360,1.25R)" in radar["formatted_text"]
