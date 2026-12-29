#!/usr/bin/env python3
"""Tests for calibrated MC scalp support, 20k contract selection, flow acceleration, Dhan Pro prep, and sniper defaults."""
from __future__ import annotations

import dataclasses
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List
from zoneinfo import ZoneInfo

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXECUTION_DIR = PROJECT_ROOT / "execution"
for _p in (str(PROJECT_ROOT), str(EXECUTION_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import execution.cockpit.cio_helper as cio_helper
import execution.cockpit.trader_cockpit as trader_cockpit
import mcp_server
from execution.analytics.options_analytics import OptionStrikeData
from execution.core.trading_policy import get_trading_policy
from execution.data.live_kite_feed import LiveMarketSnapshot
from tests.test_ai_trader_system import _authorize, _make_test_cockpit, _patch_runtime_paths

IST = ZoneInfo("Asia/Kolkata")


def test_mcuda_scalp_target_below_25pct_and_calib_json_types(tmp_path: Path) -> None:
    from simulator.mcuda import APEXConfig, EnhancedAPEXOptionMonteCarlo, variance_profile_from_calibration_file

    calib_path = tmp_path / "calib.json"
    calib_path.write_text(
        json.dumps(
            {
                "params": {
                    "n_paths": 10000,
                    "session_bars": 75,
                    "eod_bar": 72,
                    "stagnation_bars": 9,
                    "vol_uncertainty": 0.16,
                },
                "vol_state": {"nu": 0.45, "phi": 0.42},
                "spot_vol_rho": -0.03,
                "variance_profile": [1.0 / 75.0] * 75,
            }
        ),
        encoding="utf-8",
    )
    cfg = APEXConfig.from_calibration_file(calib_path, n_paths=1000, use_cuda_graph=False)
    assert isinstance(cfg.eod_bar, int) and cfg.eod_bar == 72
    assert isinstance(cfg.session_bars, int) and cfg.session_bars == 75
    assert isinstance(cfg.stagnation_bars, int) and cfg.stagnation_bars == 9

    vp = variance_profile_from_calibration_file(calib_path, n_bars=cfg.session_bars)
    eng = EnhancedAPEXOptionMonteCarlo(cfg, variance_profile=vp, device="cpu")
    res = eng.simulate(
        spot=25400.0,
        strike=25400.0,
        option_type="CE",
        days_to_expiry=2.0,
        entry_premium=138.0,
        lot_size=65,
        lots=2,
        target_pct=0.14,
        stop_loss_pct=0.20,
        entry_bar=10,
        seed=7,
    )
    assert "expected_value_inr" in res
    assert float(res["p_win_target"]) > 0.0


def test_authorize_entry_respects_scalp_target_without_30pct_clamp(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    market_dt = datetime(2026, 12, 23, 11, 0, tzinfo=IST)
    pol = dataclasses.replace(
        get_trading_policy(),
        demat_budget_inr=20000.0,
        max_position_deployment_inr=20000.0,
        max_single_trade_risk_inr=2500.0,
    )
    cockpit = _make_test_cockpit(tmp_path, now_dt=market_dt, policy=pol)

    seen_calls: List[Dict[str, Any]] = []

    class _FakeSim:
        class cfg:
            eod_bar = 72

        def simulate(self, **kwargs: Any) -> Dict[str, Any]:
            seen_calls.append(kwargs)
            return {
                "expected_value_inr": 145.0,
                "p_win_target": 0.62,
                "p_loss_hard_stop": 0.28,
                "p_intrabar_wick_stop": 0.05,
                "cvar5_inr": -1800.0,
                "profit_factor": 1.45,
                "gpu_execution_ms": 2.5,
            }

    cockpit._mc_engine = _FakeSim()
    cockpit._mc_engines = {75: _FakeSim(), 78: _FakeSim()}
    cockpit.feed.spot_ltps["NIFTY"] = 25400.0
    cockpit.feed.contract_quotes["NIFTY26DEC25400CE"] = {"bid": 137.5, "ask": 138.0, "ltp": 138.0, "mark": 138.0}

    # +14.5% scalp target (158 vs 138): must NOT be clamped to 0.30!
    res = _authorize(
        cockpit,
        "NIFTY",
        "CE",
        contract="NIFTY26DEC25400CE",
        lots=1,
        stop_loss_option=120.0,
        target_option=158.0,
        now_ist=market_dt,
    )
    assert res["status"] == "OPENED_TRADE", res
    assert seen_calls and seen_calls[0]["target_pct"] < 0.20
    assert abs(seen_calls[0]["target_pct"] - 0.145) < 0.01
    assert res["monte_carlo"]["target_pct_used"] < 0.20


def test_contract_selector_prioritizes_20k_affordable_liquid_contracts(tmp_path: Path) -> None:
    pol = dataclasses.replace(
        get_trading_policy(),
        demat_budget_inr=20000.0,
        max_position_deployment_inr=20000.0,
    )
    cockpit = _make_test_cockpit(tmp_path, policy=pol)
    chain = [
        # Deep ITM: unaffordable on 20k budget (360 * 65 = ₹23,400)
        OptionStrikeData(
            strike=25100.0, call_oi=100000, put_oi=100000,
            call_ltp=360.0, call_bid=359.5, call_ask=360.0,
            call_delta=0.82, put_ltp=20.0, put_bid=19.8, put_ask=20.2, put_delta=-0.18,
        ),
        # ATM liquid contract: affordable (140 * 65 = ₹9,100 -> max_affordable_lots = 2!)
        OptionStrikeData(
            strike=25400.0, call_oi=200000, put_oi=200000,
            call_ltp=140.0, call_bid=139.6, call_ask=140.0,
            call_delta=0.52, put_ltp=130.0, put_bid=129.6, put_ask=130.0, put_delta=-0.48,
        ),
        # Far OTM cheap lotto (delta 0.18, tiny premium with higher % spread+friction drag)
        OptionStrikeData(
            strike=25550.0, call_oi=300000, put_oi=100000,
            call_ltp=18.0, call_bid=17.5, call_ask=18.0,
            call_delta=0.18, put_ltp=240.0, put_bid=239.0, put_ask=240.0, put_delta=-0.82,
        ),
    ]
    snap = LiveMarketSnapshot(
        symbol="NIFTY",
        spot_symbol="NSE:NIFTY 50",
        spot_price=25400.0,
        vwap_live=25390.0,
        prev_close=25350.0,
        lot_size=65,
        strike_step=50.0,
        expiry="2026-12-29",
        chain=chain,
        contract_map={
            (25100.0, "CE"): "NIFTY26DEC25100CE",
            (25400.0, "CE"): "NIFTY26DEC25400CE",
            (25550.0, "CE"): "NIFTY26DEC25550CE",
        },
        price_history=[25400.0] * 10,
        volume_history=[10000] * 10,
        fetched_at=time.time(),
    )
    ranked = cockpit._extract_contract_candidates(
        snap=snap, direction="CE", spot=25400.0, lot_size=65, atr_5m=20.0, dte_days=2.0
    )
    assert ranked
    assert ranked[0]["tradingsymbol"] == "NIFTY26DEC25400CE"
    assert ranked[0]["max_affordable_lots"] == 2
    assert ranked[0]["within_super_budget"] is True


def test_flow_history_acceleration_computes_5m_15m_deltas_and_fut_z_ofi(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    base_ts = 1798000000.0
    for idx in range(7):
        res = trader_cockpit._update_flow_history_and_deltas(
            now_ts=base_ts + idx * 180.0,  # 0m, 3m, 6m, 9m, 12m, 15m, 18m
            date_ist="2026-12-24",
            gen_weighted_avg=-0.40 + idx * 0.10,  # reversing up strongly (+0.50 in 15m)
            ad_ratio=0.55 + idx * 0.08,
            sector_avgs={"BANKING": -0.30 + idx * 0.12, "IT": 0.10 - idx * 0.08},
            nifty_ltp=25350.0 + idx * 15.0,
            fut_imb=-0.10 + idx * 0.08,
        )
    assert res["gen_turning"] == "ACCELERATING_BULL"
    assert res["gen_delta_15m"] is not None and res["gen_delta_15m"] > 0.30
    assert res["sector_delta_15m"]["BANKING"] > 0.40
    assert res["sector_delta_15m"]["IT"] < -0.25
    assert res["dhan_fut_ofi_z"] is not None and res["dhan_fut_ofi_z"] > 1.0


def test_morning_prep_captures_dhan_pro_movers_and_news_failsafe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    cockpit = _make_test_cockpit(tmp_path, now_dt=datetime(2026, 12, 24, 9, 5, tzinfo=IST))

    class _FakeDhanPro:
        def fetch_market_movers(self, *, category: str = "", **_k: Any) -> List[Dict[str, Any]]:
            if category == "PRICE_GAINERS":
                return [{"tradingSymbol": "BEL", "changePercent": 3.4, "ltp": 310.0, "tradedValue": 5e8}]
            return [{"tradingSymbol": "INFY", "changePercent": -2.1, "ltp": 1580.0, "tradedValue": 4e8}]

        def fetch_news_headlines(self, **_k: Any) -> List[Dict[str, Any]]:
            return [{"category": "COMPANIES", "stockName": "BEL", "newsObject": {"title": "BEL wins ₹1,200 Cr defense order", "overallSentiment": "positive"}}]

    cockpit.dhan_feed = _FakeDhanPro()  # type: ignore[assignment]
    prep = cockpit.build_morning_prep(force_refresh_nse=False)
    assert prep["dhan_pro"]["market_movers"]["gainers"][0]["symbol"] == "BEL"
    assert prep["dhan_pro"]["news_headlines"][0]["stock"] == "BEL"
    assert "Dhan FNO Movers:" in prep["formatted_text"]
    assert "Dhan News:" in prep["formatted_text"]


def test_mcp_arm_trigger_defaults_confirm_polls_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("execution.trade.armed_triggers.DEFAULT_TRIGGERS_PATH", tmp_path / "triggers.json")
    raw = mcp_server.arm_trigger(
        symbol="NIFTY",
        direction="CE",
        spot_condition="GTE",
        spot_trigger=25450.0,
        contract="NIFTY26DEC25450CE",
        lots=1,
        stop_loss_option=110.0,
        spot_stop_loss=25380.0,
        target_option=170.0,
        thesis="Test sniper confirm_polls=2 default",
    )
    data = json.loads(raw)
    assert data["status"] == "ARMED"
    assert data["trigger"]["confirm_polls"] == 2


def test_dhan_resolve_index_future_accepts_fut_alias() -> None:
    from execution.data.dhan_feed import DhanFeed

    df = DhanFeed.__new__(DhanFeed)
    df._scrip_loaded = True
    df._ensure_scrip_index = lambda: True  # type: ignore[method-assign]
    df._index_futures = {"NIFTY": (9999999999, "53219")}
    assert df.resolve_index_future_id("NIFTY") == ("53219", "NSE_FNO")
    assert df.resolve_index_future_id("NIFTY_FUT") == ("53219", "NSE_FNO")
    assert df.resolve_index_future_id("nifty_fut") == ("53219", "NSE_FNO")
    assert df.resolve_index_future_id("BANKNIFTY_FUT") is None


def test_briefing_calls_nifty_key_and_reports_ofi_offline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_runtime_paths(monkeypatch, tmp_path)
    cockpit = _make_test_cockpit(tmp_path, now_dt=datetime(2026, 12, 24, 10, 0, tzinfo=IST))
    called_syms: List[str] = []

    class _FakeDhanDepth:
        def resolve_index_future_id(self, sym: str):
            return ("53219", "NSE_FNO") if sym == "NIFTY" else None

        def fetch_depth_20_snapshot(self, sym: str, timeout_s: float = 1.5, cache_ttl_s: float = 4.0):
            called_syms.append(sym)
            return None  # simulate offline socket

    cockpit.dhan_feed = _FakeDhanDepth()  # type: ignore[assignment]
    brief = cockpit.build_briefing(top_n=2, force_refresh=True)
    assert called_syms == ["NIFTY"]
    assert brief["telemetry_macro"]["dhan_ofi_status"] == "OFI_OFFLINE"
    assert brief["telemetry_macro"]["dhan_fut_depth_imb"] is None


def test_calib_json_decouples_iv_jump_beta_and_preserves_ou_inf() -> None:
    """DeskConfig jump_vol_beta=0.8 (Cox intensity) must never bleed into APEXConfig IV-jump coeff."""
    import math
    from simulator.mcuda import APEXConfig

    cal_path = EXECUTION_DIR / "runtime" / "calib.json"
    syn_path = EXECUTION_DIR / "runtime" / "calib_synthetic.json"
    for p in (cal_path, syn_path):
        summary = APEXConfig.calibration_schema_summary(p)
        assert summary["is_desk_schema"] is True
        assert summary["ignored_collisions"] == ["jump_vol_beta"]
        assert summary["mapped_iv_jump_beta"] == 0.0

        cfg = APEXConfig.from_calibration_file(p, n_paths=512, use_cuda_graph=False)
        assert cfg.jump_vol_beta == 0.0
        assert math.isinf(cfg.ou_half_life_bars)
        assert cfg.realized_volvol > 0.0
        assert 0.0 < cfg.realized_vol_persistence < 1.0


def test_mcuda_iv_jump_compensator_martingale_both_configs() -> None:
    """Under jump_vol_beta=0.8 and zero drift/OU/walls/HMM, E[ivfac[k]]==1 and E[S_K/S_0]==1 within 3*SE."""
    import math
    import torch
    from simulator.mcuda import APEXConfig, EnhancedAPEXOptionMonteCarlo

    cal_path = EXECUTION_DIR / "runtime" / "calib.json"
    cfg_def = APEXConfig(
        n_paths=20_000,
        jump_vol_beta=0.8,
        jump_intensity_per_day=4.0,
        use_cuda_graph=False,
        ou_half_life_bars=float("inf"),
        dynamic_vwap=False,
        hmm_trend_drift_sigma=0.0,
        hmm_range_vol_mult=1.0,
        hmm_trend_vol_mult=1.0,
        vol_uncertainty=0.0,
        realized_volvol=0.0,
        wall_drift_gamma=0.0,
        risk_free=0.0,
    )
    cfg_cal = dataclasses.replace(
        APEXConfig.from_calibration_file(cal_path, n_paths=20_000, use_cuda_graph=False),
        jump_vol_beta=0.8,
        dynamic_vwap=False,
        hmm_trend_drift_sigma=0.0,
        hmm_range_vol_mult=1.0,
        hmm_trend_vol_mult=1.0,
        vol_uncertainty=0.0,
        realized_volvol=0.0,
        wall_drift_gamma=0.0,
        risk_free=0.0,
    )
    dev = "cuda" if torch.cuda.is_available() else "cpu"
    for cfg in (cfg_def, cfg_cal):
        mc = EnhancedAPEXOptionMonteCarlo(cfg, device=dev)
        res = mc.simulate(
            spot=25500.0,
            strike=25500.0,
            option_type="CE",
            days_to_expiry=2.0,
            iv=0.14,
            daily_vol=0.14 / math.sqrt(252.0),
            entry_bar=0,
            alpha_drift=0.0,
            seed=42,
            return_paths=True,
        )
        s_paths = res["paths"]["spot"].float()
        iv_paths = res["paths"]["ivfac"].float()
        n = s_paths.shape[1]
        s_ratio = s_paths / s_paths[0:1]
        s_z = float((((s_ratio.mean(dim=1) - 1.0) / (s_ratio.std(dim=1).clamp_min(1e-9) / math.sqrt(n))).abs()).max())
        iv_z = float((((iv_paths.mean(dim=1) - 1.0) / (iv_paths.std(dim=1).clamp_min(1e-9) / math.sqrt(n))).abs()[1:]).max())
        assert s_z <= 3.0, f"Spot martingale broken: max |z|={s_z:.2f}"
        assert iv_z <= 3.0, f"IV martingale broken: max |z|={iv_z:.2f}"


def test_guardian_record_tape_records_fresh_dhan_depth_stream(tmp_path: Path) -> None:
    import json
    import sqlite3
    from datetime import datetime
    from zoneinfo import ZoneInfo

    import execution.data.tape as tape_mod
    import execution.trade.guardian as guardian

    ist = ZoneInfo("Asia/Kolkata")
    ts_fresh = datetime(2026, 12, 23, 10, 30, 0, tzinfo=ist).timestamp()
    ts_stale_tick = ts_fresh + 40.0

    ds_path = tmp_path / "dhan_depth_stream.json"
    ds_payload = {
        "updated_ts": ts_fresh - 1.0,
        "symbols": {
            "NIFTY": {
                "ts": ts_fresh - 1.5,
                "dhan_fut_depth_imb": 0.42,
                "cks_ofi_norm": 0.315,
                "cks_ofi_weighted": 182.4,
                "pulled_bid_ratio": 0.08,
                "pulled_ask_ratio": 0.24,
                "iceberg_reload_score": 0.61,
                "depth_20": {
                    "bid_qty5": 12500,
                    "ask_qty5": 7500,
                    "l2_imb_5": 0.25,
                    "l2_imb_20": 0.19,
                },
            }
        },
    }
    ds_path.write_text(json.dumps(ds_payload), encoding="utf-8")

    rec = tape_mod.TapeRecorder(tmp_path / "tape", flush_every=1)
    trades = [{"underlying": "NIFTY", "symbol": "NIFTY26DEC25500CE"}]
    quotes = {"NIFTY26DEC25500CE": {"bid": 110.0, "ask": 110.5, "ltp": 110.2, "oi": 500000}}
    spot_ltps = {"NIFTY": 25512.0, "FINNIFTY": 24100.0}

    guardian._record_tape(rec, trades, quotes, spot_ltps, ts_fresh, depth_stream_path=ds_path)
    # 40s later with stale dhan_depth_stream.json: must NOT copy stale CKS OFI or L1 imb
    guardian._record_tape(rec, trades, quotes, {"NIFTY": 25518.0}, ts_stale_tick, depth_stream_path=ds_path)
    rec.close()

    conn = sqlite3.connect(str(tmp_path / "tape" / "tape_2026-12-23.db"))
    rows = conn.execute(
        "SELECT symbol, ts, bid_qty5, ask_qty5, l1_imb, extra_json FROM ticks ORDER BY ts, symbol"
    ).fetchall()
    conn.close()

    nifty_fresh = next(r for r in rows if r[0] == "NIFTY" and abs(r[1] - ts_fresh) < 0.1)
    assert nifty_fresh[2] == 12500
    assert nifty_fresh[3] == 7500
    assert nifty_fresh[4] == pytest.approx(0.42, abs=1e-4)
    extra_fresh = json.loads(nifty_fresh[5])
    assert extra_fresh["opt"] == "NIFTY26DEC25500CE"
    assert extra_fresh["l1"] == "dhan_depth_stream"
    assert extra_fresh["cks_ofi_norm"] == pytest.approx(0.315, abs=1e-4)
    assert extra_fresh["pulled_ask_ratio"] == pytest.approx(0.24, abs=1e-4)
    assert extra_fresh["iceberg_reload_score"] == pytest.approx(0.61, abs=1e-4)
    assert extra_fresh["l2_imb_20"] == pytest.approx(0.19, abs=1e-4)

    nifty_stale = next(r for r in rows if r[0] == "NIFTY" and abs(r[1] - ts_stale_tick) < 0.1)
    assert nifty_stale[2] is None and nifty_stale[3] is None and nifty_stale[4] is None
    extra_stale = json.loads(nifty_stale[5])
    assert extra_stale == {"opt": "NIFTY26DEC25500CE"}


def test_mcuda_four_jump_martingale_and_tail_occurrence() -> None:
    import math
    import torch
    from simulator.mcuda import APEXConfig, EnhancedAPEXOptionMonteCarlo

    dev = "cuda" if torch.cuda.is_available() else "cpu"
    cfg = APEXConfig(
        n_paths=20_000,
        use_cuda_graph=False,
        jump_intensity_per_day=18.0,
        jump_scale_up=0.11,
        jump_scale_dn=0.13,
        hawkes_branching=0.55,
        jump_vol_beta=0.80,
        ou_half_life_bars=1e9,
        hmm_trend_drift_sigma=0.0,
        hmm_range_vol_mult=1.0,
        hmm_trend_vol_mult=1.0,
        vol_uncertainty=0.0,
        realized_volvol=0.0,
        wall_drift_gamma=0.0,
        risk_free=0.0,
    )
    mc = EnhancedAPEXOptionMonteCarlo(cfg, device=dev)
    res = mc.simulate(
        spot=25500.0,
        strike=25500.0,
        option_type="CE",
        days_to_expiry=2.0,
        iv=0.14,
        daily_vol=0.14 / math.sqrt(252.0),
        entry_bar=0,
        alpha_drift=0.0,
        seed=17,
        return_paths=True,
    )
    nj = res["paths"]["n_jumps"]
    assert int((nj >= 3).sum().item()) > 100
    assert int((nj == 4).sum().item()) > 0
    s_paths = res["paths"]["spot"].float()
    iv_paths = res["paths"]["ivfac"].float()
    n = s_paths.shape[1]
    s_ratio = s_paths / s_paths[0:1]
    s_z = float((((s_ratio.mean(dim=1) - 1.0) / (s_ratio.std(dim=1).clamp_min(1e-9) / math.sqrt(n))).abs()).max())
    iv_z = float((((iv_paths.mean(dim=1) - 1.0) / (iv_paths.std(dim=1).clamp_min(1e-9) / math.sqrt(n))).abs()[1:]).max())
    assert s_z <= 3.5, f"4-jump spot martingale broken: max |z|={s_z:.2f}"
    assert iv_z <= 3.5, f"4-jump IV martingale broken: max |z|={iv_z:.2f}"


def test_mcuda_ell_shift_normalizes_clamped_sv_RV_variance() -> None:
    import math
    import numpy as np
    import torch
    from simulator.mcuda import APEXConfig, EnhancedAPEXOptionMonteCarlo

    dev = "cuda" if torch.cuda.is_available() else "cpu"
    cfg = APEXConfig(
        n_paths=1024,
        use_cuda_graph=False,
        realized_volvol=0.45,
        realized_vol_persistence=0.90,
        ou_half_life_bars=1e9,
        jump_intensity_per_day=0.0,
        hmm_trend_drift_sigma=0.0,
        hmm_range_vol_mult=1.0,
        hmm_trend_vol_mult=1.0,
        vol_uncertainty=0.0,
        wall_drift_gamma=0.0,
        risk_free=0.0,
    )
    mc = EnhancedAPEXOptionMonteCarlo(cfg, device=dev)
    assert mc._rv_sigma_stat > 1.0
    assert mc._rv_ell_shift < (mc._rv_sigma_stat ** 2)  # adjusted down for [-2, 2] upper clamp

    rng = np.random.default_rng(11)
    ell = mc._rv_sigma_stat * rng.standard_normal(500_000)
    var_mult_old = float(np.mean(np.exp(2.0 * np.clip(ell - (mc._rv_sigma_stat ** 2), -2.0, 2.0))))
    var_mult_new = float(np.mean(np.exp(2.0 * np.clip(ell - mc._rv_ell_shift, -2.0, 2.0))))
    assert var_mult_old < 0.96  # old variance leak verified
    assert abs(var_mult_new - 1.0) < 0.01  # GH normalization removes clamp variance leak


def test_mcuda_oi_wall_sign_pin_and_breakout_squeeze() -> None:
    import math
    import torch
    from simulator.mcuda import APEXConfig, EnhancedAPEXOptionMonteCarlo

    dev = "cuda" if torch.cuda.is_available() else "cpu"
    cfg = APEXConfig(
        n_paths=10_000,
        use_cuda_graph=False,
        ou_half_life_bars=1e9,
        jump_intensity_per_day=0.0,
        hmm_trend_drift_sigma=0.0,
        hmm_range_vol_mult=1.0,
        hmm_trend_vol_mult=1.0,
        vol_uncertainty=0.0,
        realized_volvol=0.0,
        risk_free=0.0,
        wall_drift_gamma=0.60,
        wall_squeeze_gain=2.0,
        wall_width_pct=0.0025,
    )
    mc = EnhancedAPEXOptionMonteCarlo(cfg, device=dev)

    def _mean_term(spot: float, cw: float, pw: float, coi: float, poi: float) -> float:
        res = mc.simulate(
            spot=spot,
            strike=25500.0,
            option_type="CE",
            days_to_expiry=2.0,
            iv=0.14,
            daily_vol=0.10 / math.sqrt(252.0),
            call_wall=cw,
            put_wall=pw,
            call_oi_density=coi,
            put_oi_density=poi,
            entry_bar=0,
            seed=23,
            return_paths=True,
        )
        return float(res["paths"]["spot"][-1].mean().item())

    # Approaching Call Wall from below -> pinning pushes terminal spot DOWN vs free diffusion
    free_below_cw = _mean_term(25480.0, 25500.0, 25000.0, 0.0, 0.0)
    pin_below_cw = _mean_term(25480.0, 25500.0, 25000.0, 1.0, 0.0)
    assert pin_below_cw < free_below_cw - 8.0

    # Approaching Put Wall from above -> pinning support pushes terminal spot UP vs free diffusion
    free_above_pw = _mean_term(25520.0, 26000.0, 25500.0, 0.0, 0.0)
    pin_above_pw = _mean_term(25520.0, 26000.0, 25500.0, 0.0, 1.0)
    assert pin_above_pw > free_above_pw + 8.0

    # Breakout past Call Wall during path (call_wall > spot0 at entry, spot crosses > 25565):
    # short-gamma squeeze flips drift from pinning (<0) to positive (>free)!
    def _post_breakout_dx(coi: float) -> float:
        res = mc.simulate(
            spot=25495.0,
            strike=25500.0,
            option_type="CE",
            days_to_expiry=2.0,
            iv=0.22,
            daily_vol=0.22 / math.sqrt(252.0),
            call_wall=25500.0,
            put_wall=24500.0,
            call_oi_density=coi,
            put_oi_density=0.0,
            entry_bar=0,
            seed=23,
            return_paths=True,
        )
        s = res["paths"]["spot"]
        mask = s[:-1] > 25570.0  # z > +1.1w -> brk_ex > 0.6 -> 1 - 2*brk_ex < 0
        assert int(mask.sum().item()) > 500
        dx = torch.log(s[1:] / s[:-1])[mask]
        return float(dx.mean().item())

    dx_sq = _post_breakout_dx(1.0)
    dx_fr = _post_breakout_dx(0.0)
    assert dx_sq > 0.0 and dx_sq > dx_fr + 4e-5


def test_mcuda_multi_dte_variance_clock_stops_phantom_drift() -> None:
    import math
    import torch
    from simulator.mcuda import APEXConfig, EnhancedAPEXOptionMonteCarlo

    dev = "cuda" if torch.cuda.is_available() else "cpu"
    common = dict(
        n_paths=20_000,
        use_cuda_graph=False,
        ou_half_life_bars=1e9,
        jump_intensity_per_day=0.0,
        hmm_trend_drift_sigma=0.0,
        hmm_range_vol_mult=1.0,
        hmm_trend_vol_mult=1.0,
        vol_uncertainty=0.0,
        realized_volvol=0.0,
        wall_drift_gamma=0.0,
        jump_vol_beta=0.0,
        iv_noise_per_bar=0.0,
        skew_beta=0.0,
        svi_b=0.0,
        risk_free=0.0,
        rv_iv_ratio=math.sqrt(252.0 / 365.0),
        base_slippage_pct=0.0,
        depth_impact_per_sqrt_lot=0.0,
        brokerage_per_order=0.0,
        stt_sell_pct=0.0,
        nse_txn_pct=0.0,
        sebi_pct=0.0,
        stamp_buy_pct=0.0,
        gst_pct=0.0,
        tick_size=0.0,
        min_premium=1e-6,
        stagnation_bars=999,
    )
    trade = dict(
        spot=25_000.0,
        strike=25_000.0,
        option_type="CE",
        days_to_expiry=2.0,
        iv=0.14,
        target_pct=10.0,
        stop_loss_pct=0.999,
        entry_bar=0,
        seed=42,
        return_paths=True,
    )
    mc_old = EnhancedAPEXOptionMonteCarlo(APEXConfig(sync_variance_clock=False, **common), device=dev)
    mc_new = EnhancedAPEXOptionMonteCarlo(APEXConfig(sync_variance_clock=True, **common), device=dev)

    p_old = mc_old.simulate(**trade)["paths"]["premium"]
    p_new = mc_new.simulate(**trade)["paths"]["premium"]
    ev_old = float((p_old[-1] - p_old[0]).mean().item() * 65.0)
    ev_new = float((p_new[-1] - p_new[0]).mean().item() * 65.0)
    assert ev_old > 900.0  # legacy 0.26/365 clock printed massive fake multi-DTE drift
    assert abs(ev_new) < 60.0  # synced clock eliminates phantom drift


def test_mcuda_zero_dte_settle_tau_and_post_1435_ou_cutoff() -> None:
    import torch
    import execution.analytics.position_math as pm
    from simulator.mcuda import (
        APEXConfig,
        CAL_YEAR_MINUTES,
        EnhancedAPEXOptionMonteCarlo,
        settle_tau_years_scalar,
    )

    # Shared exact 30m Asian settlement formula across position_math and mcuda
    for rem_m in (120.0, 30.0, 15.0, 5.0):
        got_yr = settle_tau_years_scalar(rem_m / CAL_YEAR_MINUTES)
        exp_yr = pm.settle_tau_minutes(rem_m, 30.0) / CAL_YEAR_MINUTES
        assert got_yr == pytest.approx(exp_yr, rel=1e-5, abs=1e-7)

    dev = "cuda" if torch.cuda.is_available() else "cpu"
    base_cfg = dict(
        n_paths=4_000,
        use_cuda_graph=False,
        ou_half_life_bars=5.0,
        hmm_p_range_stay=0.999999,
        hmm_trend_drift_sigma=0.0,
        hmm_range_vol_mult=1.0,
        hmm_trend_vol_mult=1.0,
        breakout_z=100.0,
        dynamic_vwap=False,
        jump_intensity_per_day=0.0,
        wall_drift_gamma=0.0,
        risk_free=0.0,
        expiry_ou_cutoff_bar=64,
    )
    mc_cut = EnhancedAPEXOptionMonteCarlo(APEXConfig(**base_cfg), device=dev)
    mc_off = EnhancedAPEXOptionMonteCarlo(
        APEXConfig(**{**base_cfg, "ou_half_life_bars": 1e9}), device=dev
    )

    # Before 14:35 (entry_bar=50..64): OU pulls spot toward vwap=25000
    r_pre = mc_cut.simulate(
        spot=25_200.0, strike=25_200.0, option_type="CE", days_to_expiry=0.26,
        entry_premium=57.94, vwap=25_000.0, daily_vol=0.008, entry_bar=50, seed=5, return_paths=True,
    )
    r_off = mc_off.simulate(
        spot=25_200.0, strike=25_200.0, option_type="CE", days_to_expiry=0.26,
        entry_premium=57.94, vwap=25_000.0, daily_vol=0.008, entry_bar=50, seed=5, return_paths=True,
    )
    assert abs(float(r_pre["paths"]["premium"][0, 0].item()) - 57.94) < 1e-2
    assert float(r_pre["paths"]["spot"][14].mean().item()) < float(r_off["paths"]["spot"][14].mean().item()) - 50.0

    # At/after 14:35 (entry_bar=65..72): kmr=0 so OU detaches completely on 0-DTE
    r_late = mc_cut.simulate(
        spot=25_200.0, strike=25_200.0, option_type="CE", days_to_expiry=0.08,
        iv=0.14, vwap=25_000.0, daily_vol=0.008, entry_bar=65, seed=5, return_paths=True,
    )
    r_late_off = mc_off.simulate(
        spot=25_200.0, strike=25_200.0, option_type="CE", days_to_expiry=0.08,
        iv=0.14, vwap=25_000.0, daily_vol=0.008, entry_bar=65, seed=5, return_paths=True,
    )
    assert float((r_late["paths"]["spot"] - r_late_off["paths"]["spot"]).abs().max().item()) < 1e-2


def test_mcuda_vwap_min_weight_flag_prevents_late_freeze() -> None:
    import torch
    from simulator.mcuda import APEXConfig, EnhancedAPEXOptionMonteCarlo

    dev = "cuda" if torch.cuda.is_available() else "cpu"
    base = dict(
        n_paths=2_000,
        use_cuda_graph=False,
        ou_half_life_bars=3.0,
        hmm_p_range_stay=0.999999,
        hmm_trend_drift_sigma=0.0,
        hmm_range_vol_mult=1.0,
        hmm_trend_vol_mult=1.0,
        breakout_z=100.0,
        dynamic_vwap=True,
        jump_intensity_per_day=0.0,
        wall_drift_gamma=0.0,
        risk_free=0.0,
        expiry_ou_cutoff_bar=0,
    )
    mc_frozen = EnhancedAPEXOptionMonteCarlo(APEXConfig(vwap_min_weight=0.0, **base), device=dev)
    mc_floor = EnhancedAPEXOptionMonteCarlo(APEXConfig(vwap_min_weight=1.0 / 18.0, **base), device=dev)

    # Late bar 68, spot +350 above morning vwap=25000: b_eff>=1/18 adapts v faster toward 25350,
    # so OU pullback toward stale 25000 is materially smaller than frozen VWAP.
    kw = dict(spot=25_350.0, strike=25_350.0, option_type="CE", days_to_expiry=2.0,
              iv=0.14, vwap=25_000.0, daily_vol=0.008, entry_bar=58, seed=9, return_paths=True)
    s_frozen = float(mc_frozen.simulate(**kw)["paths"]["spot"][-1].mean().item())
    s_floor = float(mc_floor.simulate(**kw)["paths"]["spot"][-1].mean().item())
    assert s_floor > s_frozen + 15.0


def test_ev_parity_default_and_zero_ou_sync() -> None:
    import execution.analytics.ev_parity as evp

    for lbl, tr in evp._scenarios():
        res_def = evp.parity_report(lbl, tr, poll_seconds=4.0, truth_substeps=75, paths=20_000)
        assert res_def.get("verdict") == "AGREE"
        res_zou = evp.parity_report(
            lbl, tr, poll_seconds=4.0, truth_substeps=75, paths=20_000, zero_ou_trend=True
        )
        assert res_zou.get("verdict") != "DIVERGENT"


def test_mcuda_bridge_mode_flag_and_adverse_bgk() -> None:
    import math
    import torch
    from simulator.mcuda import APEXConfig, EnhancedAPEXOptionMonteCarlo

    assert APEXConfig().bridge_mode == "legacy"
    with pytest.raises(ValueError, match="bridge_mode"):
        APEXConfig(bridge_mode="invalid_mode")

    # Unit check: adverse-only BGK shifts adverse endpoint inward at poll=4s, leaving favorable endpoint untouched
    x_prev = torch.zeros(4, 5)
    x_curr = torch.zeros(4, 5)
    x_lo = torch.full((4, 5), -0.01)
    x_hi = torch.full((4, 5), +0.01)
    v_step = torch.full((4, 5), 0.0001)
    for is_ce in (True, False):
        x_adv, x_fav = EnhancedAPEXOptionMonteCarlo._apply_adverse_bgk_shift(
            x_lo, x_hi, x_prev, x_curr, v_step, torch.tensor(is_ce), 4.0
        )
        if is_ce:
            assert float(x_adv.mean()) > -0.01 and float(x_adv.max()) <= 0.0
            assert float((x_fav - x_hi).abs().max()) == 0.0
        else:
            assert float(x_adv.mean()) < +0.01 and float(x_adv.min()) >= 0.0
            assert float((x_fav - x_lo).abs().max()) == 0.0

    # CUDA-graph / eager execution of both ATM (O1) and OTM (sub5 fallback) in joint_o1 and substeps5
    dev = "cuda" if torch.cuda.is_available() else "cpu"
    for mode in ("joint_o1", "substeps5"):
        mc = EnhancedAPEXOptionMonteCarlo(
            APEXConfig(n_paths=2_000, executor_poll_seconds=4.0, bridge_mode=mode, use_cuda_graph=(dev == "cuda")),
            device=dev,
        )
        for strike in (25_000.0, 25_150.0):
            r = mc.simulate(
                spot=25_000.0,
                strike=strike,
                option_type="CE",
                days_to_expiry=2.0,
                iv=0.14,
                vwap=24_985.0,
                daily_vol=0.0075,
                entry_bar=3,
                seed=7,
            )
            assert math.isfinite(float(r["expected_value_inr"]))
            assert 0.0 <= float(r["p_loss_hard_stop"]) <= 1.0
            assert 0.0 <= float(r["p_win_target"]) <= 1.0


def test_mcuda_lifecycle_gap_below_parity() -> None:
    import torch
    from simulator.gpu_desk_mc import DeskConfig, DeskEngine
    from simulator.mcuda import APEXConfig, EnhancedAPEXOptionMonteCarlo

    dev = "cuda" if torch.cuda.is_available() else "cpu"
    common = dict(
        spot=25_000.0,
        strike=25_000.0,
        option_type="CE",
        days_to_expiry=2.0,
        iv=0.14,
        vwap=25_000.0,
        daily_vol=0.0085,
        lot_size=65,
        lots=1,
        target_pct=0.40,
        stop_loss_pct=0.20,
        entry_bar=3,
        seed=17,
    )
    z_mcfg = dict(
        n_paths=8_000,
        bridge_mode="legacy",
        use_cuda_graph=False,
        ou_half_life_bars=1e9,
        hmm_trend_drift_sigma=0.0,
        hmm_range_vol_mult=1.0,
        hmm_trend_vol_mult=1.0,
    )
    mc_4s = EnhancedAPEXOptionMonteCarlo(APEXConfig(executor_poll_seconds=4.0, **z_mcfg), device=dev)
    mc_300s = EnhancedAPEXOptionMonteCarlo(APEXConfig(executor_poll_seconds=300.0, **z_mcfg), device=dev)
    r_4s = mc_4s.simulate(**common)
    r_300s = mc_300s.simulate(**common)

    # 4s resting SL-L / poll scaling removes phantom full-bar gap_below slippage present at 300s.
    assert float(r_4s["expected_value_inr"]) > float(r_300s["expected_value_inr"])
    assert float(r_4s["cvar5_inr"]) > float(r_300s["cvar5_inr"])

    z_dcfg = dict(
        n_paths=8_000,
        use_cuda_graph=False,
        ou_half_life_bars=float("inf"),
        p_trend_day=0.0,
        trend_drift_sigma=0.0,
    )
    desk_ib = DeskEngine(DeskConfig(monitoring="intrabar", substeps=75, **z_dcfg), device=dev).simulate(**common)
    desk_bc = DeskEngine(DeskConfig(monitoring="bar_close", substeps=1, **z_dcfg), device=dev).simulate(**common)

    assert float(desk_ib["cvar5_inr"]) > float(desk_bc["cvar5_inr"])
    gap_4s_vs_ib = abs(float(r_4s["expected_value_inr"]) - float(desk_ib["expected_value_inr"]))
    gap_300s_vs_ib = abs(float(r_300s["expected_value_inr"]) - float(desk_ib["expected_value_inr"]))
    assert gap_4s_vs_ib < gap_300s_vs_ib
    assert gap_4s_vs_ib < 150.0
    assert abs(float(r_4s["p_loss_hard_stop"]) - float(desk_ib["p_hard_stop"])) < 0.03


def test_simulator_shared_primitives_and_config_guards() -> None:
    import math
    from simulator import gpu_desk_mc, mcuda

    # Both engines use one copy of the shared scalar maths (no silent divergence).
    assert gpu_desk_mc.black76_price_py is mcuda.black76_price_py
    assert gpu_desk_mc.implied_vol_black76 is mcuda.implied_vol_black76
    assert gpu_desk_mc._t_mixer is mcuda._t_mixer
    F, K, tau, iv, r = 25_015.0, 25_000.0, 2 / 365.0, 0.16, 0.06
    px = gpu_desk_mc.black76_price_py(F, K, tau, iv, 1, r)
    assert abs(gpu_desk_mc.implied_vol_black76(px, F, K, tau, 1, r) - iv) < 1e-5

    # Silent misuse of config fields must fail fast.
    bad_desk = [
        dict(ou_half_life_bars=-5.0), dict(partial_fraction=1.0), dict(partial_fraction=0.0),
        dict(jump_p_up=1.2), dict(iv_min=0.2, iv_max=0.1), dict(chase_slippage_pct=-0.01),
        dict(exec_slippage_pct=-0.01), dict(half_spread_floor_pct=-0.01),
    ]
    for kw in bad_desk:
        with pytest.raises(ValueError):
            gpu_desk_mc.DeskConfig(**kw)
    for kw in (dict(jump_p_up=0.0), dict(jump_p_up=1.0), dict(iv_min=0.2, iv_max=0.1),
               dict(base_slippage_pct=-0.01), dict(lpp_chase_penalty_pct=-0.01)):
        with pytest.raises(ValueError):
            mcuda.APEXConfig(**kw)


def test_account_risk_trade_dependence_stress() -> None:
    import torch
    from simulator.gpu_desk_mc import DeskConfig, DeskEngine

    eng = DeskEngine(DeskConfig(n_paths=8, use_cuda_graph=False), device="cpu")
    nets = [torch.tensor([1500.0, -40_000.0], dtype=torch.float64)]  # one winning path, one ruinous path
    iid = eng.account_risk(nets, capital=50_000.0, n_trades=5, n_seq=20_000, ruin_equity=25_000.0, seed=7)
    persistent = eng.account_risk(nets, capital=50_000.0, n_trades=5, n_seq=20_000, ruin_equity=25_000.0,
                                  seed=7, iid_trades=False)
    assert 0.90 < iid["p_ruin"] < 0.99        # 1 - 0.5^5 = 0.969 independent draws
    assert 0.45 < persistent["p_ruin"] < 0.55  # one path per sequence -> 50% ruin
    assert eng.account_risk(nets, capital=50_000.0, n_trades=5, n_seq=20_000, ruin_equity=25_000.0,
                            seed=7) == iid   # default stays i.i.d.


def test_simulate_invariants_both_engines() -> None:
    import math
    from simulator.gpu_desk_mc import DeskConfig, DeskEngine, REASON_NAMES
    from simulator.mcuda import APEXConfig, EnhancedAPEXOptionMonteCarlo, REASON_NAMES as APEX_REASONS

    assert REASON_NAMES == APEX_REASONS
    trade = dict(spot=25_000.0, strike=25_000.0, option_type="CE", days_to_expiry=2.0,
                 iv=0.14, daily_vol=0.0075, entry_bar=3, lots=1)
    desk = DeskEngine(DeskConfig(n_paths=1000, use_cuda_graph=False), device="cpu").simulate(**trade, seed=5)
    apex = EnhancedAPEXOptionMonteCarlo(APEXConfig(n_paths=1000, use_cuda_graph=False), device="cpu").simulate(
        **trade, seed=5)
    for name, res in (("desk", desk), ("apex", apex)):
        probs = [float(res[f"p_{n}"]) for n in REASON_NAMES]
        assert all(0.0 <= p <= 1.0 for p in probs), name
        assert abs(sum(probs) - 1.0) < 1e-5, (name, sum(probs))
        assert math.isfinite(float(res["expected_value_inr"]))
        assert float(res["p_partial_booked"]) == 0.0       # lots=1 skips partial booking
        assert math.isfinite(float(res["entry_delta"])) and math.isfinite(float(res["entry_theta_per_5min"]))
        assert float(res["entry_premium"]) > 0.0


def test_fit_execution_calibrates_engine_slippage_fields() -> None:
    import numpy as np
    from simulator.desk_calibrate import fit_execution, fit_stop_slippage, load_fills_csv

    rng = np.random.default_rng(11)
    n = 3000
    trigger = np.full(n, 80.0)
    gap = rng.random(n) < 0.08
    total = 0.002 + 0.003 + rng.normal(0.0, 0.001, n)            # half-spread 0.2% + exec 0.3%
    total[gap] = 0.03 + 0.005 + 0.025 + rng.normal(0.0, 0.002, int(gap.sum()))
    fill = trigger * (1.0 - total)
    out = fit_execution(trigger, fill, buffer_pct=0.03, half_spread_pct=0.002)
    assert abs(out["exec_slippage_pct"] - 0.003) < 0.0002
    assert abs(out["chase_slippage_pct"] - 0.025) < 0.002
    assert abs(out["p_gap_through"] - 0.08) < 0.02
    assert out["n_fills"] == n and out["n_gap"] > 0
    assert fit_stop_slippage(trigger, fill, 0.03, 0.002)["exec_slippage_pct"] == out["exec_slippage_pct"]

    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "fills.csv"
        p.write_text("Trigger,Fill,Half_Spread_Pct\n100,99.5,0.002\n100,97.0,0.002\n")
        loaded = load_fills_csv(str(p))
        assert len(loaded["trigger"]) == 2 and loaded["half_spread_pct"] == 0.002


def test_cuda_graph_seeded_calls_are_reproducible_across_first_and_cached_run() -> None:
    import torch
    from simulator.gpu_desk_mc import DeskConfig, DeskEngine
    from simulator.mcuda import APEXConfig, EnhancedAPEXOptionMonteCarlo

    if not torch.cuda.is_available():
        pytest.skip("CUDA graph determinism test needs CUDA")

    desk_trade = dict(spot=25_000.0, strike=25_000.0, option_type="CE", days_to_expiry=2.0,
                      iv=0.16, daily_vol=0.0075, entry_bar=3)
    de = DeskEngine(DeskConfig(n_paths=2000, use_cuda_graph=True), device="cuda")
    try:
        a = de.simulate(**desk_trade, seed=42)
        b = de.simulate(**desk_trade, seed=42)
        assert a["graph_mode"] and b["graph_mode"]
        assert a["expected_value_inr"] == b["expected_value_inr"]
        assert a["cvar5_inr"] == b["cvar5_inr"]
        c = de.simulate(**desk_trade, seed=43)
        assert c["expected_value_inr"] != a["expected_value_inr"]
        u1 = de.simulate(**desk_trade)
        u2 = de.simulate(**desk_trade)
        assert u1["expected_value_inr"] != u2["expected_value_inr"]
    finally:
        de.release()

    apex_trade = dict(spot=25_000.0, strike=25_000.0, option_type="CE", days_to_expiry=2.0,
                      iv=0.14, daily_vol=0.0075, entry_bar=3)
    mc = EnhancedAPEXOptionMonteCarlo(APEXConfig(n_paths=2000, use_cuda_graph=True), device="cuda")
    try:
        x = mc.simulate(**apex_trade, seed=42)
        y = mc.simulate(**apex_trade, seed=42)
        assert x["graph_mode"] and y["graph_mode"]
        assert x["expected_value_inr"] == y["expected_value_inr"]
        assert mc.simulate(**apex_trade, seed=43)["expected_value_inr"] != x["expected_value_inr"]
    finally:
        mc.release()


def test_analyze_symbol_setup_uses_scalp_target_for_monte_carlo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Radar/Inspect MC must simulate the real ScalpTgt (+12-20%) instead of hardcoded 35% moonshots."""
    _patch_runtime_paths(monkeypatch, tmp_path)
    cockpit = _make_test_cockpit(tmp_path, now_dt=datetime(2026, 12, 29, 10, 30, tzinfo=IST))
    captured: List[Dict[str, Any]] = []

    def _spy_mc(**kwargs: Any) -> Dict[str, Any]:
        captured.append(kwargs)
        return {
            "status": "OK",
            "expected_value_inr": -42.0,
            "ev_0drift_inr": -42.0,
            "p_win_target": 32.0,
            "target_pct_used": round(float(kwargs.get("target_pct") or 0.35), 4),
        }

    monkeypatch.setattr(cockpit, "_run_option_monte_carlo", _spy_mc)
    setup = cockpit.analyze_symbol_setup("NIFTY")
    assert setup is not None and setup.get("scalp_plan") is not None
    assert captured, "Expected _run_option_monte_carlo to be called"
    used_tgt = float(captured[0]["target_pct"])
    used_sl = float(captured[0]["stop_loss_pct"])
    assert 0.03 <= used_tgt < 0.30, f"Expected ScalpTgt-calibrated target_pct (<0.30), got {used_tgt}"
    assert 0.04 <= used_sl <= 0.65
