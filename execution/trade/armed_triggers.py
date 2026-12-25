#!/usr/bin/env python3
"""
Persistent Armed Spot-Barrier Triggers (`execution/runtime/armed_triggers.json`).

Only the Master AI Trader can arm or cancel triggers (`arm_trigger` / `cancel_trigger`).
Guardian evaluates ARMED triggers against live spot & option quotes every cycle and
fires via `authorize_entry` ONLY if spot crosses the exact barrier, ask/spread slippage
is within the Master's ceiling, and TTL has not expired.
"""
from __future__ import annotations

import fcntl
import json
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:  # pragma: no cover
    IST = timezone.utc

EXECUTION_DIR = Path(__file__).resolve().parent.parent
RUNTIME_DIR = EXECUTION_DIR / "runtime"
DEFAULT_TRIGGERS_PATH = RUNTIME_DIR / "armed_triggers.json"
DEFAULT_LOCK_PATH = RUNTIME_DIR / "armed_triggers.lock"


def _now_ist_iso(ts: Optional[float] = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc)
    return dt.astimezone(IST).isoformat()


@contextmanager
def _trigger_file_lock(triggers_path: Path) -> Iterator[None]:
    triggers_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = triggers_path.with_suffix(".lock")
    with open(lock_path, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def load_json_records_unlocked(path: Path, key: str = "triggers") -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get(key), list):
            return list(data[key])
        if isinstance(data, list):
            return list(data)
    except Exception:
        pass
    return []


def save_json_records_unlocked(path: Path, records: List[Dict[str, Any]], key: str = "triggers") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    import os
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    payload = {
        "updated_at_ist": _now_ist_iso(),
        "count": len(records),
        key: records,
    }
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        tmp.replace(path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _load_triggers_unlocked(triggers_path: Path) -> List[Dict[str, Any]]:
    return load_json_records_unlocked(triggers_path, key="triggers")


def _save_triggers_unlocked(triggers_path: Path, triggers: List[Dict[str, Any]]) -> None:
    save_json_records_unlocked(triggers_path, triggers, key="triggers")


def normalize_spot_condition(raw: Optional[str]) -> Optional[str]:
    if raw is None or not str(raw).strip():
        return None
    val = str(raw).upper().strip()
    if val in (">=", "GTE", "ABOVE"):
        return "GTE"
    if val in ("<=", "LTE", "BELOW"):
        return "LTE"
    return "__INVALID__"


def arm_trigger(
    symbol: str,
    direction: str,
    spot_condition: str,
    spot_trigger: float,
    contract: str = "",
    short_contract: str = "",
    lots: int = 1,
    max_ask_price: Optional[float] = None,
    max_short_bid: Optional[float] = None,
    stop_loss_option: Optional[float] = None,
    spot_stop_loss: Optional[float] = None,
    target_option: Optional[float] = None,
    ttl_minutes: float = 45.0,
    thesis: str = "",
    trigger_path: Optional[Path] = None,
    now_ts: Optional[float] = None,
    max_spread_pct: Optional[float] = 2.5,
    max_2m_rank: Optional[float] = None,
    confirm_polls: int = 1,
    reclaim_from_spot: Optional[float] = None,
    arm_target_exit: bool = False,
    exit_giveback_activate_inr: Optional[float] = None,
    exit_giveback_pct: float = 0.40,
    exit_giveback_floor_inr: Optional[float] = None,
    exit_spot_condition: Optional[str] = None,
    exit_spot_target: Optional[float] = None,
) -> Dict[str, Any]:
    """Arms a persistent conditional entry order on a spot barrier (plus optional auto-armed exit plan on fill)."""
    sym = str(symbol or "").upper().strip()
    dir_clean = str(direction or "").upper().strip()
    cond = normalize_spot_condition(spot_condition)

    if not sym:
        return {"status": "REJECTED", "reason": "MISSING_SYMBOL"}
    if dir_clean not in ("CE", "PE"):
        return {"status": "REJECTED", "reason": f"INVALID_DIRECTION:{dir_clean}"}
    if cond in (None, "__INVALID__"):
        return {"status": "REJECTED", "reason": f"INVALID_SPOT_CONDITION:{spot_condition}"}

    if float(spot_trigger) <= 0.0:
        return {"status": "REJECTED", "reason": "INVALID_SPOT_TRIGGER"}
    if int(lots) <= 0:
        return {"status": "REJECTED", "reason": "INVALID_LOTS"}
    if reclaim_from_spot is not None:
        r_lvl = float(reclaim_from_spot)
        if r_lvl <= 0.0:
            return {"status": "REJECTED", "reason": f"INVALID_RECLAIM_LEVEL:{r_lvl}"}
        if cond == "GTE" and r_lvl >= float(spot_trigger):
            return {"status": "REJECTED", "reason": f"INVALID_RECLAIM_LEVEL:GTE_needs_{r_lvl}<{spot_trigger}"}
        if cond == "LTE" and r_lvl <= float(spot_trigger):
            return {"status": "REJECTED", "reason": f"INVALID_RECLAIM_LEVEL:LTE_needs_{r_lvl}>{spot_trigger}"}

    # Validate optional auto-exit plan so trigger fill immediately protects profit while away
    exit_plan: Optional[Dict[str, Any]] = None
    has_exit_gb = exit_giveback_activate_inr is not None
    has_exit_spot = exit_spot_target is not None
    if arm_target_exit:
        tgt_val = float(target_option or 0.0)
        if tgt_val <= 0.0:
            return {"status": "REJECTED", "reason": f"INVALID_EXIT_TARGET:{tgt_val}<=0"}
        if max_ask_price is not None and float(max_ask_price) > 0.0 and tgt_val <= float(max_ask_price):
            return {"status": "REJECTED", "reason": f"INVALID_EXIT_TARGET:{tgt_val}<=max_ask_{max_ask_price}"}
    if has_exit_gb:
        act_inr = float(exit_giveback_activate_inr or 0.0)
        if act_inr <= 0.0:
            return {"status": "REJECTED", "reason": f"INVALID_ACTIVATE_PROFIT:{exit_giveback_activate_inr}"}
        if not (0.05 <= float(exit_giveback_pct) <= 0.90):
            return {"status": "REJECTED", "reason": f"INVALID_GIVEBACK_PCT:{exit_giveback_pct}"}
        if exit_giveback_floor_inr is not None and float(exit_giveback_floor_inr) >= act_inr:
            return {"status": "REJECTED", "reason": f"INVALID_FLOOR_PROFIT:{exit_giveback_floor_inr}>={act_inr}"}
    ex_spot_cond = normalize_spot_condition(exit_spot_condition)
    if has_exit_spot:
        if float(exit_spot_target or 0.0) <= 0.0:
            return {"status": "REJECTED", "reason": f"INVALID_SPOT_TARGET:{exit_spot_target}<=0"}
        if ex_spot_cond in (None, "__INVALID__"):
            return {"status": "REJECTED", "reason": f"INVALID_SPOT_CONDITION:{exit_spot_condition}"}
    elif ex_spot_cond == "__INVALID__":
        return {"status": "REJECTED", "reason": f"INVALID_SPOT_CONDITION:{exit_spot_condition}"}

    if arm_target_exit or has_exit_gb or has_exit_spot:
        exit_plan = {
            "arm_target_exit": bool(arm_target_exit),
            "activate_profit_inr": round(float(exit_giveback_activate_inr), 2) if has_exit_gb else None,
            "giveback_pct": round(float(exit_giveback_pct), 4) if has_exit_gb else None,
            "floor_profit_inr": round(float(exit_giveback_floor_inr), 2) if (has_exit_gb and exit_giveback_floor_inr is not None) else None,
            "spot_condition": ex_spot_cond if has_exit_spot else None,
            "spot_target": round(float(exit_spot_target), 2) if has_exit_spot else None,
        }

    ts = float(now_ts if now_ts is not None else time.time())
    ttl_sec = max(60.0, float(ttl_minutes) * 60.0)
    expires_ts = ts + ttl_sec
    tid = f"TRG-{sym}-{uuid.uuid4().hex[:8].upper()}"

    has_reclaim = reclaim_from_spot is not None
    record: Dict[str, Any] = {
        "trigger_id": tid,
        "symbol": sym,
        "direction": dir_clean,
        "spot_condition": cond,
        "spot_trigger": round(float(spot_trigger), 2),
        "reclaim_from_spot": round(float(reclaim_from_spot), 2) if has_reclaim else None,
        "_reclaim_armed": not has_reclaim,
        "contract": str(contract or "").upper().strip(),
        "short_contract": str(short_contract or "").upper().strip(),
        "lots": int(lots),
        "max_ask_price": round(float(max_ask_price), 2) if max_ask_price is not None else None,
        "max_short_bid": round(float(max_short_bid), 2) if max_short_bid is not None else None,
        "max_spread_pct": round(float(max_spread_pct), 2) if max_spread_pct is not None else None,
        "max_2m_rank": round(float(max_2m_rank), 3) if max_2m_rank is not None else None,
        "confirm_polls": max(1, int(confirm_polls)),
        "stop_loss_option": round(float(stop_loss_option), 2) if stop_loss_option is not None else None,
        "spot_stop_loss": round(float(spot_stop_loss), 2) if spot_stop_loss is not None else None,
        "target_option": round(float(target_option), 2) if target_option is not None else None,
        "exit_plan": exit_plan,
        "thesis": str(thesis or f"Armed {dir_clean} spot {cond} {spot_trigger}").strip(),
        "status": "ARMED",
        "status_reason": "WAITING_RECLAIM_TOUCH" if has_reclaim else "WAITING_SPOT_BARRIER",
        "created_ts": ts,
        "created_at_ist": _now_ist_iso(ts),
        "expires_ts": expires_ts,
        "expires_at_ist": _now_ist_iso(expires_ts),
        "triggered_ts": None,
        "trade_id": None,
        "execution_result": None,
    }

    path = trigger_path or DEFAULT_TRIGGERS_PATH
    with _trigger_file_lock(path):
        triggers = _load_triggers_unlocked(path)
        triggers.append(record)
        _save_triggers_unlocked(path, triggers)

    return {"status": "ARMED", "trigger": record}


def cancel_trigger(
    trigger_id: Optional[str] = None,
    symbol: Optional[str] = None,
    trigger_path: Optional[Path] = None,
    reason: str = "CANCELLED_BY_MASTER",
) -> Dict[str, Any]:
    """Cancels matching ARMED triggers by `trigger_id` and/or `symbol` (or all if both omitted)."""
    path = trigger_path or DEFAULT_TRIGGERS_PATH
    tid_target = str(trigger_id).strip() if trigger_id else None
    sym_target = str(symbol).upper().strip() if symbol else None
    cancelled: List[str] = []

    with _trigger_file_lock(path):
        triggers = _load_triggers_unlocked(path)
        for t in triggers:
            if t.get("status") != "ARMED":
                continue
            if tid_target and t.get("trigger_id") != tid_target:
                continue
            if sym_target and t.get("symbol") != sym_target:
                continue
            t["status"] = "CANCELLED"
            t["status_reason"] = reason
            t["cancelled_at_ist"] = _now_ist_iso()
            cancelled.append(str(t["trigger_id"]))
        if cancelled:
            _save_triggers_unlocked(path, triggers)

    return {
        "status": "CANCELLED" if cancelled else "NO_MATCHING_ARMED_TRIGGER",
        "cancelled_ids": cancelled,
        "count": len(cancelled),
    }


def list_triggers(
    active_only: bool = False,
    trigger_path: Optional[Path] = None,
    now_ts: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Lists persisted triggers (optionally filtered to status == 'ARMED' and not expired)."""
    path = trigger_path or DEFAULT_TRIGGERS_PATH
    ts = float(now_ts if now_ts is not None else time.time())
    with _trigger_file_lock(path):
        triggers = _load_triggers_unlocked(path)
        dirty = False
        for trg in triggers:
            if trg.get("status") == "ARMED" and ts >= float(trg.get("expires_ts") or 0.0):
                trg["status"] = "EXPIRED"
                trg["status_reason"] = "TTL_EXPIRED"
                dirty = True
        if dirty:
            _save_triggers_unlocked(path, triggers)
    if active_only:
        return [t for t in triggers if t.get("status") == "ARMED"]
    return triggers


def condition_met(spot: float, condition: str, level: float) -> bool:
    if condition == "GTE":
        return spot >= level
    if condition == "LTE":
        return spot <= level
    return False


_condition_met = condition_met


def _extract_ask(quote: Optional[Dict[str, Any]]) -> float:
    if not quote:
        return 0.0
    ask = float(quote.get("ask") or quote.get("best_ask") or 0.0)
    if ask > 0:
        return ask
    return float(quote.get("ltp") or quote.get("mark") or 0.0)


def _extract_bid(quote: Optional[Dict[str, Any]]) -> float:
    if not quote:
        return 0.0
    bid = float(quote.get("bid") or quote.get("best_bid") or 0.0)
    if bid > 0:
        return bid
    return float(quote.get("ltp") or quote.get("mark") or 0.0)


def evaluate_triggers_against_quotes(
    spot_ltps: Dict[str, float],
    contract_quotes: Dict[str, Dict[str, Any]],
    entry_executor: Callable[..., Dict[str, Any]],
    now_ts: Optional[float] = None,
    trigger_path: Optional[Path] = None,
    exit_path: Optional[Path] = None,
    ledger: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """
    Checks all ARMED triggers against latest spot LTPs and option quotes.
    Maintains lock-free execution (does not hold file lock across network/broker calls).
    Returns chronological events produced during this evaluation pass.
    """
    path = trigger_path or DEFAULT_TRIGGERS_PATH
    ts = float(now_ts if now_ts is not None else time.time())
    events: List[Dict[str, Any]] = []
    ready_to_execute: List[Dict[str, Any]] = []

    with _trigger_file_lock(path):
        triggers = _load_triggers_unlocked(path)
        dirty = False

        for trg in triggers:
            if trg.get("status") != "ARMED":
                continue

            tid = str(trg["trigger_id"])
            sym = str(trg["symbol"]).upper()

            if ts >= float(trg.get("expires_ts") or 0.0):
                trg["status"] = "EXPIRED"
                trg["status_reason"] = "TTL_EXPIRED"
                dirty = True
                events.append({"trigger_id": tid, "symbol": sym, "event": "EXPIRED", "reason": "TTL_EXPIRED"})
                continue

            contract = str(trg.get("contract") or "").strip()
            short_contract = str(trg.get("short_contract") or "").strip()
            long_q = contract_quotes.get(contract) if contract else None
            long_ask = _extract_ask(long_q)
            long_bid = _extract_bid(long_q)

            # Track rolling 2-minute option ask history for anti-exhaustion rank check.
            if contract and long_ask > 0.0:
                hist = [
                    pt for pt in (trg.get("_ask_history_2m") or [])
                    if isinstance(pt, (list, tuple)) and len(pt) == 2 and (ts - float(pt[0])) <= 120.0
                ]
                hist.append([round(ts, 3), round(long_ask, 2)])
                trg["_ask_history_2m"] = hist[-60:]
                dirty = True

            spot = float(spot_ltps.get(sym) or 0.0)
            if spot <= 0.0:
                continue

            reclaim_lvl = trg.get("reclaim_from_spot")
            if reclaim_lvl is not None and not bool(trg.get("_reclaim_armed", True)):
                cond_str = str(trg["spot_condition"])
                touched = (spot <= float(reclaim_lvl)) if cond_str == "GTE" else (spot >= float(reclaim_lvl))
                if touched:
                    trg["_reclaim_armed"] = True
                    trg["status_reason"] = "RECLAIM_TOUCHED_WAIT_BOUNCE"
                    dirty = True
                    events.append({
                        "trigger_id": tid,
                        "symbol": sym,
                        "event": "RECLAIM_ARMED",
                        "spot": spot,
                        "reclaim_from_spot": float(reclaim_lvl),
                    })
                continue

            if not _condition_met(spot, str(trg["spot_condition"]), float(trg["spot_trigger"])):
                if trg.get("_barrier_confirm_count"):
                    trg["_barrier_confirm_count"] = 0
                    dirty = True
                continue

            confirm_polls = max(1, int(trg.get("confirm_polls") or 1))
            if confirm_polls > 1:
                c_count = int(trg.get("_barrier_confirm_count") or 0) + 1
                trg["_barrier_confirm_count"] = c_count
                dirty = True
                if c_count < confirm_polls:
                    trg["status_reason"] = f"WAITING_BARRIER_CONFIRM:{c_count}/{confirm_polls}"
                    events.append({
                        "trigger_id": tid, "symbol": sym, "event": "WAITING_BARRIER_CONFIRM",
                        "spot": spot, "confirm": f"{c_count}/{confirm_polls}",
                    })
                    continue

            # Spot barrier crossed! Verify liquidity, ask-pull, 2m rank & slippage before committing.
            if contract and long_ask <= 0.0:
                events.append({
                    "trigger_id": tid, "symbol": sym, "event": "SKIPPED_NO_QUOTE",
                    "spot": spot, "contract": contract,
                })
                continue

            if contract and isinstance(long_q, dict):
                # 1. Explicit zero ask-depth check (when depth fields are present)
                for depth_key in ("ask_qty", "ask_qty5"):
                    if depth_key in long_q and long_q[depth_key] is not None and int(long_q[depth_key]) <= 0:
                        trg["status_reason"] = f"SNIPER_ASK_DEPTH_VETO:{depth_key}=0"
                        dirty = True
                        events.append({
                            "trigger_id": tid, "symbol": sym, "event": "SNIPER_ASK_DEPTH_VETO",
                            "spot": spot, "contract": contract, "depth_key": depth_key,
                        })
                        long_ask = -1.0
                        break
                if long_ask < 0.0:
                    continue

                # 2. Spread / ask-pull guard
                max_spread_pct = trg.get("max_spread_pct")
                if max_spread_pct is not None and long_bid > 0.0 and long_ask > 0.0:
                    spread_pct = ((long_ask - long_bid) / long_ask) * 100.0
                    if spread_pct > float(max_spread_pct):
                        trg["status_reason"] = f"SNIPER_SPREAD_VETO:{spread_pct:.2f}%>{float(max_spread_pct):.2f}%"
                        dirty = True
                        events.append({
                            "trigger_id": tid, "symbol": sym, "event": "SNIPER_SPREAD_VETO",
                            "spot": spot, "spread_pct": round(spread_pct, 2),
                            "max_spread_pct": float(max_spread_pct),
                        })
                        continue

                # 3. 2-minute option high rank guard (anti-exhaustion)
                max_2m_rank = trg.get("max_2m_rank")
                if max_2m_rank is not None:
                    hist_vals = [float(pt[1]) for pt in (trg.get("_ask_history_2m") or [])]
                    if len(hist_vals) >= 3:
                        low_2m = min(hist_vals)
                        high_2m = max(hist_vals)
                        span_2m = high_2m - low_2m
                        if span_2m >= 0.50:
                            rank_2m = (long_ask - low_2m) / span_2m
                            if rank_2m > float(max_2m_rank):
                                trg["status_reason"] = f"SNIPER_EXHAUSTION_VETO:rank2m={rank_2m:.2f}>{float(max_2m_rank):.2f}"
                                dirty = True
                                events.append({
                                    "trigger_id": tid, "symbol": sym, "event": "SNIPER_EXHAUSTION_VETO",
                                    "spot": spot, "rank_2m": round(rank_2m, 3),
                                    "max_2m_rank": float(max_2m_rank),
                                    "low_2m": low_2m, "high_2m": high_2m, "ask": long_ask,
                                })
                                continue

            max_ask = trg.get("max_ask_price")
            short_bid = None
            if short_contract:
                short_q = contract_quotes.get(short_contract)
                short_bid = _extract_bid(short_q)
                if short_bid <= 0.0:
                    events.append({
                        "trigger_id": tid, "symbol": sym, "event": "SKIPPED_NO_SHORT_BID",
                        "spot": spot, "short_contract": short_contract,
                    })
                    continue
                max_short_bid = trg.get("max_short_bid")
                if max_short_bid is not None and short_bid > float(max_short_bid):
                    trg["status_reason"] = f"SHORT_BID_VETO:{short_bid:.2f}>{float(max_short_bid):.2f}"
                    dirty = True
                    events.append({
                        "trigger_id": tid, "symbol": sym, "event": "SKIPPED_SHORT_BID_VETO",
                        "spot": spot, "short_bid": short_bid, "max_short_bid": float(max_short_bid),
                    })
                    continue
                effective_debit = round(max(0.05, long_ask - short_bid), 2)
                if max_ask is not None and effective_debit > float(max_ask):
                    trg["status_reason"] = f"SPREAD_ASK_SLIPPAGE:{effective_debit:.2f}>{float(max_ask):.2f}"
                    dirty = True
                    events.append({
                        "trigger_id": tid, "symbol": sym, "event": "ASK_SLIPPAGE_VETO",
                        "spot": spot, "ask_price": effective_debit, "max_ask_price": float(max_ask),
                    })
                    continue
            elif max_ask is not None and long_ask > float(max_ask):
                trg["status_reason"] = f"ASK_SLIPPAGE_VETO:{long_ask:.2f}>{float(max_ask):.2f}"
                dirty = True
                events.append({
                    "trigger_id": tid, "symbol": sym, "event": "ASK_SLIPPAGE_VETO",
                    "spot": spot, "ask_price": long_ask, "max_ask_price": float(max_ask),
                })
                continue

            # Reserve trigger so concurrent cycles cannot double-fire
            trg["status"] = "TRIGGERING"
            trg["triggered_ts"] = ts
            trg["triggered_spot"] = spot
            dirty = True
            ready_item = dict(trg)
            ready_item["_resolved_entry_px"] = effective_debit if short_contract else long_ask
            ready_to_execute.append(ready_item)

        if dirty:
            _save_triggers_unlocked(path, triggers)

    # Execute outside file lock
    for trg in ready_to_execute:
        tid = str(trg["trigger_id"])
        sym = str(trg["symbol"])
        try:
            sl_val = trg.get("stop_loss_option")
            resolved_entry = float(trg.get("_resolved_entry_px") or 0.0)
            if sl_val is None and resolved_entry > 0.0:
                sl_val = round(max(0.05, resolved_entry * 0.70), 2)

            exec_res = entry_executor(
                symbol=sym,
                direction=str(trg["direction"]),
                contract=str(trg.get("contract") or ""),
                short_contract=str(trg.get("short_contract") or "") or None,
                lots=int(trg["lots"]),
                stop_loss_option=sl_val,
                spot_stop_loss=trg.get("spot_stop_loss"),
                target_option=trg.get("target_option"),
                thesis=f"[ARMED_TRIGGER {tid} @ spot {trg.get('triggered_spot')}] {trg.get('thesis', '')}".strip(),
            )
        except Exception as exc:
            exec_res = {"status": "ERROR", "error": str(exc)}

        opened = str(exec_res.get("status", "")).upper() == "OPENED_TRADE"
        final_status = "EXECUTED" if opened else "REJECTED"
        armed_exit_res: Optional[Dict[str, Any]] = None
        if opened and isinstance(trg.get("exit_plan"), dict) and exec_res.get("trade_id"):
            plan = trg["exit_plan"]
            actual_entry = float(exec_res.get("entry_price") or 0.0)
            raw_tgt = exec_res.get("target") or trg.get("target_option")
            tgt_opt_arg = (
                float(raw_tgt)
                if (plan.get("arm_target_exit") and raw_tgt is not None and float(raw_tgt) > actual_entry)
                else None
            )
            has_gb_or_spot = (plan.get("activate_profit_inr") is not None) or (plan.get("spot_target") is not None)
            if tgt_opt_arg is not None or has_gb_or_spot:
                try:
                    import execution.trade.armed_exits as armed_exits

                    armed_exit_res = armed_exits.arm_exit(
                        trade_id=int(exec_res["trade_id"]),
                        action="BOOK_PROFIT",
                        target_option=tgt_opt_arg,
                        spot_condition=plan.get("spot_condition"),
                        spot_target=plan.get("spot_target"),
                        activate_profit_inr=plan.get("activate_profit_inr"),
                        giveback_pct=float(plan.get("giveback_pct") or 0.40),
                        floor_profit_inr=plan.get("floor_profit_inr"),
                        reason=f"[AUTO_EXIT_ON_FILL {tid}] {trg.get('thesis', '')}".strip()[:240],
                        exit_path=exit_path,
                        ledger=ledger,
                        now_ts=ts,
                    )
                except Exception as exc:
                    armed_exit_res = {"status": "REJECTED", "reason": f"AUTO_EXIT_ARM_FAILED:{exc}"}
            elif plan.get("arm_target_exit"):
                armed_exit_res = {
                    "status": "REJECTED",
                    "reason": f"INVALID_EXIT_TARGET:{raw_tgt}<=entry_{actual_entry}",
                }

        with _trigger_file_lock(path):
            triggers = _load_triggers_unlocked(path)
            for item in triggers:
                if item.get("trigger_id") == tid:
                    item["status"] = final_status
                    item["status_reason"] = str(exec_res.get("reason") or exec_res.get("status") or final_status)
                    item["trade_id"] = exec_res.get("trade_id")
                    item["execution_result"] = exec_res
                    if armed_exit_res is not None:
                        item["armed_exit_result"] = armed_exit_res
                    break
            _save_triggers_unlocked(path, triggers)

        ev_out: Dict[str, Any] = {
            "trigger_id": tid,
            "symbol": sym,
            "event": final_status,
            "spot": trg.get("triggered_spot"),
            "trade_id": exec_res.get("trade_id"),
            "result": exec_res,
        }
        if armed_exit_res is not None:
            ev_out["armed_exit"] = armed_exit_res
        events.append(ev_out)

    return events
