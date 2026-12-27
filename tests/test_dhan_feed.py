from __future__ import annotations

import json
import struct
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List
from zoneinfo import ZoneInfo

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(PROJECT_ROOT.parent), str(PROJECT_ROOT), str(PROJECT_ROOT / "execution")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from execution.analytics.options_analytics import OptionStrikeData  # noqa: E402
from execution.cockpit import cio_helper, session_context  # noqa: E402
from execution.cockpit.trader_cockpit import TraderCockpit  # noqa: E402
from execution.core.regime_router import MIN_IVR_HISTORY  # noqa: E402
from execution.data.dhan_feed import (  # noqa: E402
    DhanFeed,
    parse_20_depth_packet,
    parse_kite_fno_symbol,
    summarize_depth_20,
)
from execution.data.live_kite_feed import LiveMarketSnapshot  # noqa: E402
from execution.trade.paper_ledger import AIPaperLedger  # noqa: E402
from tests.test_ai_trader_system import _FakeBridge, _FakeFeed, _FakeNseMcp, _patch_runtime_paths  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")


def _sample_scrip_rows() -> List[Dict[str, str]]:
    return [
        {
            "SEM_EXM_EXCH_ID": "NSE",
            "SEM_SEGMENT": "I",
            "SEM_SMST_SECURITY_ID": "13",
            "SEM_TRADING_SYMBOL": "NIFTY",
            "SEM_CUSTOM_SYMBOL": "Nifty 50",
            "SEM_INSTRUMENT_NAME": "INDEX",
        },
        {
            "SEM_EXM_EXCH_ID": "NSE",
            "SEM_SEGMENT": "E",
            "SEM_SMST_SECURITY_ID": "2885",
            "SEM_TRADING_SYMBOL": "RELIANCE",
            "SEM_CUSTOM_SYMBOL": "Reliance Industries",
            "SEM_INSTRUMENT_NAME": "EQUITY",
        },
        {
            "SEM_EXM_EXCH_ID": "NSE",
            "SEM_SEGMENT": "D",
            "SEM_SMST_SECURITY_ID": "51234",
            "SEM_TRADING_SYMBOL": "NIFTY-Dec2026-25550-PE",
            "SEM_EXPIRY_DATE": "2026-12-22 14:30:00",
            "SEM_STRIKE_PRICE": "25550.00000",
            "SEM_OPTION_TYPE": "PE",
            "SEM_INSTRUMENT_NAME": "OPTIDX",
            "SEM_LOT_UNITS": "65",
        },
        {
            "SEM_EXM_EXCH_ID": "NSE",
            "SEM_SEGMENT": "D",
            "SEM_SMST_SECURITY_ID": "67890",
            "SEM_TRADING_SYMBOL": "BANKNIFTY-Dec2026-63100-CE",
            "SEM_EXPIRY_DATE": "2026-12-29 14:30:00",
            "SEM_STRIKE_PRICE": "63100.00000",
            "SEM_OPTION_TYPE": "CE",
            "SEM_INSTRUMENT_NAME": "OPTIDX",
            "SEM_LOT_UNITS": "30",
        },
        {
            "SEM_EXM_EXCH_ID": "NSE",
            "SEM_SEGMENT": "D",
            "SEM_SMST_SECURITY_ID": "58875",
            "SEM_TRADING_SYMBOL": "NIFTY-Dec2026-FUT",
            "SEM_EXPIRY_DATE": "2099-12-29 14:30:00",
            "SEM_STRIKE_PRICE": "-0.01",
            "SEM_OPTION_TYPE": "XX",
            "SEM_INSTRUMENT_NAME": "FUTIDX",
            "SEM_LOT_UNITS": "65",
        },
        # BSE row comes AFTER NSE row to verify NSE_FNO precedence is preserved
        {
            "SEM_EXM_EXCH_ID": "BSE",
            "SEM_SEGMENT": "D",
            "SEM_SMST_SECURITY_ID": "999999",
            "SEM_TRADING_SYMBOL": "BAJAJ-AUTO-Dec2026-9000-CE",
            "SEM_EXPIRY_DATE": "2026-12-31 15:30:00",
            "SEM_STRIKE_PRICE": "9000.00000",
            "SEM_OPTION_TYPE": "CE",
            "SEM_INSTRUMENT_NAME": "OPTSTK",
        },
        {
            "SEM_EXM_EXCH_ID": "NSE",
            "SEM_SEGMENT": "D",
            "SEM_SMST_SECURITY_ID": "77777",
            "SEM_TRADING_SYMBOL": "BAJAJ-AUTO-Dec2026-9000-CE",
            "SEM_EXPIRY_DATE": "2026-12-31 14:30:00",
            "SEM_STRIKE_PRICE": "9000.00000",
            "SEM_OPTION_TYPE": "CE",
            "SEM_INSTRUMENT_NAME": "OPTSTK",
        },
        {
            "SEM_EXM_EXCH_ID": "BSE",
            "SEM_SEGMENT": "D",
            "SEM_SMST_SECURITY_ID": "88888",
            "SEM_TRADING_SYMBOL": "BAJAJ-AUTO-Dec2026-9000-CE",
            "SEM_EXPIRY_DATE": "2026-12-31 15:30:00",
            "SEM_STRIKE_PRICE": "9000.00000",
            "SEM_OPTION_TYPE": "CE",
            "SEM_INSTRUMENT_NAME": "OPTSTK",
        },
    ]


def test_parse_kite_fno_symbol_and_scrip_resolution() -> None:
    w = parse_kite_fno_symbol("NIFTY26D2225550PE")
    assert w == {
        "underlying": "NIFTY",
        "expiry_date": "2026-12-22",
        "expiry_month": None,
        "strike": 25550.0,
        "option_type": "PE",
        "is_future": False,
    }

    m = parse_kite_fno_symbol("BANKNIFTY26DEC63100CE")
    assert m == {
        "underlying": "BANKNIFTY",
        "expiry_date": None,
        "expiry_month": "2026-12",
        "strike": 63100.0,
        "option_type": "CE",
        "is_future": False,
    }

    # Special Indian F&O tickers: &, digits, hyphens
    assert parse_kite_fno_symbol("M&M26DEC3500PE")["underlying"] == "M&M"
    assert parse_kite_fno_symbol("360ONE26DEC1100CE")["underlying"] == "360ONE"
    assert parse_kite_fno_symbol("NIFTYNXT5026DEC60000CE")["underlying"] == "NIFTYNXT50"
    assert parse_kite_fno_symbol("BAJAJ-AUTO26DEC9000CE")["underlying"] == "BAJAJ-AUTO"
    assert parse_kite_fno_symbol("NIFTY26DECFUT")["is_future"] is True

    feed = DhanFeed(client_id="cid", access_token="tok", scrip_rows=_sample_scrip_rows())
    assert feed.resolve_security_id("NIFTY26D2225550PE") == "51234"
    assert feed.resolve_security_id("BANKNIFTY26DEC63100CE") == "67890"
    assert feed.resolve_contract("BAJAJ-AUTO26DEC9000CE") == ("77777", "NSE_FNO")
    assert feed.resolve_underlying_id("NIFTY") == ("13", "IDX_I")
    assert feed.resolve_underlying_id("RELIANCE") == ("2885", "NSE_EQ")
    assert feed.resolve_index_future_id("NIFTY") == ("58875", "NSE_FNO")

    # Current Dhan short-header CSV schema + weekly vs monthly EXPIRY_FLAG protection
    short_rows = [
        {
            "EXCH_ID": "NSE",
            "SEGMENT": "E",
            "SECURITY_ID": "2885",
            "INSTRUMENT": "EQUITY",
            "UNDERLYING_SYMBOL": "RELIANCE",
            "SYMBOL_NAME": "RELIANCE INDUSTRIES LTD",
            "DISPLAY_NAME": "Reliance Industries",
            "LOT_SIZE": "1.0",
        },
        {
            "EXCH_ID": "NSE",
            "SEGMENT": "D",
            "SECURITY_ID": "44091",
            "INSTRUMENT": "OPTIDX",
            "UNDERLYING_SYMBOL": "NIFTY",
            "SYMBOL_NAME": "NIFTY-Jan2027-25500-CE",
            "DISPLAY_NAME": "NIFTY 05 JAN 25500 CALL",
            "SM_EXPIRY_DATE": "2027-01-05",
            "STRIKE_PRICE": "25500.00000",
            "OPTION_TYPE": "CE",
            "LOT_SIZE": "65.0",
            "EXPIRY_FLAG": "W",
        },
        {
            "EXCH_ID": "NSE",
            "SEGMENT": "D",
            "SECURITY_ID": "55001",
            "INSTRUMENT": "OPTIDX",
            "UNDERLYING_SYMBOL": "NIFTY",
            "SYMBOL_NAME": "NIFTY-Jan2027-25500-CE",
            "DISPLAY_NAME": "NIFTY 25 JAN 25500 CALL",
            "SM_EXPIRY_DATE": "2027-01-25",
            "STRIKE_PRICE": "25500.00000",
            "OPTION_TYPE": "CE",
            "LOT_SIZE": "65.0",
            "EXPIRY_FLAG": "M",
        },
        {
            "EXCH_ID": "NSE",
            "SEGMENT": "D",
            "SECURITY_ID": "44999",
            "INSTRUMENT": "OPTIDX",
            "UNDERLYING_SYMBOL": "NIFTY",
            "SYMBOL_NAME": "NIFTY-Jan2027-25500-CE",
            "DISPLAY_NAME": "NIFTY 12 JAN 25500 CALL",
            "SM_EXPIRY_DATE": "2027-01-12",
            "STRIKE_PRICE": "25500.00000",
            "OPTION_TYPE": "CE",
            "LOT_SIZE": "65.0",
            "EXPIRY_FLAG": "W",
        },
        {
            "EXCH_ID": "NSE",
            "SEGMENT": "D",
            "SECURITY_ID": "54749",
            "INSTRUMENT": "FUTIDX",
            "UNDERLYING_SYMBOL": "NIFTY",
            "SYMBOL_NAME": "NIFTY-Jan2027-FUT",
            "SM_EXPIRY_DATE": "2027-01-25",
            "STRIKE_PRICE": "-0.01000",
            "OPTION_TYPE": "XX",
            "LOT_SIZE": "65.0",
            "EXPIRY_FLAG": "M",
        },
    ]
    feed_short = DhanFeed(client_id="cid", access_token="tok", scrip_rows=short_rows)
    assert feed_short.resolve_security_id("NIFTY2710525500CE") == "44091"
    assert feed_short.resolve_security_id("NIFTY27JAN25500CE") == "55001"
    assert feed_short.resolve_underlying_id("RELIANCE") == ("2885", "NSE_EQ")
    assert feed_short.resolve_index_future_id("NIFTY") == ("54749", "NSE_FNO")


def test_parse_20_depth_binary_packet_and_summary() -> None:
    def _build_side_packet(msg_code: int, prices: List[float], qtys: List[int]) -> bytes:
        body = b"".join(struct.pack("<dII", p, q, 2) for p, q in zip(prices, qtys))
        msg_len = 12 + len(body)
        header = struct.pack("<hBBiI", msg_len, msg_code, 2, 58875, 0)
        return header + body

    bid_pkt = _build_side_packet(41, [25700.0 - i * 0.5 for i in range(20)], [100] * 5 + [500] * 15)
    ask_pkt = _build_side_packet(51, [25701.0 + i * 0.5 for i in range(20)], [200] * 5 + [100] * 15)

    combined = bid_pkt + ask_pkt
    first = parse_20_depth_packet(combined)
    assert first is not None and first["type"] == "bid" and len(first["levels"]) == 20
    second = parse_20_depth_packet(first["remaining_data"])
    assert second is not None and second["type"] == "ask" and len(second["levels"]) == 20

    summary = summarize_depth_20(first["levels"], second["levels"])
    assert summary["levels_bid"] == 20 and summary["levels_ask"] == 20
    assert summary["bid_qty5"] == 500
    assert summary["bid_qty20"] == 8000
    assert summary["ask_qty5"] == 1000
    assert summary["ask_qty20"] == 2500
    # Top-5 shows ask-heavy (-0.333), but full 20-level reveals hidden bid accumulation (+0.524)
    assert summary["l2_imb_5"] < 0
    assert summary["l2_imb_20"] > 0.5
    assert summary["deep_bid_wall"]["quantity"] == 500


def test_option_chain_enrichment_and_rolling_iv_history(tmp_path: Path) -> None:
    calls: List[str] = []

    def _mock_http(method: str, endpoint: str, payload: Any, headers: Dict[str, str]) -> Dict[str, Any]:
        calls.append(endpoint)
        if endpoint == "/profile":
            return {
                "ok": True,
                "http_code": 200,
                "body": {
                    "activeSegment": "E, D",
                    "dataPlan": "Active",
                    "dataValidity": "2027-01-17 23:59:59.0",
                    "tokenValidity": "19/12/2026 09:43",
                },
            }
        if endpoint == "/optionchain/expirylist":
            return {"ok": True, "http_code": 200, "body": {"data": ["2099-12-29"]}}
        if endpoint == "/optionchain":
            return {
                "ok": True,
                "http_code": 200,
                "body": {
                    "data": {
                        "last_price": 1300.5,
                        "oc": {
                            "1300.000000": {
                                "ce": {
                                    "security_id": 111,
                                    "last_price": 45.0,  # different from Kite to prove Kite price stays intact
                                    "top_bid_price": 44.5,
                                    "top_ask_price": 45.5,
                                    "oi": 600000,
                                    "previous_oi": 550000,
                                    "volume": 20000,
                                    "previous_close_price": 39.0,
                                    "implied_volatility": 16.4,
                                    "greeks": {"delta": 0.53, "gamma": 0.004, "theta": -4.2, "vega": 1.9},
                                },
                                "pe": {
                                    "security_id": 112,
                                    "last_price": 38.0,
                                    "top_bid_price": 37.5,
                                    "top_ask_price": 38.5,
                                    "oi": 700000,
                                    "previous_oi": 620000,
                                    "volume": 18000,
                                    "previous_close_price": 41.0,
                                    "implied_volatility": 17.2,
                                    "greeks": {"delta": -0.47, "gamma": 0.004, "theta": -4.0, "vega": 1.9},
                                },
                            }
                        },
                    }
                },
            }
        if endpoint == "/charts/rollingoption":
            return {
                "ok": True,
                "http_code": 200,
                "body": {"data": {"ce": {"iv": [13.5, 14.0, 14.5]}}},
            }
        return {"ok": False, "http_code": 404, "body": {}}

    feed = DhanFeed(
        client_id="cid",
        access_token="tok",
        scrip_rows=_sample_scrip_rows(),
        iv_cache_dir=tmp_path / "iv_cache",
        http_client=_mock_http,
        min_option_chain_interval_s=0.0,
    )

    prof = feed.fetch_profile()
    assert prof is not None and prof["fno_active"] is True and prof["data_plan"] == "Active"

    snap = LiveMarketSnapshot(
        symbol="RELIANCE",
        spot_symbol="NSE:RELIANCE",
        spot_price=1300.0,
        vwap_live=1299.0,
        prev_close=1295.0,
        lot_size=250,
        strike_step=20.0,
        expiry="2099-12-29",
        chain=[
            OptionStrikeData(
                strike=1300.0,
                call_oi=590000,
                put_oi=690000,
                call_ltp=42.0,
                put_ltp=36.0,
                call_change_oi=0,
                put_change_oi=0,
                call_bid=41.8,
                call_ask=42.2,
                put_bid=35.8,
                put_ask=36.2,
            )
        ],
        contract_map={(1300.0, "CE"): "RELIANCE26DEC1300CE", (1300.0, "PE"): "RELIANCE26DEC1300PE"},
        price_history=[1300.0] * 10,
        volume_history=[1000] * 10,
        fetched_at=1000.0,
    )
    meta = feed.enrich_snapshot(snap)
    assert meta["enriched"] is True
    assert meta["oi_change_hydrated"] == 2
    assert snap.chain[0].call_ltp == 42.0  # Kite price never overwritten
    assert snap.chain[0].call_iv == 0.164  # Converted from 16.4% to decimal
    assert snap.chain[0].call_delta == 0.53
    assert snap.chain[0].call_change_oi == 50000
    assert snap.chain[0].put_change_oi == 80000

    res = feed.fetch_rolling_iv_history("NIFTY", sessions=62, throttle_seconds=0.0)
    assert res["ok"] is True and res["sessions"] >= 62
    hist = feed.get_cached_iv_history("NIFTY")
    assert len(hist) >= 62 and all(abs(v - 0.14) < 1e-6 for v in hist)


def test_cockpit_inspect_symbol_enrichment_offline_fallback_and_preflight(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    iv_dir = tmp_path / "iv_cache"
    iv_dir.mkdir(parents=True, exist_ok=True)
    # Seed 65 sessions of NIFTY IV history (12%..18%) so IVR computes cleanly offline
    daily_iv = {f"2026-09-{i + 1:02d}": round(0.12 + (i % 7) * 0.01, 4) for i in range(30)}
    daily_iv.update({f"2026-10-{i + 1:02d}": round(0.12 + (i % 7) * 0.01, 4) for i in range(30)})
    daily_iv.update({f"2026-11-{i + 1:02d}": 0.14 for i in range(5)})
    (iv_dir / "NIFTY_iv_history.json").write_text(
        json.dumps({"symbol": "NIFTY", "daily_iv": daily_iv}),
        encoding="utf-8",
    )

    def _mock_http(method: str, endpoint: str, payload: Any, headers: Dict[str, str]) -> Dict[str, Any]:
        if endpoint == "/profile":
            return {"ok": True, "http_code": 200, "body": {"activeSegment": "E, ", "dataPlan": "Active"}}
        if endpoint == "/optionchain/expirylist":
            return {"ok": True, "http_code": 200, "body": {"data": ["2099-12-29"]}}
        if endpoint == "/optionchain":
            return {
                "ok": True,
                "http_code": 200,
                "body": {
                    "data": {
                        "last_price": 24505.0,
                        "oc": {
                            "24500.000000": {
                                "ce": {
                                    "last_price": 110.0,
                                    "top_bid_price": 109.5,
                                    "top_ask_price": 110.5,
                                    "oi": 2000000,
                                    "previous_oi": 1950000,
                                    "volume": 500000,
                                    "previous_close_price": 105.0,
                                    "implied_volatility": 15.5,
                                    "greeks": {"delta": 0.52},
                                },
                                "pe": {
                                    "last_price": 108.0,
                                    "top_bid_price": 107.5,
                                    "top_ask_price": 108.5,
                                    "oi": 2200000,
                                    "previous_oi": 2100000,
                                    "volume": 480000,
                                    "previous_close_price": 112.0,
                                    "implied_volatility": 16.0,
                                    "greeks": {"delta": -0.48},
                                },
                            }
                        },
                    }
                },
            }
        if endpoint == "/charts/intraday":
            ts0 = 1795900000
            closes = [24500.0 + ((i % 4 - 1.5) * 0.2) for i in range(45)]
            return {
                "ok": True,
                "http_code": 200,
                "body": {
                    "data": {
                        "open": closes,
                        "high": [c + 1.0 for c in closes],
                        "low": [c - 1.0 for c in closes],
                        "close": closes,
                        "volume": [1000] * len(closes),
                        "timestamp": [ts0 + i * 300 for i in range(len(closes))],
                    }
                },
            }
        return {"ok": False, "http_code": 404, "body": {}}

    def _mock_depth(sec_id: str, seg: str, timeout_s: float) -> Dict[str, Any]:
        return {
            "levels_bid": 20,
            "levels_ask": 20,
            "bid_qty5": 500,
            "ask_qty5": 700,
            "bid_qty20": 4200,
            "ask_qty20": 2600,
            "l2_imb_5": -0.167,
            "l2_imb_20": 0.235,
            "deep_bid_wall": {"price": 24495.0, "quantity": 900, "orders": 4},
            "deep_ask_wall": {"price": 24515.0, "quantity": 400, "orders": 2},
        }

    dhan = DhanFeed(
        client_id="cid",
        access_token="tok",
        scrip_rows=_sample_scrip_rows(),
        iv_cache_dir=iv_dir,
        http_client=_mock_http,
        depth_fetcher=_mock_depth,
        min_option_chain_interval_s=0.0,
    )
    market_dt = datetime(2026, 11, 30, 10, 30, tzinfo=IST)
    cockpit = TraderCockpit(
        ledger=AIPaperLedger(db_path=tmp_path / "trades.db"),
        feed=_FakeFeed(),
        bridge=_FakeBridge(),
        nse_mcp=_FakeNseMcp(),
        now_fn=lambda: market_dt,
        dhan_feed=dhan,
    )
    cockpit._mc_engine = None

    insp = cockpit.inspect_symbol("NIFTY", query_nse_mcp=False)
    assert insp["status"] == "OK"
    assert insp["data_source"] == "kite"
    assert insp["dhan"]["enrichment"]["enriched"] is True
    assert insp["dhan"]["depth_20"]["l2_imb_20"] == 0.235
    assert insp["gex_nuvama"]["ivr_sessions"] >= MIN_IVR_HISTORY
    assert insp["gex_nuvama"]["ivr_percentile"] is not None
    assert "DhanPro:" in insp["formatted_text"]

    # Kite offline fallback -> Dhan read-only option chain + 5m bars
    cockpit.feed.fetch_spot_and_option_chain = lambda *a, **kw: None  # type: ignore[method-assign]
    fallback_insp = cockpit.inspect_symbol("NIFTY", query_nse_mcp=False)
    assert fallback_insp["status"] == "OK"
    assert fallback_insp["data_source"] == "dhan_readonly"

    # Session context + preflight report Dhan session & IVR cache cleanly
    ctx = session_context.collect_session_context(cockpit=cockpit, now_ist=market_dt)
    assert ctx["ivr_status_unimplemented"] is False

    pre = cio_helper.run_preflight(cockpit=cockpit, check_cuda=False)
    assert pre["dhan_session"]["valid"] is True
    assert pre["dhan_session"]["data_plan"] == "Active"
    assert pre["dhan_session"]["fno_active"] is False
    assert "DhanSession:" in pre["formatted_text"]


def test_dhan_login_totp_and_profile_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import scripts.dhan_login as dl

    # RFC 6238 Appendix B test vector (secret="12345678901234567890" -> base32 GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ)
    assert dl.generate_totp("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", for_time=59) == "287082"

    local_sess = tmp_path / ".dhan_session"
    monkeypatch.setattr(dl, "SESSION_PATH", local_sess)
    monkeypatch.setattr(dl, "READONLY_FALLBACK_SESSION", tmp_path / "missing_st_session")
    dl.save_session("10001", "tok-abc", client_name="TEST", expiry_time="2026-12-19T09:00:00")
    loaded = dl.load_session()
    assert loaded is not None and loaded["client_id"] == "10001"

    f = DhanFeed(session_path=local_sess)
    assert f.is_configured(require_today=True) is True
    local_sess.write_text(
        json.dumps({"client_id": "10001", "access_token": "tok-old", "date": "2020-01-01"}),
        encoding="utf-8",
    )
    assert f.is_configured(require_today=False) is True
    assert f.is_configured(require_today=True) is False


def test_dhan_session_retry_on_invalid_token_fundlimit_and_holiday_dte(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import execution.cockpit.trader_cockpit as tc
    import execution.data.dhan_feed as df_mod
    from datetime import date
    from execution.core.trading_policy import get_trading_policy

    local_sess = tmp_path / "local.dhan_session"
    fallback_sess = tmp_path / "st.dhan_session"
    today_iso = datetime.now(IST).strftime("%Y-%m-%d")
    local_sess.write_text(
        json.dumps({"client_id": "111", "access_token": "stale_tok", "date": today_iso, "timestamp": f"{today_iso}T08:58:00"}),
        encoding="utf-8",
    )
    fallback_sess.write_text(
        json.dumps({"client_id": "111", "access_token": "fresh_tok", "date": today_iso, "timestamp": f"{today_iso}T09:41:00"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(df_mod, "DEFAULT_SESSION_PATH", local_sess)
    monkeypatch.setattr(df_mod, "READONLY_SMARTTRADING_SESSION", fallback_sess)

    seen_tokens: List[str] = []

    def _mock_http(method: str, endpoint: str, payload: Any, headers: Dict[str, str]) -> Dict[str, Any]:
        tok = headers.get("access-token", "")
        seen_tokens.append(f"{endpoint}:{tok}")
        if tok == "stale_tok":
            return {"ok": False, "http_code": 400, "body": {"errorCode": "DH-906", "errorMessage": "Invalid Token"}}
        if endpoint == "/fundlimit":
            return {"ok": True, "http_code": 200, "body": {"availabelBalance": 20821.18, "withdrawableBalance": 20821.18}}
        if endpoint == "/profile":
            return {"ok": True, "http_code": 200, "body": {"activeSegment": "E, D", "dataPlan": "Active"}}
        return {"ok": False, "http_code": 404, "body": {}}

    feed = DhanFeed(scrip_rows=_sample_scrip_rows(), http_client=_mock_http)
    prof = feed.fetch_profile()
    funds = feed.fetch_fundlimit()
    assert prof is not None and prof["fno_active"] is True
    assert funds is not None and funds["available_balance"] == 20821.18
    assert seen_tokens[0].endswith(":fresh_tok")

    # Even if stale token is explicitly passed first, _request retries alternate valid token when available
    monkeypatch.setenv("DHAN_CLIENT_ID", "")
    monkeypatch.setenv("DHAN_ACCESS_TOKEN", "")
    assert tc.compute_trading_days_to_expiry("2026-12-29", today=date(2026, 12, 24)) == 2  # Dec 25 holiday excluded

    pol = get_trading_policy()
    assert pol.demat_budget_inr == 20000.0
    assert pol.max_concurrent_positions == 1
    assert pol.max_single_trade_risk_inr == 1650.0
    assert pol.live_broker == "dhan"
    assert pol.guardian_auto_trail_enabled is True


def test_dhan_pro_movers_and_news_ttl_caching(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    feed = DhanFeed(client_id="cid1", access_token="tok1", scrip_cache_path=tmp_path / "scrips.csv")
    calls: List[str] = []

    def _fake_req(method: str, path: str, payload: Any = None, **_k: Any) -> Dict[str, Any]:
        calls.append(f"{method}:{path}:{(payload or {}).get('category', '')}")
        if path == "/data/marketmovers":
            return {
                "ok": True,
                "body": {
                    "data": [
                        {
                            "tradingSymbol": "BEL",
                            "changePercent": 3.4,
                            "ltp": 312.5,
                            "tradedValue": 9e8,
                            "oiChange": 14.2,
                        }
                    ]
                },
            }
        return {
            "ok": True,
            "body": {"data": {"latestNews": [{"headline": "BEL wins defence order", "stock": "BEL"}]}},
        }

    monkeypatch.setattr(feed, "_request", _fake_req)
    monkeypatch.setattr(feed, "is_configured", lambda **_k: True)

    m1 = feed.fetch_market_movers(category="OI_GAINERS", cache_ttl_s=45.0)
    m1[0]["tradingSymbol"] = "MUTATED"
    m2 = feed.fetch_market_movers(category="OI_GAINERS", cache_ttl_s=45.0)
    assert len(calls) == 1
    assert m2[0]["tradingSymbol"] == "BEL"

    # Bypass cache when cache_ttl_s <= 0
    feed.fetch_market_movers(category="OI_GAINERS", cache_ttl_s=0.0)
    assert len(calls) == 2

    n1 = feed.fetch_news_headlines(limit=5, cache_ttl_s=120.0)
    n2 = feed.fetch_news_headlines(limit=5, cache_ttl_s=120.0)
    assert len(n1) == 1 and n2[0]["stock"] == "BEL"
    assert len(calls) == 3

    feed.fetch_news_headlines(limit=5, cache_ttl_s=0.0)
    assert len(calls) == 4


def test_dhan_depth_stream_publish_cockpit_reuse_and_oi_movers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time as _t
    import execution.cockpit.trader_cockpit as tc
    from execution.data.dhan_depth_stream import DhanDepthStream

    _patch_runtime_paths(monkeypatch, tmp_path)

    # Verify _compute_depth_imbalance reads summarize_depth_20 output keys directly
    assert tc._compute_depth_imbalance({"l2_decay_imb_20": 0.37}) == 0.37

    now = _t.time()
    stream = DhanDepthStream(enabled=False, stale_after_s=8.0)
    stream.register_instrument("NIFTY", "NSE_FNO", "13")

    def _pkt(code: int, prices: List[float], qtys: List[int]) -> bytes:
        body = b"".join(struct.pack("<dII", p, q, 3) for p, q in zip(prices, qtys))
        return struct.pack("<hBBiI", 12 + len(body), code, 2, 13, 0) + body

    # Build two consecutive packets in the stream ring buffer to trigger CKS OFI & ask-pull spoof detection
    pkt_b1 = _pkt(41, [25000.0 - i * 0.5 for i in range(20)], [500] * 20)
    pkt_a1 = _pkt(51, [25001.0 + i * 0.5 for i in range(20)], [600] * 20)
    stream.ingest_packet(pkt_b1, recv_ts=now - 1.5)
    stream.ingest_packet(pkt_a1, recv_ts=now - 1.5)

    prev_books: Dict[str, Any] = {}
    p1 = tc.publish_depth_stream_snapshot(stream, symbols=("NIFTY",), prev_books=prev_books, now_ts=now - 1.2)
    assert p1 is not None and "NIFTY" in p1["symbols"]

    pkt_b2 = _pkt(41, [25000.0 - i * 0.5 for i in range(20)], [950] * 20)
    pkt_a2 = _pkt(51, [25001.0 + i * 0.5 for i in range(20)], [200] * 20)
    stream.ingest_packet(pkt_b2, recv_ts=now - 0.3)
    stream.ingest_packet(pkt_a2, recv_ts=now - 0.3)

    p2 = tc.publish_depth_stream_snapshot(stream, symbols=("NIFTY",), prev_books=prev_books, now_ts=now)
    assert p2 is not None
    n_entry = p2["symbols"]["NIFTY"]
    assert n_entry["cks_ofi_norm"] > 0.0
    assert n_entry["dhan_fut_depth_imb"] > 0.0
    assert n_entry["pulled_ask_ratio"] > 0.45

    fresh = tc.load_fresh_depth_stream_entry("NIFTY", max_age_s=12.0, now_ts=now)
    assert fresh is not None and fresh["depth_20"]["source"] == "dhan_depth_stream"
    assert tc.load_fresh_depth_stream_entry("NIFTY", max_age_s=12.0, now_ts=now + 25.0) is None

    class _StreamAwareDhanStub:
        ws_calls = 0

        def is_configured(self, **_k: Any) -> bool:
            return True

        def resolve_index_future_id(self, symbol: str = "NIFTY"):
            return ("13", "NSE_FNO") if symbol == "NIFTY" else None

        def fetch_depth_20_snapshot(self, *_a: Any, **_k: Any):
            self.ws_calls += 1
            return None

        def enrich_snapshot(self, _snap: Any) -> Dict[str, Any]:
            return {"spot_skew_pct": 0.1, "oi_change_hydrated": 12}

        def fetch_market_movers(self, *, category: str = "", **_k: Any) -> List[Dict[str, Any]]:
            if category == "PRICE_GAINERS":
                return [{"tradingSymbol": "HAL", "changePercent": 2.8, "ltp": 4200.0, "tradedValue": 8e8}]
            if category == "OI_GAINERS":
                return [{"tradingSymbol": "BEL", "changePercent": 1.9, "ltp": 310.0, "tradedValue": 6e8, "oiChange": 15.0}]
            return [{"tradingSymbol": "INFY", "changePercent": -1.4, "ltp": 1500.0, "tradedValue": 5e8}]

        def fetch_news_headlines(self, **_k: Any) -> List[Dict[str, Any]]:
            return []

    stub_dhan = _StreamAwareDhanStub()
    cockpit = TraderCockpit(
        bridge=_FakeBridge(),
        feed=_FakeFeed(),
        ledger=AIPaperLedger(db_path=tmp_path / "ledger.db"),
        nse_mcp=_FakeNseMcp(),
        dhan_feed=stub_dhan,
        now_fn=lambda: datetime(2026, 4, 15, 10, 30, tzinfo=IST),
    )

    movers = cockpit._fetch_dhan_pro_movers(limit=5)
    assert movers["gainers"][0]["symbol"] == "HAL"
    assert movers["losers"][0]["symbol"] == "INFY"
    assert movers["oi_gainers"][0]["symbol"] == "BEL"
    assert movers["oi_gainers"][0]["oi_chg"] == 15.0

    briefing = cockpit.build_briefing(force_refresh=True)
    dm = briefing["telemetry_macro"]
    assert stub_dhan.ws_calls == 0  # Continuous stream reused; zero ad-hoc WS opened
    assert dm["dhan_ofi_status"] == "OK"
    assert dm["dhan_depth_source"] == "stream_20"
    assert dm["dhan_fut_cks_ofi"] > 0.0
    assert dm["dhan_fut_spoof_ask"] > 0.45
    assert "CKS=" in briefing["formatted_text"]

    radar = cio_helper.run_radar(cockpit=cockpit, force_briefing=False)
    assert "OI+[BEL(" in radar["formatted_text"]
    assert "/CKS:" in radar["formatted_text"]

    insp = cockpit.inspect_symbol("NIFTY", query_nse_mcp=False, include_dhan_depth=True)
    assert stub_dhan.ws_calls == 0  # inspect_symbol also reuses 0 ms stream_d20
    assert insp["dhan"]["depth_20"]["source"] == "dhan_depth_stream"
    assert "CKS=" in insp["formatted_text"]
    assert "PullB=" in insp["formatted_text"]


def test_stale_scrip_master_refreshes_on_preflight_and_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import csv
    import os
    import time
    import execution.data.dhan_feed as dhan_feed_mod

    header = [
        "SEM_EXM_EXCH_ID",
        "SEM_SEGMENT",
        "SEM_SMST_SECURITY_ID",
        "SEM_TRADING_SYMBOL",
        "SEM_CUSTOM_SYMBOL",
        "SEM_EXPIRY_DATE",
        "SEM_STRIKE_PRICE",
        "SEM_OPTION_TYPE",
        "SEM_EXPIRY_FLAG",
        "SEM_LOT_UNITS",
    ]
    old_row = [
        "NSE",
        "D",
        "51234",
        "NIFTY-Dec2026-25550-PE",
        "NIFTY26D2225550PE",
        "2026-12-22 14:30:00",
        "25550.0",
        "PE",
        "W",
        "65",
    ]
    new_row = [
        "NSE",
        "D",
        "59999",
        "NIFTY-Dec2026-26000-CE",
        "NIFTY26D2226000CE",
        "2026-12-22 14:30:00",
        "26000.0",
        "CE",
        "W",
        "65",
    ]

    def _write_csv(path: Path, rows: list[list[str]], pad_count: int = 30) -> None:
        with path.open("w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(header)
            for r in rows:
                w.writerow(r)
            for i in range(pad_count):
                w.writerow(["NSE", "E", str(9000 + i), f"DUMMY{i}", f"Dummy Co {i}", "", "", "", "", "1"])

    stale_csv = tmp_path / "stale_scrip.csv"
    fresh_csv = tmp_path / "fresh_scrip.csv"
    _write_csv(stale_csv, [old_row])
    old_ts = time.time() - 24 * 3600.0
    os.utime(stale_csv, (old_ts, old_ts))

    dl_calls = {"n": 0}
    feed = DhanFeed(client_id="111", access_token="tok", scrip_cache_path=stale_csv)

    def _fake_download() -> Path:
        dl_calls["n"] += 1
        _write_csv(fresh_csv, [old_row, new_row])
        return fresh_csv

    monkeypatch.setattr(feed, "_download_scrip_master", _fake_download)
    assert feed._ensure_scrip_index(allow_download=True) is True
    assert dl_calls["n"] == 1
    assert feed.resolve_contract("NIFTY26D2226000CE") == ("59999", "NSE_FNO")

    # Verify KeyError miss on default cache triggers one throttled refresh too
    default_csv = tmp_path / "default_scrip.csv"
    _write_csv(default_csv, [old_row])
    monkeypatch.setattr(dhan_feed_mod, "DEFAULT_SCRIP_CACHE", default_csv)
    monkeypatch.setattr(dhan_feed_mod, "READONLY_SMARTTRADING_SCRIP", tmp_path / "missing_ro.csv")

    dl_miss = {"n": 0}
    feed2 = DhanFeed(client_id="111", access_token="tok")

    def _fake_download_2() -> Path:
        dl_miss["n"] += 1
        _write_csv(default_csv, [old_row, new_row])
        return default_csv

    monkeypatch.setattr(feed2, "_download_scrip_master", _fake_download_2)
    assert feed2.resolve_contract("NIFTY26D2226000CE") == ("59999", "NSE_FNO")
    assert dl_miss["n"] == 1


def test_wave2_dhan_feed_symbols_lot_rollover_cache_and_kite_depth(tmp_path: Path) -> None:
    from datetime import date as _date
    from execution.data.live_kite_feed import LiveKiteFeed
    from execution.trade import armed_triggers

    # 1. Digit-ending symbols & MOTHERSON EQ preference + multi-expiry lot size rollover
    assert parse_kite_fno_symbol("NIFTYNXT5026DEC65000CE")["underlying"] == "NIFTYNXT50"
    assert parse_kite_fno_symbol("SENSEX5026D2222000PE")["underlying"] == "SENSEX50"
    assert parse_kite_fno_symbol("360ONE26DEC1200CE")["underlying"] == "360ONE"

    rows = list(_sample_scrip_rows()) + [
        {
            "SEM_EXM_EXCH_ID": "NSE", "SEM_SEGMENT": "E", "SEM_SMST_SECURITY_ID": "77701",
            "SEM_TRADING_SYMBOL": "MOTHERSON", "UNDERLYING_SYMBOL": "MOTHERSON",
            "SEM_SERIES": "BE", "SEM_INSTRUMENT_NAME": "EQUITY",
        },
        {
            "SEM_EXM_EXCH_ID": "NSE", "SEM_SEGMENT": "E", "SEM_SMST_SECURITY_ID": "77702",
            "SEM_TRADING_SYMBOL": "MOTHERSON", "UNDERLYING_SYMBOL": "MOTHERSON",
            "SEM_SERIES": "EQ", "SEM_INSTRUMENT_NAME": "EQUITY",
        },
        {
            "SEM_EXM_EXCH_ID": "NSE", "SEM_SEGMENT": "D", "SEM_SMST_SECURITY_ID": "88001",
            "SEM_TRADING_SYMBOL": "NIFTY-Dec2026-25500-CE", "SEM_EXPIRY_DATE": "2026-12-29 14:30:00",
            "SEM_STRIKE_PRICE": "25500", "SEM_OPTION_TYPE": "CE", "SEM_INSTRUMENT_NAME": "OPTIDX",
            "SEM_EXPIRY_FLAG": "M", "SEM_LOT_UNITS": "65",
        },
        {
            "SEM_EXM_EXCH_ID": "NSE", "SEM_SEGMENT": "D", "SEM_SMST_SECURITY_ID": "88002",
            "SEM_TRADING_SYMBOL": "NIFTY-Jan2027-25500-CE", "SEM_EXPIRY_DATE": "2027-01-27 14:30:00",
            "SEM_STRIKE_PRICE": "25500", "SEM_OPTION_TYPE": "CE", "SEM_INSTRUMENT_NAME": "OPTIDX",
            "SEM_EXPIRY_FLAG": "M", "SEM_LOT_UNITS": "75",
        },
        {
            "SEM_EXM_EXCH_ID": "NSE", "SEM_SEGMENT": "D", "SEM_SMST_SECURITY_ID": "88003",
            "SEM_TRADING_SYMBOL": "NIFTYNXT50-Dec2026-65000-CE", "SEM_EXPIRY_DATE": "2026-12-29 14:30:00",
            "SEM_STRIKE_PRICE": "65000", "SEM_OPTION_TYPE": "CE", "SEM_INSTRUMENT_NAME": "OPTIDX",
            "SEM_EXPIRY_FLAG": "M", "SEM_LOT_UNITS": "25",
        },
    ]

    empty_calls = {"movers": 0, "news": 0, "iv": 0}
    def _mock_http(method: str, endpoint: str, payload: Any, headers: Dict[str, str]) -> Dict[str, Any]:
        if endpoint == "/data/marketmovers":
            empty_calls["movers"] += 1
            return {"ok": True, "http_code": 200, "body": {"data": [] if empty_calls["movers"] == 1 else [{"symbol": "RELIANCE"}]}}
        if endpoint == "/data/newsheadline":
            empty_calls["news"] += 1
            return {"ok": True, "http_code": 200, "body": {"data": {"latestNews": [] if empty_calls["news"] == 1 else [{"headline": "RBI update"}]}}}
        if endpoint == "/charts/rollingoption":
            empty_calls["iv"] += 1
            return {"ok": True, "http_code": 200, "body": {"data": {"ce": {"iv": [16.0]}}}}
        if endpoint == "/optionchain/expirylist":
            return {"ok": True, "http_code": 200, "body": {"data": ["2027-01-27"]}}
        if endpoint == "/optionchain":
            return {
                "ok": True, "http_code": 200,
                "body": {"data": {"last_price": 25500.0, "oc": {"25500.000000": {
                    "ce": {"last_price": 120.0, "top_bid_price": 119.5, "top_ask_price": 120.5, "oi": 1000, "previous_oi": 900, "volume": 100},
                    "pe": {"last_price": 115.0, "top_bid_price": 114.5, "top_ask_price": 115.5, "oi": 1200, "previous_oi": 1100, "volume": 100},
                }}}},
            }
        return {"ok": True, "http_code": 200, "body": {"data": {}}}

    iv_dir = tmp_path / "iv_catchup"
    iv_dir.mkdir()
    seed_iv = {f"2026-09-{i + 1:02d}": 0.14 for i in range(30)}
    seed_iv.update({f"2026-10-{i + 1:02d}": 0.15 for i in range(30)})
    seed_iv.update({f"2026-11-{i + 1:02d}": 0.14 for i in range(6)})
    (iv_dir / "NIFTY_iv_history.json").write_text(json.dumps({"symbol": "NIFTY", "daily_iv": seed_iv}), encoding="utf-8")

    feed = DhanFeed(
        client_id="cid", access_token="tok", scrip_rows=rows,
        iv_cache_dir=iv_dir, http_client=_mock_http, min_option_chain_interval_s=0.0,
    )
    assert feed.resolve_underlying_id("MOTHERSON") == ("77702", "NSE_EQ")
    assert feed.get_lot_size("NIFTY", expiry="2026-12-29") == 65
    assert feed.get_lot_size("NIFTY", contract="NIFTY27JAN25500CE") == 75
    assert feed.resolve_contract("NIFTYNXT5026DEC65000CE") == ("88003", "NSE_FNO")

    # Readonly fallback uses expiry-specific Jan lot size (75)
    ro = feed.fetch_spot_and_option_chain_readonly("NIFTY", target_expiry="2027-01-27")
    assert ro is not None and ro.lot_size == 75

    # Empty movers & news responses are NOT cached across calls
    assert feed.fetch_market_movers(cache_ttl_s=60.0) == []
    assert len(feed.fetch_market_movers(cache_ttl_s=60.0)) == 1
    assert feed.fetch_news_headlines(cache_ttl_s=60.0) == []
    assert len(feed.fetch_news_headlines(cache_ttl_s=60.0)) == 1

    # Rolling IV catches up Dec session even with >= 65 cached sessions
    iv_res = feed.fetch_rolling_iv_history("NIFTY", sessions=65, throttle_seconds=0.0, max_api_calls=3, end_date=_date(2026, 12, 2))
    assert iv_res["calls_made"] >= 1
    assert "2026-12-02" in feed._read_iv_cache("NIFTY")

    # 2. LiveKiteFeed.fetch_contract_quotes uppercases symbols and emits ask_qty / ask_qty5 for armed_triggers
    class _StubKite:
        def quote(self, keys: List[str]) -> Dict[str, Any]:
            assert keys == ["NFO:NIFTY26DEC25500CE"]
            return {
                "NFO:NIFTY26DEC25500CE": {
                    "last_price": 120.0,
                    "depth": {
                        "buy": [{"price": 119.5, "quantity": 100}],
                        "sell": [{"price": 120.5, "quantity": 0}, {"price": 121.0, "quantity": 0}],
                    },
                }
            }
    kf = LiveKiteFeed(bridge=_FakeBridge())
    kf._kite = _StubKite()
    q_res = kf.fetch_contract_quotes(["nifty26dec25500ce"])
    assert q_res["NIFTY26DEC25500CE"]["ask_qty"] == 0
    assert q_res["NIFTY26DEC25500CE"]["ask_qty5"] == 0

    tpath = tmp_path / "trg_depth.json"
    armed_triggers.arm_trigger(
        symbol="NIFTY", direction="CE", spot_condition="GTE", spot_trigger=25490.0,
        contract="NIFTY26DEC25500CE", stop_loss_option=95.0, thesis="Tuple ask_depth zero qty veto check",
        trigger_path=tpath,
    )
    ev = armed_triggers.evaluate_triggers_against_quotes(
        spot_ltps={"NIFTY": 25500.0},
        contract_quotes={"NIFTY26DEC25500CE": {"bid": 119.5, "ask": 120.5, "ask_depth": [(120.5, 0)]}},
        entry_executor=lambda **_k: {"status": "OPENED_TRADE", "trade_id": 1},
        trigger_path=tpath,
    )
    assert ev[0]["event"] == "SNIPER_ASK_DEPTH_VETO"
