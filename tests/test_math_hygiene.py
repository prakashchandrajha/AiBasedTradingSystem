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


def test_calculate_atr_and_vol_skips_overnight_gap() -> None:
    from execution.analytics.technical_lens import TechnicalLensEngine

    closes, highs, lows, ts = [], [], [], []
    px = 25000.0
    for i in range(45):
        day = "2026-12-23" if i < 35 else "2026-12-24"
        bar_idx = i if i < 35 else (i - 35)
        hh = 9 + (15 + bar_idx * 5) // 60
        mm = (15 + bar_idx * 5) % 60
        if i == 35:
            px *= 1.012  # +1.2% overnight gap inside both 14-bar ATR and 45-bar RV windows
        else:
            px *= 1.0005 if i % 2 == 0 else 0.9995
        closes.append(round(px, 2))
        highs.append(round(px + 8.0, 2))
        lows.append(round(px - 8.0, 2))
        ts.append(f"{day}T{hh:02d}:{mm:02d}:00+05:30")

    atr_no_ts, rv_no_ts = TechnicalLensEngine.calculate_atr_and_vol(closes, highs, lows)
    atr_ts, rv_ts = TechnicalLensEngine.calculate_atr_and_vol(closes, highs, lows, timestamps=ts)
    assert rv_no_ts > 0.20  # un-timestamped gap contaminates RV
    assert rv_ts < 0.14     # session boundary filtered out
    assert atr_ts < atr_no_ts
    assert atr_ts == pytest.approx(20.0, abs=1.5)


def test_0dte_mc_uses_calendar_dte_clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    from execution.analytics.greeks_gex import calendar_session_dte
    from execution.analytics.options_analytics import OptionStrikeData
    from execution.data.live_kite_feed import LiveMarketSnapshot
    from tests.test_ai_trader_system import _make_test_cockpit, _patch_runtime_paths

    _patch_runtime_paths(monkeypatch, tmp_path)
    dt_0dte = datetime(2026, 12, 8, 9, 45, tzinfo=IST)  # Tuesday 0-DTE expiry
    cockpit = _make_test_cockpit(tmp_path, now_dt=dt_0dte)
    cockpit.feed.expiry = "2026-12-08"
    cockpit.feed.spot_ltps["NIFTY"] = 25300.0
    cockpit.feed.contract_quotes["NIFTY26DEC25300CE"] = {
        "bid": 41.0, "ask": 41.5, "ltp": 41.3, "mark": 41.3, "oi": 1_500_000,
    }

    seen_dtes: list[float] = []

    class _CapSim:
        class cfg:
            eod_bar = 73

        def simulate(self, **kwargs):
            seen_dtes.append(float(kwargs["days_to_expiry"]))
            return {
                "expected_value_inr": 120.0,
                "p_win_target": 0.55,
                "p_breakeven_scratch": 0.10,
                "p_loss_hard_stop": 0.25,
                "p_intrabar_wick_stop": 0.05,
                "cvar5_inr": -1200.0,
                "profit_factor": 1.35,
                "win_loss_ratio": 1.4,
                "gpu_execution_ms": 1.0,
            }

    cap = _CapSim()
    cockpit._mc_engine = cap
    cockpit._mc_engines = {75: cap, 78: cap}

    expected_cal = calendar_session_dte(0, now_ist=dt_0dte)
    chain = [
        OptionStrikeData(
            strike=25300.0, call_oi=1_500_000, put_oi=1_500_000,
            call_ltp=41.3, call_bid=41.0, call_ask=41.5, call_delta=0.50,
            put_ltp=40.0, put_bid=39.5, put_ask=40.2, put_delta=-0.50,
        )
    ]
    bars = [{"open": 25295.0, "high": 25305.0, "low": 25290.0, "close": 25300.0, "volume": 10000} for _ in range(45)]
    snap = LiveMarketSnapshot(
        symbol="NIFTY",
        spot_symbol="NSE:NIFTY 50",
        spot_price=25300.0,
        vwap_live=25295.0,
        prev_close=25280.0,
        lot_size=65,
        strike_step=50.0,
        expiry="2026-12-08",
        chain=chain,
        contract_map={(25300.0, "CE"): "NIFTY26DEC25300CE", (25300.0, "PE"): "NIFTY26DEC25300PE"},
        price_history=[25300.0] * 45,
        volume_history=[10000] * 45,
        fetched_at=time.time(),
    )
    setup = cockpit.analyze_symbol_setup("NIFTY", snapshot=snap, hist_bars=bars)
    assert setup is not None and setup["effective_dte_days"] >= 0.85
    assert seen_dtes and all(d == pytest.approx(expected_cal, abs=1e-4) for d in seen_dtes)

    seen_dtes.clear()
    cockpit.feed.contract_quotes["NIFTY26DEC25300CE"]["ask"] = 41.5
    cockpit.feed.contract_quotes["NIFTY26DEC25300CE"]["bid"] = 41.0
    res = cockpit.authorize_entry(
        symbol="NIFTY", direction="CE", contract="NIFTY26DEC25300CE",
        lots=1, stop_loss_option=28.0, spot_stop_loss=25250.0, target_option=62.0,
        thesis="0-DTE calendar-clock Monte Carlo verification setup.",
    )
    assert res["status"] == "OPENED_TRADE", res
    assert seen_dtes and all(d == pytest.approx(expected_cal, abs=1e-4) for d in seen_dtes)


def test_trail_and_sl_audit_use_exact_bsm_convexity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from execution.analytics.greeks_gex import FrontierAnalyticsEngine, effective_dte_days
    from tests.test_ai_trader_system import _FakeFeed, _make_test_cockpit, _patch_runtime_paths

    _patch_runtime_paths(monkeypatch, tmp_path)
    spot, strike, atr_15m, iv, dte = 25300.0, 25300.0, 50.0, 0.16, 0.26
    prem = position_math.bs_price(spot, strike, dte / 365.0, iv, "CE")
    greeks = FrontierAnalyticsEngine.calculate_greeks(spot, strike, dte, iv=iv)
    adv_move = position_math.adverse_option_move_pts(
        spot=spot, strike=strike, t_years=dte / 365.0, iv=iv, spot_move_pts=atr_15m, option_type="CE",
    )
    assert 0.0 < adv_move < atr_15m * abs(greeks.delta_call)
    assert adv_move <= prem

    # Check broker_execution.compute_trail_context vs cio_helper._calibrate_contract parity
    dt = datetime(2026, 11, 30, 11, 0, tzinfo=IST)
    feed = _FakeFeed(universe=["NIFTY"], expiry="2026-12-01")
    feed.spot_ltps["NIFTY"] = 25800.0
    feed.fetch_spot_atr_15m = lambda _s, days=5: (25800.0, 45.0)  # type: ignore[method-assign]
    q = {"bid": 136.0, "ask": 136.5, "ltp": 136.2, "mark": 136.2, "spread_pts": 0.5, "tradingsymbol": "NIFTY26D0125800CE", "strike": 25800.0, "premium": 136.5, "lot_size": 65, "direction": "CE"}
    feed.contract_quotes["NIFTY26D0125800CE"] = q

    cockpit = _make_test_cockpit(tmp_path, now_dt=dt, feed=feed)
    eff_dte = effective_dte_days(10)  # matches _FakeFeed.get_symbol_meta dte_days=10
    cal = cio_helper._calibrate_contract(
        q, spot=25800.0, spot_sl=25740.0, atr_15m=45.0, dte_days=eff_dte, lots=1, policy=get_trading_policy(),
    )
    trail = cockpit.broker.compute_trail_context(
        {"underlying": "NIFTY", "symbol": "NIFTY26D0125800CE", "direction": "CE", "entry_price": 136.5, "stop_loss": 100.0},
        mark=136.2,
        quotes={"NIFTY26D0125800CE": q},
    )
    assert trail["gamma_contribution_pts"] <= 0.0  # convexity cushions long-option downside
    assert trail["option_atr_15m"] == pytest.approx(cal["option_atr_15m"], abs=0.25)
    assert trail["atr_cushion"] == pytest.approx(cal["atr_cushion"], abs=0.35)


def test_zero_dte_mc_eod_bar_68_and_daily_vol_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """0-DTE MC uses 14:55 flat (eod_bar=68) on CAS expiry and avoids 2.37x calendar IV inflation."""
    from simulator.mcuda import APEXConfig, EnhancedAPEXOptionMonteCarlo
    from execution.analytics.greeks_gex import calendar_session_dte, effective_dte_days
    from tests.test_ai_trader_system import _make_test_cockpit, _patch_runtime_paths

    _patch_runtime_paths(monkeypatch, tmp_path)
    dt_exp = datetime(2026, 12, 8, 9, 20, tzinfo=IST)  # Tuesday CAS expiry (session_bars=78)
    cockpit = _make_test_cockpit(tmp_path, now_dt=dt_exp)
    cockpit._mc_engine = None
    cockpit._mc_engines = {}
    cockpit._mc_engines_by_horizon = {}
    cockpit._mc_engine_attempted = False

    eng_default = cockpit._get_mc_engine()
    if eng_default is not None:
        assert eng_default.cfg.eod_bar == 73
        cal_0 = calendar_session_dte(0, now_ist=dt_exp, session_minutes=390.0)
        eff_0 = effective_dte_days(0, now_ist=dt_exp, session_minutes=390.0)
        eng_0dte = cockpit._get_mc_engine_for_dte(cal_dte_days=cal_0, trading_dte_days=0)
        eng_far = cockpit._get_mc_engine_for_dte(cal_dte_days=7.25, trading_dte_days=7)
        assert eng_0dte is not None and eng_0dte.cfg.eod_bar == 68
        assert eng_far is not None and eng_far.cfg.eod_bar == 73

        dv_fb = cockpit._implied_daily_vol_fallback(
            eng_0dte, ask_px=91.50, spot=25500.0, strike=25500.0,
            cal_dte=cal_0, eff_dte=eff_0, opt="CE",
        )
        assert dv_fb is not None and 0.005 < dv_fb < 0.011

    dt_norm = datetime(2026, 12, 9, 9, 20, tzinfo=IST)  # Wednesday CAS normal
    cockpit.now_fn = lambda: dt_norm
    eng_norm = cockpit._get_mc_engine()
    if eng_norm is not None:
        assert eng_norm.cfg.eod_bar == 74

    # Standalone mcuda with entry_premium and daily_vol=None on 0-DTE must recover ~0.0077, not ~0.018
    mc = EnhancedAPEXOptionMonteCarlo(APEXConfig(n_paths=256, eod_bar=68, use_cuda_graph=False), device="cpu")
    res = mc.simulate(
        spot=25500.0, strike=25500.0, option_type="CE",
        days_to_expiry=0.2569, entry_premium=91.50, daily_vol=None, entry_bar=1, seed=7,
    )
    assert 0.005 < float(res["daily_vol_used"]) < 0.011


