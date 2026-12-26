#!/usr/bin/env python3
"""Tests for Step 3 Commit H: bounded COIL->ABSORB->IGNITE->FIRE Ignition Script DSL."""
from __future__ import annotations

from execution.trade.ignition_dsl import IgnitionScript, IgnitionStateMachine


def _base_script(**overrides) -> IgnitionScript:
    kw = dict(
        script_id="IGN-NIFTY-01",
        symbol="NIFTY",
        direction="CE",
        contract="NIFTY27JAN25450CE",
        lots=1,
        max_ask_price=145.0,
        stop_loss_option=120.0,
        spot_stop_loss=25380.0,
        target_option=185.0,
        coil_range_max_pts=18.0,
        absorb_min_ofi_norm=0.25,
        ignite_condition="GTE",
        ignite_trigger=25440.0,
        abort_spot=25390.0,
        dwell_polls=2,
        cusum_drift=0.05,
        cusum_threshold=0.40,
        ttl_s=600.0,
        cooldown_s=120.0,
        thesis="Coiled breakout above 25440 with absorbed futures bids; invalidation below 25390.",
        created_ts=1000.0,
    )
    kw.update(overrides)
    return IgnitionScript(**kw)


def test_full_coil_absorb_ignite_shadow_fire_and_idempotency() -> None:
    sm = IgnitionStateMachine()
    sc = _base_script()
    assert sc.shadow_only is True

    # IDLE -> COIL
    r1 = sm.step(sc, spot=25425.0, recent_range_pts=12.0, ofi_norm=0.05, option_ask=135.0, now_ts=1004.0)
    assert r1["state"] == "COIL"

    # COIL -> ABSORB
    r2 = sm.step(sc, spot=25432.0, recent_range_pts=13.0, ofi_norm=0.32, option_ask=138.0, now_ts=1008.0)
    assert r2["state"] == "ABSORB"

    # ABSORB -> IGNITE (dwell=1, cusum=0.30)
    r3 = sm.step(sc, spot=25441.0, recent_range_pts=14.0, ofi_norm=0.35, option_ask=141.0, now_ts=1012.0)
    assert r3["state"] == "IGNITE"

    # Ask above cap blocks fire without burning idempotency
    r_ask = sm.step(sc, spot=25442.0, recent_range_pts=14.0, ofi_norm=0.35, option_ask=150.0, now_ts=1016.0)
    assert r_ask["event"] == "WAIT_ASK"
    assert sc.fired_once is False

    # Ask returns inside cap -> SHADOW_FIRE with idempotency key + shadow entry_timing diagnostics
    spot_hist = [25410.0 + i * 0.8 + ((-1) ** i) * 1.5 for i in range(40)]
    r4 = sm.step(
        sc,
        spot=25443.0,
        recent_range_pts=14.0,
        ofi_norm=0.35,
        option_ask=143.0,
        now_ts=1020.0,
        spot_history=spot_hist,
        atr_5m=14.0,
    )
    assert r4["event"] == "SHADOW_FIRE"
    assert r4["idempotency_key"] == "IGN-NIFTY-01:FIRE:1"
    assert sc.fired_once is True
    assert r4["entry_timing_shadow"]["shadow_only"] is True
    assert r4["entry_timing_shadow"]["reclaim_jumps_j"] == 0
    assert r4["entry_timing_shadow"]["vr_midquote"]["status"] == "ok"

    # Second tick cannot double-fire
    r5 = sm.step(sc, spot=25450.0, recent_range_pts=10.0, ofi_norm=0.80, option_ask=144.0, now_ts=1024.0)
    assert r5["event"] == "NO_OP_TERMINAL"


def test_abort_ttl_validation_and_cooldown() -> None:
    sm = IgnitionStateMachine()
    bad = _base_script(dwell_polls=1)
    r_bad = sm.step(bad, spot=25420.0, recent_range_pts=10.0, ofi_norm=0.3, option_ask=140.0, now_ts=1004.0)
    assert r_bad["event"] == "ABORTED" and r_bad["reason"] == "DWELL_POLLS_MIN_2"

    sc = _base_script()
    r_ab = sm.step(sc, spot=25385.0, recent_range_pts=10.0, ofi_norm=0.5, option_ask=120.0, now_ts=1004.0)
    assert r_ab["event"] == "ABORTED" and "ABORT_SPOT_BREACHED" in r_ab["reason"]

    # Cooldown prevents immediate re-arm firing on same symbol
    sc2 = _base_script(script_id="IGN-NIFTY-02", cusum_threshold=0.20)
    sm.step(sc2, spot=25425.0, recent_range_pts=10.0, ofi_norm=0.0, option_ask=135.0, now_ts=1010.0)
    sm.step(sc2, spot=25432.0, recent_range_pts=10.0, ofi_norm=0.40, option_ask=138.0, now_ts=1014.0)
    sm.step(sc2, spot=25441.0, recent_range_pts=10.0, ofi_norm=0.40, option_ask=140.0, now_ts=1018.0)
    r_blk = sm.step(sc2, spot=25442.0, recent_range_pts=10.0, ofi_norm=0.40, option_ask=140.0, now_ts=1022.0)
    assert r_blk["event"] == "BLOCKED_COOLDOWN"

    sc_exp = _base_script(script_id="IGN-NIFTY-03")
    r_exp = sm.step(sc_exp, spot=25425.0, recent_range_pts=10.0, ofi_norm=0.0, option_ask=135.0, now_ts=1700.0)
    assert r_exp["event"] == "EXPIRED"
