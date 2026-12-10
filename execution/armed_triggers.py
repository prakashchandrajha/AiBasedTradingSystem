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

EXECUTION_DIR = Path(__file__).resolve().parent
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


def _load_triggers_unlocked(triggers_path: Path) -> List[Dict[str, Any]]:
    if not triggers_path.exists():
        return []
    try:
        with open(triggers_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("triggers"), list):
            return list(data["triggers"])
        if isinstance(data, list):
            return list(data)
    except Exception:
        pass
    return []


def _save_triggers_unlocked(triggers_path: Path, triggers: List[Dict[str, Any]]) -> None:
    triggers_path.parent.mkdir(parents=True, exist_ok=True)
    import os
    tmp = triggers_path.with_name(f"{triggers_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    payload = {
        "updated_at_ist": _now_ist_iso(),
        "count": len(triggers),
        "triggers": triggers,
    }
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        tmp.replace(triggers_path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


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
) -> Dict[str, Any]:
    """Arms a persistent conditional entry order on a spot barrier."""
    sym = str(symbol or "").upper().strip()
    dir_clean = str(direction or "").upper().strip()
    cond = str(spot_condition or "").upper().strip()

    if not sym:
        return {"status": "REJECTED", "reason": "MISSING_SYMBOL"}
    if dir_clean not in ("CE", "PE"):
        return {"status": "REJECTED", "reason": f"INVALID_DIRECTION:{dir_clean}"}
    if cond in (">=", "GTE", "ABOVE"):
        cond = "GTE"
    elif cond in ("<=", "LTE", "BELOW"):
        cond = "LTE"
    else:
        return {"status": "REJECTED", "reason": f"INVALID_SPOT_CONDITION:{spot_condition}"}

    if float(spot_trigger) <= 0.0:
        return {"status": "REJECTED", "reason": "INVALID_SPOT_TRIGGER"}
    if int(lots) <= 0:
        return {"status": "REJECTED", "reason": "INVALID_LOTS"}

    ts = float(now_ts if now_ts is not None else time.time())
    ttl_sec = max(60.0, float(ttl_minutes) * 60.0)
    expires_ts = ts + ttl_sec
    tid = f"TRG-{sym}-{uuid.uuid4().hex[:8].upper()}"

    record: Dict[str, Any] = {
        "trigger_id": tid,
        "symbol": sym,
        "direction": dir_clean,
        "spot_condition": cond,
        "spot_trigger": round(float(spot_trigger), 2),
        "contract": str(contract or "").upper().strip(),
        "short_contract": str(short_contract or "").upper().strip(),
        "lots": int(lots),
        "max_ask_price": round(float(max_ask_price), 2) if max_ask_price is not None else None,
        "max_short_bid": round(float(max_short_bid), 2) if max_short_bid is not None else None,
        "stop_loss_option": round(float(stop_loss_option), 2) if stop_loss_option is not None else None,
        "spot_stop_loss": round(float(spot_stop_loss), 2) if spot_stop_loss is not None else None,
        "target_option": round(float(target_option), 2) if target_option is not None else None,
        "thesis": str(thesis or f"Armed {dir_clean} spot {cond} {spot_trigger}").strip(),
        "status": "ARMED",
        "status_reason": "WAITING_SPOT_BARRIER",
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


def _condition_met(spot: float, condition: str, level: float) -> bool:
    if condition == "GTE":
        return spot >= level
    if condition == "LTE":
        return spot <= level
    return False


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

            spot = float(spot_ltps.get(sym) or 0.0)
            if spot <= 0.0:
                continue

            if not _condition_met(spot, str(trg["spot_condition"]), float(trg["spot_trigger"])):
                continue

            # Spot barrier crossed! Verify slippage & short-leg quotes before committing.
            contract = str(trg.get("contract") or "").strip()
            short_contract = str(trg.get("short_contract") or "").strip()
            long_q = contract_quotes.get(contract) if contract else None
            long_ask = _extract_ask(long_q)

            if contract and long_ask <= 0.0:
                events.append({
                    "trigger_id": tid, "symbol": sym, "event": "SKIPPED_NO_QUOTE",
                    "spot": spot, "contract": contract,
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
        with _trigger_file_lock(path):
            triggers = _load_triggers_unlocked(path)
            for item in triggers:
                if item.get("trigger_id") == tid:
                    item["status"] = final_status
                    item["status_reason"] = str(exec_res.get("reason") or exec_res.get("status") or final_status)
                    item["trade_id"] = exec_res.get("trade_id")
                    item["execution_result"] = exec_res
                    break
            _save_triggers_unlocked(path, triggers)

        events.append({
            "trigger_id": tid,
            "symbol": sym,
            "event": final_status,
            "spot": trg.get("triggered_spot"),
            "trade_id": exec_res.get("trade_id"),
            "result": exec_res,
        })

    return events
