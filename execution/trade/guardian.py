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
  5. Refreshes `cockpit_briefing.json` every ~20s (never forcing a live NSE auction
     call) and hosts `:8776` Screener bridge.
"""
from __future__ import annotations

import argparse
import fcntl
import inspect
import json
import os
import signal
import subprocess
import sys
import threading
import time
import traceback
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:  # pragma: no cover
    IST = timezone.utc

EXECUTION_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = EXECUTION_DIR.parent
REPO_ROOT = PROJECT_ROOT.parent
RUNTIME_DIR = EXECUTION_DIR / "runtime"
HEARTBEAT_PATH = RUNTIME_DIR / "guardian_heartbeat.json"
SAFE_MODE_PATH = RUNTIME_DIR / "safe_mode.json"
# Consecutive failed cycles that latch SAFE MODE (new entries blocked).
SAFE_MODE_FAILURE_THRESHOLD = 3
_TAPE_LOCK = threading.Lock()
_INFLECTION_LOCK = threading.Lock()
_STAGNATION_ALERTED: set[int] = set()
_PROFIT_MILESTONE_ALERTED: Dict[int, float] = {}
_GIVEBACK_WARN_PEAK: Dict[int, float] = {}
_SPOOF_PEAK_TRACKERS: Dict[int, Any] = {}

for _p in (str(REPO_ROOT), str(PROJECT_ROOT), str(EXECUTION_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import execution.trade.armed_exits as armed_exits  # noqa: E402
import execution.trade.armed_triggers as armed_triggers  # noqa: E402
from execution.trade.broker_execution import resolve_trade_mark_from_quotes, round_nse_tick  # noqa: E402
import execution.data.screener_bridge as screener_bridge  # noqa: E402
from execution.cockpit.trader_cockpit import (  # noqa: E402
    INDEX_UNDERLYINGS,
    TraderCockpit,
    _atomic_write_json,
    append_alert,
    compute_trading_days_to_expiry,
    evaluate_session_clock,
    get_cockpit,
    load_fresh_depth_stream_entry,
    publish_depth_stream_snapshot,
)


def _write_heartbeat(payload: Dict[str, Any], path: Optional[Path] = None) -> None:
    _atomic_write_json(path or HEARTBEAT_PATH, payload)


def _write_safe_mode(
    reason_code: str,
    failures: int,
    detail: str,
    path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Latches SAFE MODE on disk. Only a human or agent clears it; no loop timer does."""
    payload: Dict[str, Any] = {
        "reason_code": str(reason_code).upper(),
        "consecutive_failures": int(failures),
        "detail": detail,
        "entered_at": time.time(),
        "entered_at_ist": datetime.now(timezone.utc).astimezone(IST).isoformat(),
    }
    _atomic_write_json(path or SAFE_MODE_PATH, payload)
    return payload


def _run_guarded_cycle(
    cockpit: TraderCockpit,
    *,
    failures: int = 0,
    refresh_briefing: bool = False,
    tape: Optional[Any] = None,
    now_ist: Optional[datetime] = None,
    safe_mode_path: Optional[Path] = None,
    last_known_marks: Optional[Dict[int, Tuple[float, Optional[float]]]] = None,
) -> Dict[str, Any]:
    """Runs ONE cycle with failure containment.

    A stop-loss must never die because one cycle raised. The exception is logged in full, the
    heartbeat is still written (so a watchdog sees a live but unhealthy daemon), and
    SAFE_MODE_FAILURE_THRESHOLD consecutive failures latch SAFE MODE so no new risk is added.
    """
    try:
        extra_kw: Dict[str, Any] = {}
        if last_known_marks is not None:
            extra_kw["last_known_marks"] = last_known_marks
        summary = run_guardian_cycle(
            cockpit, now_ist=now_ist, refresh_briefing=refresh_briefing, tape=tape, **extra_kw
        )
        return {"ok": True, "failures": 0, "safe_mode": False, "summary": summary}
    except Exception:
        tb = traceback.format_exc()
        print(tb, file=sys.stderr)
        failures += 1
        try:
            append_alert(
                "CRITICAL",
                "GUARDIAN_CYCLE_FAILED",
                f"Guardian cycle failed ({failures} consecutive)",
                {"traceback": tb[-4000:]},
            )
        except Exception:
            pass
        try:
            _write_heartbeat(
                {
                    "ts": time.time(),
                    "timestamp_ist": datetime.now(timezone.utc).astimezone(IST).isoformat(),
                    "healthy": False,
                    "consecutive_failures": failures,
                }
            )
        except Exception:
            pass

        entered = False
        if failures >= SAFE_MODE_FAILURE_THRESHOLD:
            try:
                _write_safe_mode(
                    "GUARDIAN_CYCLE_FAILURES", failures, tb[-2000:], path=safe_mode_path
                )
                append_alert(
                    "CRITICAL",
                    "SAFE_MODE_ENTERED",
                    (
                        f"SAFE MODE after {failures} consecutive Guardian cycle failures; "
                        "new entries are blocked until it is cleared"
                    ),
                    {"consecutive_failures": failures},
                )
                entered = True
            except Exception:
                pass
        return {"ok": False, "failures": failures, "safe_mode": entered, "traceback": tb}


def heartbeat_age_seconds(path: Optional[Path] = None, now_ts: Optional[float] = None) -> Optional[float]:
    """Age of the Guardian heartbeat in seconds, or None when it is missing/unreadable."""
    target = path or HEARTBEAT_PATH
    try:
        with open(target, encoding="utf-8") as f:
            data = json.load(f)
        ts = float(data.get("ts") or 0.0)
    except (OSError, ValueError, TypeError):
        return None
    if ts <= 0:
        return None
    now = float(now_ts if now_ts is not None else time.time())
    return max(0.0, now - ts)


def watchdog_should_restart(age: Optional[float], stale_after_seconds: float = 15.0) -> bool:
    """A missing or stale heartbeat means the Guardian is dead: restart it."""
    return age is None or age > float(stale_after_seconds)


def _restart_guardian(poll_seconds: float = 4.0) -> Optional[int]:
    """Starts a detached Guardian daemon and returns its PID (None if the spawn fails)."""
    try:
        proc = subprocess.Popen(
            [sys.executable, "-u", str(Path(__file__).resolve()), "--poll", str(poll_seconds)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return int(proc.pid)
    except Exception:
        return None


def _terminate_pid(pid: Optional[int], wait_seconds: float = 2.5) -> None:
    if not pid or pid <= 0:
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except OSError:
            return
        time.sleep(0.1)


def _read_pid_file(pid_path: Path) -> Optional[int]:
    try:
        if not pid_path.exists():
            return None
        raw = pid_path.read_text(encoding="utf-8").strip().splitlines()[0].strip()
        pid = int(raw)
        return pid if pid > 0 else None
    except Exception:
        return None


def run_watchdog(
    interval_seconds: float = 5.0,
    stale_after_seconds: float = 15.0,
    poll_seconds: float = 4.0,
    max_rounds: Optional[int] = None,
    heartbeat_path: Optional[Path] = None,
    restart_fn: Optional[Any] = None,
    restart_cooldown_seconds: float = 30.0,
    pid_path: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Outside-the-loop watchdog: restarts Guardian when its heartbeat goes stale.

    This is the only thing that survives a Guardian crash, so it must not depend on Guardian.
    `restart_fn(pid)` is injectable so the behaviour can be tested without spawning.
    """
    events: List[Dict[str, Any]] = []
    rounds = 0
    last_restart_ts = 0.0
    last_spawned_pid: Optional[int] = None
    resolved_pid_path = pid_path or (RUNTIME_DIR / "guardian.pid")
    while True:
        now = time.time()
        age = heartbeat_age_seconds(path=heartbeat_path, now_ts=now)
        event: Dict[str, Any] = {
            "ts": now,
            "timestamp_ist": datetime.now(timezone.utc).astimezone(IST).isoformat(),
            "heartbeat_age_s": None if age is None else round(age, 2),
        }
        if watchdog_should_restart(age, stale_after_seconds):
            if last_restart_ts > 0 and (now - last_restart_ts) < float(restart_cooldown_seconds):
                event.update({"action": "COOLDOWN", "pid": last_spawned_pid})
            else:
                if restart_fn is None:
                    stale_pids = {
                        p
                        for p in (last_spawned_pid, _read_pid_file(resolved_pid_path))
                        if p and p > 0 and p != os.getpid()
                    }
                    for stale_pid in stale_pids:
                        _terminate_pid(stale_pid)
                pid = (restart_fn or _restart_guardian)(poll_seconds=poll_seconds)
                last_restart_ts = now
                last_spawned_pid = pid
                if restart_fn is None and pid:
                    try:
                        resolved_pid_path.parent.mkdir(parents=True, exist_ok=True)
                        resolved_pid_path.write_text(f"{pid}\n", encoding="utf-8")
                    except OSError:
                        pass
                event.update({"action": "RESTART", "pid": pid})
                try:
                    append_alert(
                        "CRITICAL",
                        "GUARDIAN_WATCHDOG_RESTART",
                        f"Guardian heartbeat stale ({event['heartbeat_age_s']}s); restarted (PID {pid})",
                        event,
                    )
                except Exception:
                    pass
        else:
            event.update({"action": "OK", "pid": None})
        events.append(event)
        rounds += 1
        if max_rounds is not None and rounds >= max_rounds:
            return events
        time.sleep(max(0.5, float(interval_seconds)))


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


def _check_zero_dte_flat_due(
    trade: Dict[str, Any],
    expiry_str: Optional[str],
    clock: Dict[str, Any],
    policy: Any,
    today: date,
) -> Optional[str]:
    """Enforces 14:55 IST mandatory square-off on active 0-DTE expiry positions."""
    if today.weekday() >= 5:
        return None
    flat_t = getattr(policy, "zero_dte_mandatory_flat", (14, 55))
    flat_hhmm = f"{int(flat_t[0]):02d}:{int(flat_t[1]):02d}"
    hhmm_ist = str(clock.get("hhmm_ist") or "")
    if hhmm_ist < flat_hhmm:
        return None

    sym = str(trade.get("underlying") or "").upper().strip()
    contract = str(trade.get("symbol") or "").upper().strip()
    is_exp_day = bool(clock.get("is_expiry_day"))

    import calendar
    import execution.core.trading_calendar as trading_calendar
    from execution.data.dhan_feed import parse_kite_fno_symbol

    parsed = parse_kite_fno_symbol(contract)
    is_zero_dte = False
    if parsed and parsed.get("expiry_date"):
        t_days = compute_trading_days_to_expiry(parsed["expiry_date"], today=today)
        is_zero_dte = t_days is not None and t_days <= 0
    elif parsed and parsed.get("expiry_month"):
        if parsed["expiry_month"] == today.strftime("%Y-%m"):
            last_dom = calendar.monthrange(today.year, today.month)[1]
            has_later_expiry = False
            try:
                has_later_expiry = any(
                    trading_calendar.is_expiry_day(date(today.year, today.month, d))
                    for d in range(today.day + 1, last_dom + 1)
                )
            except Exception:
                has_later_expiry = False
            if not has_later_expiry:
                if expiry_str and str(expiry_str).startswith(parsed["expiry_month"]):
                    t_days = compute_trading_days_to_expiry(expiry_str, today=today)
                    is_zero_dte = t_days is not None and t_days <= 0
                else:
                    is_zero_dte = is_exp_day
    elif is_exp_day:
        if expiry_str:
            t_days = compute_trading_days_to_expiry(expiry_str, today=today)
            is_zero_dte = t_days is not None and t_days == 0
        else:
            is_zero_dte = sym in INDEX_UNDERLYINGS

    if not is_zero_dte:
        return None
    return f"EXPIRY_DAY_FLAT_1455:{contract}@{hhmm_ist}>={flat_hhmm}"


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


def _record_tape(
    tape: Any,
    trades: List[Dict[str, Any]],
    quotes: Dict[str, Any],
    spot_ltps: Dict[str, Any],
    ts: float,
    depth_stream_path: Optional[Path] = None,
) -> None:
    """Appends the 4 s microstructure sample. Must never disturb the safety loop.

    The tape is the only high-frequency record this system keeps; it costs one SQLite insert
    per underlying per poll and needs no extra API call (the quotes and cached L2 WebSocket
    snapshot from `dhan_depth_stream.json` are already in hand).
    """
    if tape is None:
        return
    try:
        # Map each underlying to its traded option quote (if any) so the tape carries the
        # option's bid/ask/ltp/oi alongside the spot LTP. Underlyings without an open trade
        # (or without an armed trigger) still get a row: the spot LTP alone is enough for the
        # later feature build, and skipping them left whole sessions with zero tape rows.
        by_underlying: Dict[str, tuple[str, Dict[str, Any]]] = {}
        for t in trades:
            u = str(t.get("underlying") or "").upper()
            if not u or u in by_underlying:
                continue
            opt_sym = str(t.get("symbol") or "").upper()
            q_opt = quotes.get(opt_sym) or {}
            if opt_sym and q_opt:
                by_underlying[u] = (opt_sym, q_opt)
        for sym, spot_px in (spot_ltps or {}).items():
            sym_u = str(sym).upper()
            opt_sym, q = by_underlying.get(sym_u) or ("", quotes.get(sym_u) or {})
            extra_payload: Dict[str, Any] = {"opt": opt_sym} if opt_sym else {}
            bid_qty5: Optional[int] = None
            ask_qty5: Optional[int] = None
            l1_imb: Optional[float] = None
            depth_entry = load_fresh_depth_stream_entry(
                sym_u, max_age_s=12.0, path=depth_stream_path, now_ts=ts
            )
            if isinstance(depth_entry, dict):
                d20 = depth_entry.get("depth_20") if isinstance(depth_entry.get("depth_20"), dict) else {}
                b5_raw = d20.get("bid_qty5")
                a5_raw = d20.get("ask_qty5")
                if b5_raw is not None and a5_raw is not None and float(b5_raw) > 0 and float(a5_raw) > 0:
                    bid_qty5 = int(b5_raw)
                    ask_qty5 = int(a5_raw)
                    if depth_entry.get("dhan_fut_depth_imb") is not None:
                        l1_imb = float(depth_entry["dhan_fut_depth_imb"])
                    elif d20.get("l2_imb_5") is not None:
                        l1_imb = float(d20["l2_imb_5"])
                extra_payload["l1"] = "dhan_depth_stream"
                for k in (
                    "cks_ofi_norm",
                    "cks_ofi_weighted",
                    "dhan_fut_depth_imb",
                    "pulled_bid_ratio",
                    "pulled_ask_ratio",
                    "iceberg_reload_score",
                ):
                    if depth_entry.get(k) is not None:
                        extra_payload[k] = depth_entry[k]
                for dk, ek in (
                    ("l2_imb_20", "l2_imb_20"),
                    ("best_bid", "fut_best_bid"),
                    ("best_ask", "fut_best_ask"),
                    ("bid_qty20", "bid_qty20"),
                    ("ask_qty20", "ask_qty20"),
                ):
                    if d20.get(dk) is not None:
                        extra_payload[ek] = d20[dk]
            extra = json.dumps(extra_payload) if extra_payload else None
            with _TAPE_LOCK:
                tape.tick(
                    sym_u,
                    ts,
                    spot=float(spot_px) if spot_px else None,
                    bid=q.get("bid"),
                    ask=q.get("ask"),
                    ltp=q.get("ltp"),
                    oi=q.get("oi"),
                    bid_qty5=bid_qty5,
                    ask_qty5=ask_qty5,
                    l1_imb=l1_imb,
                    extra_json=extra,
                )
    except Exception:
        pass


def _cache_live_trade_marks(
    open_trades: List[Dict[str, Any]],
    quotes: Dict[str, Dict[str, Any]],
    last_known_marks: Optional[Dict[int, Tuple[float, Optional[float]]]],
) -> None:
    if last_known_marks is None or not quotes:
        return
    for t in open_trades:
        sym = str(t.get("symbol") or "").upper()
        if not sym or sym not in quotes:
            continue
        short_sym = str(t.get("short_contract") or "").upper()
        if short_sym and short_sym not in quotes:
            continue
        m, sm = resolve_trade_mark_from_quotes(t, quotes)
        if m > 0:
            last_known_marks[int(t["trade_id"])] = (float(m), float(sm) if sm is not None else None)


def _fill_missing_exit_quotes(
    cockpit: TraderCockpit,
    trades: List[Dict[str, Any]],
    quotes: Dict[str, Dict[str, Any]],
    last_known_marks: Optional[Dict[int, Tuple[float, Optional[float]]]],
    *,
    log_alert: bool = True,
) -> None:
    """Re-fetches missing quotes or injects cached last_known_marks before exit valuation."""
    missing_syms: List[str] = []
    for t in trades:
        ls = str(t.get("symbol") or "").upper()
        ss = str(t.get("short_contract") or "").upper()
        if ls and not quotes.get(ls):
            missing_syms.append(ls)
        if ss and not quotes.get(ss):
            missing_syms.append(ss)
    if missing_syms and hasattr(cockpit.feed, "fetch_contract_quotes"):
        try:
            refetched = cockpit.feed.fetch_contract_quotes(list(dict.fromkeys(missing_syms))) or {}
            quotes.update(refetched)
        except Exception:
            pass

    for t in trades:
        tid = int(t["trade_id"])
        ls = str(t.get("symbol") or "").upper()
        ss = str(t.get("short_contract") or "").upper()
        need_long = bool(ls and not quotes.get(ls))
        need_short = bool(ss and not quotes.get(ss))
        if not need_long and not need_short:
            continue
        cached = (last_known_marks or {}).get(tid)
        if cached and float(cached[0]) > 0:
            fb_m = round(float(cached[0]), 2)
            fb_s = (
                round(float(cached[1]), 2)
                if (len(cached) > 1 and cached[1] is not None and float(cached[1]) > 0)
                else round(float(t.get("short_entry_price") or 0.0), 2)
            )
            if need_long:
                # Cached spread net mark is (long_bid - short_ask); reconstruct long leg so resolve_trade_mark_from_quotes does not subtract short_ask twice.
                long_fb = round(fb_m + fb_s, 2) if (ss and fb_s > 0) else fb_m
                quotes[ls] = {"mark": long_fb, "bid": long_fb, "ltp": long_fb, "fallback": "LAST_KNOWN_MARK"}
            if need_short and fb_s > 0:
                quotes[ss] = {"mark": fb_s, "ask": fb_s, "ltp": fb_s, "fallback": "LAST_KNOWN_MARK"}
            if log_alert:
                append_alert(
                    "WARN",
                    "MISSING_EXIT_QUOTE_FALLBACK",
                    f"Missing quote for #{tid} {ls}; using cached last mark ₹{fb_m:.2f}",
                    {"trade_id": tid, "symbol": ls, "mark": fb_m, "source": "LAST_KNOWN_MARK"},
                )
        elif log_alert:
            append_alert(
                "WARN",
                "MISSING_EXIT_QUOTE_FALLBACK",
                f"Missing quote for #{tid} {ls} with no cached mark; broker falling back to entry",
                {"trade_id": tid, "symbol": ls, "source": "ENTRY_FALLBACK"},
            )


def _maybe_auto_trail_open_trade(
    cockpit: TraderCockpit,
    trade: Dict[str, Any],
    mark: float,
    quotes: Dict[str, Dict[str, Any]],
    regime: str,
) -> Optional[Dict[str, Any]]:
    """Deterministically tightens protective stop-loss upward when profit & ATR clearance unlock."""
    pol = getattr(cockpit, "policy", None)
    if pol is None or not bool(getattr(pol, "guardian_auto_trail_enabled", True)):
        return None
    entry_px = float(trade.get("entry_price") or 0.0)
    current_sl = float(trade.get("stop_loss") or 0.0)
    if entry_px <= 0 or current_sl <= 0 or mark <= entry_px or mark <= current_sl:
        return None

    pnl_pct = (mark - entry_px) / entry_px
    tiers = tuple(getattr(pol, "guardian_profit_lock_tiers", ()) or ())
    first_tier_trigger = float(tiers[0][0]) if tiers else 0.15
    min_unlock_pct = max(0.15, first_tier_trigger)
    if pnl_pct < min_unlock_pct:
        return None

    try:
        ctx = cockpit.broker.compute_trail_context(trade, mark, quotes=quotes)
    except Exception:
        return None

    if not bool(ctx.get("breakeven_unlocked")):
        return None

    safe_max = ctx.get("safe_max_trail_sl")
    if safe_max is None:
        return None

    low_b, high_b = (
        float((ctx.get("entry_avoid_band") or [0.0, 0.0])[0]),
        float((ctx.get("entry_avoid_band") or [0.0, 0.0])[1]),
    )
    desired_sl = current_sl
    if bool(getattr(pol, "guardian_auto_trail_breakeven", True)):
        bps = float(getattr(pol, "guardian_auto_trail_friction_bps", 35.0))
        be_floor = round_nse_tick(max(entry_px * (1.0 + bps / 10000.0), high_b))
        desired_sl = max(desired_sl, be_floor)

    for trig_pct, lock_pct in tiers:
        if pnl_pct >= float(trig_pct):
            desired_sl = max(desired_sl, round_nse_tick(entry_px * (1.0 + float(lock_pct))))

    if bool(getattr(pol, "guardian_auto_trail_chandelier", True)) and ctx.get("chandelier_max_sl"):
        desired_sl = max(desired_sl, float(ctx["chandelier_max_sl"]))

    candidate_sl = round_nse_tick(min(desired_sl, float(safe_max)))
    if low_b > 0 and low_b <= candidate_sl < high_b:
        candidate_sl = round_nse_tick(high_b)
    if candidate_sl <= current_sl or candidate_sl >= mark or candidate_sl > float(safe_max) + 1e-6:
        return None

    spread_w = float(ctx.get("spread_width") or 0.25)
    min_step = round_nse_tick(max(0.50, spread_w * 2.0, entry_px * 0.015))
    crossing_be = current_sl < high_b <= candidate_sl
    if not crossing_be and (candidate_sl - current_sl) < min_step:
        return None

    tid = int(trade["trade_id"])
    res = cockpit.broker.execute_exit(
        trade=trade,
        mark=round(mark, 2),
        action="TRAIL_SL",
        reason=(
            f"GUARDIAN_AUTO_TRAIL (+{pnl_pct * 100:.1f}% mark ₹{mark:.2f}; "
            f"ATR cushion ₹{float(ctx.get('atr_cushion') or 0.0):.2f})"
        ),
        regime=regime,
        new_sl=candidate_sl,
    )
    if res.get("status") == "SL_UPDATED":
        append_alert(
            "INFO",
            "GUARDIAN_AUTO_TRAIL_SL",
            f"Auto-trailed #{tid} {trade['symbol']} SL ₹{current_sl:.2f} -> ₹{candidate_sl:.2f} "
            f"(mark ₹{mark:.2f}, +{pnl_pct * 100:.1f}%)",
            {"trade_id": tid, "old_sl": current_sl, "new_sl": candidate_sl, "mark": round(mark, 2)},
        )
        return {"trade_id": tid, "old_sl": current_sl, "new_sl": candidate_sl, "mark": round(mark, 2)}
    return None


def _check_stagnation_alert(
    trade: Dict[str, Any],
    mark: float,
    now_ts: float,
    is_expiry_day: bool,
    policy: Any,
) -> Optional[Dict[str, Any]]:
    """Emits a one-time STAGNATION_WARNING when an open trade stalls below +15% past max_stagnation_minutes."""
    tid = int(trade.get("trade_id") or 0)
    if tid <= 0 or tid in _STAGNATION_ALERTED:
        return None
    entry_px = float(trade.get("entry_price") or 0.0)
    if entry_px <= 0.0 or mark <= 0.0:
        return None
    raw_ts = trade.get("entry_timestamp") or trade.get("entry_ts")
    if not raw_ts:
        return None
    try:
        dt = datetime.fromisoformat(str(raw_ts))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        elapsed_min = (float(now_ts) - dt.timestamp()) / 60.0
    except Exception:
        return None

    base_limit = float(getattr(policy, "max_stagnation_minutes", 45.0) or 45.0)
    stag_limit = min(base_limit, 25.0) if is_expiry_day else base_limit
    if elapsed_min < stag_limit:
        return None

    peak_px = max(float(mark), float(trade.get("max_mark_seen") or 0.0))
    max_gain_pct = ((peak_px - entry_px) / entry_px) * 100.0
    if max_gain_pct >= 15.0:
        return None

    _STAGNATION_ALERTED.add(tid)
    msg = (
        f"STAGNATION_WARNING #{tid} {trade.get('symbol')} open {elapsed_min:.0f}m (>= {stag_limit:.0f}m) "
        f"with peak gain only {max_gain_pct:+.1f}% (mark ₹{mark:.2f} vs entry ₹{entry_px:.2f}) — evaluate EXIT to stop theta bleed."
    )
    payload = {
        "trade_id": tid,
        "symbol": trade.get("symbol"),
        "elapsed_minutes": round(elapsed_min, 1),
        "stagnation_limit_minutes": round(stag_limit, 1),
        "max_gain_pct": round(max_gain_pct, 2),
        "mark": round(mark, 2),
    }
    append_alert("WARN", "STAGNATION_WARNING", msg, payload)
    return payload


_PROFIT_MILESTONES_INR = (750.0, 1500.0, 2500.0)


def _check_open_trade_inflection_alerts(
    trade: Dict[str, Any],
    mark: float,
) -> None:
    """Emits deduplicated alerts on profit milestones (+₹750/+₹1500/+₹2500) and >=40% giveback from peak."""
    tid = int(trade.get("trade_id") or 0)
    entry_px = float(trade.get("entry_price") or 0.0)
    qty = int(trade.get("quantity") or 0)
    if tid <= 0 or entry_px <= 0.0 or mark <= 0.0 or qty <= 0:
        return

    curr_pnl = round((mark - entry_px) * qty, 2)
    peak_pts = max(0.0, float(trade.get("max_mark_seen") or entry_px) - entry_px, mark - entry_px)
    peak_pnl = round(peak_pts * qty, 2)
    sym = str(trade.get("symbol") or "")

    with _INFLECTION_LOCK:
        prev_ms = float(_PROFIT_MILESTONE_ALERTED.get(tid, 0.0))
        hit_ms = max((m for m in _PROFIT_MILESTONES_INR if curr_pnl >= m), default=0.0)
        if hit_ms > prev_ms:
            _PROFIT_MILESTONE_ALERTED[tid] = hit_ms
            msg_ms = f"Profit milestone #{tid} {sym} crossed +₹{hit_ms:.0f} (live PnL ₹{curr_pnl:+.0f}, mark ₹{mark:.2f})"
            append_alert("INFO", "PROFIT_MILESTONE_REACHED", msg_ms, {"trade_id": tid, "symbol": sym, "milestone_inr": hit_ms, "unrealized_pnl_inr": curr_pnl, "mark": round(mark, 2)})

        if peak_pnl >= 600.0 and curr_pnl <= (peak_pnl * 0.60):
            last_warn_peak = float(_GIVEBACK_WARN_PEAK.get(tid, 0.0))
            if last_warn_peak <= 0.0 or peak_pnl >= (last_warn_peak + 300.0):
                _GIVEBACK_WARN_PEAK[tid] = peak_pnl
                giveback_pct = round(((peak_pnl - curr_pnl) / peak_pnl) * 100.0, 1)
                msg_gb = f"Giveback #{tid} {sym} slipped {giveback_pct:.1f}% off peak +₹{peak_pnl:.0f} to ₹{curr_pnl:+.0f} (mark ₹{mark:.2f})"
                append_alert("WARN", "PROFIT_GIVEBACK_WARN", msg_gb, {"trade_id": tid, "symbol": sym, "peak_pnl_inr": peak_pnl, "unrealized_pnl_inr": curr_pnl, "giveback_pct": giveback_pct})


def run_guardian_cycle(
    cockpit: TraderCockpit,
    now_ist: Optional[datetime] = None,
    now_ts: Optional[float] = None,
    trigger_path: Optional[Path] = None,
    exit_path: Optional[Path] = None,
    refresh_briefing: bool = False,
    tape: Optional[Any] = None,
    last_known_marks: Optional[Dict[int, Tuple[float, Optional[float]]]] = None,
    depth_stream_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Executes one non-discretionary Guardian cycle."""
    now_dt = now_ist or datetime.now(timezone.utc).astimezone(IST)
    ts = float(now_ts if now_ts is not None else now_dt.timestamp())
    clock = evaluate_session_clock(cockpit.policy, now_ist=now_dt)

    open_trades = cockpit.ledger.get_open_trades()
    active_triggers = armed_triggers.list_triggers(active_only=True, trigger_path=trigger_path, now_ts=ts)

    opt_syms, spot_syms = _collect_contracts_for_trades_and_triggers(open_trades, active_triggers)
    # Whenever the tape is attached, always include the core indices (even when flat OR while
    # holding a single-stock trade/trigger) so multi-day index sessions have no blind gaps.
    if tape is not None:
        for _idx in ("NIFTY", "BANKNIFTY", "FINNIFTY"):
            if _idx not in spot_syms:
                spot_syms.append(_idx)
    quotes = cockpit.feed.fetch_contract_quotes(opt_syms) if opt_syms else {}
    spot_ltps = cockpit.feed.fetch_spot_ltps(spot_syms) if spot_syms else {}
    _cache_live_trade_marks(open_trades, quotes, last_known_marks)
    _record_tape(
        tape, open_trades, quotes, spot_ltps, ts, depth_stream_path=depth_stream_path
    )   # 4 s tape, fail-safe, no API cost

    exits: List[Dict[str, Any]] = []
    trailed_stops: List[Dict[str, Any]] = []

    # 1. CAS-Aware Hard EOD Square-Off
    if (
        open_trades
        and clock.get("phase") != "HOLIDAY_CLOSED"
        and clock["hhmm_ist"] >= clock["eod_square_off_hhmm"]
        and now_dt.weekday() < 5
    ):
        _fill_missing_exit_quotes(cockpit, open_trades, quotes, last_known_marks, log_alert=True)
        sq_kw: Dict[str, Any] = {"reason": f"HARD_EOD_{clock['eod_square_off_hhmm'].replace(':', '')}"}
        try:
            sq_sig = inspect.signature(cockpit.broker.square_off_all)
            if "exit_ts" in sq_sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sq_sig.parameters.values()
            ):
                sq_kw["exit_ts"] = now_dt.isoformat()
        except (TypeError, ValueError):
            pass
        sq_res = cockpit.broker.square_off_all(
            open_trades,
            quotes,
            **sq_kw,
        )
        append_alert(
            "CRITICAL",
            "HARD_EOD_SQUARE_OFF",
            f"Hard EOD square-off triggered at {clock['hhmm_ist']} IST (cutoff {clock['eod_square_off_hhmm']}): {sq_res}",
            sq_res,
        )
        exits.append({"rule": "HARD_EOD_SQUARE_OFF", **sq_res})
        open_trades = cockpit.ledger.get_open_trades()

    spoof_peak_events: List[Dict[str, Any]] = []
    open_tids = {int(t["trade_id"]) for t in open_trades if t.get("trade_id") is not None}
    for _stale_tid in list(_SPOOF_PEAK_TRACKERS):
        if _stale_tid not in open_tids:
            _SPOOF_PEAK_TRACKERS.pop(_stale_tid, None)
    _replay_exit_ts: Optional[str] = None
    try:
        ex_sig = inspect.signature(cockpit.broker.execute_exit)
        if "exit_ts" in ex_sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in ex_sig.parameters.values()
        ):
            _replay_exit_ts = now_dt.isoformat()
    except (TypeError, ValueError):
        _replay_exit_ts = None

    # 2. Hard Option SL, Spot SL, E-5/E-4 Physical Delivery Protection & Deterministic Auto-Trail per Open Position
    for trade in open_trades:
        tid = int(trade["trade_id"])
        sym = str(trade["underlying"]).upper()
        long_sym = str(trade["symbol"]).upper()
        sl_px = float(trade["stop_loss"])
        spot_sl = trade.get("spot_stop_loss")
        direction = str(trade["direction"]).upper()

        mark, short_mark = resolve_trade_mark_from_quotes(
            trade, quotes, last_known_marks=last_known_marks
        )
        if mark > 0:
            try:
                from execution.analytics.dynamic_exit import SpoofFilteredPeakTracker

                trk = _SPOOF_PEAK_TRACKERS.get(tid)
                if trk is None:
                    trk = SpoofFilteredPeakTracker(
                        initial_peak=float(trade.get("max_mark_seen") or trade.get("entry_price") or mark)
                    )
                    _SPOOF_PEAK_TRACKERS[tid] = trk
                lq = quotes.get(long_sym) or {}
                l_bid = float(lq.get("bid") or 0.0)
                l_ask = float(lq.get("ask") or 0.0)
                sp_pct = ((l_ask - l_bid) / mark * 100.0) if (l_ask >= l_bid > 0.0) else 0.0
                sp_res = trk.update(mark, spread_pct=sp_pct)
                if sp_res.spoof_suppressed:
                    spoof_peak_events.append(
                        {
                            "trade_id": tid,
                            "symbol": long_sym,
                            "mark": round(mark, 2),
                            "confirmed_peak": sp_res.confirmed_peak,
                            "raw_peak": sp_res.raw_peak,
                            "note": sp_res.note,
                        }
                    )
            except Exception:
                pass
        if mark > 0 and hasattr(cockpit.ledger, "update_trade_excursion"):
            try:
                cockpit.ledger.update_trade_excursion(
                    trade_id=tid,
                    mark=mark,
                    entry_price=float(trade.get("entry_price") or 0.0),
                    prev_max=trade.get("max_mark_seen"),
                    prev_min=trade.get("min_mark_seen"),
                )
            except Exception:
                pass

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
            contract_exp: Optional[str] = None
            if hasattr(cockpit.feed, "get_contract_meta"):
                try:
                    c_meta = cockpit.feed.get_contract_meta(long_sym, fallback_symbol=sym) or {}
                    contract_exp = c_meta.get("expiry")
                except Exception:
                    contract_exp = None
            if not contract_exp:
                meta = cockpit.feed.get_symbol_meta(sym) or {}
                feed_exp = str(meta.get("expiry") or "") or None
                try:
                    from execution.data.dhan_feed import parse_kite_fno_symbol
                    parsed = parse_kite_fno_symbol(long_sym)
                except Exception:
                    parsed = None
                if parsed and parsed.get("expiry_date"):
                    contract_exp = str(parsed["expiry_date"])
                elif parsed and parsed.get("expiry_month"):
                    exp_mo = str(parsed["expiry_month"])
                    if feed_exp and feed_exp.startswith(exp_mo):
                        contract_exp = feed_exp
                    else:
                        dhan_feed = getattr(cockpit, "dhan_feed", None)
                        if dhan_feed is not None and hasattr(dhan_feed, "resolve_contract_expiry"):
                            try:
                                contract_exp = dhan_feed.resolve_contract_expiry(long_sym)
                            except Exception:
                                contract_exp = None
                        if not contract_exp:
                            try:
                                from execution.data.dhan_feed import infer_monthly_expiry_date
                                contract_exp = infer_monthly_expiry_date(exp_mo)
                            except Exception:
                                contract_exp = None
                else:
                    contract_exp = feed_exp

            deliv_reason = _check_delivery_exit_due(sym, contract_exp, clock["hhmm_ist"], today=now_dt.date())
            if deliv_reason:
                exit_code = "HARD_DELIVERY_EXIT"
                exit_msg = deliv_reason
            else:
                zdte_reason = _check_zero_dte_flat_due(
                    trade=trade,
                    expiry_str=contract_exp,
                    clock=clock,
                    policy=cockpit.policy,
                    today=now_dt.date(),
                )
                if zdte_reason:
                    exit_code = "EXPIRY_DAY_FLAT_1455"
                    exit_msg = zdte_reason

        if exit_code and exit_msg:
            if not quotes.get(long_sym):
                _fill_missing_exit_quotes(cockpit, [trade], quotes, last_known_marks, log_alert=True)
                mark, short_mark = resolve_trade_mark_from_quotes(
                    trade, quotes, last_known_marks=last_known_marks
                )
            reason_str = (
                f"HARD_EOD_1455:{exit_msg}"
                if exit_code == "EXPIRY_DAY_FLAT_1455"
                else f"STOP_LOSS_{exit_code}:{exit_msg}"
            )
            ex_kw: Dict[str, Any] = dict(
                trade=trade,
                mark=round(mark, 2),
                action="EXIT",
                reason=reason_str,
                regime=clock["expiry_regime"],
                short_mark=short_mark,
            )
            if _replay_exit_ts is not None:
                ex_kw["exit_ts"] = _replay_exit_ts
            res = cockpit.broker.execute_exit(**ex_kw)
            append_alert("CRITICAL", exit_code, exit_msg, {"trade_id": tid, "result": res})
            exits.append({"trade_id": tid, "rule": exit_code, "result": res})
        else:
            sll_mon: Optional[Dict[str, Any]] = None
            if hasattr(cockpit.broker, "monitor_resting_sl_l"):
                try:
                    sll_mon = cockpit.broker.monitor_resting_sl_l(
                        trade, current_mark=mark, regime=clock["expiry_regime"]
                    )
                except Exception:
                    sll_mon = None
            if isinstance(sll_mon, dict) and sll_mon.get("status") == "ALREADY_TRADED":
                exits.append(
                    {"trade_id": tid, "rule": "EXCHANGE_SL_ALREADY_TRADED", "result": sll_mon.get("exit_result")}
                )
            elif mark > 0 and quotes.get(long_sym):
                if isinstance(sll_mon, dict) and sll_mon.get("new_order_id"):
                    trade = {**trade, "exchange_sl_order_id": sll_mon["new_order_id"]}
                trailed = _maybe_auto_trail_open_trade(
                    cockpit, trade, mark, quotes, regime=clock["expiry_regime"]
                )
                if trailed:
                    trailed_stops.append(trailed)
                _check_stagnation_alert(
                    trade=trade,
                    mark=mark,
                    now_ts=ts,
                    is_expiry_day=bool(clock.get("is_expiry_day")),
                    policy=cockpit.policy,
                )
                _check_open_trade_inflection_alerts(trade=trade, mark=mark)

    # 2B. Evaluate Master-Armed Exit Rules (Target / Spot-Barrier / Post-Profit Giveback / Spot Trail)
    exit_rule_events: List[Dict[str, Any]] = []
    remaining_open = cockpit.ledger.get_open_trades()
    active_exit_rules = armed_exits.list_exits(
        active_only=True,
        exit_path=exit_path,
        now_ts=ts,
        open_trade_ids={int(t["trade_id"]) for t in remaining_open if t.get("trade_id")},
    )
    if active_exit_rules and remaining_open:
        def _exec_from_armed_exit(**kwargs: Any) -> Dict[str, Any]:
            ex_kw: Dict[str, Any] = dict(
                trade=kwargs["trade"],
                mark=float(kwargs["mark"]),
                action=str(kwargs["action"]),
                reason=str(kwargs["reason"]),
                regime=clock["expiry_regime"],
                exit_lots=kwargs.get("exit_lots"),
                new_sl=kwargs.get("new_sl"),
                short_mark=kwargs.get("short_mark"),
                new_spot_sl=kwargs.get("new_spot_sl"),
            )
            if _replay_exit_ts is not None:
                ex_kw["exit_ts"] = _replay_exit_ts
            return cockpit.broker.execute_exit(**ex_kw)

        exit_rule_events = armed_exits.evaluate_exits_against_quotes(
            open_trades=remaining_open,
            spot_ltps=spot_ltps,
            contract_quotes=quotes,
            exit_executor=_exec_from_armed_exit,
            now_ts=ts,
            exit_path=exit_path,
            last_known_marks=last_known_marks,
            ledger=cockpit.ledger,
        )
        for ev in exit_rule_events:
            ev_name = str(ev.get("event") or "")
            if ev_name == "EXIT_RULE_EXECUTED":
                append_alert(
                    "INFO",
                    "EXIT_RULE_EXECUTED",
                    f"Armed exit {ev.get('exit_id')} (#{ev.get('trade_id')} {ev.get('symbol')}): "
                    f"{ev.get('action')} via {ev.get('rule_code')} @ ₹{ev.get('mark')}",
                    ev,
                )
                if str((ev.get("result") or {}).get("status") or "").upper() in ("CLOSED", "PARTIAL_BOOKED"):
                    exits.append({"trade_id": ev.get("trade_id"), "rule": ev.get("rule_code"), "result": ev.get("result")})
            elif ev_name == "EXIT_RULE_REJECTED":
                append_alert(
                    "WARN",
                    "EXIT_RULE_REJECTED",
                    f"Armed exit {ev.get('exit_id')} (#{ev.get('trade_id')} {ev.get('symbol')}) rejected: {ev.get('result')}",
                    ev,
                )
            elif ev_name == "EXIT_GIVEBACK_ARMED":
                append_alert(
                    "INFO",
                    "EXIT_GIVEBACK_ARMED",
                    f"Giveback lock armed on {ev.get('exit_id')} (#{ev.get('trade_id')} {ev.get('symbol')}) at peak +₹{ev.get('peak_profit_inr')}",
                    ev,
                )

    open_tid_set = {int(t["trade_id"]) for t in cockpit.ledger.get_open_trades() if t.get("trade_id")}
    with _INFLECTION_LOCK:
        for stale_tid in [k for k in _PROFIT_MILESTONE_ALERTED if k not in open_tid_set]:
            _PROFIT_MILESTONE_ALERTED.pop(stale_tid, None)
        for stale_tid in [k for k in _GIVEBACK_WARN_PEAK if k not in open_tid_set]:
            _GIVEBACK_WARN_PEAK.pop(stale_tid, None)

    # 3. Evaluate Master-Armed Spot-Barrier Triggers (ONLY fires if entries_allowed or weekend/test check via authorize_entry)
    trigger_events: List[Dict[str, Any]] = []
    if active_triggers:
        def _exec_from_trigger(**kwargs: Any) -> Dict[str, Any]:
            return cockpit.authorize_entry(
                **kwargs,
                now_ist=now_dt,
                prefetched_quotes=quotes,
                prefetched_spot_ltps=spot_ltps,
            )

        trigger_events = armed_triggers.evaluate_triggers_against_quotes(
            spot_ltps=spot_ltps,
            contract_quotes=quotes,
            entry_executor=_exec_from_trigger,
            now_ts=ts,
            trigger_path=trigger_path,
            exit_path=exit_path,
            ledger=cockpit.ledger,
        )
        for ev in trigger_events:
            ev_name = ev.get("event", "")
            if ev_name in (
                "EXECUTED",
                "REJECTED",
                "EXPIRED",
                "ASK_SLIPPAGE_VETO",
                "SNIPER_SPREAD_VETO",
                "SNIPER_EXHAUSTION_VETO",
                "SNIPER_ASK_DEPTH_VETO",
            ):
                level = "INFO" if ev_name == "EXECUTED" else "WARN"
                append_alert(level, f"TRIGGER_{ev_name}", f"Trigger {ev.get('trigger_id')} ({ev.get('symbol')}): {ev_name}", ev)
            auto_ex = ev.get("armed_exit")
            if isinstance(auto_ex, dict):
                if auto_ex.get("status") == "ARMED_EXIT":
                    ex_id = (auto_ex.get("exit_rule") or {}).get("exit_id")
                    append_alert("INFO", "AUTO_EXIT_ARMED_ON_FILL", f"Auto-armed exit {ex_id} on trigger fill #{ev.get('trade_id')} ({ev.get('symbol')})", auto_ex)
                else:
                    append_alert("WARN", "AUTO_EXIT_ARM_FAILED", f"Auto-exit failed on trigger fill #{ev.get('trade_id')}: {auto_ex.get('reason')}", auto_ex)

    # 4. Periodic Briefing Cache Refresh
    briefing_refreshed = False
    if refresh_briefing:
        try:
            cockpit.build_briefing(force_refresh=True)
            briefing_refreshed = True
            if tape is not None and hasattr(tape, "record_snapshot"):
                for _snap in (getattr(cockpit, "_last_briefing_snapshots", None) or {}).values():
                    try:
                        with _TAPE_LOCK:
                            tape.record_snapshot(_snap, ts=ts)
                    except Exception:
                        pass
        except Exception as exc:
            append_alert("WARN", "BRIEFING_REFRESH_ERROR", str(exc))

    summary = {
        "ts": ts,
        "timestamp_ist": now_dt.isoformat(),
        "phase": clock["phase"],
        "open_trades_checked": len(open_trades),
        "active_triggers_checked": len(active_triggers),
        "active_exits_checked": len(active_exit_rules),
        "exits": exits,
        "exit_rule_events": exit_rule_events,
        "trailed_stops": trailed_stops,
        "trigger_events": trigger_events,
        "spoof_peak_events": spoof_peak_events,
        "briefing_refreshed": briefing_refreshed,
    }
    _write_heartbeat(summary)
    return summary


def _acquire_guardian_singleton_lock(once: bool) -> Any:
    if once:
        return None
    lock_path = HEARTBEAT_PATH.with_name("guardian_daemon.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + 2.5
    while True:
        fh = open(lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fh.seek(0)
            fh.truncate()
            fh.write(f"{os.getpid()}\n")
            fh.flush()
            return fh
        except BlockingIOError:
            fh.close()
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)


def _release_guardian_singleton_lock(fh: Any) -> None:
    if not fh:
        return
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        fh.close()
    except Exception:
        pass


def run_guardian_loop(
    poll_seconds: float = 4.0,
    briefing_interval_seconds: float = 20.0,
    screener_port: int = 8776,
    enable_screener_server: bool = True,
    enable_depth_stream: bool = True,
    once: bool = False,
) -> None:
    daemon_lock_fh = _acquire_guardian_singleton_lock(once)
    if daemon_lock_fh is False:
        append_alert(
            "WARN",
            "GUARDIAN_HEARTBEAT_STALE",
            "Duplicate Guardian daemon detected (guardian_daemon.lock held); aborting.",
        )
        return

    def _emit_startup_heartbeat(phase: str = "STARTUP") -> None:
        try:
            _write_heartbeat(
                {
                    "ts": time.time(),
                    "timestamp_ist": datetime.now(timezone.utc).astimezone(IST).isoformat(),
                    "phase": phase,
                    "open_trades_checked": 0,
                    "active_triggers_checked": 0,
                    "exits": [],
                    "trailed_stops": [],
                    "trigger_events": [],
                    "briefing_refreshed": False,
                }
            )
        except Exception:
            pass

    cockpit: Optional[TraderCockpit] = None
    screener_srv = None
    stop_requested = False
    tape = None
    depth_stream = None
    briefing_thread: Optional[threading.Thread] = None

    def _handle_sig(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    try:
        # Emit heartbeat BEFORE get_cockpit() / :8776 bridge retry waits so the watchdog
        # never misclassifies cold startup I/O as a stale hang.
        _emit_startup_heartbeat("STARTUP_BOOTING")

        cockpit = get_cockpit()
        if enable_screener_server:
            health = screener_bridge.is_bridge_running(port=screener_port)
            if not health.get("running"):
                # A restart overlaps the previous daemon's shutdown: the old `:8776` bridge can
                # still answer the health probe (or still hold the port) for a second or two, so
                # a single attempt either skips the start or raises OSError - and the desk is
                # left with NO bridge once the old daemon exits (2026-12-03 handover). Retry
                # briefly, and prove the port answers before declaring the start done.
                for _attempt in range(4):
                    try:
                        screener_srv = screener_bridge.start_screener_server(
                            port=screener_port, blocking=False
                        )
                    except OSError:
                        screener_srv = None
                    if screener_srv is not None:
                        break
                    if screener_bridge.is_bridge_running(port=screener_port).get("running"):
                        break
                    time.sleep(1.5)

        # 4 s microstructure tape. Optional and fail-safe: a storage problem must never stop a stop-loss.
        try:
            from execution.data.tape import TapeRecorder

            tape_root = (HEARTBEAT_PATH.parent if HEARTBEAT_PATH is not None else RUNTIME_DIR) / "tape"
            tape = TapeRecorder(tape_root, flush_every=max(15, int(60.0 / max(1.0, poll_seconds))))
        except Exception:
            tape = None

        # Continuous 20-level L2 WebSocket stream on front-month index futures (CKS OFI + spoof pull).
        # Optional and strictly fail-safe: disabled in --once mode, tests, or closed sessions.
        depth_prev_books: Dict[str, Tuple[List[Tuple[float, int]], List[Tuple[float, int]], float]] = {}
        if enable_depth_stream and not once and cockpit.dhan_feed is not None:
            try:
                init_clock = evaluate_session_clock(cockpit.policy, now_ist=cockpit._current_ist())
                if (
                    init_clock.get("phase") not in ("POST_MARKET_CLOSED", "WEEKEND_CLOSED", "HOLIDAY_CLOSED")
                    and hasattr(cockpit.dhan_feed, "is_configured")
                    and cockpit.dhan_feed.is_configured(require_today=True)
                    and hasattr(cockpit.dhan_feed, "resolve_index_future_id")
                ):
                    from execution.data.dhan_depth_stream import DhanDepthStream

                    ds = DhanDepthStream(
                        enabled=True,
                        stale_after_s=8.0,
                        session_provider=cockpit.dhan_feed._resolve_session,
                    )
                    reg_count = 0
                    for idx_sym in ("NIFTY", "BANKNIFTY", "FINNIFTY"):
                        fut_info = cockpit.dhan_feed.resolve_index_future_id(idx_sym)
                        if fut_info and len(fut_info) >= 2:
                            ds.register_instrument(idx_sym, str(fut_info[1]), str(fut_info[0]))
                            reg_count += 1
                    if reg_count > 0 and ds.start():
                        depth_stream = ds
            except Exception:
                depth_stream = None

        last_briefing_ts = 0.0
        consecutive_failures = 0
        last_known_marks: Dict[int, Tuple[float, Optional[float]]] = {}

        def _async_briefing_worker(cp: TraderCockpit, tp: Any, refresh_ts: float) -> None:
            try:
                cp.build_briefing(force_refresh=True)
                if tp is not None and hasattr(tp, "record_snapshot"):
                    for _snap in (getattr(cp, "_last_briefing_snapshots", None) or {}).values():
                        try:
                            with _TAPE_LOCK:
                                tp.record_snapshot(_snap, ts=refresh_ts)
                        except Exception:
                            pass
            except Exception as exc:
                append_alert("WARN", "BRIEFING_REFRESH_ERROR", str(exc))

        # Write immediate startup heartbeat BEFORE synchronous reconciler / broker network I/O so
        # the watchdog does not mistake startup latency or yesterday's stale heartbeat for a hang.
        _emit_startup_heartbeat("STARTUP_RECONCILING")

        # Startup reconciliation. A ledger row left over from a previous session is not a
        # protected position, and a local success is not exchange execution: say which it is
        # before the first poll can act on a stale book.
        try:
            from execution.core.reconciler import reconcile_positions

            startup_rec = reconcile_positions(cockpit)
            append_alert(
                "INFO" if startup_rec.get("status") != "MISMATCH" else "CRITICAL",
                f"STARTUP_RECONCILE_{startup_rec.get('status')}",
                f"Startup reconcile {startup_rec.get('status')} ({startup_rec.get('source')}): "
                f"{len(startup_rec.get('mismatches') or [])} mismatch(es)",
                startup_rec,
            )
            if startup_rec.get("status") == "MISMATCH":
                _write_safe_mode(
                    "STARTUP_RECONCILE_MISMATCH",
                    0,
                    json.dumps(startup_rec.get("mismatches"), default=str)[:2000],
                )
        except Exception as exc:
            err_txt = str(exc)[:1000]
            is_live = getattr(getattr(cockpit, "policy", None), "target_venue", "PAPER") == "LIVE"
            append_alert(
                "CRITICAL" if is_live else "WARN",
                "STARTUP_RECONCILE_MISMATCH",
                f"Startup reconcile failed: {err_txt}",
            )
            if is_live:
                _write_safe_mode("STARTUP_RECONCILE_MISMATCH", 0, f"Startup reconciler exception: {err_txt}")

        _emit_startup_heartbeat("STARTUP")

        while not stop_requested:
            now_ts = time.time()
            if depth_stream is not None:
                try:
                    publish_depth_stream_snapshot(depth_stream, prev_books=depth_prev_books, now_ts=now_ts)
                except Exception:
                    pass
            should_refresh = (now_ts - last_briefing_ts) >= max(5.0, briefing_interval_seconds)
            if (not once) and should_refresh and (briefing_thread is None or not briefing_thread.is_alive()):
                last_briefing_ts = now_ts
                briefing_thread = threading.Thread(
                    target=_async_briefing_worker,
                    args=(cockpit, tape, now_ts),
                    name="guardian-briefing-refresh",
                    daemon=True,
                )
                briefing_thread.start()

            guarded = _run_guarded_cycle(
                cockpit,
                failures=consecutive_failures,
                refresh_briefing=(should_refresh if once else False),
                tape=tape,
                last_known_marks=last_known_marks,
            )
            consecutive_failures = int(guarded["failures"])
            if once and should_refresh:
                last_briefing_ts = now_ts
            if once:
                break
            time.sleep(max(1.0, poll_seconds))
    finally:
        if briefing_thread is not None and briefing_thread.is_alive():
            try:
                briefing_thread.join(timeout=1.0)
            except Exception:
                pass
        if depth_stream is not None:
            try:
                depth_stream.stop()
            except Exception:
                pass
        if tape is not None:
            try:
                tape.close()
            except Exception:
                pass
        if screener_srv is not None:
            screener_srv.stop()
        _release_guardian_singleton_lock(daemon_lock_fh)


def main() -> None:  # pragma: no cover
    parser = argparse.ArgumentParser(description="AI Trading Guardian Daemon (Safety + Triggers + Screener Bridge)")
    parser.add_argument("--poll", type=float, default=4.0, help="Guardian poll interval in seconds")
    parser.add_argument("--briefing-interval", type=float, default=20.0, help="Briefing refresh interval in seconds (NSE-free rebuild)")
    parser.add_argument("--screener-port", type=int, default=8776, help="Screener Chrome extension bridge port")
    parser.add_argument("--no-screener", action="store_true", help="Disable embedded :8776 Screener HTTP bridge")
    parser.add_argument("--no-depth-stream", action="store_true", help="Disable continuous Dhan 20-level L2 WebSocket stream")
    parser.add_argument("--once", action="store_true", help="Run a single cycle and exit")
    parser.add_argument(
        "--watchdog",
        action="store_true",
        help="Run the external watchdog (restarts Guardian when its heartbeat goes stale) instead of the loop",
    )
    parser.add_argument(
        "--stale-after",
        type=float,
        default=15.0,
        help="Watchdog: restart Guardian when its heartbeat is older than this many seconds",
    )
    args = parser.parse_args()

    if args.watchdog:
        run_watchdog(
            interval_seconds=max(1.0, args.poll),
            stale_after_seconds=args.stale_after,
            poll_seconds=args.poll,
        )
        return

    run_guardian_loop(
        poll_seconds=args.poll,
        briefing_interval_seconds=args.briefing_interval,
        screener_port=args.screener_port,
        enable_screener_server=not args.no_screener,
        enable_depth_stream=not args.no_depth_stream,
        once=args.once,
    )


if __name__ == "__main__":  # pragma: no cover
    main()
