#!/usr/bin/env python3
"""Tests for LiveDhanExecutionBroker, resting SL-L lifecycle, reconciler, and Paper depth walk."""
from __future__ import annotations

import dataclasses
import sys
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXECUTION_DIR = PROJECT_ROOT / "execution"
for _p in (str(PROJECT_ROOT), str(EXECUTION_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import execution.core.reconciler as reconciler
from execution.core.trading_policy import get_trading_policy
from execution.data.dhan_feed import DhanFeed
from execution.trade.broker_execution import (
    LiveKiteExecutionBroker,
    PaperExecutionBroker,
    get_execution_broker,
)
from execution.trade.dhan_execution import LiveDhanExecutionBroker
from execution.trade.paper_ledger import AIPaperLedger


def _sample_scrip_rows() -> List[Dict[str, str]]:
    return [
        {
            "SEM_EXM_EXCH_ID": "NSE",
            "SEM_SEGMENT": "D",
            "SEM_SMST_SECURITY_ID": "51234",
            "SEM_TRADING_SYMBOL": "NIFTY-Dec2026-25450-CE",
            "SEM_CUSTOM_SYMBOL": "NIFTY 29 DEC 25450 CALL",
            "SEM_EXPIRY_DATE": "2026-12-29 14:30:00",
            "SEM_STRIKE_PRICE": "25450.00000",
            "SEM_OPTION_TYPE": "CE",
            "SEM_INSTRUMENT_NAME": "OPTIDX",
            "SEM_LOT_UNITS": "65",
        },
        {
            "SEM_EXM_EXCH_ID": "NSE",
            "SEM_SEGMENT": "D",
            "SEM_SMST_SECURITY_ID": "59999",
            "SEM_TRADING_SYMBOL": "NIFTY-Dec2026-25600-CE",
            "SEM_CUSTOM_SYMBOL": "NIFTY 29 DEC 25600 CALL",
            "SEM_EXPIRY_DATE": "2026-12-29 14:30:00",
            "SEM_STRIKE_PRICE": "25600.00000",
            "SEM_OPTION_TYPE": "CE",
            "SEM_INSTRUMENT_NAME": "OPTIDX",
            "SEM_LOT_UNITS": "65",
        },
    ]


def _make_mock_dhan() -> MagicMock:
    client = MagicMock()
    client.BUY = "BUY"
    client.SELL = "SELL"
    client.LIMIT = "LIMIT"
    client.MARKET = "MARKET"
    client.SL = "SL"
    client.MARGIN = "MARGIN"
    client.INTRA = "INTRA"
    client.DAY = "DAY"
    client.NSE_FNO = "NSE_FNO"
    client.BSE_FNO = "BSE_FNO"
    return client


def _test_clock() -> Dict[str, Any]:
    return {"expiry_regime": "NORMAL_DAY", "now_ist": "2026-12-24T10:15:00+05:30"}


def test_get_execution_broker_routes_dhan_vs_kite_and_fno_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import execution.cockpit.trader_cockpit as trader_cockpit

    alerts_p = tmp_path / "alerts.jsonl"
    monkeypatch.setattr(trader_cockpit, "ALERTS_LOG_PATH", alerts_p)
    pol_dhan = dataclasses.replace(get_trading_policy(), target_venue="LIVE", live_broker="dhan")
    b_dhan = get_execution_broker(policy=pol_dhan, ledger=AIPaperLedger(tmp_path / "l1.db"))
    assert isinstance(b_dhan, LiveDhanExecutionBroker)

    pol_kite = dataclasses.replace(get_trading_policy(), target_venue="LIVE", live_broker="kite")
    b_kite = get_execution_broker(policy=pol_kite, ledger=AIPaperLedger(tmp_path / "l2.db"))
    assert isinstance(b_kite, LiveKiteExecutionBroker)

    b_paper = get_execution_broker(policy=pol_dhan, ledger=AIPaperLedger(tmp_path / "l3.db"), force_paper=True)
    assert isinstance(b_paper, PaperExecutionBroker)

    # Inactive Derivatives segment fails closed before touching order endpoints
    inactive_feed = DhanFeed(
        client_id="111",
        access_token="tok",
        scrip_rows=_sample_scrip_rows(),
        http_client=lambda *_a, **_k: {"ok": True, "status": 200, "body": {"activeSegment": "E, "}},
    )
    broker_inactive = LiveDhanExecutionBroker(
        ledger=AIPaperLedger(tmp_path / "l4.db"),
        dhan_feed=inactive_feed,
        policy=pol_dhan,
    )
    res = broker_inactive.execute_entry(
        symbol="NIFTY",
        direction="CE",
        contract="NIFTY26DEC25450CE",
        lots=1,
        lot_size=65,
        exec_px=138.0,
        sl=110.0,
        target=190.0,
        thesis="Test inactive FNO",
        clock=_test_clock(),
        max_risk=1820.0,
        ticket=8970.0,
    )
    assert res["status"] == "LIVE_ORDER_REJECTED"
    assert "DHAN_FNO_SEGMENT_INACTIVE" in res["error"]
    assert "LIVE_ORDER_REJECTED" in alerts_p.read_text(encoding="utf-8")


def test_dhan_entry_catastrophe_sll_trail_and_exit_cancels_sl(tmp_path: Path) -> None:
    dhan = _make_mock_dhan()
    dhan.place_order.side_effect = [
        {"status": "success", "data": {"orderId": "ORD-IN-1"}},
        {"status": "success", "data": {"orderId": "SL-1"}},
        {"status": "success", "data": {"orderId": "ORD-OUT-1"}},
    ]
    dhan.get_order_by_id.side_effect = [
        {"status": "success", "data": {"orderStatus": "TRADED", "averageTradedPrice": 138.5, "filledQty": 130}},
        {"status": "success", "data": {"orderStatus": "PENDING"}},   # TRAIL_SL check
        {"status": "success", "data": {"orderStatus": "PENDING"}},   # pre-exit SL check
        {"status": "success", "data": {"orderStatus": "CANCELLED"}}, # post-cancel SL check
        {"status": "success", "data": {"orderStatus": "TRADED", "averageTradedPrice": 172.0, "filledQty": 130}},
    ]
    dhan.modify_order.return_value = {"status": "success", "data": {"orderId": "SL-1"}}
    dhan.cancel_order.return_value = {"status": "success"}
    dhan.get_positions.return_value = {
        "status": "success",
        "data": [{"securityId": "51234", "netQty": 130, "productType": "MARGIN"}],
    }

    ledger = AIPaperLedger(tmp_path / "dhan.db")
    dfeed = DhanFeed(client_id="111", access_token="tok", scrip_rows=_sample_scrip_rows())
    broker = LiveDhanExecutionBroker(
        ledger=ledger, dhan_feed=dfeed, dhan_client=dhan, poll_attempts=3, poll_interval_seconds=0.0
    )

    ent = broker.execute_entry(
        symbol="NIFTY",
        direction="CE",
        contract="NIFTY26DEC25450CE",
        lots=2,
        lot_size=65,
        exec_px=138.0,
        sl=110.0,
        target=190.0,
        thesis="CE breakout test",
        clock=_test_clock(),
        max_risk=3640.0,
        ticket=17940.0,
    )
    assert ent["status"] == "OPENED_TRADE"
    assert ent["entry_price"] == 138.5
    assert ent["exchange_sl_order_id"] == "SL-1"
    # Second place_order must be the resting SEBI SL-L (SELL SL with limit <= trigger)
    sl_kwargs = dhan.place_order.call_args_list[1].kwargs
    assert sl_kwargs["transaction_type"] == "SELL"
    assert sl_kwargs["order_type"] == "SL"
    assert sl_kwargs["product_type"] == "MARGIN"
    assert sl_kwargs["trigger_price"] == 110.0
    assert 0 < sl_kwargs["price"] < 110.0

    trade = ledger.get_open_trades()[0]
    assert trade["exchange_sl_order_id"] == "SL-1"

    trail_res = broker.execute_exit(
        trade=trade,
        mark=175.0,
        action="TRAIL_SL",
        reason="FORCE: lock profit",
        regime="NORMAL_DAY",
        new_sl=145.0,
    )
    assert trail_res["status"] == "SL_UPDATED"
    assert trail_res["exchange_sl_status"] == "MODIFIED"
    mod_kw = dhan.modify_order.call_args.kwargs
    assert mod_kw["order_id"] == "SL-1"
    assert mod_kw["trigger_price"] == 145.0
    assert mod_kw["quantity"] == 130

    trade = ledger.get_open_trades()[0]
    exit_res = broker.execute_exit(
        trade=trade, mark=172.0, action="BOOK_PROFIT", reason="Target reached", regime="NORMAL_DAY"
    )
    assert exit_res["status"] == "CLOSED"
    assert float(exit_res["exit_price"]) == 172.0
    dhan.cancel_order.assert_called_once_with("SL-1")
    assert ledger.get_open_trades() == []


def test_dhan_exit_never_double_sells_when_catastrophe_sl_already_traded(tmp_path: Path) -> None:
    dhan = _make_mock_dhan()
    dhan.place_order.side_effect = [
        {"status": "success", "data": {"orderId": "ORD-IN-2"}},
        {"status": "success", "data": {"orderId": "SL-2"}},
    ]
    dhan.get_order_by_id.side_effect = [
        {"status": "success", "data": {"orderStatus": "TRADED", "averageTradedPrice": 120.0, "filledQty": 65}},
        # Resting SL already filled at exchange before Guardian tries EXIT!
        {"status": "success", "data": {"orderStatus": "TRADED", "averageTradedPrice": 107.5, "filledQty": 65}},
    ]

    ledger = AIPaperLedger(tmp_path / "sl_raced.db")
    dfeed = DhanFeed(client_id="111", access_token="tok", scrip_rows=_sample_scrip_rows())
    broker = LiveDhanExecutionBroker(
        ledger=ledger, dhan_feed=dfeed, dhan_client=dhan, poll_attempts=3, poll_interval_seconds=0.0
    )
    broker.execute_entry(
        symbol="NIFTY",
        direction="CE",
        contract="NIFTY26DEC25450CE",
        lots=1,
        lot_size=65,
        exec_px=120.0,
        sl=108.0,
        target=160.0,
        thesis="Test SL filled race",
        clock=_test_clock(),
        max_risk=780.0,
        ticket=7800.0,
    )
    calls_before_exit = dhan.place_order.call_count
    trade = ledger.get_open_trades()[0]
    exit_res = broker.execute_exit(
        trade=trade, mark=107.5, action="EXIT", reason="STOP_LOSS_HARD_OPTION_SL", regime="NORMAL_DAY"
    )
    assert exit_res["status"] == "CLOSED"
    assert float(exit_res["exit_price"]) == 107.5
    # CRITICAL: zero duplicate SELL order submitted when resting SL-L already traded
    assert dhan.place_order.call_count == calls_before_exit
    dhan.cancel_order.assert_not_called()


def test_dhan_ambiguous_entry_recovers_via_correlation_id_without_double_buy(tmp_path: Path) -> None:
    dhan = _make_mock_dhan()
    # Ambiguous empty gateway response after order accepted at exchange
    dhan.place_order.side_effect = [
        {},
        {"status": "success", "data": {"orderId": "SL-CORR-1"}},
    ]
    dhan.get_order_by_correlationID.return_value = {
        "status": "success",
        "data": {"orderId": "ORD-RECOVERED", "orderStatus": "TRADED", "averageTradedPrice": 135.2, "filledQty": 65},
    }

    ledger = AIPaperLedger(tmp_path / "corr.db")
    dfeed = DhanFeed(client_id="111", access_token="tok", scrip_rows=_sample_scrip_rows())
    broker = LiveDhanExecutionBroker(
        ledger=ledger, dhan_feed=dfeed, dhan_client=dhan, poll_attempts=2, poll_interval_seconds=0.0
    )
    ent = broker.execute_entry(
        symbol="NIFTY",
        direction="CE",
        contract="NIFTY26DEC25450CE",
        lots=1,
        lot_size=65,
        exec_px=135.0,
        sl=110.0,
        target=180.0,
        thesis="Test correlationId lookup",
        clock=_test_clock(),
        max_risk=1625.0,
        ticket=8775.0,
    )
    assert ent["status"] == "OPENED_TRADE"
    assert ent["exchange_order_id"] == "ORD-RECOVERED"
    assert ent["entry_price"] == 135.2
    # Only 1 entry call + 1 SL-L call (never double-bought entry)
    assert dhan.place_order.call_count == 2


def test_dhan_lpp_17070_recovery_and_live_reconciler(tmp_path: Path) -> None:
    dhan = _make_mock_dhan()
    dhan.place_order.side_effect = [
        {"status": "success", "data": {"orderId": "ORD-3"}},
        {"status": "success", "data": {"orderId": "SL-3"}},
        {"status": "failure", "data": {"errorMessage": "Error 17070 LPP price band exceeded"}},
        {"status": "success", "data": {"orderId": "ORD-MKT-3"}},
    ]
    dhan.get_order_by_id.side_effect = [
        {"status": "success", "data": {"orderStatus": "TRADED", "averageTradedPrice": 140.0, "filledQty": 65}},
        {"status": "success", "data": {"orderStatus": "PENDING"}},
        {"status": "success", "data": {"orderStatus": "CANCELLED"}},
        {"status": "success", "data": {"orderStatus": "TRADED", "averageTradedPrice": 122.0, "filledQty": 65}},
    ]
    dhan.get_positions.return_value = {
        "status": "success",
        "data": [{"securityId": "51234", "netQty": 65, "productType": "MARGIN"}],
    }

    ledger = AIPaperLedger(tmp_path / "lpp_rec.db")
    dfeed = DhanFeed(client_id="111", access_token="tok", scrip_rows=_sample_scrip_rows())
    broker = LiveDhanExecutionBroker(
        ledger=ledger, dhan_feed=dfeed, dhan_client=dhan, poll_attempts=2, poll_interval_seconds=0.0
    )
    broker.execute_entry(
        symbol="NIFTY",
        direction="CE",
        contract="NIFTY26DEC25450CE",
        lots=1,
        lot_size=65,
        exec_px=140.0,
        sl=115.0,
        target=190.0,
        thesis="Test reconciler + LPP exit",
        clock=_test_clock(),
        max_risk=1625.0,
        ticket=9100.0,
    )

    class _CockpitStub:
        def __init__(self, b: Any, l: Any) -> None:
            self.broker = b
            self.ledger = l

    # Live reconciler must hit BROKER_FEED (never PAPER_LEDGER_DERIVED!) and agree when Dhan netQty==65
    rec_ok = reconciler.reconcile_positions(_CockpitStub(broker, ledger))
    assert rec_ok["source"] == "BROKER_FEED"
    assert rec_ok["status"] == "CONSISTENT"

    # Orphan mismatch if Dhan holds an extra unknown option position
    dhan.get_positions.return_value = {
        "status": "success",
        "data": [
            {"securityId": "51234", "netQty": 65, "productType": "MARGIN"},
            {"securityId": "59999", "netQty": 65, "productType": "MARGIN"},
        ],
    }
    rec_bad = reconciler.reconcile_positions(_CockpitStub(broker, ledger))
    assert rec_bad["status"] == "MISMATCH"
    assert any(m["contract"] == "NIFTY26DEC25600CE" for m in rec_bad["mismatches"])

    dhan.get_positions.return_value = {
        "status": "success",
        "data": [{"securityId": "51234", "netQty": 65, "productType": "MARGIN"}],
    }
    sq = broker.square_off_all(ledger.get_open_trades(), {"NIFTY26DEC25450CE": {"mark": 122.0}}, reason="HARD_EOD_1525")
    assert sq["status"] == "ALL_SQUARED_OFF"
    assert broker.compliance.lpp_recoveries == 1
    assert dhan.place_order.call_args_list[3].kwargs["order_type"] == "MARKET"


def test_paper_broker_depth_walk_slippage_on_multi_level_asks(tmp_path: Path) -> None:
    class _DepthFeed:
        def fetch_contract_quotes(self, syms: List[str]) -> Dict[str, Any]:
            return {
                "NIFTY26DEC25450CE": {
                    "ask": 138.0,
                    "asks": [
                        {"price": 138.0, "quantity": 65},
                        {"price": 139.0, "quantity": 65},
                    ],
                }
            }

    ledger = AIPaperLedger(tmp_path / "depth_walk.db")
    broker = PaperExecutionBroker(ledger=ledger, feed=_DepthFeed())  # type: ignore[arg-type]
    res = broker.execute_entry(
        symbol="NIFTY",
        direction="CE",
        contract="NIFTY26DEC25450CE",
        lots=2,
        lot_size=65,
        exec_px=138.0,
        sl=110.0,
        target=180.0,
        thesis="Depth walk slippage test",
        clock=_test_clock(),
        max_risk=3640.0,
        ticket=17940.0,
    )
    assert res["status"] == "OPENED_TRADE"
    # Buying 130 qty across (65 @ 138.0 + 65 @ 139.0) walks average fill to 138.50!
    assert float(res["entry_price"]) == 138.5


def test_dhan_book_walked_limit_uses_depth_and_caps_at_2pct_fallback(tmp_path: Path) -> None:
    class _DepthFeed:
        def __init__(self, has_depth: bool = True) -> None:
            self.has_depth = has_depth

        def fetch_contract_quotes(self, syms: List[str]) -> Dict[str, Any]:
            if not self.has_depth:
                return {}
            return {
                "NIFTY26DEC25450CE": {
                    "ask": 138.0,
                    "depth": {"sell": [{"price": 138.0, "quantity": 65}, {"price": 139.0, "quantity": 65}]},
                }
            }

    dhan = _make_mock_dhan()
    dhan.place_order.side_effect = [
        {"status": "success", "data": {"orderId": "ORD-BW"}},
        {"status": "success", "data": {"orderId": "SL-BW"}},
        {"status": "success", "data": {"orderId": "ORD-ND"}},
        {"status": "success", "data": {"orderId": "SL-ND"}},
    ]
    dhan.get_order_by_id.side_effect = [
        {"status": "success", "data": {"orderStatus": "TRADED", "averageTradedPrice": 138.5, "filledQty": 130}},
        {"status": "success", "data": {"orderStatus": "TRADED", "averageTradedPrice": 138.0, "filledQty": 130}},
    ]
    dfeed = DhanFeed(client_id="111", access_token="tok", scrip_rows=_sample_scrip_rows())
    b_depth = LiveDhanExecutionBroker(
        ledger=AIPaperLedger(tmp_path / "bw1.db"),
        feed=_DepthFeed(has_depth=True),  # type: ignore[arg-type]
        dhan_feed=dfeed,
        dhan_client=dhan,
        poll_attempts=2,
        poll_interval_seconds=0.0,
    )
    b_depth.execute_entry(
        symbol="NIFTY", direction="CE", contract="NIFTY26DEC25450CE", lots=2, lot_size=65,
        exec_px=138.0, sl=110.0, target=180.0, thesis="depth walk live",
        clock=_test_clock(), max_risk=3640.0, ticket=17940.0,
    )
    assert dhan.place_order.call_args_list[0].kwargs["price"] == 139.1  # worst 139.0 + 0.10, << 140.75 (2%)

    b_nodepth = LiveDhanExecutionBroker(
        ledger=AIPaperLedger(tmp_path / "bw2.db"),
        feed=_DepthFeed(has_depth=False),  # type: ignore[arg-type]
        dhan_feed=dfeed,
        dhan_client=dhan,
        poll_attempts=2,
        poll_interval_seconds=0.0,
    )
    b_nodepth.execute_entry(
        symbol="NIFTY", direction="CE", contract="NIFTY26DEC25450CE", lots=2, lot_size=65,
        exec_px=138.0, sl=110.0, target=180.0, thesis="no depth fallback",
        clock=_test_clock(), max_risk=3640.0, ticket=17940.0,
    )
    assert dhan.place_order.call_args_list[2].kwargs["price"] == 140.75  # 138.0 * 1.02 rounded


def test_dhan_sll_lpp_clamp_retry_and_partial_entry_qty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import execution.cockpit.trader_cockpit as tc

    alerts_p = tmp_path / "alerts.jsonl"
    monkeypatch.setattr(tc, "ALERTS_LOG_PATH", alerts_p)

    dhan = _make_mock_dhan()
    # Entry fills PART_TRADED (65 of 130); SL-L #1 rejects 17070, retry #2 succeeds with tighter LPP clamp
    dhan.place_order.side_effect = [
        {"status": "success", "data": {"orderId": "ORD-P"}},
        {"status": "failure", "data": {"errorMessage": "Error 17070 LPP band exceeded"}},
        {"status": "success", "data": {"orderId": "SL-RETRY"}},
    ]
    dhan.get_order_by_id.return_value = {
        "status": "success",
        "data": {"orderStatus": "PART_TRADED", "averageTradedPrice": 140.0, "filledQty": 65},
    }
    dfeed = DhanFeed(client_id="111", access_token="tok", scrip_rows=_sample_scrip_rows())
    broker = LiveDhanExecutionBroker(
        ledger=AIPaperLedger(tmp_path / "part.db"),
        dhan_feed=dfeed,
        dhan_client=dhan,
        poll_attempts=2,
        poll_interval_seconds=0.0,
    )
    ent = broker.execute_entry(
        symbol="NIFTY", direction="CE", contract="NIFTY26DEC25450CE", lots=2, lot_size=65,
        exec_px=140.0, sl=120.0, target=180.0, thesis="partial entry + SL-L retry",
        clock=_test_clock(), max_risk=2600.0, ticket=18200.0,
    )
    assert ent["status"] == "OPENED_TRADE"
    assert ent["quantity"] == 65
    assert ent["exchange_sl_order_id"] == "SL-RETRY"
    dhan.cancel_order.assert_called_once_with("ORD-P")
    # Both SL-L calls sized to actual filledQty=65 (not 130) and clamped inside LPP around trigger=120.0
    sl1 = dhan.place_order.call_args_list[1].kwargs
    sl2 = dhan.place_order.call_args_list[2].kwargs
    assert sl1["quantity"] == 65 and sl2["quantity"] == 65
    assert sl1["price"] >= broker.compliance.nse_lpp_band(120.0)[0]
    assert sl2["price"] == 114.0  # 120 * 0.95

    # When both SL-L attempts fail, LIVE_SL_L_UNPROTECTED alert must be written
    dhan.place_order.side_effect = [
        {"status": "failure", "data": {"errorMessage": "Error 17070 LPP"}},
        {"status": "failure", "data": {"errorMessage": "Error 17070 LPP"}},
    ]
    assert broker._place_catastrophe_sl_l(dhan, "NIFTY26DEC25450CE", 65, 120.0) is None
    assert "LIVE_SL_L_UNPROTECTED" in alerts_p.read_text(encoding="utf-8")


def test_dhan_symbol_formatting_honors_expiry_flag_across_month_boundaries(tmp_path: Path) -> None:
    from execution.trade.dhan_execution import _format_meta_as_kite_symbol

    rows = [
        {
            "EXCH_ID": "NSE",
            "SEGMENT": "D",
            "SECURITY_ID": "70001",
            "INSTRUMENT": "OPTIDX",
            "UNDERLYING_SYMBOL": "NIFTY",
            "SYMBOL_NAME": "NIFTY-Feb2026-25500-CE",
            "SM_EXPIRY_DATE": "2026-02-24",
            "STRIKE_PRICE": "25500.00000",
            "OPTION_TYPE": "CE",
            "LOT_SIZE": "65",
            "EXPIRY_FLAG": "M",
        },
        {
            "EXCH_ID": "NSE",
            "SEGMENT": "D",
            "SECURITY_ID": "70002",
            "INSTRUMENT": "OPTIDX",
            "UNDERLYING_SYMBOL": "BANKNIFTY",
            "SYMBOL_NAME": "BANKNIFTY-Feb2026-52000-CE",
            "SM_EXPIRY_DATE": "2026-02-24",
            "STRIKE_PRICE": "52000.00000",
            "OPTION_TYPE": "CE",
            "LOT_SIZE": "30",
            "EXPIRY_FLAG": "M",
        },
        {
            "EXCH_ID": "NSE",
            "SEGMENT": "D",
            "SECURITY_ID": "70003",
            "INSTRUMENT": "OPTIDX",
            "UNDERLYING_SYMBOL": "NIFTY",
            "SYMBOL_NAME": "NIFTY-Apr2026-25500-CE",
            "SM_EXPIRY_DATE": "2026-04-28",
            "STRIKE_PRICE": "25500.00000",
            "OPTION_TYPE": "CE",
            "LOT_SIZE": "65",
            "EXPIRY_FLAG": "W",
        },
    ]
    dfeed = DhanFeed(client_id="111", access_token="tok", scrip_rows=rows)
    assert _format_meta_as_kite_symbol(dfeed.resolve_secid_meta("70001") or {}) == "NIFTY26FEB25500CE"
    assert _format_meta_as_kite_symbol(dfeed.resolve_secid_meta("70002") or {}) == "BANKNIFTY26FEB52000CE"
    assert _format_meta_as_kite_symbol(dfeed.resolve_secid_meta("70003") or {}) == "NIFTY2642825500CE"
    # Legacy metadata stub without expiry_flag still treats BANKNIFTY as monthly-only
    assert (
        _format_meta_as_kite_symbol(
            {"underlying": "BANKNIFTY", "expiry": "2026-02-24", "strike": 52000, "option_type": "CE"}
        )
        == "BANKNIFTY26FEB52000CE"
    )


def test_dhan_and_kite_clamp_exit_qty_sums_multiple_product_rows(tmp_path: Path) -> None:
    dhan = _make_mock_dhan()
    dhan.get_positions.return_value = {
        "status": "success",
        "data": [
            {"securityId": "51234", "productType": "INTRADAY", "netQty": 0},
            {"securityId": "51234", "productType": "MARGIN", "netQty": 65},
            {"securityId": "59999", "productType": "INTRADAY", "netQty": 0},
            {"securityId": "59999", "productType": "MARGIN", "netQty": -65},
        ],
    }
    dfeed = DhanFeed(client_id="111", access_token="tok", scrip_rows=_sample_scrip_rows())
    broker = LiveDhanExecutionBroker(
        ledger=AIPaperLedger(tmp_path / "clamp.db"),
        dhan_feed=dfeed,
        dhan_client=dhan,
        poll_attempts=1,
        poll_interval_seconds=0.0,
    )
    assert broker._clamp_dhan_exit_qty(dhan, "51234", 130, expected_side="LONG") == 65
    assert broker._clamp_dhan_exit_qty(dhan, "59999", 130, expected_side="SHORT") == 65

    kite = MagicMock()
    kite.positions.return_value = {
        "net": [
            {"tradingsymbol": "NIFTY26DEC25450CE", "product": "MIS", "quantity": 0},
            {"tradingsymbol": "NIFTY26DEC25450CE", "product": "NRML", "quantity": 65},
        ]
    }
    assert LiveKiteExecutionBroker._clamp_live_exit_qty(kite, "NIFTY26DEC25450CE", 130, expected_side="LONG") == 65


def test_dhan_partial_exit_sell_failure_restores_resting_sll_qty(tmp_path: Path) -> None:
    dhan = _make_mock_dhan()
    dhan.place_order.side_effect = [
        {"status": "success", "data": {"orderId": "ORD-1"}},
        {"status": "success", "data": {"orderId": "SL-1"}},
        RuntimeError("network drop on partial sell"),
    ]
    dhan.get_order_by_id.side_effect = [
        {"status": "success", "data": {"orderStatus": "TRADED", "averageTradedPrice": 140.0, "filledQty": 130}},
        {"status": "success", "data": {"orderStatus": "PENDING"}},
        {"status": "success", "data": {"orderStatus": "PENDING"}},
    ]
    dhan.modify_order.return_value = {"status": "success", "data": {"orderId": "SL-1"}}
    dhan.get_positions.return_value = {
        "status": "success",
        "data": [{"securityId": "51234", "productType": "MARGIN", "netQty": 130}],
    }
    dfeed = DhanFeed(client_id="111", access_token="tok", scrip_rows=_sample_scrip_rows())
    ledger = AIPaperLedger(tmp_path / "partial_rollback.db")
    broker = LiveDhanExecutionBroker(
        ledger=ledger,
        dhan_feed=dfeed,
        dhan_client=dhan,
        poll_attempts=2,
        poll_interval_seconds=0.0,
    )
    ent = broker.execute_entry(
        symbol="NIFTY", direction="CE", contract="NIFTY26DEC25450CE", lots=2, lot_size=65,
        exec_px=140.0, sl=120.0, target=190.0, thesis="partial rollback test",
        clock=_test_clock(), max_risk=2600.0, ticket=18200.0,
    )
    trade = next(t for t in ledger.get_open_trades() if t["trade_id"] == ent["trade_id"])

    oid, _, _, err = broker._exit_live_position(dhan, trade, exit_qty=65, net_mark=170.0, short_mark=None, is_partial=True)
    assert oid is None and err is not None and "network drop on partial sell" in err
    # SL-L was shrunk to 65 before the partial SELL attempt, then restored back to 130 on failure.
    mod_qtys = [c.kwargs["quantity"] for c in dhan.modify_order.call_args_list]
    assert mod_qtys == [65, 130]


def test_guardian_monitors_resting_dhan_sll_rearm_and_already_traded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import json
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import execution.trade.guardian as guardian
    import execution.cockpit.trader_cockpit as trader_cockpit
    from tests.test_ai_trader_system import _make_test_cockpit, _patch_runtime_paths

    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 12, 24, 10, 30, tzinfo=ZoneInfo("Asia/Kolkata"))
    pol_dhan = dataclasses.replace(get_trading_policy(), target_venue="LIVE", live_broker="dhan")
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt, policy=pol_dhan)

    dhan = _make_mock_dhan()
    dfeed = DhanFeed(client_id="111", access_token="tok", scrip_rows=_sample_scrip_rows())
    broker_dhan = LiveDhanExecutionBroker(
        ledger=cockpit.ledger, dhan_feed=dfeed, dhan_client=dhan, policy=pol_dhan, poll_attempts=2, poll_interval_seconds=0.0
    )
    assert broker_dhan.supports_exchange_sl_l is True
    assert LiveKiteExecutionBroker.supports_exchange_sl_l is False
    cockpit.broker = broker_dhan

    cockpit.feed.spot_ltps["NIFTY"] = 25450.0
    cockpit.feed.contract_quotes["NIFTY26DEC25450CE"] = {"bid": 139.0, "ask": 140.0, "ltp": 139.5, "mark": 139.5}

    # 1. Open trade #1 with resting SL-1
    dhan.place_order.side_effect = [
        {"status": "success", "data": {"orderId": "ORD-1"}},
        {"status": "success", "data": {"orderId": "SL-1"}},
    ]
    dhan.get_order_by_id.side_effect = [
        {"status": "success", "data": {"orderStatus": "TRADED", "averageTradedPrice": 140.0, "filledQty": 65}},
        {"status": "success", "data": {"orderStatus": "PENDING"}},
    ]
    ent1 = broker_dhan.execute_entry(
        symbol="NIFTY", direction="CE", contract="NIFTY26DEC25450CE", lots=1, lot_size=65,
        exec_px=140.0, sl=115.0, target=190.0, thesis="sll monitor test 1",
        clock=_test_clock(), max_risk=1625.0, ticket=9100.0,
    )
    tid1 = ent1["trade_id"]

    # Cycle A: SL-1 became REJECTED (post-gap LPP); Guardian re-arms SL-2 & emits LIVE_SL_L_REARMED.
    dhan.get_order_by_id.side_effect = [
        {"status": "success", "data": {"orderStatus": "REJECTED"}},
        {"status": "success", "data": {"orderStatus": "PENDING"}},
    ]
    dhan.place_order.side_effect = [{"status": "success", "data": {"orderId": "SL-2"}}]
    guardian.run_guardian_cycle(cockpit, now_ist=market_dt, trigger_path=tmp_path / "t.json", exit_path=tmp_path / "e.json")
    t1_after_rearm = next(t for t in cockpit.ledger.get_open_trades() if t["trade_id"] == tid1)
    assert t1_after_rearm["exchange_sl_order_id"] == "SL-2"

    # Cycle B: SL-2 died & re-arm fails -> exchange_sl_order_id cleared & LIVE_SL_L_UNPROTECTED logged.
    dhan.get_order_by_id.side_effect = [{"status": "success", "data": {"orderStatus": "CANCELLED"}}]
    dhan.place_order.side_effect = RuntimeError("LPP_BAND_REJECT")
    guardian.run_guardian_cycle(cockpit, now_ist=market_dt, trigger_path=tmp_path / "t.json", exit_path=tmp_path / "e.json")
    t1_after_fail = next(t for t in cockpit.ledger.get_open_trades() if t["trade_id"] == tid1)
    assert t1_after_fail.get("exchange_sl_order_id") is None

    # Close trade #1 cleanly via ledger, then verify exchange TRADED SL-10 closes trade #2 with ZERO double-SELL.
    cockpit.ledger.close_trade(tid1, exit_price=140.0, exit_reason="MANUAL_CLOSE")
    dhan.place_order.reset_mock()
    dhan.place_order.side_effect = [
        {"status": "success", "data": {"orderId": "ORD-2"}},
        {"status": "success", "data": {"orderId": "SL-10"}},
    ]
    dhan.get_order_by_id.side_effect = [
        {"status": "success", "data": {"orderStatus": "TRADED", "averageTradedPrice": 140.0, "filledQty": 65}},
        {"status": "success", "data": {"orderStatus": "PENDING"}},
    ]
    ent2 = broker_dhan.execute_entry(
        symbol="NIFTY", direction="CE", contract="NIFTY26DEC25450CE", lots=1, lot_size=65,
        exec_px=140.0, sl=115.0, target=190.0, thesis="sll traded test 2",
        clock=_test_clock(), max_risk=1625.0, ticket=9100.0,
    )
    tid2 = ent2["trade_id"]

    dhan.place_order.reset_mock()
    dhan.get_order_by_id.side_effect = [
        {"status": "success", "data": {"orderStatus": "TRADED", "averageTradedPrice": 114.5, "filledQty": 65}},
        {"status": "success", "data": {"orderStatus": "TRADED", "averageTradedPrice": 114.5, "filledQty": 65}},
    ]
    cyc_tr = guardian.run_guardian_cycle(
        cockpit, now_ist=market_dt, trigger_path=tmp_path / "t.json", exit_path=tmp_path / "e.json"
    )
    assert any(e["rule"] == "EXCHANGE_SL_ALREADY_TRADED" and e["trade_id"] == tid2 for e in cyc_tr["exits"])
    assert cockpit.ledger.get_open_trades() == []
    dhan.place_order.assert_not_called()

    # Kite single-leg LIVE entry emits LIVE_SL_L_UNPROTECTED alert & returns sl_protection_mode=POLL_ONLY_KITE.
    kite = MagicMock()
    pol_kite = dataclasses.replace(get_trading_policy(), target_venue="LIVE", live_broker="kite")
    broker_kite = LiveKiteExecutionBroker(
        ledger=cockpit.ledger,
        policy=pol_kite,
    )
    monkeypatch.setattr(broker_kite, "_get_kite", lambda: kite)
    monkeypatch.setattr(broker_kite, "_place_protected_order", lambda *_a, **_k: ("KITE-1", 140.0))
    res_k = broker_kite.execute_entry(
        symbol="NIFTY", direction="CE", contract="NIFTY26DEC25450CE", lots=1, lot_size=65,
        exec_px=140.0, sl=115.0, target=190.0, thesis="kite poll-only check",
        clock=_test_clock(), max_risk=1625.0, ticket=9100.0,
    )
    assert res_k["sl_protection_mode"] == "POLL_ONLY_KITE"

    alerts = [json.loads(ln) for ln in trader_cockpit.ALERTS_LOG_PATH.read_text().splitlines() if ln.strip()]
    codes = [a["code"] for a in alerts]
    assert "LIVE_SL_L_REARMED" in codes
    assert codes.count("LIVE_SL_L_UNPROTECTED") >= 2


def test_dhan_part_traded_lifecycle_poll_cancel_and_partial_book_already_traded(tmp_path: Path) -> None:
    dhan = _make_mock_dhan()
    dfeed = DhanFeed(client_id="111", access_token="tok", scrip_rows=_sample_scrip_rows())
    ledger = AIPaperLedger(tmp_path / "pt_life.db")
    broker = LiveDhanExecutionBroker(
        ledger=ledger, dhan_feed=dfeed, dhan_client=dhan, poll_attempts=3, poll_interval_seconds=0.0
    )

    # 1. Poll 1 PART_TRADED (65) -> Poll 2 TRADED (130): completes full 130 without premature cancel
    dhan.place_order.side_effect = [
        {"status": "success", "data": {"orderId": "ORD-UP"}},
        {"status": "success", "data": {"orderId": "SL-UP"}},
    ]
    dhan.get_order_by_id.side_effect = [
        {"status": "success", "data": {"orderStatus": "PART_TRADED", "averageTradedPrice": 140.0, "filledQty": 65}},
        {"status": "success", "data": {"orderStatus": "TRADED", "averageTradedPrice": 140.5, "filledQty": 130}},
    ]
    ent = broker.execute_entry(
        symbol="NIFTY", direction="CE", contract="NIFTY26DEC25450CE", lots=2, lot_size=65,
        exec_px=140.0, sl=120.0, target=190.0, thesis="part traded completes to full",
        clock=_test_clock(), max_risk=2600.0, ticket=18200.0,
    )
    assert ent["status"] == "OPENED_TRADE"
    assert ent["quantity"] == 130
    dhan.cancel_order.assert_not_called()

    # 2. Resting SL-L is PART_TRADED (65/130 open); full EXIT cancels remainder & sells only remaining netQty=65
    t1 = ledger.get_open_trades()[0]
    dhan.place_order.reset_mock()
    dhan.cancel_order.reset_mock()
    dhan.get_positions.return_value = {
        "status": "success",
        "data": [{"securityId": "51234", "netQty": 65, "productType": "MARGIN"}],
    }
    dhan.get_order_by_id.side_effect = [
        {"status": "success", "data": {"orderStatus": "PART_TRADED", "averageTradedPrice": 120.0, "filledQty": 65}},
        {"status": "success", "data": {"orderStatus": "CANCELLED", "averageTradedPrice": 120.0, "filledQty": 65}},
        {"status": "success", "data": {"orderStatus": "TRADED", "averageTradedPrice": 119.0, "filledQty": 65}},
    ]
    dhan.place_order.side_effect = [{"status": "success", "data": {"orderId": "EX-REM"}}]
    ex = broker.execute_exit(trade=t1, mark=119.0, action="EXIT", reason="STOP_LOSS_OPT", regime="NORMAL_DAY")
    assert ex["status"] == "CLOSED"
    dhan.cancel_order.assert_called_once_with("SL-UP")
    assert dhan.place_order.call_args_list[0].kwargs["quantity"] == 65
    assert ledger.get_open_trades() == []

    # 3. PARTIAL_BOOK closes trade cleanly if resting SL-L already TRADED before modify
    dhan.place_order.reset_mock()
    dhan.place_order.side_effect = [
        {"status": "success", "data": {"orderId": "ORD-PB"}},
        {"status": "success", "data": {"orderId": "SL-PB"}},
    ]
    dhan.get_order_by_id.side_effect = [
        {"status": "success", "data": {"orderStatus": "TRADED", "averageTradedPrice": 150.0, "filledQty": 130}},
    ]
    ent2 = broker.execute_entry(
        symbol="NIFTY", direction="CE", contract="NIFTY26DEC25450CE", lots=2, lot_size=65,
        exec_px=150.0, sl=125.0, target=200.0, thesis="partial book sl race test",
        clock=_test_clock(), max_risk=3250.0, ticket=19500.0,
    )
    t2 = ledger.get_open_trades()[0]
    assert ent2["trade_id"] == t2["trade_id"]
    dhan.get_positions.return_value = {
        "status": "success",
        "data": [{"securityId": "51234", "netQty": 130, "productType": "MARGIN"}],
    }
    dhan.get_order_by_id.side_effect = [
        {"status": "success", "data": {"orderStatus": "TRADED", "averageTradedPrice": 124.5, "filledQty": 130}},
    ]
    pb = broker.execute_exit(trade=t2, mark=165.0, action="PARTIAL_BOOK", reason="BOOK_HALF", regime="NORMAL_DAY", exit_lots=1)
    assert pb["status"] == "CLOSED"
    assert pb["reason"] == "EXCHANGE_SL_ALREADY_TRADED"
    assert float(pb["exit_price"]) == 124.5
    assert ledger.get_open_trades() == []


def test_dhan_sll_30s_lpp_clamp_and_25mod_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import execution.cockpit.trader_cockpit as trader_cockpit
    from execution.trade.broker_execution import ComplianceGuard

    monkeypatch.setattr(trader_cockpit, "ALERTS_LOG_PATH", tmp_path / "alerts.jsonl")

    # 1. Exchange-exact NSE option LPP bounds: ±₹20 for <=₹50, ±40% for >₹50
    assert ComplianceGuard.nse_option_lpp_band(40.0) == (20.0, 60.0)
    assert ComplianceGuard.nse_option_lpp_band(100.0) == (60.0, 140.0)

    dhan = _make_mock_dhan()
    dhan.place_order.side_effect = [
        {"status": "success", "data": {"orderId": "ORD-LPP"}},
        {"status": "success", "data": {"orderId": "SL-LPP-1"}},
        {"status": "success", "data": {"orderId": "SL-ROT-2"}},
        {"status": "success", "data": {"orderId": "SL-ROT-3"}},
    ]
    dhan.get_order_by_id.side_effect = [
        {"status": "success", "data": {"orderStatus": "TRADED", "averageTradedPrice": 100.0, "filledQty": 65}},
        # Rotation at mod_count=20: _modify queries, _cancel_sl_before_exit queries pre-cancel + post-cancel
        {"status": "success", "data": {"orderStatus": "PENDING", "filledQty": 0}},
        {"status": "success", "data": {"orderStatus": "PENDING", "filledQty": 0}},
        {"status": "success", "data": {"orderStatus": "CANCELLED", "filledQty": 0}},
        # Subsequent mod-limit error rotation on SL-ROT-2
        {"status": "success", "data": {"orderStatus": "PENDING", "filledQty": 0}},
        {"status": "success", "data": {"orderStatus": "PENDING", "filledQty": 0}},
        {"status": "success", "data": {"orderStatus": "CANCELLED", "filledQty": 0}},
    ]
    dhan.modify_order.return_value = {
        "status": "failure",
        "data": {"errorCode": "DH-906", "errorMessage": "Max modification count limit 25 exceeded"},
    }

    ledger = AIPaperLedger(tmp_path / "lpp_rot.db")
    dfeed = DhanFeed(client_id="111", access_token="tok", scrip_rows=_sample_scrip_rows())
    broker = LiveDhanExecutionBroker(
        ledger=ledger, dhan_feed=dfeed, dhan_client=dhan, poll_attempts=3, poll_interval_seconds=0.0
    )

    # Without Ref_30s clamping, sl=65.0 * 0.90 = 58.50 would breach Ref_30s=100 LPP_low (60.00) post-trigger!
    ent = broker.execute_entry(
        symbol="NIFTY",
        direction="CE",
        contract="NIFTY26DEC25450CE",
        lots=1,
        lot_size=65,
        exec_px=100.0,
        sl=65.0,
        target=150.0,
        thesis="30s LPP clamp & 25-mod rotation test",
        clock=_test_clock(),
        max_risk=2275.0,
        ticket=6500.0,
    )
    assert ent["status"] == "OPENED_TRADE"
    sl_place_kw = dhan.place_order.call_args_list[1].kwargs
    assert sl_place_kw["trigger_price"] == 65.0
    assert sl_place_kw["price"] == 60.25  # Safely clamped >= LPP_low (60.00) + 0.25

    # 2. Simulate 20 prior modifications on SL-LPP-1 -> next TRAIL_SL cleanly rotates orderId without calling modify_order
    broker._sl_mod_counts["SL-LPP-1"] = 20
    t = ledger.get_open_trades()[0]
    tr1 = broker.execute_exit(
        trade=t, mark=125.0, action="TRAIL_SL", reason="FORCE: lock +25%", regime="NORMAL_DAY", new_sl=105.0
    )
    assert tr1["status"] == "SL_UPDATED"
    assert tr1["exchange_sl_status"] == "ROTATED"
    assert tr1["exchange_sl_order_id"] == "SL-ROT-2"
    assert dhan.modify_order.call_count == 0
    dhan.cancel_order.assert_called_once_with("SL-LPP-1")
    assert ledger.get_open_trades()[0]["exchange_sl_order_id"] == "SL-ROT-2"

    # 3. If exchange still rejects modify_order with 25-mod limit error, rotate gracefully to SL-ROT-3
    t2 = ledger.get_open_trades()[0]
    tr2 = broker.execute_exit(
        trade=t2, mark=140.0, action="TRAIL_SL", reason="FORCE: lock +40%", regime="NORMAL_DAY", new_sl=118.0
    )
    assert tr2["status"] == "SL_UPDATED"
    assert tr2["exchange_sl_status"] == "ROTATED"
    assert tr2["exchange_sl_order_id"] == "SL-ROT-3"
    assert dhan.modify_order.call_count == 1
    assert ledger.get_open_trades()[0]["exchange_sl_order_id"] == "SL-ROT-3"


def test_dhan_rotate_aborts_when_cancel_remains_pending(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import execution.cockpit.trader_cockpit as trader_cockpit

    alerts_p = tmp_path / "alerts.jsonl"
    monkeypatch.setattr(trader_cockpit, "ALERTS_LOG_PATH", alerts_p)

    dhan = _make_mock_dhan()
    dhan.place_order.side_effect = [
        {"status": "success", "data": {"orderId": "ORD-ACT"}},
        {"status": "success", "data": {"orderId": "SL-ACT-1"}},
    ]
    dhan.get_order_by_id.side_effect = [
        {"status": "success", "data": {"orderStatus": "TRADED", "averageTradedPrice": 100.0, "filledQty": 65}},
        {"status": "success", "data": {"orderStatus": "PENDING"}},
        {"status": "success", "data": {"orderStatus": "PENDING"}},
        {"status": "success", "data": {"orderStatus": "PENDING"}},
        {"status": "success", "data": {"orderStatus": "PENDING"}},
    ]

    ledger = AIPaperLedger(tmp_path / "abort_rot.db")
    dfeed = DhanFeed(client_id="111", access_token="tok", scrip_rows=_sample_scrip_rows())
    broker = LiveDhanExecutionBroker(
        ledger=ledger, dhan_feed=dfeed, dhan_client=dhan, poll_attempts=3, poll_interval_seconds=0.0
    )
    ent = broker.execute_entry(
        symbol="NIFTY",
        direction="CE",
        contract="NIFTY26DEC25450CE",
        lots=1,
        lot_size=65,
        exec_px=100.0,
        sl=85.0,
        target=140.0,
        thesis="Abort rotation if cancel still active",
        clock=_test_clock(),
        max_risk=975.0,
        ticket=6500.0,
    )
    assert ent["status"] == "OPENED_TRADE"

    broker._sl_mod_counts["SL-ACT-1"] = 20
    t = ledger.get_open_trades()[0]
    tr = broker.execute_exit(
        trade=t, mark=115.0, action="TRAIL_SL", reason="FORCE: trail", regime="NORMAL_DAY", new_sl=95.0
    )
    assert tr["exchange_sl_status"] == "FAILED"
    assert dhan.place_order.call_count == 2  # Never place a 2nd active SELL SL-L
    assert ledger.get_open_trades()[0]["exchange_sl_order_id"] == "SL-ACT-1"
    assert "SL-ACT-1" in broker._sl_mod_counts
    assert "SL_L_ROTATE_CANCEL_PENDING" in alerts_p.read_text(encoding="utf-8")


def test_dhan_monitor_resting_sl_l_post_restart_lpp_sync(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import execution.cockpit.trader_cockpit as trader_cockpit

    alerts_p = tmp_path / "alerts.jsonl"
    monkeypatch.setattr(trader_cockpit, "ALERTS_LOG_PATH", alerts_p)

    dhan1 = _make_mock_dhan()
    dhan1.place_order.side_effect = [
        {"status": "success", "data": {"orderId": "ORD-RST"}},
        {"status": "success", "data": {"orderId": "SL-RST-1"}},
    ]
    dhan1.get_order_by_id.return_value = {
        "status": "success",
        "data": {"orderStatus": "TRADED", "averageTradedPrice": 100.0, "filledQty": 65},
    }

    ledger = AIPaperLedger(tmp_path / "restart_lpp.db")
    dfeed = DhanFeed(client_id="111", access_token="tok", scrip_rows=_sample_scrip_rows())
    broker1 = LiveDhanExecutionBroker(
        ledger=ledger, dhan_feed=dfeed, dhan_client=dhan1, poll_attempts=3, poll_interval_seconds=0.0
    )
    ent = broker1.execute_entry(
        symbol="NIFTY",
        direction="CE",
        contract="NIFTY26DEC25450CE",
        lots=1,
        lot_size=65,
        exec_px=100.0,
        sl=65.0,
        target=150.0,
        thesis="Post-restart LPP sync seed test",
        clock=_test_clock(),
        max_risk=2275.0,
        ticket=6500.0,
    )
    assert ent["status"] == "OPENED_TRADE"

    # Fresh broker instance simulates Guardian restart with empty in-RAM _sl_order_meta/_sl_mod_counts
    dhan2 = _make_mock_dhan()
    dhan2.get_order_by_id.return_value = {
        "status": "success",
        "data": {"orderStatus": "PENDING", "triggerPrice": 65.0, "price": 55.0},
    }
    dhan2.modify_order.return_value = {"status": "success", "data": {"orderId": "SL-RST-1"}}
    broker2 = LiveDhanExecutionBroker(
        ledger=ledger, dhan_feed=dfeed, dhan_client=dhan2, poll_attempts=3, poll_interval_seconds=0.0
    )
    t = ledger.get_open_trades()[0]
    res = broker2.monitor_resting_sl_l(t, current_mark=100.0, regime="NORMAL_DAY")
    assert isinstance(res, dict) and res["status"] == "SL_L_LPP_SYNCED"
    dhan2.modify_order.assert_called_once()
    assert dhan2.modify_order.call_args.kwargs["price"] == 60.25
    assert "LPP_SYNC" in alerts_p.read_text(encoding="utf-8")


def test_dhan_monitor_resting_sl_l_skips_rearm_when_closed_or_zero_netqty(tmp_path: Path) -> None:
    dhan = _make_mock_dhan()
    dhan.place_order.side_effect = [
        {"status": "success", "data": {"orderId": "ORD-RACE"}},
        {"status": "success", "data": {"orderId": "SL-RACE-1"}},
    ]
    dhan.get_order_by_id.side_effect = [
        {"status": "success", "data": {"orderStatus": "TRADED", "averageTradedPrice": 100.0, "filledQty": 65}},
        {"status": "success", "data": {"orderStatus": "CANCELLED"}},
        {"status": "success", "data": {"orderStatus": "CANCELLED"}},
    ]

    ledger = AIPaperLedger(tmp_path / "race_rearm.db")
    dfeed = DhanFeed(client_id="111", access_token="tok", scrip_rows=_sample_scrip_rows())
    broker = LiveDhanExecutionBroker(
        ledger=ledger, dhan_feed=dfeed, dhan_client=dhan, poll_attempts=3, poll_interval_seconds=0.0
    )
    broker.execute_entry(
        symbol="NIFTY",
        direction="CE",
        contract="NIFTY26DEC25450CE",
        lots=1,
        lot_size=65,
        exec_px=100.0,
        sl=80.0,
        target=140.0,
        thesis="Concurrent exit vs Guardian SL-L rearm guard",
        clock=_test_clock(),
        max_risk=1300.0,
        ticket=6500.0,
    )
    stale_trade_snapshot = dict(ledger.get_open_trades()[0])

    # Case 1: Dhan position netQty is already 0 (concurrent exit in flight) -> must NOT place orphan SELL SL-L
    dhan.get_positions.return_value = {"status": "success", "data": []}
    assert broker.monitor_resting_sl_l(stale_trade_snapshot, current_mark=115.0, regime="NORMAL_DAY") is None
    assert dhan.place_order.call_count == 2

    # Case 2: Ledger already closed by UI/MCP while Guardian holds stale snapshot -> must NOT place orphan SELL SL-L
    ledger.close_trade(int(stale_trade_snapshot["trade_id"]), 115.0, "OWNER_UI_BOOK_PROFIT")
    dhan.get_positions.return_value = {
        "status": "success",
        "data": [{"securityId": "51234", "netQty": 65, "productType": "MARGIN"}],
    }
    assert broker.monitor_resting_sl_l(stale_trade_snapshot, current_mark=115.0, regime="NORMAL_DAY") is None
    assert dhan.place_order.call_count == 2


def test_partial_exit_fill_keeps_remainder_open_and_rearms_sll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import execution.cockpit.trader_cockpit as trader_cockpit

    monkeypatch.setattr(trader_cockpit, "ALERTS_LOG_PATH", tmp_path / "alerts.jsonl")
    dhan = _make_mock_dhan()
    dhan.place_order.side_effect = [
        {"status": "success", "data": {"orderId": "BUY-2LOT"}},
        {"status": "success", "data": {"orderId": "SL-2LOT"}},
        {"status": "success", "data": {"orderId": "EX-PART-1"}},
        {"status": "success", "data": {"orderId": "SL-REM-1"}},
    ]
    dhan.get_order_by_id.side_effect = [
        # Entry poll -> 130 filled @ 100
        {"status": "success", "data": {"orderStatus": "TRADED", "averageTradedPrice": 100.0, "filledQty": 130}},
        # _cancel_sl_before_exit pre-check -> SL-2LOT PENDING
        {"status": "success", "data": {"orderStatus": "PENDING", "filledQty": 0}},
        # _cancel_sl_before_exit post-cancel -> CANCELLED
        {"status": "success", "data": {"orderStatus": "CANCELLED", "filledQty": 0}},
        # Exit order poll -> PENDING, then cancel_and_recheck -> CANCELLED with 65 filled @ 120
        {"status": "success", "data": {"orderStatus": "PENDING", "filledQty": 65}},
        {"status": "success", "data": {"orderStatus": "CANCELLED", "filledQty": 65, "averageTradedPrice": 120.0}},
    ]
    dhan.get_positions.side_effect = [
        # _clamp_dhan_exit_qty before placing exit (130 open)
        {"status": "success", "data": [{"securityId": "51234", "netQty": 130, "productType": "MARGIN"}]},
        # _clamp_dhan_exit_qty before re-arming SL-L on remaining 65
        {"status": "success", "data": [{"securityId": "51234", "netQty": 65, "productType": "MARGIN"}]},
    ]

    ledger = AIPaperLedger(tmp_path / "partial_exit.db")
    dfeed = DhanFeed(client_id="111", access_token="tok", scrip_rows=_sample_scrip_rows())
    broker = LiveDhanExecutionBroker(
        ledger=ledger, dhan_feed=dfeed, dhan_client=dhan, poll_attempts=1, poll_interval_seconds=0.0
    )

    ent = broker.execute_entry(
        symbol="NIFTY",
        direction="CE",
        contract="NIFTY26DEC25450CE",
        lots=2,
        lot_size=65,
        exec_px=100.0,
        sl=80.0,
        target=140.0,
        thesis="Partial exit fill should keep remaining 1 lot open with SL-L",
        clock=_test_clock(),
        max_risk=2600.0,
        ticket=13000.0,
    )
    assert ent["status"] == "OPENED_TRADE"
    trade = ledger.get_open_trades()[0]

    ex = broker.execute_exit(trade=trade, mark=120.0, action="EXIT", reason="BOOK_PROFIT_TEST", regime="NORMAL_DAY")
    assert ex["status"] == "PARTIAL_BOOKED"
    assert ex["reason"] == "PARTIAL_EXIT_FILL"
    open_after = ledger.get_open_trades()
    assert len(open_after) == 1
    assert open_after[0]["quantity"] == 65
    assert open_after[0]["lots"] == 1
    assert open_after[0]["exchange_sl_order_id"] == "SL-REM-1"
    sl_rem_kw = dhan.place_order.call_args_list[3].kwargs
    assert sl_rem_kw["order_type"] == "SL" and sl_rem_kw["quantity"] == 65


def test_empty_dhan_acks_never_fake_sll_success_and_missing_sll_auto_heals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import execution.cockpit.trader_cockpit as trader_cockpit

    alerts_p = tmp_path / "alerts.jsonl"
    monkeypatch.setattr(trader_cockpit, "ALERTS_LOG_PATH", alerts_p)
    dhan = _make_mock_dhan()
    dhan.place_order.side_effect = [
        {"status": "success", "data": {"orderId": "BUY-1"}},
        {},  # Initial SL-L returns empty gateway body {}
        {"status": "success", "data": {"orderId": "SL-HEAL-1"}},  # Auto-heal in monitor_resting_sl_l
    ]
    dhan.get_order_by_id.side_effect = [
        {"status": "success", "data": {"orderStatus": "TRADED", "averageTradedPrice": 100.0, "filledQty": 65}},
        {"status": "success", "data": {"orderStatus": "PENDING", "filledQty": 0}},
    ]
    dhan.get_order_by_correlationID.return_value = {}
    dhan.get_positions.return_value = {
        "status": "success",
        "data": [{"securityId": "51234", "netQty": 65, "productType": "MARGIN"}],
    }
    dhan.modify_order.return_value = {}

    ledger = AIPaperLedger(tmp_path / "empty_ack.db")
    dfeed = DhanFeed(client_id="111", access_token="tok", scrip_rows=_sample_scrip_rows())
    broker = LiveDhanExecutionBroker(
        ledger=ledger, dhan_feed=dfeed, dhan_client=dhan, poll_attempts=1, poll_interval_seconds=0.0
    )

    ent = broker.execute_entry(
        symbol="NIFTY",
        direction="CE",
        contract="NIFTY26DEC25450CE",
        lots=1,
        lot_size=65,
        exec_px=100.0,
        sl=80.0,
        target=140.0,
        thesis="Empty ack safety + missing SL-L heal test",
        clock=_test_clock(),
        max_risk=1300.0,
        ticket=6500.0,
    )
    assert ent["exchange_sl_order_id"] is None
    assert "LIVE_SL_L_UNPROTECTED" in alerts_p.read_text(encoding="utf-8")

    # monitor_resting_sl_l auto-heals missing SL-L when current_mark > 0
    healed = broker.monitor_resting_sl_l(ledger.get_open_trades()[0], current_mark=108.0, regime="NORMAL_DAY")
    assert healed is not None
    assert healed["status"] == "SL_L_REARMED"
    assert healed["new_order_id"] == "SL-HEAL-1"
    assert ledger.get_open_trades()[0]["exchange_sl_order_id"] == "SL-HEAL-1"

    # Empty {} from modify_order must NEVER succeed or increment _sl_mod_counts
    st_mod, _ = broker._modify_catastrophe_sl_l(
        dhan, "SL-HEAL-1", 65, 90.0, contract="NIFTY26DEC25450CE", ref_30s=108.0
    )
    assert st_mod == "FAILED"
    assert broker._sl_mod_counts.get("SL-HEAL-1", 0) == 0


def test_get_open_positions_filters_non_fno_and_cnc_mtf(tmp_path: Path) -> None:
    dhan = _make_mock_dhan()
    dhan.get_positions.return_value = {
        "status": "success",
        "data": [
            {"securityId": "1333", "tradingSymbol": "HDFCBANK", "netQty": 10, "productType": "CNC", "exchangeSegment": "NSE_EQ"},
            {"securityId": "2885", "tradingSymbol": "RELIANCE", "netQty": 5, "productType": "MTF", "exchangeSegment": "NSE_EQ"},
            {"securityId": "3045", "tradingSymbol": "SBIN", "netQty": 20, "productType": "INTRADAY", "exchangeSegment": "NSE_EQ"},
            {"securityId": "51234", "netQty": 65, "productType": "MARGIN", "exchangeSegment": "NSE_FNO"},
        ],
    }
    ledger = AIPaperLedger(tmp_path / "pos_filter.db")
    dfeed = DhanFeed(client_id="111", access_token="tok", scrip_rows=_sample_scrip_rows())
    broker = LiveDhanExecutionBroker(ledger=ledger, dhan_feed=dfeed, dhan_client=dhan)
    positions = broker.get_open_positions()
    assert len(positions) == 1
    assert positions[0]["security_id"] == "51234"
    assert positions[0]["quantity"] == 65


def test_execute_entry_post_fill_actual_risk_and_live_margin_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from tests.test_ai_trader_system import _authorize, _make_test_cockpit, _patch_runtime_paths

    # Part A: slipped fill updates max_risk_inr to actual (net_entry - sl) * actual_qty
    dhan = _make_mock_dhan()
    dhan.place_order.side_effect = [
        {"status": "success", "data": {"orderId": "BUY-SLIP"}},
        {"status": "success", "data": {"orderId": "SL-SLIP"}},
    ]
    dhan.get_order_by_id.return_value = {
        "status": "success",
        "data": {"orderStatus": "TRADED", "averageTradedPrice": 104.0, "filledQty": 65},
    }
    ledger = AIPaperLedger(tmp_path / "slip_risk.db")
    dfeed = DhanFeed(client_id="111", access_token="tok", scrip_rows=_sample_scrip_rows())
    broker = LiveDhanExecutionBroker(
        ledger=ledger, dhan_feed=dfeed, dhan_client=dhan, poll_attempts=1, poll_interval_seconds=0.0
    )
    ent = broker.execute_entry(
        symbol="NIFTY",
        direction="CE",
        contract="NIFTY26DEC25450CE",
        lots=1,
        lot_size=65,
        exec_px=100.0,
        sl=80.0,
        target=140.0,
        thesis="Slippage post-fill risk test",
        clock=_test_clock(),
        max_risk=1300.0,
        ticket=6500.0,
    )
    assert ent["max_risk_inr"] == 1560.0
    assert ent["quoted_max_risk_inr"] == 1300.0

    # Part B: TraderCockpit.authorize_entry rejects on INSUFFICIENT_LIVE_MARGIN before order placement
    _patch_runtime_paths(monkeypatch, tmp_path)
    ist = ZoneInfo("Asia/Kolkata")
    pol = dataclasses.replace(
        get_trading_policy(),
        target_venue="LIVE",
        live_broker="dhan",
        demat_budget_inr=100000.0,
        max_single_trade_risk_inr=5000.0,
        max_concurrent_positions=2,
    )
    cp = _make_test_cockpit(tmp_path, now_dt=datetime(2026, 12, 23, 10, 30, tzinfo=ist), policy=pol)
    dfeed_margin = DhanFeed(client_id="111", access_token="tok", scrip_rows=_sample_scrip_rows())
    monkeypatch.setattr(dfeed_margin, "fetch_fundlimit", lambda: {"available_balance": 1500.0})
    cp.dhan_feed = dfeed_margin
    dhan_calls = {"n": 0}
    cp.broker = broker
    orig_exec = broker.execute_entry

    def _spy_exec(*a: Any, **kw: Any) -> Dict[str, Any]:
        dhan_calls["n"] += 1
        return orig_exec(*a, **kw)

    monkeypatch.setattr(broker, "execute_entry", _spy_exec)
    auth = _authorize(
        cp,
        symbol="NIFTY",
        direction="CE",
        contract="NIFTY26DEC25450CE",
        lots=1,
        stop_loss_option=80.0,
        target_option=140.0,
        prefetched_quotes={
            "NIFTY26DEC25450CE": {
                "ltp": 100.0,
                "bid": 99.5,
                "ask": 100.5,
                "mark": 100.0,
                "oi": 500000,
                "volume": 1000000,
                "lot_size": 65,
            }
        },
        prefetched_spot_ltps={"NIFTY": 25500.0},
    )
    assert auth["status"] == "REJECTED"
    assert "INSUFFICIENT_LIVE_MARGIN" in str(auth.get("reason") or "")
    assert dhan_calls["n"] == 0


def test_wave2_dhan_one_lot_partial_cancels_sll_trigger_drift_and_tuple_depth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import execution.cockpit.trader_cockpit as trader_cockpit

    monkeypatch.setattr(trader_cockpit, "ALERTS_LOG_PATH", tmp_path / "alerts.jsonl")
    ledger = AIPaperLedger(db_path=tmp_path / "w2_dhan.db")
    dfeed = DhanFeed(client_id="111", access_token="tok", scrip_rows=_sample_scrip_rows())
    dhan = MagicMock()
    dhan.NSE_FNO = "NSE_FNO"
    dhan.BUY = "BUY"
    dhan.SELL = "SELL"
    dhan.LIMIT = "LIMIT"
    dhan.SL = "SL"
    dhan.MARGIN = "MARGIN"
    dhan.DAY = "DAY"
    dhan.get_positions.return_value = {
        "status": "success",
        "data": [{"securityId": "51234", "netQty": 65, "productType": "MARGIN"}],
    }
    dhan.place_order.side_effect = [
        {"status": "success", "data": {"orderId": "BUY-1"}},
        {"status": "success", "data": {"orderId": "SL-1"}},
        {"status": "success", "data": {"orderId": "EX-1"}},
    ]
    dhan.get_order_by_id.side_effect = [
        {"status": "success", "data": {"orderStatus": "TRADED", "averageTradedPrice": 100.0, "filledQty": 65}},
        {"status": "success", "data": {"orderStatus": "PENDING", "triggerPrice": 80.0, "price": 78.0, "filledQty": 0}},
        {"status": "success", "data": {"orderStatus": "PENDING", "triggerPrice": 80.0, "price": 78.0, "filledQty": 0}},
        {"status": "success", "data": {"orderStatus": "PENDING", "triggerPrice": 90.0, "price": 87.5, "filledQty": 0}},
        {"status": "success", "data": {"orderStatus": "CANCELLED"}},
        {"status": "success", "data": {"orderStatus": "TRADED", "averageTradedPrice": 120.0, "filledQty": 65}},
    ]
    dhan.cancel_order.return_value = {"status": "success", "data": {"orderStatus": "CANCELLED"}}
    dhan.modify_order.return_value = {"status": "success", "data": {"orderId": "SL-1"}}

    # 1. tuple depth walk
    from unittest.mock import patch
    class _DepthTupleFeed(DhanFeed):
        def fetch_contract_quotes(self, contracts: List[str]) -> Dict[str, Any]:
            return {c: {"bid": 99.0, "ask": 100.0, "depth": {"sell": [(100.0, 20), (101.0, 100)], "buy": [(99.0, 100)]}} for c in contracts}
    q_feed = _DepthTupleFeed(client_id="111", access_token="tok", scrip_rows=_sample_scrip_rows())
    broker = LiveDhanExecutionBroker(
        ledger=ledger, dhan_feed=dfeed, feed=q_feed, dhan_client=dhan, poll_attempts=1, poll_interval_seconds=0.0,
    )
    walk_lim = broker._book_walked_limit_px("NIFTY26DEC25450CE", "BUY", 65, 100.0, 0.05)
    assert walk_lim >= 101.0

    with patch.object(q_feed, "fetch_contract_quotes", return_value={}):
        ent = broker.execute_entry(
            symbol="NIFTY", direction="CE", contract="NIFTY26DEC25450CE", lots=1, lot_size=65,
            exec_px=100.0, sl=80.0, target=140.0, thesis="1 lot partial & drift sync test",
            clock={"now_ist": "2026-12-23T10:30:00+05:30", "expiry_regime": "NORMAL_DAY"},
            max_risk=1300.0, ticket=6500.0,
        )
    assert ent["status"] == "OPENED_TRADE"
    trade = ledger.get_open_trades()[0]

    # 2. monitor_resting_sl_l detects drifted triggerPrice (80.0 vs DB 90.0) even without LPP floor breach
    ledger.update_stop_loss(int(trade["trade_id"]), new_stop_loss=90.0)
    sync_res = broker.monitor_resting_sl_l(ledger.get_open_trades()[0], current_mark=115.0, regime="NORMAL_DAY")
    assert sync_res is not None and sync_res["status"] == "SL_L_LPP_SYNCED"
    dhan.modify_order.assert_called_once()

    # 3. PARTIAL_BOOK on 1-lot position routes through EXIT, cancels resting SL-L, and returns CLOSED
    pb_full = broker.execute_exit(
        trade=ledger.get_open_trades()[0], mark=120.0, action="PARTIAL_BOOK", reason="Book 1 lot", regime="NORMAL_DAY", exit_lots=1,
    )
    assert pb_full["status"] == "CLOSED"
    dhan.cancel_order.assert_called_once_with("SL-1")
    assert ledger.get_open_trades() == []


