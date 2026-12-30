#!/usr/bin/env python3
"""
Read-Only AI CIO Operational Shortcut CLI (`preflight` | `pulse` | `sl-audit`).

Strictly non-mutating diagnostic and deterministic math helper for the External AI CIO.
Never places orders, never modifies SQLite trades/SLs, and never mutates armed triggers.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional

try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:  # pragma: no cover
    IST = timezone.utc

EXECUTION_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = EXECUTION_DIR.parent
REPO_ROOT = PROJECT_ROOT.parent

for _p in (str(REPO_ROOT), str(PROJECT_ROOT), str(EXECUTION_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import execution.trade.armed_triggers as armed_triggers  # noqa: E402
from execution.trade.broker_execution import parse_option_strike, round_nse_tick  # noqa: E402
from execution.analytics.greeks_gex import FrontierAnalyticsEngine, effective_dte_days  # noqa: E402
from execution.trade.paper_ledger import AIPaperLedger  # noqa: E402
import execution.data.screener_bridge as screener_bridge  # noqa: E402
import execution.core.trading_calendar as trading_calendar  # noqa: E402
from execution.analytics.position_math import (  # noqa: E402
    adverse_option_move_pts,
    estimate_scalp_target_plan,
    estimate_spread_margin_inr,
    one_sigma_option_move_pts,
    spot_sigma_15m_from_atr,
)
from execution.cockpit.trader_cockpit import INDEX_UNDERLYINGS, TraderCockpit, check_alerts, get_cockpit  # noqa: E402


def _parse_iso_utc(raw_ts: Optional[str]) -> Optional[datetime]:
    if not raw_ts:
        return None
    try:
        dt = datetime.fromisoformat(str(raw_ts))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _compute_minutes_open(entry_ts: Optional[str], now_dt: datetime) -> Optional[float]:
    opened = _parse_iso_utc(entry_ts)
    if opened is None:
        return None
    ref = now_dt if now_dt.tzinfo is not None else now_dt.replace(tzinfo=timezone.utc)
    return round(max(0.0, (ref - opened).total_seconds() / 60.0), 1)


def _check_guardian_heartbeat() -> Dict[str, Any]:
    hb_path = EXECUTION_DIR / "runtime" / "guardian_heartbeat.json"
    pid_path = EXECUTION_DIR / "runtime" / "guardian.pid"
    running_pid: Optional[int] = None
    if pid_path.exists():
        try:
            pid = int(pid_path.read_text(encoding="utf-8").strip())
            import os
            os.kill(pid, 0)
            running_pid = pid
        except Exception:
            running_pid = None

    hb_age_s: Optional[float] = None
    hb_phase: Optional[str] = None
    if hb_path.exists():
        try:
            data = json.loads(hb_path.read_text(encoding="utf-8"))
            ts = float(data.get("ts") or 0.0)
            if ts > 0:
                hb_age_s = round(max(0.0, datetime.now(timezone.utc).timestamp() - ts), 1)
            hb_phase = data.get("phase")
        except Exception:
            pass

    return {
        "guardian_running": running_pid is not None,
        "guardian_pid": running_pid,
        "heartbeat_age_s": hb_age_s,
        "heartbeat_phase": hb_phase,
    }


def _check_cuda_status() -> Dict[str, Any]:
    try:
        import torch
        avail = bool(torch.cuda.is_available())
        name = torch.cuda.get_device_name(0) if avail else None
        return {"available": avail, "device": name}
    except Exception as exc:
        return {"available": False, "device": None, "error": str(exc)}


def run_preflight(
    cockpit: Optional[TraderCockpit] = None,
    check_cuda: bool = True,
) -> Dict[str, Any]:
    """Runs read-only pre-market health & authority verification."""
    cp = cockpit or get_cockpit()
    auth = cp.get_trading_authority()
    bridge_sess: Dict[str, Any] = {}
    if hasattr(cp.bridge, "get_kite_session"):
        try:
            bridge_sess = cp.bridge.get_kite_session() or {}
        except Exception as exc:
            bridge_sess = {"valid": False, "error": str(exc)}

    screener = screener_bridge.is_bridge_running()
    guardian = _check_guardian_heartbeat()
    triggers = armed_triggers.list_triggers(active_only=True)
    cuda = _check_cuda_status() if check_cuda else {"available": None, "device": "SKIPPED"}
    calendar = trading_calendar.freshness()

    dhan_info: Dict[str, Any] = {"configured": False, "valid": False, "token_verified": False, "is_today": False}
    dhan_feed = getattr(cp, "dhan_feed", None)
    if dhan_feed is not None:
        try:
            dhan_info = dict(dhan_feed.session_status())
            prof = None
            funds = None
            if dhan_info.get("valid"):
                prof = dhan_feed.fetch_profile()
                if prof:
                    dhan_info.update({
                        "token_verified": True,
                        "fno_active": prof.get("fno_active"),
                        "segments": prof.get("segments"),
                        "data_plan": prof.get("data_plan"),
                        "data_validity": prof.get("data_validity"),
                    })
                    if hasattr(dhan_feed, "fetch_fundlimit"):
                        funds = dhan_feed.fetch_fundlimit() or {}
                        dhan_info["available_balance_inr"] = funds.get("available_balance")
                    if hasattr(dhan_feed, "_ensure_scrip_index"):
                        dhan_info["scrip_master_ready"] = bool(
                            dhan_feed._ensure_scrip_index(allow_download=True)
                        )
                else:
                    # Do not report valid=True when /v2/profile rejects the token (e.g. DH-906).
                    dhan_info["valid"] = False
                    dhan_info["token_verified"] = False
            if hasattr(dhan_feed, "get_iv_cache_meta"):
                iv_meta = dhan_feed.get_iv_cache_meta("NIFTY")
                dhan_info["nifty_ivr_sessions"] = int(iv_meta.get("sessions") or 0)
                dhan_info["nifty_ivr_last_date"] = iv_meta.get("last_date")
                dhan_info["nifty_ivr_age_days"] = iv_meta.get("age_days")
                dhan_info["nifty_ivr_stale"] = bool(iv_meta.get("stale", True))
            else:
                dhan_info["nifty_ivr_sessions"] = len(dhan_feed.get_cached_iv_history("NIFTY"))
        except Exception as exc:
            dhan_info = {"configured": True, "valid": False, "token_verified": False, "error": str(exc)}

    report = {
        "status": "OK",
        "checked_at_ist": datetime.now(IST).isoformat(),
        "kite_session": {
            "valid": bool(
                bridge_sess.get("valid")
                or (bridge_sess.get("access_token") and bridge_sess.get("api_key"))
            ),
            "is_today": bool(
                bridge_sess.get("is_today")
                or bridge_sess.get("date") == datetime.now(IST).date().isoformat()
            ),
            "user_id": bridge_sess.get("user_id"),
            "date": bridge_sess.get("date"),
        },
        "dhan_session": dhan_info,
        "guardian": guardian,
        "screener_bridge": screener,
        "cuda": cuda,
        "armed_triggers_count": len(triggers),
        "market_calendar": calendar,
        "authority": auth,
    }
    if calendar["stale"]:
        # A stale calendar eventually picks the wrong expiry day, so preflight must not
        # report a green board on dates nobody has confirmed.
        report["status"] = "STALE"
    report["formatted_text"] = _format_preflight_text(report)
    return report


def _format_preflight_text(rep: Dict[str, Any]) -> str:
    ks = rep["kite_session"]
    ds = rep.get("dhan_session") or {}
    gd = rep["guardian"]
    sc = rep["screener_bridge"]
    cu = rep["cuda"]
    cg = rep["market_calendar"]
    au = rep["authority"]
    bg = au["budget"]
    sess = au["session"]
    st = au["state"]
    cool_tag = " [COOLDOWN_30M_ACTIVE]" if bg.get("cooldown_active") else ""
    auto_trail_tag = "on" if au.get("guardian_auto_trail_enabled") else "off"
    lines = [
        f"=== PREFLIGHT ({sess['date_ist']} {sess['hhmm_ist']} IST | {sess['phase']} | {sess['expiry_regime']}) ===",
        f"Authority: {au['execution_authority_mode']} | Venue={au['venue']} ({au['product']}) | LiveBroker={au.get('live_broker', 'dhan')} | AutoTrail={auto_trail_tag} | EOD={sess['eod_square_off_hhmm']} | Cutoff={sess['entry_cutoff_hhmm']}",
        f"KiteSession: valid={ks['valid']} is_today={ks['is_today']} date={ks['date']} user={ks['user_id']}",
    ]
    if ds.get("configured"):
        bal_s = f" avail=₹{ds['available_balance_inr']:.2f}" if ds.get("available_balance_inr") is not None else ""
        iv_last = ds.get("nifty_ivr_last_date")
        iv_tag = f"(last={iv_last}{',STALE' if ds.get('nifty_ivr_stale') else ''})" if iv_last else ""
        lines.append(
            f"DhanSession: valid={ds.get('valid')} tokenVerified={ds.get('token_verified', False)} is_today={ds.get('is_today')} date={ds.get('date')} "
            f"dataPlan={ds.get('data_plan')} fno_active={ds.get('fno_active')}{bal_s} niftyIVR={ds.get('nifty_ivr_sessions', 0)}d{iv_tag}"
        )
    lines.extend([
        f"Calendar: as_of={cg['as_of']} age={cg['age_days']}d max={cg['max_age_days']}d stale={cg['stale']} ({cg['reason']})",
        f"Daemons: Guardian={'RUNNING' if gd['guardian_running'] else 'STOPPED'} (hb_age={gd['heartbeat_age_s']}s) | Screener(:8776)={sc.get('running')} | CUDA={cu.get('available')} ({cu.get('device')})",
        f"Budget: Demat=₹{bg['demat_budget_inr']:.0f} | Tier1=₹{bg['tier_1_super_setup_budget_inr']:.0f} | MaxRisk/Trade=₹{bg['max_single_trade_risk_inr']:.0f} | MaxPos={bg['max_concurrent_positions']} | Halt=₹{bg['daily_drawdown_hard_halt_inr']:.0f}",
        f"State: OpenPos={st['open_positions_count']} ({st['open_symbols']}) | ArmedTriggers={rep['armed_triggers_count']} | CombinedPnL=₹{bg.get('combined_daily_pnl_inr', bg['today_realized_pnl_inr']):+.2f} | Streak={bg.get('today_consecutive_losses', 0)} | Halted={bg['drawdown_halted']}{cool_tag} | TelemetryOpen={st['telemetry_open_symbols']}",
    ])
    return "\n".join(lines)


def run_pulse(
    cockpit: Optional[TraderCockpit] = None,
    mark_read: bool = False,
    force_briefing: bool = False,
) -> Dict[str, Any]:
    """Produces a compact active-trade management digest combining portfolio, alerts, and live flow."""
    cp = cockpit or get_cockpit()
    now_dt = cp._current_ist() or datetime.now(timezone.utc).astimezone(IST)
    portfolio = cp.get_portfolio_status()
    alerts = check_alerts(mark_read=mark_read, limit=5)
    briefing = cp.build_briefing(top_n=4, force_refresh=force_briefing, max_cache_age_s=25.0)

    finalists_by_sym = {
        str(item.get("symbol") or "").upper(): item
        for item in (briefing.get("all_finalists") or [])
    }

    open_enriched: List[Dict[str, Any]] = []
    for trade in portfolio.get("open_trades") or []:
        und = str(trade.get("underlying") or "").upper()
        setup = finalists_by_sym.get(und)
        if setup is None and und:
            setup = cp.analyze_symbol_setup(und)
        sens = (setup or {}).get("sensibull") or {}
        gex = (setup or {}).get("gex_nuvama") or {}
        tech = (setup or {}).get("technicals") or {}
        minutes_open = _compute_minutes_open(trade.get("entry_timestamp"), now_dt)
        open_enriched.append({
            **trade,
            "minutes_open": minutes_open,
            "setup_snapshot": {
                "vwap": (setup or {}).get("vwap"),
                "ema_9": tech.get("ema_9"),
                "ema_20": tech.get("ema_20"),
                "ema_40": tech.get("ema_40"),
                "z_vwap": tech.get("z_vwap"),
                "spot_l1_imb": tech.get("spot_l1_imb"),
                "call_wall": sens.get("call_wall"),
                "put_wall": sens.get("put_wall"),
                "call_headroom_atr": sens.get("call_headroom_atr"),
                "put_headroom_atr": sens.get("put_headroom_atr"),
                "ce_state": sens.get("ce_state"),
                "pe_state": sens.get("pe_state"),
                "gex_regime": gex.get("gex_regime"),
                "max_pain": sens.get("max_pain"),
            },
        })

    realized = float(portfolio.get("today_realized_pnl_inr") or 0.0)
    unrealized = float(portfolio.get("total_unrealized_pnl_inr") or 0.0)
    combined_pnl = round(realized + unrealized, 2)
    daily_limit = float(cp.policy.daily_loss_limit_inr)

    report = {
        "status": "OK",
        "timestamp_ist": now_dt.isoformat(),
        "session": briefing.get("session") or {},
        "telemetry_macro": briefing.get("telemetry_macro") or {},
        "six_generals": briefing.get("six_generals") or {},
        "market_breadth": briefing.get("market_breadth") or {},
        "pnl": {
            "today_realized_pnl_inr": realized,
            "total_unrealized_pnl_inr": unrealized,
            "combined_daily_pnl_inr": combined_pnl,
            "daily_loss_limit_inr": -daily_limit,
            "cooldown_half_limit_inr": round(-daily_limit * 0.5, 2),
            "remaining_budget_inr": portfolio.get("remaining_budget_inr"),
            "today_consecutive_losses": portfolio.get("today_consecutive_losses", 0),
            "minutes_since_last_loss": portfolio.get("minutes_since_last_loss"),
            "cooldown_active": bool(portfolio.get("cooldown_active")),
            "drawdown_halted": bool(portfolio.get("drawdown_halted")),
        },
        "open_trades": open_enriched,
        "armed_triggers": portfolio.get("armed_triggers") or [],
        "armed_exits": portfolio.get("armed_exits") or [],
        "recent_alerts": alerts.get("alerts") or [],
        "unread_alerts": alerts.get("unread_count", 0),
    }
    report["formatted_text"] = _format_pulse_text(report)
    return report


def _format_exit_rule_tag(rule: Dict[str, Any]) -> str:
    parts: List[str] = []
    if rule.get("target_option") is not None:
        parts.append(f"opt>={rule['target_option']}")
    if rule.get("spot_target") is not None and rule.get("spot_condition"):
        parts.append(f"{rule['spot_condition']}_{rule['spot_target']}")
    if rule.get("activate_profit_inr") is not None:
        gb_pct = int(round(float(rule.get("giveback_pct") or 0.40) * 100.0))
        st = "ARMED" if rule.get("_giveback_armed") else f"arm>=₹{int(round(float(rule['activate_profit_inr'])))}"
        parts.append(f"gb{gb_pct}%({st})")
    return f"{rule.get('exit_id')} #{rule.get('trade_id')}:{rule.get('action')}[{','.join(parts)}]"


def _format_pulse_text(rep: Dict[str, Any]) -> str:
    sess = rep["session"]
    dm = rep["telemetry_macro"]
    gen = rep["six_generals"]
    mb = rep["market_breadth"]
    pnl = rep["pnl"]
    is_exp = bool(sess.get("is_expiry_day"))
    stag_limit = 25 if is_exp else 45

    ofi = dm.get("nifty_fut_ofi_z") if dm.get("pulse_fresh") else (dm.get("dhan_ofi_status") or "OFI_OFFLINE")
    risk_tag = " [HALTED]" if pnl.get("drawdown_halted") else (" [COOLDOWN_30M_ACTIVE]" if pnl.get("cooldown_active") else "")
    lines = [
        f"=== LIVE PULSE ({sess.get('hhmm_ist')} IST | {sess.get('phase')} | {sess.get('expiry_regime')} | EOD={sess.get('eod_square_off_hhmm')}) ===",
        f"Flow: Generals={gen.get('regime')} ({gen.get('weighted_avg_chg_pct')}% | VWAP {gen.get('above_vwap_count')}) | Breadth={mb.get('advances', 0)}A/{mb.get('declines', 0)}D (AD={mb.get('ad_ratio')}) | VIX={dm.get('india_vix')} | PulseFresh={dm.get('pulse_fresh')} OFI_Z={ofi}",
        f"PnL: Realized=₹{pnl['today_realized_pnl_inr']:+.2f} | Unr=₹{pnl['total_unrealized_pnl_inr']:+.2f} | Combined=₹{pnl['combined_daily_pnl_inr']:+.2f} (50% Cool={pnl['cooldown_half_limit_inr']:.0f}, Halt={pnl['daily_loss_limit_inr']:.0f}) | Streak={pnl.get('today_consecutive_losses', 0)} | RemCap=₹{pnl['remaining_budget_inr']}{risk_tag}",
    ]

    trades = rep["open_trades"]
    if not trades:
        lines.append("OpenTrades: NONE")
    for t in trades:
        tg = t.get("trailing_guidance") or {}
        ss = t.get("setup_snapshot") or {}
        m_open = t.get("minutes_open")
        stag_flag = " [STAGNATION_CHECK]" if (m_open is not None and m_open >= stag_limit and float(t.get("unrealized_pct") or 0.0) < 15.0) else ""
        lines.append(
            f"Trade #{t['trade_id']} {t['symbol']} ({t['direction']} x{t['lots']}|qty={t['quantity']}) open={m_open}m{stag_flag}"
        )
        lines.append(
            f"  Px: entry=₹{t['entry_price']} mark(bid)=₹{t['live_mark']} PnL=₹{t['unrealized_pnl_inr']:+.2f} ({t['unrealized_pct']:+.2f}%) | SL=₹{t['stop_loss']} Target=₹{t['target']} | Spot={t.get('live_spot')} SpotSL={t.get('spot_stop_loss')}"
        )
        lines.append(
            f"  TrailCtx: ATR15m={tg.get('atr_15m')} Δ={tg.get('delta_eff')} Spread=₹{tg.get('spread_width')} Cushion=₹{tg.get('atr_cushion')} | BE_Unlocked={tg.get('breakeven_unlocked')} (need>=₹{tg.get('required_breakeven_mark')}) Avoid={tg.get('entry_avoid_band')} | SafeMaxSL={tg.get('safe_max_trail_sl')} SafeSpotSL={tg.get('safe_max_spot_sl')} ChandSL={tg.get('chandelier_max_sl')} Step50={tg.get('max_trail_step')}"
        )
        lines.append(
            f"  Structure: VWAP={ss.get('vwap')} E9/20/40={ss.get('ema_9')}/{ss.get('ema_20')}/{ss.get('ema_40')} Zvw={ss.get('z_vwap')} L1Imb={ss.get('spot_l1_imb')} | PutW={ss.get('put_wall')}({ss.get('put_headroom_atr')}ATR) CallW={ss.get('call_wall')}({ss.get('call_headroom_atr')}ATR) | CE={ss.get('ce_state')} PE={ss.get('pe_state')} | GEX={ss.get('gex_regime')}"
        )
        pmn = t.get("position_math") or {}
        if pmn.get("status") == "OK":
            budget = pmn.get("theta_budget_minutes")
            hor_m = float(pmn.get("horizon_minutes") or 0.0)
            ev_part = (
                f"EV@0drift({int(round(hor_m))}m)=₹{pmn['ev_hold_inr']:+.0f} (need vs have {pmn['p_first_required']:.2f}/{pmn['p_first_target']:.2f}, gap {pmn['conviction_gap_pct']:+.1f}pts) | "
                if 0.0 < hor_m < 300.0
                else ""
            )
            lines.append(
                f"  Hold: {ev_part}Theta=₹{pmn['theta_burn_inr_per_hour']:.0f}/h budget={budget if budget is not None else 'n/a'}m"
                f" | 1σ=₹{pmn['one_sigma_option_move_pts']} SL/σ={pmn['stop_distance_in_noise_units']}"
                f" Tgt={pmn['distance_to_target_atr']}ATR R={pmn['r_multiple_open']:+.2f}"
                + (f" Giveback={pmn['giveback_from_peak_pct']}%" if pmn.get("giveback_from_peak_pct") is not None else "")
            )
            dyn = pmn.get("dynamic_exit_shadow") or {}
            if dyn.get("shadow_only"):
                lines.append(
                    f"  DynShadow: chi={dyn.get('chi')}({dyn.get('carry_regime')}) "
                    f"keepLots={dyn.get('recommended_keep_lots')}/{dyn.get('n_open_lots')} "
                    f"cusumTrailSL=₹{dyn.get('shadow_trail_sl')} hint={dyn.get('shadow_hint')}"
                )

    trgs = rep["armed_triggers"]
    lines.append(f"ArmedTriggers ({len(trgs)}): " + (", ".join(f"{x['trigger_id']} {x['contract']} ({x['spot_condition']} {x['spot_trigger']}, maxAsk=₹{x.get('max_ask_price')})" for x in trgs) if trgs else "NONE"))
    ex_rules = rep.get("armed_exits") or []
    lines.append(f"ArmedExits ({len(ex_rules)}): " + (", ".join(_format_exit_rule_tag(x) for x in ex_rules) if ex_rules else "NONE"))
    alerts = rep["recent_alerts"]
    if alerts:
        latest = alerts[-1]
        lines.append(f"Alerts(unread={rep['unread_alerts']}): latest=[{latest.get('level')}] {latest.get('code')}: {latest.get('message')}")
    return "\n".join(lines)


def _compute_sl_cushion_and_viability(
    entry_px: float,
    spread_w: float,
    delta_eff: float,
    spot: float,
    spot_sl: float,
    atr_15m: float,
    lots: int,
    lot_sz: int,
    direction: str,
    policy: Any,
    max_loss_frac: float = 0.65,
    option_atr_15m_override: Optional[float] = None,
) -> Dict[str, Any]:
    """Shared SL/ATR cushion/risk math aligned deterministically with broker_execution.compute_trail_context."""
    atr_mult = float(getattr(policy, "atr_trail_multiple", 1.25))
    spread_mult = float(getattr(policy, "microstructure_spread_multiple", 2.0))
    is_ce = direction.upper() == "CE"
    spot_sl_valid = (spot_sl < spot) if (spot > 0 and is_ce) else ((spot_sl > spot) if spot > 0 else True)

    if option_atr_15m_override is not None and option_atr_15m_override > 0:
        opt_atr_15m = round(max(spread_w, float(option_atr_15m_override)), 2)
    elif atr_15m > 0:
        opt_atr_15m = round(max(spread_w, atr_15m * delta_eff), 2)
    else:
        opt_atr_15m = round(max(spread_w, entry_px * 0.05), 2)
    atr_cushion = round(max(atr_mult * opt_atr_15m, spread_mult * spread_w), 2)
    delta_sl_pts = round(delta_eff * abs(spot - spot_sl), 2) if spot_sl_valid else 0.0
    required_room = max(atr_cushion, delta_sl_pts)
    raw_sl = entry_px - required_room
    rec_sl = round_nse_tick(max(0.05, raw_sl))
    sl_viable = bool(spot_sl_valid and entry_px > 0 and raw_sl > 0.05 and (required_room <= entry_px * max_loss_frac))
    risk_per_share = round(max(0.05, entry_px - rec_sl), 2)
    qty = int(lots) * int(lot_sz)
    return {
        "spot_sl_valid": spot_sl_valid,
        "option_atr_15m": opt_atr_15m,
        "atr_cushion": atr_cushion,
        "spot_sl_delta_pts": delta_sl_pts,
        "recommended_sl": rec_sl,
        "sl_viable": sl_viable,
        "risk_per_share": risk_per_share,
        "max_risk_inr": round(risk_per_share * qty, 2),
        "ticket_inr": round(entry_px * qty, 2),
    }


def _calibrate_contract(
    contract: Dict[str, Any],
    spot: float,
    spot_sl: float,
    atr_15m: float,
    dte_days: float,
    lots: int,
    policy: Any,
    wall_room_pts: Optional[float] = None,
) -> Dict[str, Any]:
    entry_ask = float(contract.get("premium") or 0.0)
    spread_w = float(contract.get("spread_pts") or 0.0)
    lot_sz = int(contract.get("lot_size") or 1)
    strike_val = float(contract.get("strike") or 0.0)
    direction = str(contract.get("direction") or "CE").upper()
    is_ce = direction == "CE"

    delta_abs = abs(float(contract.get("delta") or 0.50))
    eff_dte = max(0.02, float(dte_days if dte_days is not None else 1.0))
    solved_iv = float(contract.get("iv") or 0.0)
    if spot > 0 and strike_val > 0:
        bid_px = float(contract.get("bid") or 0.0)
        mid_px = ((bid_px + entry_ask) / 2.0) if (bid_px > 0 and entry_ask >= bid_px) else entry_ask
        if solved_iv <= 0.0:
            solved_iv = FrontierAnalyticsEngine.solve_effective_iv(
                market_price=mid_px,
                spot=spot,
                strike=strike_val,
                dte=eff_dte,
                option_type=direction,
                default_iv=0.14,
            )
        g = FrontierAnalyticsEngine.calculate_greeks(spot=spot, strike=strike_val, dte=eff_dte, iv=solved_iv)
        bs_delta = abs(g.delta_call if is_ce else g.delta_put)
        if 0.01 <= bs_delta <= 0.99:
            delta_abs = round(max(0.15, min(0.95, bs_delta)), 3)

    exact_opt_atr = (
        adverse_option_move_pts(
            spot=spot,
            strike=strike_val,
            t_years=eff_dte / 365.0,
            iv=solved_iv,
            spot_move_pts=atr_15m,
            option_type=direction,
            delta_fallback=delta_abs,
        )
        if atr_15m > 0
        else None
    )
    m = _compute_sl_cushion_and_viability(
        entry_px=entry_ask,
        spread_w=spread_w,
        delta_eff=delta_abs,
        spot=spot,
        spot_sl=spot_sl,
        atr_15m=atr_15m,
        lots=lots,
        lot_sz=lot_sz,
        direction=direction,
        policy=policy,
        max_loss_frac=0.65,
        option_atr_15m_override=exact_opt_atr,
    )
    # One-sigma premium swing (delta + gamma). A stop closer than half of this is inside noise:
    # `authorize_entry` rejects it (STOP_INSIDE_OPTION_NOISE), so size the stop from this number.
    noise_pts = 0.0
    if spot > 0 and strike_val > 0 and atr_15m > 0 and solved_iv > 0:
        noise_pts = one_sigma_option_move_pts(
            spot=spot,
            strike=strike_val,
            t_years=eff_dte / 365.0,
            iv=solved_iv,
            spot_sigma_pts=spot_sigma_15m_from_atr(atr_15m),
            option_type=direction,
        )["one_sigma_pts"]
    scalp = estimate_scalp_target_plan(
        entry_px=entry_ask,
        risk_per_share=m["risk_per_share"],
        option_atr_15m=m["option_atr_15m"],
        hurdle_3x_pts=float(contract.get("hurdle_3x_pts") or 0.0),
        spot=spot,
        strike=strike_val,
        dte_days=eff_dte,
        iv=solved_iv,
        direction=direction,
        wall_room_pts=wall_room_pts,
        quantity=int(lots) * int(lot_sz),
        delta_fallback=delta_abs,
    )
    return {
        "tradingsymbol": contract.get("tradingsymbol"),
        "strike": contract.get("strike"),
        "moneyness": contract.get("moneyness"),
        "ask": entry_ask,
        "bid": contract.get("bid"),
        "spread_pts": spread_w,
        "spread_pct": contract.get("spread_pct"),
        "delta_abs": round(delta_abs, 3),
        "option_atr_15m": m["option_atr_15m"],
        "atr_cushion": m["atr_cushion"],
        "spot_sl_delta_pts": m["spot_sl_delta_pts"],
        "one_sigma_move_pts": round(noise_pts, 2),
        "min_noise_stop_pts": round(0.5 * noise_pts, 2),
        "spot_sl_valid": m["spot_sl_valid"],
        "recommended_option_sl": m["recommended_sl"],
        "sl_viable": m["sl_viable"],
        "recommended_target": scalp["runner_target"],
        "runner_net_profit_inr": scalp["runner_net_profit_inr"],
        "scalp_target": scalp["scalp_target"],
        "scalp_net_profit_inr": scalp["scalp_net_profit_inr"],
        "scalp_gain_pct": scalp["scalp_gain_pct"],
        "scalp_r_multiple": scalp["scalp_r_multiple"],
        "scalp_wall_room_pts": scalp["scalp_wall_room_pts"],
        "scalp_wall_capped": scalp["scalp_wall_capped"],
        "scalp_wall_boxed": scalp["scalp_wall_boxed"],
        "scalp_feasible": scalp["scalp_feasible"],
        "scalp_giveback_activate_inr": scalp["scalp_giveback_activate_inr"],
        "lots": lots,
        "lot_size": lot_sz,
        "ticket_inr": m["ticket_inr"],
        "within_tier1_cap": m["ticket_inr"] <= policy.tier_1_super_setup_budget_inr,
        "max_risk_inr": m["max_risk_inr"],
        "within_risk_cap": m["max_risk_inr"] <= policy.max_single_trade_risk_inr,
        "hurdle_3x_pts": contract.get("hurdle_3x_pts"),
    }


def _calibrate_vertical_spread(
    spread_hint: Dict[str, Any],
    primary: Dict[str, Any],
    symbol: str,
    direction: str,
    spot: float,
    spot_sl: float,
    atr_15m: float,
    dte_days: float,
    lots: int,
    lot_size: int,
    policy: Any,
    is_expiry_day: bool = False,
) -> Dict[str, Any]:
    long_sym = str(spread_hint["long_contract"])
    short_sym = str(spread_hint["short_contract"])
    long_strike = parse_option_strike(long_sym)
    short_strike = float(spread_hint.get("short_strike") or parse_option_strike(short_sym))
    is_ce = direction.upper() == "CE"

    dte = max(0.02, float(dte_days if dte_days is not None else 1.0))
    net_debit = float(spread_hint["net_debit"])
    short_entry = float(spread_hint.get("short_bid") or 0.0)
    long_entry = float(primary.get("premium") or (net_debit + short_entry))

    opt_t = "CE" if is_ce else "PE"
    iv_long = float(primary.get("iv") or 0.0)
    if iv_long <= 0.0:
        iv_long = FrontierAnalyticsEngine.solve_effective_iv(
            market_price=long_entry, spot=spot, strike=long_strike, dte=dte, option_type=opt_t, default_iv=0.14
        )
    iv_short = FrontierAnalyticsEngine.solve_effective_iv(
        market_price=short_entry, spot=spot, strike=short_strike, dte=dte, option_type=opt_t, default_iv=iv_long
    )

    gl = FrontierAnalyticsEngine.calculate_greeks(spot=spot, strike=long_strike, dte=dte, iv=iv_long)
    gs = FrontierAnalyticsEngine.calculate_greeks(spot=spot, strike=short_strike, dte=dte, iv=iv_short)
    d_long = abs(gl.delta_call if is_ce else gl.delta_put)
    d_short = abs(gs.delta_call if is_ce else gs.delta_put)
    net_delta = round(max(0.05, min(0.95, abs(d_long - d_short))), 3)

    long_spread = float(spread_hint.get("long_spread_pts") if spread_hint.get("long_spread_pts") is not None else (primary.get("spread_pts") or 0.0))
    short_spread = float(spread_hint.get("short_spread_pts") or 0.0)
    spread_w = round(long_spread + short_spread, 2)

    exact_spread_atr = (
        adverse_option_move_pts(
            spot=spot,
            strike=long_strike,
            t_years=dte / 365.0,
            iv=iv_long,
            spot_move_pts=atr_15m,
            option_type=opt_t,
            delta_fallback=net_delta,
            short_strike=short_strike,
            short_iv=iv_short,
        )
        if atr_15m > 0
        else None
    )
    m = _compute_sl_cushion_and_viability(
        entry_px=net_debit,
        spread_w=spread_w,
        delta_eff=net_delta,
        spot=spot,
        spot_sl=spot_sl,
        atr_15m=atr_15m,
        lots=lots,
        lot_sz=lot_size,
        direction=direction,
        policy=policy,
        max_loss_frac=0.70,
        option_atr_15m_override=exact_spread_atr,
    )
    qty = int(lots) * int(lot_size)
    fric_4leg = AIPaperLedger.calculate_vertical_spread_friction(
        long_entry=long_entry,
        long_exit=long_entry,
        short_entry=short_entry,
        short_exit=short_entry,
        quantity=qty,
    )
    fps = round(fric_4leg / max(1, qty), 3)
    fric_debit_pct = round((fric_4leg / max(1.0, m["ticket_inr"])) * 100.0, 2)
    margin_est = estimate_spread_margin_inr(
        spot=spot,
        quantity=qty,
        net_debit=net_debit,
        is_expiry_day=bool(is_expiry_day),
        is_index=(str(symbol).upper() in INDEX_UNDERLYINGS),
    )

    return {
        "underlying": symbol,
        "long_contract": long_sym,
        "short_contract": short_sym,
        "net_debit": net_debit,
        "net_delta_abs": net_delta,
        "spread_width_pts": spread_w,
        "atr_cushion": m["atr_cushion"],
        "spot_sl_valid": m["spot_sl_valid"],
        "recommended_net_sl": m["recommended_sl"],
        "sl_viable": m["sl_viable"],
        "net_ticket_inr": m["ticket_inr"],
        "estimated_margin_inr": margin_est["total_required_inr"],
        "expiry_elm_surcharge_inr": margin_est["expiry_elm_surcharge_inr"],
        "max_risk_inr": m["max_risk_inr"],
        "within_risk_cap": m["max_risk_inr"] <= policy.max_single_trade_risk_inr,
        "within_spread_debit_cap": m["ticket_inr"] <= policy.max_spread_net_debit_inr,
        "within_demat_budget": margin_est["total_required_inr"] <= policy.demat_budget_inr,
        "friction_4leg_inr": fric_4leg,
        "friction_to_debit_pct": fric_debit_pct,
        "hurdle_3x_pts_4leg": round(fps * 3.0, 2),
    }


def run_sl_audit(
    symbol: str,
    direction: str,
    spot_sl: Optional[float] = None,
    strike: Optional[float] = None,
    lots: int = 1,
    cockpit: Optional[TraderCockpit] = None,
) -> Dict[str, Any]:
    """Deterministically calibrates ATR-synced Option SL, ₹2,500 risk cap, and vertical spread fallback."""
    cp = cockpit or get_cockpit()
    sym = str(symbol or "").upper().strip()
    d_upper = str(direction or "CE").upper().strip()
    if d_upper not in ("CE", "PE"):
        return {"status": "ERROR", "reason": f"INVALID_DIRECTION:{d_upper}", "formatted_text": f"Invalid direction: {d_upper}"}

    inspect_kwargs: Dict[str, Any] = {"query_screener_live": False, "query_nse_mcp": False}
    if getattr(cp, "dhan_feed", None) is not None:
        inspect_kwargs["include_dhan_depth"] = False
    setup = cp.inspect_symbol(sym, **inspect_kwargs)
    if setup.get("status") != "OK":
        msg = f"=== SL-AUDIT {sym} {d_upper}: {setup.get('status')} ==="
        return {**setup, "formatted_text": msg}

    spot = float(setup["spot"])
    atr_15m = float(setup.get("atr_15m") or 0.0)
    atr_5m = float(setup.get("atr_5m") or 0.0)
    lot_size = int(setup.get("lot_size") or 1)
    meta = cp.feed.get_symbol_meta(sym) or {}
    # Explicit None check: 0 trading days to expiry (0-DTE!) must never fall through `or 2.0`.
    raw_dte = setup.get("trading_days_to_expiry")
    if raw_dte is None:
        raw_dte = meta.get("dte_days")
    now_ist = cp._current_ist() if hasattr(cp, "_current_ist") else None
    ref_dt = now_ist or datetime.now(IST)
    sess_minutes = cp.policy.get_session_minutes(ref_dt.date())
    is_exp = cp.policy.is_expiry_day(ref_dt.date())
    dte_days = effective_dte_days(raw_dte, now_ist=now_ist, session_minutes=sess_minutes)

    if spot_sl is not None:
        eff_spot_sl = round(float(spot_sl), 2)
    else:
        sign = -1.0 if d_upper == "CE" else 1.0
        eff_spot_sl = round(spot + sign * max(atr_15m * 1.25, atr_5m), 2)

    spot_sl_valid = (eff_spot_sl < spot) if (spot > 0 and d_upper == "CE") else ((eff_spot_sl > spot) if spot > 0 else True)

    contracts_box = setup.get("contracts") or {}
    pool_key = "ce_top" if d_upper == "CE" else "pe_top"
    all_dir_cands = list(contracts_box.get(pool_key) or [])
    for rec in contracts_box.get("recommended") or []:
        if str(rec.get("direction") or "").upper() == d_upper and rec.get("tradingsymbol") not in {x.get("tradingsymbol") for x in all_dir_cands}:
            all_dir_cands.append(rec)

    cands = list(all_dir_cands)
    if strike is not None:
        filtered = [c for c in cands if abs(float(c.get("strike") or 0.0) - float(strike)) < 1e-6]
        if filtered:
            cands = filtered

    sens = setup.get("sensibull") or {}
    wall_strike = sens.get("call_wall") if d_upper == "CE" else sens.get("put_wall")
    wall_room_pts: Optional[float] = None
    if wall_strike is not None and spot > 0:
        w_val = float(wall_strike)
        wall_room_pts = round(max(0.0, (w_val - spot) if d_upper == "CE" else (spot - w_val)), 2)

    calibrated = [
        _calibrate_contract(
            c,
            spot=spot,
            spot_sl=eff_spot_sl,
            atr_15m=atr_15m,
            dte_days=dte_days,
            lots=lots,
            policy=cp.policy,
            wall_room_pts=wall_room_pts,
        )
        for c in cands
    ]

    spread_audit = None
    dir_hint_key = "ce_spread_hint" if d_upper == "CE" else "pe_spread_hint"
    spread_hint = contracts_box.get(dir_hint_key) or contracts_box.get("vertical_spread_hint")
    if spread_hint and str(spread_hint.get("long_contract") or "").upper().endswith(d_upper) and all_dir_cands:
        long_tsym = str(spread_hint["long_contract"]).upper()
        primary = next((c for c in all_dir_cands if str(c.get("tradingsymbol") or "").upper() == long_tsym), all_dir_cands[0])
        spread_audit = _calibrate_vertical_spread(
            spread_hint=spread_hint,
            primary=primary,
            symbol=sym,
            direction=d_upper,
            spot=spot,
            spot_sl=eff_spot_sl,
            atr_15m=atr_15m,
            dte_days=dte_days,
            lots=lots,
            lot_size=lot_size,
            policy=cp.policy,
            is_expiry_day=is_exp,
        )

    rep = {
        "status": "OK",
        "symbol": sym,
        "direction": d_upper,
        "spot": spot,
        "atr_5m": atr_5m,
        "atr_15m": atr_15m,
        "spot_sl": eff_spot_sl,
        "spot_sl_valid": spot_sl_valid,
        "wall_room_pts": wall_room_pts,
        "delivery_blocked": bool(setup.get("delivery_blocked")),
        "gex_regime": (setup.get("gex_nuvama") or {}).get("gex_regime"),
        "candidates": calibrated,
        "vertical_spread": spread_audit,
    }
    rep["formatted_text"] = _format_sl_audit_text(rep)
    return rep


def _format_sl_audit_text(rep: Dict[str, Any]) -> str:
    sl_side_tag = "" if rep.get("spot_sl_valid", True) else " [INVALID_SPOT_SL_SIDE]"
    lines = [
        f"=== SL-AUDIT {rep['symbol']} {rep['direction']} | Spot={rep['spot']} | 5mATR={rep['atr_5m']} 15mATR={rep['atr_15m']} | SpotSL={rep['spot_sl']}{sl_side_tag} | GEX={rep.get('gex_regime')} | DelivBan={rep['delivery_blocked']} ==="
    ]
    for c in rep.get("candidates") or []:
        if not c.get("spot_sl_valid", True):
            cap_tag = "INVALID_SPOT_SL_SIDE"
        elif not c["sl_viable"]:
            cap_tag = "SL_TOO_DEEP_FOR_STRIKE"
        elif not c["within_risk_cap"]:
            cap_tag = "EXCEEDS_RISK_CAP"
        else:
            cap_tag = "OK"
        w_tag = " wallBoxed" if c.get("scalp_wall_boxed") else (" wallCapped" if c.get("scalp_wall_capped") else "")
        gb_tag = f" gb@+₹{c['scalp_giveback_activate_inr']:.0f}" if c.get("scalp_giveback_activate_inr") else ""
        scalp_s = (
            f" ScalpTgt=₹{c['scalp_target']}(+₹{c['scalp_net_profit_inr']:.0f}net,{c['scalp_r_multiple']}R{w_tag}{gb_tag})"
            if c.get("scalp_target") is not None
            else ""
        )
        lines.append(
            f"  Naked {c['tradingsymbol']} ({c['moneyness']}): ask=₹{c['ask']} spread={c['spread_pct']}% Δ={c['delta_abs']} | OptATR15m=₹{c['option_atr_15m']} Cushion=₹{c['atr_cushion']} SpotΔ=₹{c['spot_sl_delta_pts']} 1σ=₹{c['one_sigma_move_pts']} | RecSL=₹{c['recommended_option_sl']}{scalp_s} Tgt=₹{c['recommended_target']} | Ticket=₹{c['ticket_inr']:.0f} Risk=₹{c['max_risk_inr']:.0f} [{cap_tag}] 3xHurdle={c['hurdle_3x_pts']}pts"
        )
    vs = rep.get("vertical_spread")
    if vs:
        if not vs.get("spot_sl_valid", True):
            sp_tag = "INVALID_SPOT_SL_SIDE"
        elif not vs["sl_viable"]:
            sp_tag = "SL_TOO_DEEP_FOR_SPREAD"
        elif not vs.get("within_demat_budget", True):
            sp_tag = "EXCEEDS_DEMAT_ELM" if vs.get("expiry_elm_surcharge_inr") else "EXCEEDS_DEMAT_BUDGET"
        elif not (vs["within_risk_cap"] and vs["within_spread_debit_cap"]):
            sp_tag = "EXCEEDS_CAP"
        else:
            sp_tag = "OK"
        elm_note = (
            f" EstMargin=₹{vs['estimated_margin_inr']:.0f}"
            + (f"(+0DTE_ELM₹{vs['expiry_elm_surcharge_inr']:.0f})" if vs.get("expiry_elm_surcharge_inr") else "")
            if vs.get("estimated_margin_inr") is not None
            else ""
        )
        lines.append(
            f"  Spread {vs['long_contract']} / -{vs['short_contract']}: netDebit=₹{vs['net_debit']} netΔ={vs['net_delta_abs']} Cushion=₹{vs['atr_cushion']} | RecNetSL=₹{vs['recommended_net_sl']} | NetTicket=₹{vs['net_ticket_inr']:.0f}{elm_note} Risk=₹{vs['max_risk_inr']:.0f} [{sp_tag}] 4LegFric=₹{vs['friction_4leg_inr']} ({vs['friction_to_debit_pct']}% debit) 3xHurdle={vs['hurdle_3x_pts_4leg']}pts"
        )
    return "\n".join(lines)


def _compact_setup_row(st: Dict[str, Any]) -> Dict[str, Any]:
    barriers = st.get("spot_barriers") or {}
    sens = st.get("sensibull") or {}
    gex = st.get("gex_nuvama") or {}
    tech = st.get("technicals") or {}
    mc = st.get("monte_carlo") or {}
    place = st.get("entry_placement") or {}
    re_sh = st.get("remaining_edge_shadow") or {}
    tm_sh = st.get("entry_timing_shadow") or {}
    fp_sh = st.get("flow_predictor_shadow") or {}
    sg_sh = st.get("score_strike_grid_shadow") or []
    sc_plan = st.get("scalp_plan") or {}
    rec = ((st.get("contracts") or {}).get("recommended") or [{}])[0]
    return {
        "symbol": st.get("symbol"),
        "setup_type": st.get("setup_type"),
        "bias": st.get("bias"),
        "score": st.get("score"),
        "spot": st.get("spot"),
        "chg_pct": st.get("chg_pct"),
        "vwap": st.get("vwap"),
        "atr_5m": st.get("atr_5m"),
        "atr_15m": st.get("atr_15m"),
        "ce_trigger": barriers.get("ce_trigger"),
        "pe_trigger": barriers.get("pe_trigger"),
        "spot_sl_hint": barriers.get("spot_sl_hint"),
        "ribbon_width_atr": tech.get("ribbon_width_atr"),
        "z_vwap": tech.get("z_vwap"),
        "efficiency_ratio": tech.get("efficiency_ratio"),
        "vwap_aligned": tech.get("vwap_aligned"),
        "put_wall": sens.get("put_wall"),
        "put_headroom_atr": sens.get("put_headroom_atr"),
        "call_wall": sens.get("call_wall"),
        "call_headroom_atr": sens.get("call_headroom_atr"),
        "ce_state": sens.get("ce_state"),
        "pe_state": sens.get("pe_state"),
        "gex_regime": gex.get("gex_regime"),
        "rv_iv_ratio": gex.get("rv_iv_ratio"),
        "delivery_blocked": st.get("delivery_blocked"),
        "best_contract": rec.get("tradingsymbol"),
        "best_ask": rec.get("premium"),
        "best_spread_pct": rec.get("spread_pct"),
        "best_low_premium": bool(rec.get("low_premium_flag")),
        "hurdle_3x_pts": rec.get("hurdle_3x_pts"),
        "max_affordable_lots": rec.get("max_affordable_lots"),
        "mc_ev_inr": mc.get("expected_value_inr"),
        "mc_ev_0drift_inr": mc.get("ev_0drift_inr"),
        "mc_p_win_pct": mc.get("p_win_target"),
        "scalp_target": sc_plan.get("scalp_target"),
        "scalp_net_profit_inr": sc_plan.get("scalp_net_profit_inr"),
        "scalp_r_multiple": sc_plan.get("scalp_r_multiple"),
        "scalp_wall_capped": sc_plan.get("scalp_wall_capped"),
        "scalp_wall_boxed": sc_plan.get("scalp_wall_boxed"),
        "scalp_feasible": sc_plan.get("scalp_feasible"),
        "placement_verdict": place.get("verdict"),
        "placement_d_atr": place.get("d_atr"),
        "overpay_pct": place.get("overpay_pct"),
        "overpay_inr_per_lot": place.get("overpay_inr_per_lot"),
        "remaining_edge_inr": re_sh.get("remaining_edge_inr"),
        "timing_hint": tm_sh.get("timing_hint"),
        "pullback_depth_pts": tm_sh.get("pullback_depth_pts"),
        "flow_shadow_alpha": fp_sh.get("shadow_alpha_drift"),
        "top_grid_contract": sg_sh[0].get("tradingsymbol") if sg_sh else None,
        "top_grid_j_inr": sg_sh[0].get("j_score_inr") if sg_sh else None,
    }


def run_radar(
    top_n: int = 8,
    force_briefing: bool = False,
    cockpit: Optional[TraderCockpit] = None,
) -> Dict[str, Any]:
    """Produces an ultra-compact (~25-line) setup radar instead of 130KB raw briefing JSON."""
    cp = cockpit or get_cockpit()
    # An explicit radar is the only caller allowed to complete a blind pre-open snapshot
    # from the official server (and `get_call_auction` caches it for 90 s); background
    # rebuilds stay NSE-free.
    briefing = cp.build_briefing(
        top_n=top_n, force_refresh=force_briefing, max_cache_age_s=25.0, allow_live_auction=True
    )
    all_setups = briefing.get("all_finalists") or []

    # Prioritize actionable non-LATE COILED_READY / FLOW_BREAKOUT / TRAP_REVERSAL / EMA_PULLBACK + NIFTY / BANKNIFTY
    def _radar_priority_key(r: Dict[str, Any]) -> Tuple[int, int, float]:
        actionable = r.get("setup_type") in ("COILED_READY", "FLOW_BREAKOUT", "TRAP_REVERSAL", "EMA_PULLBACK")
        late_or_over = (r.get("setup_type") == "OVEREXTENDED") or (str(r.get("placement_verdict") or "").upper() == "LATE")
        tier = 0 if (actionable and not late_or_over) else (1 if actionable else 2)
        boxed_pen = 1 if r.get("scalp_wall_boxed") else 0
        return (tier, boxed_pen, -float(r.get("score") or 0.0))

    priority = sorted(
        [
            _compact_setup_row(s)
            for s in all_setups
            if s.get("setup_type") in ("COILED_READY", "FLOW_BREAKOUT", "TRAP_REVERSAL", "EMA_PULLBACK")
            or s.get("symbol") in ("NIFTY", "BANKNIFTY")
        ],
        key=_radar_priority_key,
    )
    others = [
        _compact_setup_row(s)
        for s in all_setups
        if s.get("symbol") not in {p["symbol"] for p in priority}
    ]
    rows = (priority + others)[: max(4, min(10, int(top_n)))]

    rep = {
        "status": "OK",
        "generated_at_ist": briefing.get("generated_at_ist"),
        "cache_hit": briefing.get("cache_hit", False),
        "session": briefing.get("session") or {},
        "telemetry_macro": briefing.get("telemetry_macro") or {},
        "six_generals": briefing.get("six_generals") or {},
        "regime_route": briefing.get("regime_route"),
        "market_breadth": briefing.get("market_breadth") or {},
        "money_flowing_now": briefing.get("money_flowing_now") or {},
        "sector_heatmap": briefing.get("sector_heatmap") or {},
        "dhan_movers": briefing.get("dhan_movers") or {},
        "top_turnover": briefing.get("top_turnover") or [],
        "candidates": rows,
    }
    rep["formatted_text"] = _format_radar_text(rep)
    return rep


def _format_radar_text(rep: Dict[str, Any]) -> str:
    sess = rep["session"]
    dm = rep["telemetry_macro"]
    gen = rep["six_generals"]
    mb = rep["market_breadth"]
    mfn = rep.get("money_flowing_now") or {}
    secs = rep["sector_heatmap"]
    if dm.get("pulse_fresh") and dm.get("nifty_fut_ofi_z") is not None:
        ofi = dm.get("nifty_fut_ofi_z")
    elif dm.get("dhan_fut_ofi_z") is not None:
        ofi = f"{dm.get('dhan_fut_ofi_z')}(Dhan)"
    elif dm.get("dhan_fut_depth_imb") is not None:
        ofi = f"Imb:{dm.get('dhan_fut_depth_imb'):+.2f}(Dhan)"
    else:
        ofi = dm.get("dhan_ofi_status") or "OFI_OFFLINE"
    if dm.get("dhan_fut_cks_ofi") is not None and ofi != "OFI_OFFLINE":
        ofi = f"{ofi}/CKS:{float(dm['dhan_fut_cks_ofi']):+.2f}"
    gen_d15 = gen.get("delta_15m_pct")
    gen_turn_s = f" d15={gen_d15:+.2f}%({gen.get('turning')})" if gen_d15 is not None else ""
    sec_str = " | ".join(f"{k}:{v['avg_chg_pct']:+}%(₹{v['turnover_cr']:.0f}Cr)" for k, v in secs.items())
    lines = [
        f"=== COMPACT RADAR ({sess.get('hhmm_ist')} IST | {sess.get('phase')} | {sess.get('expiry_regime')} | cache={rep.get('cache_hit')}) ===",
        f"Macro: Nifty={dm.get('nifty_ltp')} BNF={dm.get('banknifty_ltp')} VIX={dm.get('india_vix')} | Generals={gen.get('regime')} ({gen.get('weighted_avg_chg_pct')}% VWAP:{gen.get('above_vwap_count')}{gen_turn_s}) | AD={mb.get('ad_ratio')} ({mb.get('advances', 0)}/{mb.get('declines', 0)}) | PulseFresh={dm.get('pulse_fresh')} OFI={ofi}",
    ]
    rr = rep.get("regime_route") or {}
    if isinstance(rr, dict) and rr.get("stand_aside"):
        lines.append(f"RegimeGate: {rr.get('reason_code')} ({rr.get('detail')})")
    if mfn.get("flowing_in") or mfn.get("flowing_out"):
        in_s = ", ".join(f"{x['sector']}({(x.get('delta_15m_pct') if x.get('delta_15m_pct') is not None else x.get('delta_5m_pct')):+.2f}%)" for x in (mfn.get("flowing_in") or []))
        out_s = ", ".join(f"{x['sector']}({(x.get('delta_15m_pct') if x.get('delta_15m_pct') is not None else x.get('delta_5m_pct')):+.2f}%)" for x in (mfn.get("flowing_out") or []))
        lines.append(f"FlowNow: IN=[{in_s or '-'}] | OUT=[{out_s or '-'}]")
    lines.append(f"Sectors: {sec_str}" if sec_str else "Sectors: N/A")
    dm_movers = rep.get("dhan_movers") or {}
    g_list = dm_movers.get("gainers") or []
    l_list = dm_movers.get("losers") or []
    oi_list = dm_movers.get("oi_gainers") or []
    t_list = rep.get("top_turnover") or []
    if g_list or l_list or oi_list:
        g_s = ", ".join(f"{x['symbol']}({x['chg_pct']:+}% ₹{x['turnover_cr']:.0f}Cr)" for x in g_list[:3])
        l_s = ", ".join(f"{x['symbol']}({x['chg_pct']:+}% ₹{x['turnover_cr']:.0f}Cr)" for x in l_list[:3])
        oi_tag = ""
        if oi_list:
            oi_s = ", ".join(f"{x['symbol']}({x['chg_pct']:+}%)" for x in oi_list[:3])
            oi_tag = f" | OI+[{oi_s}]"
        lines.append(f"ProMovers: +[{g_s or '-'}] | -[{l_s or '-'}]{oi_tag}")
    elif t_list:
        t_s = ", ".join(f"{x['symbol']}({x['chg_pct']:+}% ₹{x['turnover_cr']:.0f}Cr)" for x in t_list[:4])
        lines.append(f"TopTurn: {t_s}")
    for r in rep.get("candidates") or []:
        ban_tag = " [E4_BAN]" if r.get("delivery_blocked") else ""
        lp_tag = " [LowPrem]" if r.get("best_low_premium") else ""
        vw_tag = "v" if r.get("vwap_aligned", True) else "xVW"
        er_str = f" ER={r['efficiency_ratio']}" if r.get("efficiency_ratio") is not None else ""
        rviv_str = f" RV/IV={r['rv_iv_ratio']}" if r.get("rv_iv_ratio") is not None else ""
        ev_val = r.get("mc_ev_inr")
        ev_str = f"EV=₹{ev_val}" if ev_val is not None else "EV=skipped"
        if ev_val is not None and r.get("mc_ev_0drift_inr") is not None and r.get("mc_ev_0drift_inr") != ev_val:
            ev_str += f"(0d:{r['mc_ev_0drift_inr']})"
        place_str = ""
        if r.get("placement_verdict"):
            inr_p = f",₹{r['overpay_inr_per_lot']:.0f}" if r.get("overpay_inr_per_lot") is not None else ""
            place_str = f" Place={r['placement_verdict']}(d={r.get('placement_d_atr')}{inr_p})"
        re_str = f" RE=₹{r['remaining_edge_inr']}" if r.get("remaining_edge_inr") is not None else ""
        tm_str = f" Timing={r['timing_hint']}" if r.get("timing_hint") else ""
        scalp_str = ""
        if r.get("scalp_target") is not None and r.get("scalp_net_profit_inr") is not None:
            w_s = "(box)" if r.get("scalp_wall_boxed") else ("(cap)" if r.get("scalp_wall_capped") else "")
            scalp_str = f" Scalp=₹{r['scalp_target']}(+₹{r['scalp_net_profit_inr']:.0f},{r.get('scalp_r_multiple')}R{w_s})"
        lines.append(
            f"  {r['symbol']:<10} {r['setup_type']:<13} {r['bias']}({vw_tag}) sc={r['score']} spot={r['spot']}({r['chg_pct']:+}%) VWAP={r['vwap']} 15mATR={r['atr_15m']}{er_str}{rviv_str} | CE>{r['ce_trigger']} PE<{r['pe_trigger']} SL={r['spot_sl_hint']} | W={r['put_wall']}/{r['call_wall']}({r['put_headroom_atr']}/{r['call_headroom_atr']}ATR) {r['gex_regime']} | {r['best_contract']}@₹{r['best_ask']} sp={r['best_spread_pct']}% 3x={r['hurdle_3x_pts']} {ev_str}{scalp_str}{place_str}{re_str}{tm_str}{lp_tag}{ban_tag}"
        )
    return "\n".join(lines)


def run_eod_review(
    target_date: Optional[str] = None,
    cockpit: Optional[TraderCockpit] = None,
    trigger_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Summarizes realized trades, friction, hold durations, CIO decisions, and trigger stats for a session date."""
    cp = cockpit or get_cockpit()
    date_ist = target_date or datetime.now(IST).strftime("%Y-%m-%d")

    all_trades = cp.ledger.get_all_trades()
    day_trades: List[Dict[str, Any]] = []
    for t in all_trades:
        opened = _parse_iso_utc(t.get("entry_timestamp"))
        if opened is None:
            continue
        if opened.astimezone(IST).strftime("%Y-%m-%d") != date_ist:
            continue
        closed_dt = _parse_iso_utc(t.get("exit_timestamp"))
        hold_m = round(max(0.0, (closed_dt - opened).total_seconds() / 60.0), 1) if closed_dt else None
        day_trades.append({
            "trade_id": t["trade_id"],
            "underlying": t["underlying"],
            "symbol": t["symbol"],
            "direction": t["direction"],
            "status": t["status"],
            "lots": t["lots"],
            "entry_price": t["entry_price"],
            "exit_price": t.get("exit_price"),
            "stop_loss": t["stop_loss"],
            "spot_stop_loss": t.get("spot_stop_loss"),
            "hold_minutes": hold_m,
            "gross_pnl": t.get("gross_pnl") or 0.0,
            "statutory_friction": t.get("statutory_friction") or 0.0,
            "net_pnl": t.get("net_pnl") or 0.0,
            "exit_reason": t.get("exit_reason") or "",
        })

    day_trades.sort(key=lambda x: x["trade_id"])
    closed_like = [t for t in day_trades if t["status"] in ("CLOSED", "ARCHIVED")]
    wins = sum(1 for t in closed_like if float(t["net_pnl"]) > 0)
    losses = sum(1 for t in closed_like if float(t["net_pnl"]) <= 0)
    gross_tot = round(sum(float(t["gross_pnl"]) for t in closed_like), 2)
    fric_tot = round(sum(float(t["statutory_friction"]) for t in closed_like), 2)
    net_tot = round(sum(float(t["net_pnl"]) for t in closed_like), 2)

    recent_decisions = cp.ledger.get_recent_cio_decisions(limit=1000)
    day_decisions = [d for d in recent_decisions if str(d.get("timestamp_ist") or "").startswith(date_ist)]
    action_counts: Dict[str, int] = {}
    for d in day_decisions:
        act = str(d.get("action") or "UNKNOWN")
        action_counts[act] = action_counts.get(act, 0) + 1

    all_trgs = armed_triggers.list_triggers(active_only=False, trigger_path=trigger_path)
    day_trgs = [trg for trg in all_trgs if str(trg.get("created_at_ist") or "").startswith(date_ist)]
    trg_counts: Dict[str, int] = {}
    for trg in day_trgs:
        st = str(trg.get("status") or "UNKNOWN")
        trg_counts[st] = trg_counts.get(st, 0) + 1

    rep = {
        "status": "OK",
        "date_ist": date_ist,
        "summary": {
            "total_trades": len(day_trades),
            "closed_or_archived": len(closed_like),
            "open": sum(1 for t in day_trades if t["status"] == "OPEN"),
            "wins": wins,
            "losses": losses,
            "win_rate_pct": round((wins / len(closed_like)) * 100.0, 1) if closed_like else 0.0,
            "gross_pnl_inr": gross_tot,
            "total_friction_inr": fric_tot,
            "net_pnl_inr": net_tot,
        },
        "trades": day_trades,
        "cio_action_counts": action_counts,
        "trigger_status_counts": trg_counts,
    }
    rep["formatted_text"] = _format_eod_review_text(rep)
    return rep


def _format_eod_review_text(rep: Dict[str, Any]) -> str:
    sm = rep["summary"]
    lines = [
        f"=== EOD REVIEW ({rep['date_ist']}) ===",
        f"Summary: Trades={sm['total_trades']} (Win={sm['wins']}/Loss={sm['losses']}, WR={sm['win_rate_pct']}%) | Gross=₹{sm['gross_pnl_inr']:+.2f} | Friction=₹{sm['total_friction_inr']:.2f} | Net=₹{sm['net_pnl_inr']:+.2f}",
        f"Actions: {rep['cio_action_counts']} | Triggers: {rep['trigger_status_counts']}",
    ]
    for t in rep.get("trades") or []:
        lines.append(
            f"  #{t['trade_id']} [{t['status']}] {t['symbol']} x{t['lots']}: in=₹{t['entry_price']} out=₹{t['exit_price']} sl=₹{t['stop_loss']} spotSL={t['spot_stop_loss']} hold={t['hold_minutes']}m | net=₹{t['net_pnl']:+.2f} (fric=₹{t['statutory_friction']:.2f}) | {str(t['exit_reason'])[:72]}"
        )
    return "\n".join(lines)


def main() -> None:  # pragma: no cover
    parser = argparse.ArgumentParser(description="Read-only AI CIO Operational Shortcuts")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_pre = sub.add_parser("preflight", help="Pre-market system & authority health check")
    p_pre.add_argument("--no-cuda", action="store_true", help="Skip CUDA check")
    p_pre.add_argument("--json", action="store_true", help="Emit JSON instead of compact text")

    p_pls = sub.add_parser("pulse", help="Compact active-trade management digest")
    p_pls.add_argument("--cached", action="store_true", help="Allow <12s cached briefing instead of forced refresh")
    p_pls.add_argument("--mark-read", action="store_true", help="Advance unread alerts cursor")
    p_pls.add_argument("--json", action="store_true", help="Emit JSON instead of compact text")

    p_rad = sub.add_parser("radar", help="Compact money-flow & candidate setup radar (~25 lines)")
    p_rad.add_argument("--top-n", type=int, default=8, help="Max finalist rows (default 8)")
    p_rad.add_argument("--cached", action="store_true", help="Allow <12s cached briefing instead of forced refresh")
    p_rad.add_argument("--json", action="store_true", help="Emit JSON instead of compact text")

    p_sl = sub.add_parser("sl-audit", help="Pre-entry Option ATR / Spot SL & Spread risk calculator")
    p_sl.add_argument("symbol", help="Underlying symbol (e.g. NIFTY, BANKNIFTY, RELIANCE)")
    p_sl.add_argument("direction", choices=["CE", "PE", "ce", "pe"], help="Option direction")
    p_sl.add_argument("--spot-sl", type=float, default=None, help="Planned structural spot_stop_loss")
    p_sl.add_argument("--strike", type=float, default=None, help="Filter to exact strike price")
    p_sl.add_argument("--lots", type=int, default=1, help="Number of lots (default 1)")
    p_sl.add_argument("--json", action="store_true", help="Emit JSON instead of compact text")

    p_eod = sub.add_parser("eod-review", help="Post-market session trades, friction & trigger digest")
    p_eod.add_argument("--date", type=str, default=None, help="IST date YYYY-MM-DD (default today)")
    p_eod.add_argument("--json", action="store_true", help="Emit JSON instead of compact text")

    args = parser.parse_args()
    if args.cmd == "preflight":
        out = run_preflight(check_cuda=not args.no_cuda)
    elif args.cmd == "pulse":
        out = run_pulse(mark_read=args.mark_read, force_briefing=not args.cached)
    elif args.cmd == "radar":
        out = run_radar(top_n=args.top_n, force_briefing=not args.cached)
    elif args.cmd == "eod-review":
        out = run_eod_review(target_date=args.date)
    else:
        out = run_sl_audit(
            symbol=args.symbol,
            direction=args.direction,
            spot_sl=args.spot_sl,
            strike=args.strike,
            lots=args.lots,
        )

    if args.json:
        clean = {k: v for k, v in out.items() if k != "formatted_text"}
        print(json.dumps(clean, indent=2, ensure_ascii=False, default=str))
    else:
        print(out["formatted_text"])


if __name__ == "__main__":  # pragma: no cover
    main()
