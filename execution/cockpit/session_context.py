#!/usr/bin/env python3
"""Phase router for the MD guidance system.

`get_session_context` is the only supported way to pick a phase doc. The clock alone
cannot see a latched SAFE MODE, a stale Guardian heartbeat, an unreconciled book or a
post-clear cooldown, and picking the wrong doc is how an agent trades a dead session.

`build_session_context` is pure (no I/O) so the acceptance test can cold-start it with a
mocked state. `collect_session_context` gathers the live state and calls it.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:  # pragma: no cover
    IST = timezone.utc

EXECUTION_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = EXECUTION_DIR.parent
JOURNAL_DIR = PROJECT_ROOT / "ai-docs" / "journal"

DOC_PRE_MARKET = "01_pre_market.md"
DOC_SELECTION = "02_trade_selection.md"
DOC_MANAGEMENT = "03_trade_management.md"
DOC_FAILURES = "04_execution_failures.md"
DOC_REVIEW = "07_post_trade_review.md"
DOC_SAFE_MODE = "08_safe_mode.md"

MODE_NORMAL = "NORMAL"
MODE_NO_ENTRIES = "NO_ENTRIES"
MODE_MANAGE_ONLY = "MANAGE_ONLY"
MODE_EXIT_ONLY = "EXIT_ONLY"
MODE_REDUCE_ONLY = "REDUCE_ONLY"
MODE_REVIEW = "REVIEW"

_READ = ["get_session_context", "get_portfolio", "check_alerts"]
_MANAGE = ["get_trade_pulse", "manage_position", "arm_exit", "cancel_exit", "list_exits"]
_SELECT = [
    "get_compact_radar",
    "inspect_symbol",
    "audit_sl_sizing",
    "arm_trigger",
    "authorize_entry",
    "log_stand_aside",
]
_DOCS = {DOC_PRE_MARKET, DOC_SELECTION, DOC_MANAGEMENT, DOC_REVIEW, DOC_SAFE_MODE}


def _minutes_to(hhmm: str, target: str) -> Optional[int]:
    """Minutes from `hhmm` to `target` (HH:MM), None when either is unreadable."""
    try:
        now_h, now_m = (int(p) for p in str(hhmm).split(":", 1))
        tgt_h, tgt_m = (int(p) for p in str(target).split(":", 1))
    except (TypeError, ValueError):
        return None
    return (tgt_h * 60 + tgt_m) - (now_h * 60 + now_m)


def build_session_context(
    clock: Dict[str, Any],
    policy: Any,
    *,
    safe_mode: Optional[Dict[str, Any]] = None,
    reconciliation_required: Optional[Dict[str, Any]] = None,
    heartbeat_age_s: Optional[float] = None,
    watchdog_alive: bool = False,
    open_positions: int = 0,
    triggers_armed: int = 0,
    cooldown_remaining_minutes: float = 0.0,
    spread_entry_enabled: bool = False,
    autonomous_entry_enabled: bool = False,
    heartbeat_stale_after_s: float = 15.0,
    journal_path: Optional[str] = None,
    ivr_implemented: bool = False,
    target_venue: Optional[str] = None,
    running_broker: Optional[str] = None,
    venue_broker_mismatch: Optional[str] = None,
) -> Dict[str, Any]:
    """Routes one session to exactly one phase doc plus the actions it allows."""
    hhmm = str(clock.get("hhmm_ist") or "")
    phase = str(clock.get("phase") or "")
    entries_allowed = bool(clock.get("entries_allowed"))
    is_expiry = bool(clock.get("is_expiry_day"))
    cutoff = getattr(policy, "zero_dte_new_entry_cutoff", (14, 30))
    cutoff_hhmm = f"{int(cutoff[0]):02d}:{int(cutoff[1]):02d}"

    ctx: Dict[str, Any] = {
        "clock": clock,
        "target_venue": target_venue or str(getattr(policy, "target_venue", "PAPER")).upper(),
        "running_broker": running_broker,
        "venue_broker_mismatch": venue_broker_mismatch,
        "open_positions": int(open_positions),
        "triggers_armed": int(triggers_armed),
        "safe_mode": safe_mode,
        "reconciliation_required": reconciliation_required,
        "guardian_heartbeat_age_s": (
            None if heartbeat_age_s is None else round(float(heartbeat_age_s), 2)
        ),
        "watchdog_alive": bool(watchdog_alive),
        "spread_entry_enabled": bool(spread_entry_enabled),
        "autonomous_entry_enabled": bool(autonomous_entry_enabled),
        "ivr_status_unimplemented": not bool(ivr_implemented),
        "ivr_status_note": (
            "Cached Dhan rolling IV history available for IVR"
            if ivr_implemented
            else "IV percentile cache below 60 sessions; iv_dependent regimes stand aside (IVR_UNKNOWN)"
        ),
        "cooldown_remaining_minutes": round(float(cooldown_remaining_minutes or 0.0), 1),
        "minutes_to_entry_cutoff": _minutes_to(
            hhmm,
            str(
                clock.get("entry_cutoff_hhmm")
                or f"{int(getattr(policy, 'entry_cutoff', (14, 40))[0]):02d}:{int(getattr(policy, 'entry_cutoff', (14, 40))[1]):02d}"
            ),
        ),
        "minutes_to_eod_square_off": _minutes_to(
            hhmm,
            str(clock.get("eod_square_off_hhmm") or ("15:20" if is_expiry else "15:25")),
        ),
        "minutes_to_1455_flat": _minutes_to(hhmm, "14:55"),
        "zero_dte_1455_flat_implemented": True,
        "minutes_to_zero_dte_cutoff": _minutes_to(hhmm, cutoff_hhmm) if is_expiry else None,
        "journal_path": journal_path,
        "mistakes_doc": "ai-docs/LESSONS.md",
        "failures_doc": DOC_FAILURES,
    }

    def _out(doc: str, mode: str, reason: str, allowed: List[str], forbidden: List[str]) -> Dict[str, Any]:
        return {**ctx, "doc": doc, "mode": mode, "reason": reason,
                "allowed_actions": allowed, "forbidden_actions": forbidden}

    # 1–3: a fault outranks the clock. Reduce risk, never add it.
    if safe_mode:
        return _out(
            DOC_SAFE_MODE,
            MODE_REDUCE_ONLY,
            f"SAFE_MODE_ACTIVE:{safe_mode.get('reason_code', 'UNKNOWN')}",
            _READ + ["manage_position", "arm_exit", "cancel_exit", "list_exits"],
            ["authorize_entry", "arm_trigger"],
        )
    if reconciliation_required:
        return _out(
            DOC_SAFE_MODE,
            MODE_REDUCE_ONLY,
            f"RECONCILIATION_REQUIRED:{reconciliation_required.get('reason_code', 'UNKNOWN')}",
            _READ + ["manage_position", "arm_exit", "cancel_exit", "list_exits"],
            ["authorize_entry", "arm_trigger"],
        )
    heartbeat_stale = (
        heartbeat_age_s is None or float(heartbeat_age_s) > heartbeat_stale_after_s
    )
    if not watchdog_alive and not heartbeat_stale:
        # A dead watchdog is a fault of its own: nothing restarts the Guardian, so its next
        # crash goes unnoticed and stops are unenforced until a human looks. The Guardian is
        # alive, so exits still work; that is risk reduction, not permission to add risk.
        return _out(
            DOC_SAFE_MODE,
            MODE_NO_ENTRIES,
            "WATCHDOG_DEAD",
            _READ + ["manage_position", "arm_exit", "cancel_exit", "list_exits"],
            ["authorize_entry", "arm_trigger"],
        )
    if heartbeat_stale:
        reason = (
            "GUARDIAN_HEARTBEAT_MISSING"
            if heartbeat_age_s is None
            else f"GUARDIAN_HEARTBEAT_STALE:{round(float(heartbeat_age_s), 1)}s"
        )
        if not watchdog_alive:
            # Dead restarter AND a stale Guardian: nothing is enforcing the stops right now.
            reason = f"WATCHDOG_DEAD:{reason}"
        return _out(
            DOC_SAFE_MODE,
            MODE_REDUCE_ONLY,
            reason,
            _READ + ["manage_position", "arm_exit", "cancel_exit", "list_exits"],
            ["authorize_entry", "arm_trigger"],
        )

    # 4: after the close (or on an NSE holiday/weekend), the day is written up, not traded.
    if phase in ("POST_MARKET_CLOSED", "WEEKEND_CLOSED", "HOLIDAY_CLOSED"):
        return _out(
            DOC_REVIEW,
            MODE_REVIEW,
            f"MARKET_CLOSED:{phase}",
            _READ + ["get_eod_review"],
            ["authorize_entry", "arm_trigger", "manage_position", "arm_exit"],
        )

    # 5: before 09:25 (open auction + opening quarantine) nothing is entered.
    if phase in ("PRE_MARKET", "OPEN_AUCTION", "OPENING_QUARANTINE"):
        return _out(
            DOC_PRE_MARKET,
            MODE_NO_ENTRIES,
            f"PRE_MARKET:{phase}_{hhmm}",
            _READ + ["get_morning_prep", "get_trading_authority", "get_compact_radar", "cancel_trigger"],
            ["authorize_entry", "arm_trigger"],
        )

    # 6: open positions are managed; whether new risk is allowed comes from the clock.
    if open_positions > 0:
        if not entries_allowed:
            reason = (
                f"EXPIRY_DAY_FLAT_1455:{hhmm}"
                if is_expiry and hhmm >= "14:40"
                else f"NO_NEW_ENTRIES:{phase}_{hhmm}"
            )
            return _out(
                DOC_MANAGEMENT,
                MODE_EXIT_ONLY,
                reason,
                _MANAGE + ["check_alerts", "get_session_context"],
                ["authorize_entry", "arm_trigger"],
            )
        return _out(
            DOC_MANAGEMENT,
            MODE_MANAGE_ONLY,
            f"IN_TRADE:{phase}_{hhmm}",
            _MANAGE + _READ + ["get_eod_review"],
            [],
        )

    # 6b: flat, in an open window, but a SAFE MODE clear is still cooling down. The gate
    #     already rejects with SAFE_MODE_EXIT_COOLDOWN; the router must not say NORMAL.
    if cooldown_remaining_minutes and float(cooldown_remaining_minutes) > 0.0:
        minutes = round(float(cooldown_remaining_minutes), 1)
        return _out(
            DOC_SAFE_MODE,
            MODE_NO_ENTRIES,
            f"SAFE_MODE_EXIT_COOLDOWN:{minutes}m",
            _READ + ["manage_position", "arm_exit", "cancel_exit", "list_exits", "check_alerts"],
            ["authorize_entry", "arm_trigger"],
        )

    # 7–9: flat. Selection is allowed only while the clock allows a new entry.
    if entries_allowed:
        return _out(
            DOC_SELECTION,
            MODE_NORMAL,
            f"SELECTION_OPEN:{phase}_{hhmm}",
            _SELECT + _READ,
            [],
        )
    return _out(
        DOC_SELECTION,
        MODE_NO_ENTRIES,
        f"NO_NEW_ENTRIES_FLAT:{phase}_{hhmm}",
        _READ + ["cancel_trigger", "log_stand_aside"],
        ["authorize_entry", "arm_trigger"],
    )


def _watchdog_alive(runtime_dir: Optional[Path] = None) -> bool:
    path = (runtime_dir or EXECUTION_DIR / "runtime") / "guardian_watchdog.pid"
    try:
        pid = int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def collect_session_context(
    cockpit: Any = None,
    now_ist: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Reads the live safety state and routes the session through `build_session_context`."""
    import execution.cockpit.trader_cockpit as trader_cockpit

    co = cockpit or trader_cockpit.get_cockpit()
    now = now_ist or getattr(co, "_current_ist", lambda: None)() or datetime.now(timezone.utc).astimezone(IST)
    policy = co.policy

    heartbeat_age: Optional[float] = None
    try:
        from execution.trade.guardian import heartbeat_age_seconds

        heartbeat_age = heartbeat_age_seconds()
    except Exception:
        heartbeat_age = None

    armed = 0
    try:
        import execution.trade.armed_triggers as armed_triggers

        armed = len(armed_triggers.list_triggers(active_only=True))
    except Exception:
        armed = 0

    try:
        open_trades = len(co.ledger.get_open_trades())
    except Exception:
        open_trades = 0

    cooldown = trader_cockpit.entry_cooldown_remaining_minutes(policy, now_ist=now)
    clock = trader_cockpit.evaluate_session_clock(policy, now_ist=now)
    day = now.astimezone(IST).date().isoformat()

    ivr_implemented = False
    dhan_feed = getattr(co, "dhan_feed", None)
    if dhan_feed is not None:
        try:
            from execution.core.regime_router import MIN_IVR_HISTORY

            ivr_implemented = len(dhan_feed.get_cached_iv_history("NIFTY")) >= MIN_IVR_HISTORY
        except Exception:
            ivr_implemented = False

    broker_obj = getattr(co, "broker", None)
    broker_name = type(broker_obj).__name__ if broker_obj is not None else None
    _, mismatch_reason = trader_cockpit.check_venue_broker_match(policy, broker_obj)

    return build_session_context(
        clock,
        policy,
        safe_mode=trader_cockpit.read_safe_mode(),
        reconciliation_required=trader_cockpit.read_reconciliation_required(),
        heartbeat_age_s=heartbeat_age,
        watchdog_alive=_watchdog_alive(),
        open_positions=open_trades,
        triggers_armed=armed,
        cooldown_remaining_minutes=float(cooldown.get("remaining_minutes") or 0.0),
        spread_entry_enabled=bool(getattr(policy, "spread_entry_enabled", False)),
        autonomous_entry_enabled=bool(
            getattr(policy, "autonomous_entry_enabled", False)
        ),
        journal_path=str(JOURNAL_DIR / f"{day}.md"),
        ivr_implemented=ivr_implemented,
        target_venue=str(getattr(policy, "target_venue", "PAPER")).upper(),
        running_broker=broker_name,
        venue_broker_mismatch=mismatch_reason or None,
    )


def collect_state_card(
    cockpit: Any = None,
    now_ist: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Single compact wake-sync call: phase/mode, venue/broker match, book, triggers, alerts, freshness, decisions."""
    import time as _time
    import execution.cockpit.trader_cockpit as trader_cockpit
    import execution.trade.armed_triggers as armed_triggers

    co = cockpit or trader_cockpit.get_cockpit()
    now = now_ist or getattr(co, "_current_ist", lambda: None)() or datetime.now(timezone.utc).astimezone(IST)
    ctx = collect_session_context(cockpit=co, now_ist=now)
    clk = ctx.get("clock") or {}

    open_rows: List[Dict[str, Any]] = []
    try:
        raw_open = co.ledger.get_open_trades()
        marks = trader_cockpit._read_json_safe(trader_cockpit.RUNTIME_DIR / "last_known_marks.json") or {}
        for t in raw_open:
            sym = str(t.get("symbol") or "").upper()
            mk_raw = marks.get(sym)
            if isinstance(mk_raw, dict) and mk_raw.get("trade_id") is not None and int(mk_raw.get("trade_id") or 0) != int(t.get("trade_id") or 0):
                mk_raw = None
            mk = float(mk_raw.get("mark") if isinstance(mk_raw, dict) else (mk_raw or 0.0)) or None
            en = float(t.get("entry_price") or 0.0)
            qty = int(t.get("quantity") or 0)
            unr = round((mk - en) * qty, 2) if (mk is not None and en > 0 and qty > 0) else None
            open_rows.append(
                {
                    "trade_id": t.get("trade_id"),
                    "symbol": sym,
                    "direction": t.get("direction"),
                    "lots": t.get("lots"),
                    "entry_price": en,
                    "stop_loss": t.get("stop_loss"),
                    "spot_stop_loss": t.get("spot_stop_loss"),
                    "target": t.get("target"),
                    "last_mark": mk,
                    "unrealized_pnl_inr": unr,
                    "exchange_sl_order_id": t.get("exchange_sl_order_id"),
                }
            )
    except Exception:
        open_rows = []

    trg_rows: List[Dict[str, Any]] = []
    try:
        now_ts = _time.time()
        for x in armed_triggers.list_triggers(active_only=True):
            exp_ts = float(x.get("expires_ts") or 0.0)
            trg_rows.append(
                {
                    "trigger_id": x.get("trigger_id"),
                    "symbol": x.get("symbol"),
                    "direction": x.get("direction"),
                    "spot_condition": x.get("spot_condition"),
                    "spot_trigger": x.get("spot_trigger"),
                    "contract": x.get("contract"),
                    "confirm_polls": x.get("confirm_polls"),
                    "max_2m_rank": x.get("max_2m_rank"),
                    "ttl_left_s": max(0, int(exp_ts - now_ts)) if exp_ts > 0 else None,
                }
            )
    except Exception:
        trg_rows = []

    exit_rows: List[Dict[str, Any]] = []
    try:
        import execution.trade.armed_exits as armed_exits

        open_tid_set = {int(r["trade_id"]) for r in open_rows if r.get("trade_id")}
        now_ts_ex = _time.time()
        for x in armed_exits.list_exits(active_only=True, open_trade_ids=open_tid_set):
            exp_ts = float(x.get("expires_ts") or 0.0)
            exit_rows.append(
                {
                    "exit_id": x.get("exit_id"),
                    "trade_id": x.get("trade_id"),
                    "action": x.get("action"),
                    "target_option": x.get("target_option"),
                    "spot_condition": x.get("spot_condition"),
                    "spot_target": x.get("spot_target"),
                    "activate_profit_inr": x.get("activate_profit_inr"),
                    "giveback_pct": x.get("giveback_pct"),
                    "giveback_armed": bool(x.get("_giveback_armed")),
                    "ttl_left_s": max(0, int(exp_ts - now_ts_ex)) if exp_ts > 0 else None,
                }
            )
    except Exception:
        exit_rows = []

    try:
        al = trader_cockpit.check_alerts(mark_read=False, limit=5)
        alerts_card = {
            "unread_count": int(al.get("unread_count") or 0),
            "severity_counts": al.get("unread_severity_counts") or {},
            "top5": [
                {"level": a.get("level"), "code": a.get("code"), "message": str(a.get("message") or "")[:140]}
                for a in (al.get("alerts") or [])[:5]
            ],
        }
    except Exception:
        alerts_card = {"unread_count": 0, "severity_counts": {}, "top5": []}

    b_cache = trader_cockpit._read_json_safe(trader_cockpit.BRIEFING_CACHE_PATH) or {}
    b_ts = float(b_cache.get("generated_ts") or 0.0)
    b_age = round(max(0.0, _time.time() - b_ts), 1) if b_ts > 0 else None
    b_dm = b_cache.get("telemetry_macro") or {}
    ofi_status = b_dm.get("dhan_ofi_status") or ("OK" if b_dm.get("dhan_fut_depth_imb") is not None else "OFI_OFFLINE")

    iv_meta: Dict[str, Any] = {"sessions": 0, "last_date": None, "stale": True}
    dhan_feed = getattr(co, "dhan_feed", None)
    if dhan_feed is not None and hasattr(dhan_feed, "get_iv_cache_meta"):
        try:
            iv_meta = dhan_feed.get_iv_cache_meta("NIFTY", today=now.astimezone(IST).date())
        except Exception:
            pass

    decisions: List[Dict[str, Any]] = []
    try:
        raw_dec = co.ledger.get_recent_cio_decisions(limit=3) if hasattr(co.ledger, "get_recent_cio_decisions") else []
        decisions = [
            {
                "id": d.get("id") or d.get("decision_id"),
                "action": d.get("action"),
                "underlying": d.get("underlying"),
                "contract": d.get("contract"),
                "reasoning": str(d.get("reasoning") or "")[:120],
            }
            for d in raw_dec[:3]
        ]
    except Exception:
        decisions = []

    return {
        "doc": ctx["doc"],
        "mode": ctx["mode"],
        "reason": ctx["reason"],
        "allowed_actions": ctx["allowed_actions"],
        "forbidden_actions": ctx["forbidden_actions"],
        "target_venue": ctx["target_venue"],
        "running_broker": ctx["running_broker"],
        "venue_broker_mismatch": ctx["venue_broker_mismatch"],
        "safe_mode": ctx["safe_mode"],
        "reconciliation_required": ctx["reconciliation_required"],
        "guardian_heartbeat_age_s": ctx["guardian_heartbeat_age_s"],
        "watchdog_alive": ctx["watchdog_alive"],
        "cooldown_remaining_minutes": ctx["cooldown_remaining_minutes"],
        "clock_minutes": {
            "hhmm_ist": clk.get("hhmm_ist"),
            "phase": clk.get("phase"),
            "is_expiry_day": bool(clk.get("is_expiry_day")),
            "minutes_to_entry_cutoff": ctx.get("minutes_to_entry_cutoff"),
            "minutes_to_zero_dte_cutoff": ctx.get("minutes_to_zero_dte_cutoff"),
            "minutes_to_eod_square_off": ctx.get("minutes_to_eod_square_off"),
            "zero_dte_1455_flat_implemented": bool(ctx.get("zero_dte_1455_flat_implemented", True)),
        },
        "open_trades": open_rows,
        "armed_triggers": trg_rows,
        "armed_exits": exit_rows,
        "alerts": alerts_card,
        "freshness": {
            "ofi_status": ofi_status,
            "briefing_age_s": b_age,
            "iv_last_date": iv_meta.get("last_date"),
            "iv_sessions": iv_meta.get("sessions"),
            "iv_stale": bool(iv_meta.get("stale", True)),
        },
        "journal_path": ctx.get("journal_path"),
        "last_decisions": decisions,
    }

