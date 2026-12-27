#!/usr/bin/env python3
"""
Persistent Armed Exit Rules (`execution/runtime/armed_exits.json`).

Symmetric counterpart to `armed_triggers.py`:
- Only the external AI CIO arms or cancels exit rules (`arm_exit` / `cancel_exit`).
- Guardian evaluates ARMED exit rules against live spot & option quotes every ~4s cycle
  and executes `BOOK_PROFIT` / `PARTIAL_BOOK` / `EXIT` / `TRAIL_SL` through the broker
  WITHOUT waiting minutes for the next AI polling wakeup.
"""
from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from execution.trade.armed_triggers import (
    _now_ist_iso,
    _trigger_file_lock,
    condition_met,
    load_json_records_unlocked,
    normalize_spot_condition as _normalize_spot_condition,
    save_json_records_unlocked,
)
from execution.trade.broker_execution import resolve_trade_mark_from_quotes, round_nse_tick

EXECUTION_DIR = Path(__file__).resolve().parent.parent
RUNTIME_DIR = EXECUTION_DIR / "runtime"
DEFAULT_EXITS_PATH = RUNTIME_DIR / "armed_exits.json"
DEFAULT_EXITS_LOCK_PATH = RUNTIME_DIR / "armed_exits.lock"

_VALID_ACTIONS = ("BOOK_PROFIT", "PARTIAL_BOOK", "EXIT", "TRAIL_SL")


def _resolve_open_trade(trade_id: int, ledger: Optional[Any] = None) -> Optional[Dict[str, Any]]:
    if ledger is None:
        from execution.trade.paper_ledger import AIPaperLedger

        ledger = AIPaperLedger()
    for t in ledger.get_open_trades():
        if int(t.get("trade_id") or 0) == int(trade_id):
            return t
    return None


def validate_exit_plan(
    *,
    target_option: Optional[float] = None,
    reference_entry_px: Optional[float] = None,
    arm_target_exit: bool = False,
    exit_giveback_activate_inr: Optional[float] = None,
    exit_giveback_pct: float = 0.40,
    exit_giveback_floor_inr: Optional[float] = None,
    exit_spot_condition: Optional[str] = None,
    exit_spot_target: Optional[float] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Validates optional CIO auto-exit plan params shared by arm_trigger() and authorize_entry()."""
    has_gb = exit_giveback_activate_inr is not None
    has_spot = exit_spot_target is not None
    if arm_target_exit:
        tgt_val = float(target_option or 0.0)
        if tgt_val <= 0.0:
            return None, f"INVALID_EXIT_TARGET:{tgt_val}<=0"
        if reference_entry_px is not None and float(reference_entry_px) > 0.0 and tgt_val <= float(reference_entry_px):
            return None, f"INVALID_EXIT_TARGET:{tgt_val}<=entry_{reference_entry_px}"
    if has_gb:
        act_inr = float(exit_giveback_activate_inr or 0.0)
        if act_inr <= 0.0:
            return None, f"INVALID_ACTIVATE_PROFIT:{exit_giveback_activate_inr}"
        if not (0.05 <= float(exit_giveback_pct) <= 0.90):
            return None, f"INVALID_GIVEBACK_PCT:{exit_giveback_pct}"
        if exit_giveback_floor_inr is not None and float(exit_giveback_floor_inr) >= act_inr:
            return None, f"INVALID_FLOOR_PROFIT:{exit_giveback_floor_inr}>={act_inr}"
    ex_spot_cond = _normalize_spot_condition(exit_spot_condition)
    if has_spot:
        if float(exit_spot_target or 0.0) <= 0.0:
            return None, f"INVALID_SPOT_TARGET:{exit_spot_target}<=0"
        if ex_spot_cond in (None, "__INVALID__"):
            return None, f"INVALID_SPOT_CONDITION:{exit_spot_condition}"
    elif ex_spot_cond == "__INVALID__":
        return None, f"INVALID_SPOT_CONDITION:{exit_spot_condition}"

    if not (arm_target_exit or has_gb or has_spot):
        return None, None

    return {
        "arm_target_exit": bool(arm_target_exit),
        "activate_profit_inr": round(float(exit_giveback_activate_inr), 2) if has_gb else None,
        "giveback_pct": round(float(exit_giveback_pct), 4) if has_gb else None,
        "floor_profit_inr": round(float(exit_giveback_floor_inr), 2) if (has_gb and exit_giveback_floor_inr is not None) else None,
        "spot_condition": ex_spot_cond if has_spot else None,
        "spot_target": round(float(exit_spot_target), 2) if has_spot else None,
    }, None


def apply_exit_plan_on_fill(
    *,
    trade_id: int,
    actual_entry_price: float,
    target_option: Optional[float],
    plan: Dict[str, Any],
    source_tag: str,
    exit_path: Optional[Path] = None,
    ledger: Optional[Any] = None,
    now_ts: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Arms Guardian 4s exit rules immediately after an entry opens."""
    tgt_opt_arg = (
        float(target_option)
        if (plan.get("arm_target_exit") and target_option is not None and float(target_option) > actual_entry_price)
        else None
    )
    has_gb_or_spot = (plan.get("activate_profit_inr") is not None) or (plan.get("spot_target") is not None)
    if tgt_opt_arg is None and not has_gb_or_spot:
        if plan.get("arm_target_exit"):
            return {
                "status": "REJECTED",
                "reason": f"INVALID_EXIT_TARGET:{target_option}<=entry_{actual_entry_price}",
            }
        return None
    try:
        return arm_exit(
            trade_id=int(trade_id),
            action="BOOK_PROFIT",
            target_option=tgt_opt_arg,
            spot_condition=plan.get("spot_condition"),
            spot_target=plan.get("spot_target"),
            activate_profit_inr=plan.get("activate_profit_inr"),
            giveback_pct=float(plan.get("giveback_pct") or 0.40),
            floor_profit_inr=plan.get("floor_profit_inr"),
            reason=str(source_tag or "AUTO_EXIT_ARMED_ON_FILL")[:240],
            exit_path=exit_path,
            ledger=ledger,
            now_ts=now_ts,
        )
    except Exception as exc:
        return {"status": "REJECTED", "reason": f"AUTO_EXIT_ARM_FAILED:{exc}"}


def arm_exit(
    trade_id: int,
    action: str = "BOOK_PROFIT",
    target_option: Optional[float] = None,
    spot_condition: Optional[str] = None,
    spot_target: Optional[float] = None,
    activate_profit_inr: Optional[float] = None,
    giveback_pct: float = 0.40,
    floor_profit_inr: Optional[float] = None,
    exit_lots: Optional[int] = None,
    new_sl: Optional[float] = None,
    new_spot_sl: Optional[float] = None,
    confirm_polls: int = 1,
    ttl_minutes: float = 360.0,
    reason: str = "",
    exit_path: Optional[Path] = None,
    ledger: Optional[Any] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Arms a deterministic Guardian exit/trail rule on an existing open position."""
    import time

    try:
        tid = int(trade_id)
    except (TypeError, ValueError):
        return {"status": "REJECTED", "reason": f"INVALID_TRADE_ID:{trade_id}"}
    if tid <= 0:
        return {"status": "REJECTED", "reason": f"INVALID_TRADE_ID:{trade_id}"}

    trade = _resolve_open_trade(tid, ledger=ledger)
    if not trade:
        return {"status": "REJECTED", "reason": f"OPEN_TRADE_NOT_FOUND:{tid}"}

    act = str(action or "BOOK_PROFIT").upper().strip()
    if act not in _VALID_ACTIONS:
        return {"status": "REJECTED", "reason": f"UNSUPPORTED_ACTION:{act}"}

    has_target_opt = target_option is not None
    has_spot_tgt = spot_target is not None
    has_giveback = activate_profit_inr is not None
    if not (has_target_opt or has_spot_tgt or has_giveback):
        return {
            "status": "REJECTED",
            "reason": f"INVALID_EXIT_CONDITION:{'supply_target_option_spot_target_or_activate_profit_inr'}",
        }

    entry_px = float(trade.get("entry_price") or 0.0)
    cur_sl = float(trade.get("stop_loss") or 0.0)
    qty = max(1, int(trade.get("quantity") or 1))
    open_lots = max(1, int(trade.get("lots") or 1))

    tgt_opt_val: Optional[float] = None
    if has_target_opt:
        tgt_opt_val = round(float(target_option), 2)
        if tgt_opt_val <= 0.0:
            return {"status": "REJECTED", "reason": f"INVALID_EXIT_TARGET:{tgt_opt_val}<=0"}
        if act in ("BOOK_PROFIT", "PARTIAL_BOOK", "EXIT") and entry_px > 0.0 and tgt_opt_val <= entry_px:
            return {"status": "REJECTED", "reason": f"INVALID_EXIT_TARGET:{tgt_opt_val}<=entry_{entry_px}"}

    spot_cond_clean = _normalize_spot_condition(spot_condition)
    spot_tgt_val: Optional[float] = None
    if has_spot_tgt:
        spot_tgt_val = round(float(spot_target), 2)
        if spot_tgt_val <= 0.0:
            return {"status": "REJECTED", "reason": f"INVALID_SPOT_TARGET:{spot_tgt_val}<=0"}
        if spot_cond_clean in (None, "__INVALID__"):
            return {"status": "REJECTED", "reason": f"INVALID_SPOT_CONDITION:{spot_condition}"}
    elif spot_cond_clean == "__INVALID__":
        return {"status": "REJECTED", "reason": f"INVALID_SPOT_CONDITION:{spot_condition}"}

    act_profit_val: Optional[float] = None
    activate_pts: Optional[float] = None
    gb_pct_val: Optional[float] = None
    floor_val: Optional[float] = None
    floor_pts: Optional[float] = None
    initial_peak_pts = max(0.0, float(trade.get("max_mark_seen") or entry_px) - entry_px)
    giveback_armed = False

    if has_giveback:
        act_profit_val = round(float(activate_profit_inr), 2)
        if act_profit_val <= 0.0:
            return {"status": "REJECTED", "reason": f"INVALID_ACTIVATE_PROFIT:{activate_profit_inr}"}
        gb_pct_val = round(float(giveback_pct), 4)
        if not (0.05 <= gb_pct_val <= 0.90):
            return {"status": "REJECTED", "reason": f"INVALID_GIVEBACK_PCT:{giveback_pct}"}
        activate_pts = round(act_profit_val / qty, 4)
        if floor_profit_inr is not None:
            floor_val = round(float(floor_profit_inr), 2)
            if floor_val >= act_profit_val:
                return {"status": "REJECTED", "reason": f"INVALID_FLOOR_PROFIT:{floor_val}>={act_profit_val}"}
            floor_pts = round(floor_val / qty, 4)
        giveback_armed = initial_peak_pts >= activate_pts

    est_charges_warning: Optional[str] = None
    if has_giveback and floor_val is not None:
        try:
            from execution.trade.paper_ledger import AIPaperLedger

            if trade.get("short_contract"):
                s_in = float(trade.get("short_entry_price") or 0.0)
                est_fric = AIPaperLedger.calculate_vertical_spread_friction(entry_px + s_in, entry_px + s_in, s_in, s_in, qty)
            else:
                est_fric = AIPaperLedger.calculate_indian_friction(entry_px, entry_px, qty)
            if floor_val <= est_fric:
                est_charges_warning = (
                    f"floor_profit_inr (₹{floor_val:.2f} gross) <= est charges ₹{est_fric:.2f} "
                    f"(net exit would be ~₹{floor_val - est_fric:+.2f})"
                )
        except Exception:
            pass

    exit_lots_val: Optional[int] = None
    if act == "PARTIAL_BOOK":
        if open_lots < 2:
            return {"status": "REJECTED", "reason": f"PARTIAL_REQUIRES_MULTI_LOT:lots={open_lots}"}
        exit_lots_val = int(exit_lots) if exit_lots is not None else max(1, open_lots // 2)
        if exit_lots_val <= 0 or exit_lots_val >= open_lots:
            return {"status": "REJECTED", "reason": f"INVALID_EXIT_LOTS:{exit_lots_val}_for_open_{open_lots}"}
    elif exit_lots is not None:
        exit_lots_val = int(exit_lots)
        if exit_lots_val <= 0:
            return {"status": "REJECTED", "reason": f"INVALID_EXIT_LOTS:{exit_lots_val}"}

    new_sl_val = round_nse_tick(float(new_sl)) if new_sl is not None else None
    new_spot_sl_val = round(float(new_spot_sl), 2) if new_spot_sl is not None else None
    if act == "TRAIL_SL":
        if new_sl_val is None and new_spot_sl_val is None:
            return {"status": "REJECTED", "reason": f"MISSING_TRAIL_LEVEL:{'need_new_sl_or_new_spot_sl'}"}
        if new_sl_val is not None and cur_sl > 0.0 and new_sl_val <= cur_sl:
            return {"status": "REJECTED", "reason": f"INVALID_TRAIL_SL:{new_sl_val}<={cur_sl}"}

    polls = int(confirm_polls)
    if polls <= 0:
        return {"status": "REJECTED", "reason": f"INVALID_CONFIRM_POLLS:{confirm_polls}"}
    ttl_min = float(ttl_minutes)
    if ttl_min <= 0.0:
        return {"status": "REJECTED", "reason": f"INVALID_TTL_MINUTES:{ttl_minutes}"}

    ts = float(now_ts if now_ts is not None else time.time())
    expires_ts = ts + max(60.0, ttl_min * 60.0)
    sym = str(trade.get("underlying") or "").upper().strip()
    contract = str(trade.get("symbol") or "").upper().strip()
    exid = f"EXT-{sym or tid}-{uuid.uuid4().hex[:8].upper()}"

    record: Dict[str, Any] = {
        "exit_id": exid,
        "trade_id": tid,
        "symbol": sym,
        "contract": contract,
        "action": act,
        "entry_price": round(entry_px, 2),
        "initial_qty": qty,
        "target_option": tgt_opt_val,
        "spot_condition": spot_cond_clean if has_spot_tgt else None,
        "spot_target": spot_tgt_val,
        "activate_profit_inr": act_profit_val,
        "activate_pts": activate_pts,
        "giveback_pct": gb_pct_val,
        "floor_profit_inr": floor_val,
        "floor_pts": floor_pts,
        "_giveback_armed": giveback_armed,
        "_peak_pts": round(initial_peak_pts, 4),
        "exit_lots": exit_lots_val,
        "new_sl": new_sl_val,
        "new_spot_sl": new_spot_sl_val,
        "confirm_polls": polls,
        "reason": str(reason or f"Armed {act} on #{tid} {contract}").strip(),
        "status": "ARMED",
        "status_reason": "EXIT_GIVEBACK_ARMED" if giveback_armed else "WAITING_EXIT_CONDITIONS",
        "created_ts": ts,
        "created_at_ist": _now_ist_iso(ts),
        "expires_ts": expires_ts,
        "expires_at_ist": _now_ist_iso(expires_ts),
        "triggered_ts": None,
        "execution_result": None,
    }

    path = exit_path or DEFAULT_EXITS_PATH
    with _trigger_file_lock(path):
        exits = load_json_records_unlocked(path, key="exits")
        exits.append(record)
        save_json_records_unlocked(path, exits, key="exits")

    out_res: Dict[str, Any] = {"status": "ARMED_EXIT", "exit_rule": record}
    if est_charges_warning:
        out_res["warning"] = est_charges_warning
    return out_res


def cancel_exit(
    exit_id: Optional[str] = None,
    trade_id: Optional[int] = None,
    exit_path: Optional[Path] = None,
    reason: str = "CANCELLED_BY_MASTER",
) -> Dict[str, Any]:
    """Cancels matching ARMED exit rules by `exit_id` and/or `trade_id` (or all if omitted)."""
    path = exit_path or DEFAULT_EXITS_PATH
    eid_target = str(exit_id).strip() if exit_id else None
    tid_target = int(trade_id) if trade_id is not None else None
    cancelled: List[str] = []

    with _trigger_file_lock(path):
        exits = load_json_records_unlocked(path, key="exits")
        for item in exits:
            if item.get("status") != "ARMED":
                continue
            if eid_target and item.get("exit_id") != eid_target:
                continue
            if tid_target is not None and int(item.get("trade_id") or 0) != tid_target:
                continue
            item["status"] = "CANCELLED"
            item["status_reason"] = reason
            item["cancelled_at_ist"] = _now_ist_iso()
            cancelled.append(str(item["exit_id"]))
        if cancelled:
            save_json_records_unlocked(path, exits, key="exits")

    return {
        "status": "CANCELLED" if cancelled else "NO_MATCHING_ARMED_EXIT",
        "cancelled_ids": cancelled,
        "count": len(cancelled),
    }


def list_exits(
    active_only: bool = True,
    exit_path: Optional[Path] = None,
    now_ts: Optional[float] = None,
    open_trade_ids: Optional[Set[int]] = None,
) -> List[Dict[str, Any]]:
    """Lists persisted armed exit rules, pruning expired TTLs and externally closed trades."""
    import time

    path = exit_path or DEFAULT_EXITS_PATH
    ts = float(now_ts if now_ts is not None else time.time())
    with _trigger_file_lock(path):
        exits = load_json_records_unlocked(path, key="exits")
        dirty = False
        for item in exits:
            if item.get("status") != "ARMED":
                continue
            if open_trade_ids is not None and int(item.get("trade_id") or 0) not in open_trade_ids:
                item["status"] = "CANCELLED"
                item["status_reason"] = "TRADE_ALREADY_CLOSED"
                dirty = True
                continue
            if ts >= float(item.get("expires_ts") or 0.0):
                item["status"] = "EXPIRED"
                item["status_reason"] = "TTL_EXPIRED"
                dirty = True
        if dirty:
            save_json_records_unlocked(path, exits, key="exits")
    if active_only:
        return [item for item in exits if item.get("status") == "ARMED"]
    return exits


def evaluate_exits_against_quotes(
    open_trades: List[Dict[str, Any]],
    spot_ltps: Dict[str, float],
    contract_quotes: Dict[str, Dict[str, Any]],
    exit_executor: Callable[..., Dict[str, Any]],
    now_ts: Optional[float] = None,
    exit_path: Optional[Path] = None,
    last_known_marks: Optional[Dict[int, Tuple[float, Optional[float]]]] = None,
    ledger: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """
    Evaluates all ARMED exit rules against current open trades, option marks, and spot LTPs.
    Holds the file lock only around state read/reserve/commit — never across broker network calls.
    """
    import time

    path = exit_path or DEFAULT_EXITS_PATH
    ts = float(now_ts if now_ts is not None else time.time())
    trades_by_id: Dict[int, Dict[str, Any]] = {int(t["trade_id"]): t for t in open_trades if t.get("trade_id")}
    marks_by_tid: Dict[int, Tuple[float, Optional[float]]] = {}
    has_live_mark_by_tid: Dict[int, bool] = {}
    q_map = contract_quotes if isinstance(contract_quotes, dict) else {}
    for tid, tr in trades_by_id.items():
        lsym = str(tr.get("symbol") or "").upper()
        ssym = str(tr.get("short_contract") or "").upper()
        lq = q_map.get(lsym)
        sq = q_map.get(ssym) if ssym else None
        l_live = isinstance(lq, dict) and float(lq.get("bid") or lq.get("mark") or lq.get("ltp") or lq.get("ask") or 0.0) > 0.0
        s_live = (not ssym) or (isinstance(sq, dict) and float(sq.get("ask") or sq.get("mark") or sq.get("ltp") or sq.get("bid") or 0.0) > 0.0)
        has_cached = bool(last_known_marks and tid in last_known_marks and float(last_known_marks[tid][0] or 0.0) > 0.0)
        has_live_mark_by_tid[tid] = bool((l_live and s_live) or has_cached)
        marks_by_tid[tid] = resolve_trade_mark_from_quotes(tr, contract_quotes, last_known_marks=last_known_marks)

    events: List[Dict[str, Any]] = []
    ready_to_execute: List[Dict[str, Any]] = []
    reserved_full_close_tids: Set[int] = set()

    with _trigger_file_lock(path):
        exits = load_json_records_unlocked(path, key="exits")
        dirty = False

        # Sort deterministic priority per cycle: full closes before partials/trails so no orphan dual execution runs
        priority_map = {"EXIT": 0, "BOOK_PROFIT": 1, "PARTIAL_BOOK": 2, "TRAIL_SL": 3}
        armed_indices = [
            i for i, item in enumerate(exits) if item.get("status") == "ARMED"
        ]
        armed_indices.sort(key=lambda idx: priority_map.get(str(exits[idx].get("action") or "").upper(), 9))

        for idx in armed_indices:
            rule = exits[idx]
            eid = str(rule["exit_id"])
            tid = int(rule.get("trade_id") or 0)
            raw_act = rule.get("action")
            act = str(raw_act or "BOOK_PROFIT").upper()

            if ts >= float(rule.get("expires_ts") or 0.0):
                rule["status"] = "EXPIRED"
                rule["status_reason"] = "TTL_EXPIRED"
                dirty = True
                events.append({"exit_id": eid, "trade_id": tid, "event": "TTL_EXPIRED", "reason": "TTL_EXPIRED"})
                continue

            trade = trades_by_id.get(tid)
            if not trade:
                rule["status"] = "CANCELLED"
                rule["status_reason"] = "TRADE_ALREADY_CLOSED"
                dirty = True
                events.append({"exit_id": eid, "trade_id": tid, "event": "TRADE_ALREADY_CLOSED"})
                continue

            if tid in reserved_full_close_tids:
                continue

            mark, short_mark = marks_by_tid.get(tid, (0.0, None))
            has_live_mark = has_live_mark_by_tid.get(tid, False)
            entry_px = float(trade.get("entry_price") or rule.get("entry_price") or 0.0)
            qty = max(1, int(trade.get("quantity") or 1))
            und = str(trade.get("underlying") or rule.get("symbol") or "").upper()
            spot = float(spot_ltps.get(und) or 0.0)

            curr_pts = (mark - entry_px) if (has_live_mark and mark > 0.0 and entry_px > 0.0) else 0.0
            trigger_code: Optional[str] = None
            trigger_detail: str = ""

            # Update trailing giveback state monotonically ONLY from genuine live/cached marks (never entry_price fallback)
            if rule.get("activate_pts") is not None and has_live_mark and mark > 0.0 and entry_px > 0.0:
                hist_peak_pts = max(0.0, float(trade.get("max_mark_seen") or entry_px) - entry_px)
                prev_peak_pts = float(rule.get("_peak_pts") or 0.0)
                peak_pts = max(prev_peak_pts, hist_peak_pts, curr_pts)
                if peak_pts > prev_peak_pts:
                    rule["_peak_pts"] = round(peak_pts, 4)
                    dirty = True

                act_pts = float(rule["activate_pts"])
                if not bool(rule.get("_giveback_armed")) and peak_pts >= act_pts:
                    rule["_giveback_armed"] = True
                    rule["status_reason"] = "EXIT_GIVEBACK_ARMED"
                    dirty = True
                    events.append({
                        "exit_id": eid,
                        "trade_id": tid,
                        "symbol": und,
                        "event": "EXIT_GIVEBACK_ARMED",
                        "peak_profit_inr": round(peak_pts * qty, 2),
                        "mark": round(mark, 2),
                    })

                if bool(rule.get("_giveback_armed")):
                    gb = float(rule.get("giveback_pct") or 0.40)
                    floor_pts = rule.get("floor_pts")
                    lock_pts = peak_pts * (1.0 - gb)
                    if floor_pts is not None:
                        lock_pts = max(lock_pts, float(floor_pts))
                    if curr_pts <= lock_pts:
                        trigger_code = "EXIT_RULE_GIVEBACK_LOCK"
                        trigger_detail = (
                            f"profit ₹{curr_pts * qty:+.0f} <= giveback lock ₹{lock_pts * qty:+.0f} "
                            f"(peak ₹{peak_pts * qty:+.0f}, keep {(1.0 - gb) * 100:.0f}%)"
                        )

            # Check target_option & spot_target conditions (require confirm_polls consecutive holds)
            cond_hit_code: Optional[str] = None
            cond_hit_detail: str = ""
            if trigger_code is None:
                tgt_opt = rule.get("target_option")
                if tgt_opt is not None and has_live_mark and mark > 0.0 and mark >= float(tgt_opt):
                    cond_hit_code = "EXIT_RULE_TARGET_OPTION_HIT"
                    cond_hit_detail = f"mark ₹{mark:.2f} >= target ₹{float(tgt_opt):.2f}"
                elif rule.get("spot_target") is not None and rule.get("spot_condition") and spot > 0.0:
                    s_cond = str(rule["spot_condition"])
                    s_tgt = float(rule["spot_target"])
                    if condition_met(spot, s_cond, s_tgt):
                        cond_hit_code = "EXIT_RULE_SPOT_BARRIER_HIT"
                        cond_hit_detail = f"{und} spot {spot:.2f} {s_cond} {s_tgt:.2f}"

                if cond_hit_code is not None:
                    polls_needed = max(1, int(rule.get("confirm_polls") or 1))
                    if polls_needed > 1:
                        cnt = int(rule.get("_confirm_count") or 0) + 1
                        rule["_confirm_count"] = cnt
                        dirty = True
                        if cnt < polls_needed:
                            rule["status_reason"] = f"WAITING_EXIT_CONFIRM:{cnt}/{polls_needed}"
                            events.append({
                                "exit_id": eid,
                                "trade_id": tid,
                                "symbol": und,
                                "event": "WAITING_EXIT_CONFIRM",
                                "confirm": f"{cnt}/{polls_needed}",
                                "spot": spot,
                                "mark": round(mark, 2),
                            })
                            continue
                    trigger_code = cond_hit_code
                    trigger_detail = cond_hit_detail
                elif rule.get("_confirm_count"):
                    opt_missing_only = (tgt_opt is not None and rule.get("spot_target") is None and not has_live_mark)
                    if not opt_missing_only:
                        rule["_confirm_count"] = 0
                        dirty = True

            if trigger_code is None:
                continue

            if mark <= 0.0 and act != "TRAIL_SL":
                continue

            rule["status"] = "TRIGGERING"
            rule["triggered_ts"] = ts
            rule["triggered_mark"] = round(mark, 2)
            rule["triggered_spot"] = round(spot, 2) if spot > 0 else None
            dirty = True
            if act in ("BOOK_PROFIT", "EXIT"):
                reserved_full_close_tids.add(tid)
            ready_item = dict(rule)
            ready_item["_trade"] = dict(trade)
            ready_item["_mark"] = round(mark, 2)
            ready_item["_short_mark"] = round(short_mark, 2) if short_mark is not None else None
            ready_item["_trigger_code"] = trigger_code
            ready_item["_trigger_detail"] = trigger_detail
            ready_to_execute.append(ready_item)

        if dirty:
            save_json_records_unlocked(path, exits, key="exits")

    closed_tids: Set[int] = set()
    for item in ready_to_execute:
        eid = str(item["exit_id"])
        tid = int(item["trade_id"])
        trade = item["_trade"]
        act = str(item["action"]).upper()
        trig_code = str(item["_trigger_code"])
        trig_detail = str(item["_trigger_detail"])
        exec_reason = f"GUARDIAN_ARMED_EXIT_{trig_code} [{eid}] ({trig_detail}; {item.get('reason', '')})".strip()

        if tid in closed_tids:
            with _trigger_file_lock(path):
                exits = load_json_records_unlocked(path, key="exits")
                for row in exits:
                    if row.get("exit_id") == eid and row.get("status") == "TRIGGERING":
                        row["status"] = "CANCELLED"
                        row["status_reason"] = "SUPERSEDED_BY_CLOSE"
                save_json_records_unlocked(path, exits, key="exits")
            continue

        if ledger is not None and hasattr(ledger, "get_open_trades"):
            fresh_trade = next((t for t in ledger.get_open_trades() if int(t["trade_id"]) == tid), None)
            if fresh_trade is None:
                closed_tids.add(tid)
                with _trigger_file_lock(path):
                    exits = load_json_records_unlocked(path, key="exits")
                    for row in exits:
                        if row.get("exit_id") == eid and row.get("status") == "TRIGGERING":
                            row["status"] = "CANCELLED"
                            row["status_reason"] = "TRADE_ALREADY_CLOSED"
                    save_json_records_unlocked(path, exits, key="exits")
                events.append({"exit_id": eid, "trade_id": tid, "event": "TRADE_ALREADY_CLOSED"})
                continue
            trade = dict(fresh_trade)

        try:
            exec_res = exit_executor(
                trade=trade,
                mark=float(item["_mark"]),
                short_mark=item["_short_mark"],
                action=act,
                reason=exec_reason,
                exit_lots=item.get("exit_lots"),
                new_sl=item.get("new_sl"),
                new_spot_sl=item.get("new_spot_sl"),
            )
        except Exception as exc:
            exec_res = {"status": "ERROR", "error": str(exc)}

        res_status = str(exec_res.get("status") or "").upper()
        partial_fill_keep_armed = (
            act in ("EXIT", "BOOK_PROFIT")
            and (
                str(exec_res.get("reason") or "").upper() == "PARTIAL_EXIT_FILL"
                or res_status == "PARTIAL_BOOKED"
            )
        )
        succeeded = (res_status in ("CLOSED", "PARTIAL_BOOKED", "SL_UPDATED")) and not partial_fill_keep_armed
        if res_status == "CLOSED":
            closed_tids.add(tid)
        err_reason = str(exec_res.get("reason") or exec_res.get("error") or res_status or trig_code)
        err_upper = err_reason.upper()
        non_retryable = (
            res_status in ("OPEN_TRADE_NOT_FOUND", "UNSUPPORTED_ACTION", "PARTIAL_REQUIRES_MULTI_LOT")
            or res_status.startswith("INVALID_")
            or err_upper in ("OPEN_TRADE_NOT_FOUND", "UNSUPPORTED_ACTION", "PARTIAL_REQUIRES_MULTI_LOT")
            or err_upper.startswith("INVALID_")
        )
        final_status = "EXECUTED" if succeeded else "REJECTED"
        rearmed_retry = False

        with _trigger_file_lock(path):
            exits = load_json_records_unlocked(path, key="exits")
            for row in exits:
                if row.get("exit_id") == eid:
                    if partial_fill_keep_armed:
                        final_status = "ARMED"
                        rearmed_retry = True
                        row["status"] = "ARMED"
                        row["triggered_ts"] = None
                        row["status_reason"] = "PARTIAL_EXIT_FILL"
                    elif succeeded:
                        row["status"] = "EXECUTED"
                        row["status_reason"] = str(exec_res.get("reason") or res_status or trig_code)
                    elif not non_retryable:
                        retry_cnt = int(row.get("_retry_count") or 0) + 1
                        row["_retry_count"] = retry_cnt
                        if retry_cnt < 3:
                            final_status = "ARMED"
                            rearmed_retry = True
                            row["status"] = "ARMED"
                            row["status_reason"] = err_reason
                        else:
                            final_status = "REJECTED"
                            row["status"] = "REJECTED"
                            row["status_reason"] = err_reason
                    else:
                        final_status = "REJECTED"
                        row["status"] = "REJECTED"
                        row["status_reason"] = err_reason
                    row["execution_result"] = exec_res
                elif tid in closed_tids and row.get("status") == "ARMED" and int(row.get("trade_id") or 0) == tid:
                    row["status"] = "CANCELLED"
                    row["status_reason"] = "SUPERSEDED_BY_CLOSE"
            save_json_records_unlocked(path, exits, key="exits")

        event_name = "EXIT_RULE_EXECUTED" if (succeeded or partial_fill_keep_armed) else "EXIT_RULE_REJECTED"
        events.append({
            "exit_id": eid,
            "trade_id": tid,
            "symbol": item.get("symbol"),
            "action": act,
            "rule_code": trig_code,
            "event": event_name,
            "status": final_status,
            "rearmed": rearmed_retry,
            "mark": item["_mark"],
            "spot": item.get("triggered_spot"),
            "result": exec_res,
        })

    return events
