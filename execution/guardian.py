#!/usr/bin/env python3
"""
Execution Guardian Daemon — Mechanical Safety & Trigger Dispatcher.

STRICT MASTER/SLAVE INVARIANT:
- NEVER opens a new discretionary trade on its own.
- NEVER books profits autonomously (target, trailing SL, partial booking belong 100% to the AI Trader).
- ONLY:
  1. Enforces hard Option Stop-Loss (`mark <= stop_loss`) & Spot Stop-Loss.
  2. Enforces single-stock E-5 (>=15:10 IST) / E-4 physical delivery exits.
  3. Enforces CAS-aware EOD square-off (`15:15` pre-2026-12-07; `15:20` expiry / `15:25` normal from 2026-12-07).
  4. Fires Master-authorized ARMED triggers via `cockpit.authorize_entry` when exact spot/slippage gates pass.
  5. Refreshes `cockpit_briefing.json` every ~15s and hosts `:8776` Screener bridge.
"""
from __future__ import annotations

import argparse
import json
import signal
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:  # pragma: no cover
    IST = timezone.utc

EXECUTION_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = EXECUTION_DIR.parent
REPO_ROOT = PROJECT_ROOT.parent
RUNTIME_DIR = EXECUTION_DIR / "runtime"
HEARTBEAT_PATH = RUNTIME_DIR / "guardian_heartbeat.json"

for _p in (str(REPO_ROOT), str(PROJECT_ROOT), str(EXECUTION_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import armed_triggers  # noqa: E402
from broker_execution import _spread_net_mark_from_quotes  # noqa: E402
import screener_bridge  # noqa: E402
from trader_cockpit import (  # noqa: E402
    INDEX_UNDERLYINGS,
    TraderCockpit,
    append_alert,
    compute_trading_days_to_expiry,
    evaluate_session_clock,
    get_cockpit,
)


def _write_heartbeat(payload: Dict[str, Any], path: Optional[Path] = None) -> None:
    target = path or HEARTBEAT_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False, default=str)
    tmp.replace(target)


def _check_delivery_exit_due(
    underlying: str,
    expiry_str: Optional[str],
    hhmm_ist: str,
    today: Optional[date] = None,
) -> Optional[str]:
    sym = str(underlying or "").upper().strip()
    if sym in INDEX_UNDERLYINGS or not expiry_str:
        return None
    t_days = compute_trading_days_to_expiry(expiry_str, today=today)
    if t_days is None:
        return None
    if t_days <= 4:
        return f"HARD_E4_DELIVERY_EXIT:T-{t_days}_{sym}"
    if t_days <= 5 and hhmm_ist >= "15:10":
        return f"HARD_E5_DELIVERY_EXIT:T-{t_days}_{sym}"
    return None


def _collect_contracts_for_trades_and_triggers(
    open_trades: List[Dict[str, Any]],
    active_triggers: List[Dict[str, Any]],
) -> tuple[List[str], List[str]]:
    opt_syms: List[str] = []
    spot_syms: List[str] = []
    for t in open_trades:
        if t.get("symbol"):
            opt_syms.append(str(t["symbol"]).upper())
        if t.get("short_contract"):
            opt_syms.append(str(t["short_contract"]).upper())
        if t.get("underlying"):
            spot_syms.append(str(t["underlying"]).upper())
    for trg in active_triggers:
        if trg.get("contract"):
            opt_syms.append(str(trg["contract"]).upper())
        if trg.get("short_contract"):
            opt_syms.append(str(trg["short_contract"]).upper())
        if trg.get("symbol"):
            spot_syms.append(str(trg["symbol"]).upper())
    return list(dict.fromkeys(opt_syms)), list(dict.fromkeys(spot_syms))


def run_guardian_cycle(
    cockpit: TraderCockpit,
    now_ist: Optional[datetime] = None,
    now_ts: Optional[float] = None,
    trigger_path: Optional[Path] = None,
    refresh_briefing: bool = False,
) -> Dict[str, Any]:
    """Executes one non-discretionary Guardian cycle."""
    now_dt = now_ist or datetime.now(timezone.utc).astimezone(IST)
    ts = float(now_ts if now_ts is not None else now_dt.timestamp())
    clock = evaluate_session_clock(cockpit.policy, now_ist=now_dt)

    open_trades = cockpit.ledger.get_open_trades()
    active_triggers = armed_triggers.list_triggers(active_only=True, trigger_path=trigger_path, now_ts=ts)

    opt_syms, spot_syms = _collect_contracts_for_trades_and_triggers(open_trades, active_triggers)
    quotes = cockpit.feed.fetch_contract_quotes(opt_syms) if opt_syms else {}
    spot_ltps = cockpit.feed.fetch_spot_ltps(spot_syms) if spot_syms else {}

    exits: List[Dict[str, Any]] = []

    # 1. CAS-Aware Hard EOD Square-Off
    if open_trades and clock["hhmm_ist"] >= clock["eod_square_off_hhmm"] and now_dt.weekday() < 5:
        sq_res = cockpit.broker.square_off_all(
            open_trades,
            quotes,
            reason=f"HARD_EOD_{clock['eod_square_off_hhmm'].replace(':', '')}",
        )
        append_alert(
            "CRITICAL",
            "HARD_EOD_SQUARE_OFF",
            f"Hard EOD square-off triggered at {clock['hhmm_ist']} IST (cutoff {clock['eod_square_off_hhmm']}): {sq_res}",
            sq_res,
        )
        exits.append({"rule": "HARD_EOD_SQUARE_OFF", **sq_res})
        open_trades = cockpit.ledger.get_open_trades()

    # 2. Hard Option SL, Spot SL, and E-5/E-4 Physical Delivery Protection per Open Position
    for trade in open_trades:
        tid = int(trade["trade_id"])
        sym = str(trade["underlying"]).upper()
        long_sym = str(trade["symbol"]).upper()
        short_sym = trade.get("short_contract")
        entry_px = float(trade["entry_price"])
        sl_px = float(trade["stop_loss"])
        spot_sl = trade.get("spot_stop_loss")
        direction = str(trade["direction"]).upper()

        if short_sym:
            mark, short_mark = _spread_net_mark_from_quotes(
                quotes.get(long_sym),
                quotes.get(short_sym),
                fallback_net=entry_px,
                fallback_short=float(trade.get("short_entry_price") or 0.0),
            )
        else:
            q = quotes.get(long_sym)
            if q is not None and len(q) > 0:
                raw_mark = float(q.get("mark") or q.get("bid") or q.get("ltp") or 0.0)
                mark = raw_mark if raw_mark > 0.0 else 0.05
            else:
                mark = entry_px
            short_mark = None

        live_spot = float(spot_ltps.get(sym) or 0.0)
        exit_code: Optional[str] = None
        exit_msg: Optional[str] = None

        if mark > 0 and sl_px > 0 and mark <= sl_px:
            exit_code = "HARD_OPTION_SL"
            exit_msg = f"GUARDIAN_OPT_SL #{tid} {long_sym} mark ₹{mark:.2f} <= SL ₹{sl_px:.2f}"
        elif spot_sl is not None and live_spot > 0:
            s_sl = float(spot_sl)
            if direction == "CE" and live_spot <= s_sl:
                exit_code = "HARD_SPOT_SL"
                exit_msg = f"GUARDIAN_SPOT_SL #{tid} {sym} spot {live_spot:.2f} <= SL {s_sl:.2f}"
            elif direction == "PE" and live_spot >= s_sl:
                exit_code = "HARD_SPOT_SL"
                exit_msg = f"GUARDIAN_SPOT_SL #{tid} {sym} spot {live_spot:.2f} >= SL {s_sl:.2f}"

        if exit_code is None:
            meta = cockpit.feed.get_symbol_meta(sym) or {}
            deliv_reason = _check_delivery_exit_due(sym, meta.get("expiry"), clock["hhmm_ist"], today=now_dt.date())
            if deliv_reason:
                exit_code = "HARD_DELIVERY_EXIT"
                exit_msg = deliv_reason

        if exit_code and exit_msg:
            res = cockpit.broker.execute_exit(
                trade=trade,
                mark=round(mark, 2),
                action="EXIT",
                reason=f"STOP_LOSS_{exit_code}:{exit_msg}",
                regime=clock["expiry_regime"],
                short_mark=short_mark,
            )
            append_alert("CRITICAL", exit_code, exit_msg, {"trade_id": tid, "result": res})
            exits.append({"trade_id": tid, "rule": exit_code, "result": res})

    # 3. Evaluate Master-Armed Spot-Barrier Triggers (ONLY fires if entries_allowed or weekend/test check via authorize_entry)
    trigger_events: List[Dict[str, Any]] = []
    if active_triggers:
        def _exec_from_trigger(**kwargs: Any) -> Dict[str, Any]:
            return cockpit.authorize_entry(**kwargs, now_ist=now_dt)

        trigger_events = armed_triggers.evaluate_triggers_against_quotes(
            spot_ltps=spot_ltps,
            contract_quotes=quotes,
            entry_executor=_exec_from_trigger,
            now_ts=ts,
            trigger_path=trigger_path,
        )
        for ev in trigger_events:
            ev_name = ev.get("event", "")
            if ev_name in ("EXECUTED", "REJECTED", "EXPIRED", "ASK_SLIPPAGE_VETO"):
                level = "INFO" if ev_name == "EXECUTED" else "WARN"
                append_alert(level, f"TRIGGER_{ev_name}", f"Trigger {ev.get('trigger_id')} ({ev.get('symbol')}): {ev_name}", ev)

    # 4. Periodic Briefing Cache Refresh
    briefing_refreshed = False
    if refresh_briefing:
        try:
            cockpit.build_briefing(force_refresh=True)
            briefing_refreshed = True
        except Exception as exc:
            append_alert("WARN", "BRIEFING_REFRESH_ERROR", str(exc))

    summary = {
        "ts": ts,
        "timestamp_ist": now_dt.isoformat(),
        "phase": clock["phase"],
        "open_trades_checked": len(open_trades),
        "active_triggers_checked": len(active_triggers),
        "exits": exits,
        "trigger_events": trigger_events,
        "briefing_refreshed": briefing_refreshed,
    }
    _write_heartbeat(summary)
    return summary


def run_guardian_loop(
    poll_seconds: float = 4.0,
    briefing_interval_seconds: float = 15.0,
    screener_port: int = 8776,
    enable_screener_server: bool = True,
    once: bool = False,
) -> None:
    cockpit = get_cockpit()
    screener_srv = None
    if enable_screener_server:
        health = screener_bridge.is_bridge_running(port=screener_port)
        if not health.get("running"):
            try:
                screener_srv = screener_bridge.start_screener_server(port=screener_port, blocking=False)
            except OSError:
                screener_srv = None

    stop_requested = False

    def _handle_sig(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    last_briefing_ts = 0.0
    try:
        while not stop_requested:
            now_ts = time.time()
            should_refresh = (now_ts - last_briefing_ts) >= max(5.0, briefing_interval_seconds)
            run_guardian_cycle(cockpit, refresh_briefing=should_refresh)
            if should_refresh:
                last_briefing_ts = now_ts
            if once:
                break
            time.sleep(max(1.0, poll_seconds))
    finally:
        if screener_srv is not None:
            screener_srv.stop()


def main() -> None:  # pragma: no cover
    parser = argparse.ArgumentParser(description="AI Trading Guardian Daemon (Safety + Triggers + Screener Bridge)")
    parser.add_argument("--poll", type=float, default=4.0, help="Guardian poll interval in seconds")
    parser.add_argument("--briefing-interval", type=float, default=15.0, help="Briefing refresh interval in seconds")
    parser.add_argument("--screener-port", type=int, default=8776, help="Screener Chrome extension bridge port")
    parser.add_argument("--no-screener", action="store_true", help="Disable embedded :8776 Screener HTTP bridge")
    parser.add_argument("--once", action="store_true", help="Run a single cycle and exit")
    args = parser.parse_args()

    run_guardian_loop(
        poll_seconds=args.poll,
        briefing_interval_seconds=args.briefing_interval,
        screener_port=args.screener_port,
        enable_screener_server=not args.no_screener,
        once=args.once,
    )


if __name__ == "__main__":  # pragma: no cover
    main()
