#!/usr/bin/env python3
"""
AI Trader Cockpit — Slim Execution, Pre-Move Scanning & Discretionary Control Plane.

Design:
- External IDE Agent (Antigravity / Codex / Claude) is Master & Sole Trader.
- This module is the helping hand ("slave"): sub-second breadth -> top-N deep
  synthesis (Telemetry + Varuma + Coiled EMA + Sensibull + Nuvama/GEX + NSE MCP + Screener),
  deterministic safety validation, order routing, position management, and journaling.
- ZERO autonomous auto-entry or autonomous profit-booking.
"""
from __future__ import annotations

import inspect
import json
import math
import os
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:  # pragma: no cover
    IST = timezone.utc

EXECUTION_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = EXECUTION_DIR.parent
REPO_ROOT = PROJECT_ROOT.parent
RUNTIME_DIR = EXECUTION_DIR / "runtime"


def _ensure_paths() -> None:
    for p in (str(REPO_ROOT), str(PROJECT_ROOT), str(EXECUTION_DIR)):
        if p not in sys.path:
            sys.path.insert(0, p)


_ensure_paths()

from execution.data.local_telemetry import LocalTelemetryBridge, LocalTelemetryEngine  # noqa: E402
from execution.trade.broker_execution import (  # noqa: E402
    BaseExecutionBroker,
    get_execution_broker,
    parse_option_strike,
    resolve_trade_mark_from_quotes,
    round_nse_tick,
    trade_action_lock,
)
from execution.analytics.greeks_gex import (  # noqa: E402
    FrontierAnalyticsEngine,
    calendar_session_dte,
    compute_session_vrp,
    effective_dte_days,
)
from execution.core.regime_router import ivr_label, resolve_ivr_percentile, route_regime  # noqa: E402
from execution.data.dhan_feed import DhanFeed, summarize_depth_20  # noqa: E402
from execution.analytics.microstructure import compute_book_features  # noqa: E402
from execution.data.live_kite_feed import INDEX_SPOT_MAP, LiveKiteFeed, LiveMarketSnapshot  # noqa: E402
from execution.trade.paper_ledger import AIPaperLedger  # noqa: E402
from execution.analytics.position_math import (  # noqa: E402
    SESSION_MINUTES,
    adverse_option_move_pts,
    analyze_position,
    estimate_scalp_target_plan,
    estimate_spread_margin_inr,
    leg_exposure,
    one_sigma_option_move_pts,
    open_risk_inr,
    spot_sigma_15m_from_atr,
)
import execution.data.screener_bridge as screener_bridge  # noqa: E402
from execution.analytics.technical_lens import TechnicalLensEngine  # noqa: E402
from execution.analytics.entry_placement import assess_entry_placement, placement_score_penalty  # noqa: E402
from execution.core.trading_policy import TradingPolicy, get_trading_policy  # noqa: E402

from modules.coiled_ema.engine import CandleBar, CoiledEmaEngine  # noqa: E402
from modules.telemetry.engine import TelemetryEngine  # noqa: E402
from modules.sensibull.engine import OptionStrikeData as SensibullStrikeData, SensibullEngine  # noqa: E402
from modules.varuma.engine import NseOfficialMcpClient, VarumaEngine  # noqa: E402

INDEX_UNDERLYINGS = frozenset({"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY"})

BRIEFING_CACHE_PATH = RUNTIME_DIR / "cockpit_briefing.json"
DHAN_DEPTH_STREAM_PATH = RUNTIME_DIR / "dhan_depth_stream.json"
MORNING_PREP_PATH = RUNTIME_DIR / "morning_prep.json"
NSE_MOVERS_CACHE_PATH = RUNTIME_DIR / "nse_movers_cache.json"
ALERTS_LOG_PATH = RUNTIME_DIR / "alerts.jsonl"
ALERTS_CURSOR_PATH = RUNTIME_DIR / "alerts_cursor.json"
MC_CALIBRATION_PATH = RUNTIME_DIR / "calib.json"
_DEPTH_DECAY_WEIGHTS = (0.40, 0.25, 0.15, 0.12, 0.08)
_FLOW_HIST_LOCK = threading.RLock()
_ALERTS_LOCK = threading.RLock()


def _level_qty(lvl: Any) -> float:
    if isinstance(lvl, dict):
        return float(lvl.get("quantity") or lvl.get("qty") or 0.0)
    if isinstance(lvl, (tuple, list)) and len(lvl) >= 2:
        return float(lvl[1] or 0.0)
    return 0.0


def _compute_depth_imbalance(depth_snap: Optional[Dict[str, Any]]) -> Optional[float]:
    """Computes decay-weighted L2 bid/ask imbalance in [-1, +1] from 20-level or 5-level depth."""
    if not isinstance(depth_snap, dict):
        return None
    bids = list(depth_snap.get("bids") or [])
    asks = list(depth_snap.get("asks") or [])
    if not bids and not asks:
        for key in ("imbalance", "l2_decay_imb_20", "l2_imb_20", "l2_imb_5"):
            if depth_snap.get(key) is not None:
                try:
                    return round(max(-1.0, min(1.0, float(depth_snap[key]))), 4)
                except (TypeError, ValueError):
                    return None
        return None
    w_bid = 0.0
    w_ask = 0.0
    for idx, wt in enumerate(_DEPTH_DECAY_WEIGHTS):
        if idx < len(bids):
            w_bid += wt * _level_qty(bids[idx])
        if idx < len(asks):
            w_ask += wt * _level_qty(asks[idx])
    denom = w_bid + w_ask
    if denom <= 0.0:
        return None
    return round(max(-1.0, min(1.0, (w_bid - w_ask) / denom)), 4)


def publish_depth_stream_snapshot(
    depth_stream: Any,
    *,
    symbols: Sequence[str] = ("NIFTY", "BANKNIFTY", "FINNIFTY"),
    prev_books: Optional[Dict[str, Tuple[List[Tuple[float, int]], List[Tuple[float, int]], float]]] = None,
    path: Optional[Path] = None,
    now_ts: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Persist fresh DhanDepthStream CKS OFI, L2 20-depth summary, and spoof metrics to disk."""
    if depth_stream is None or not hasattr(depth_stream, "get_latest"):
        return None
    ref = float(now_ts if now_ts is not None else time.time())
    sym_entries: Dict[str, Any] = {}
    for sym in symbols:
        lbl = str(sym or "").upper().strip()
        if not lbl:
            continue
        res = depth_stream.get_latest(lbl, now_ts=ref)
        frame = res.get("frame") if isinstance(res, dict) else None
        if not isinstance(res, dict) or res.get("stale") or not isinstance(frame, dict):
            continue
        raw_bids = [(float(px), int(qty)) for px, qty in (frame.get("bids") or []) if float(px) > 0 and int(qty) > 0]
        raw_asks = [(float(px), int(qty)) for px, qty in (frame.get("asks") or []) if float(px) > 0 and int(qty) > 0]
        if not raw_bids and not raw_asks:
            continue
        bids_d = [{"price": px, "quantity": qty} for px, qty in raw_bids]
        asks_d = [{"price": px, "quantity": qty} for px, qty in raw_asks]
        d20 = summarize_depth_20(bids_d, asks_d)
        d20["fetched_at"] = float(frame.get("ts") or ref)
        d20["source"] = "dhan_depth_stream"
        imb = _compute_depth_imbalance(d20)
        ofi = frame.get("ofi") if isinstance(frame.get("ofi"), dict) else {}

        prev_b: Optional[List[Tuple[float, int]]] = None
        prev_a: Optional[List[Tuple[float, int]]] = None
        frame_ts = float(frame.get("ts") or ref)
        if prev_books is not None:
            cached_prev = prev_books.get(lbl)
            if cached_prev is not None:
                prev_b, prev_a, prev_ts = cached_prev
                if frame_ts <= prev_ts:
                    prev_b, prev_a = None, None
            if cached_prev is None or frame_ts > cached_prev[2]:
                prev_books[lbl] = (raw_bids, raw_asks, frame_ts)

        book_feats = compute_book_features(raw_bids, raw_asks, prev_bids=prev_b, prev_asks=prev_a)
        sym_entries[lbl] = {
            "ts": frame_ts,
            "age_s": res.get("age_s"),
            "dhan_fut_depth_imb": imb,
            "cks_ofi_norm": round(float(ofi.get("ofi_norm") or 0.0), 4),
            "cks_ofi_weighted": round(float(ofi.get("ofi_weighted") or 0.0), 2),
            "pulled_bid_ratio": book_feats.get("pulled_bid_ratio"),
            "pulled_ask_ratio": book_feats.get("pulled_ask_ratio"),
            "iceberg_reload_score": book_feats.get("iceberg_reload_score"),
            "depth_20": d20,
        }
    if not sym_entries:
        return None
    payload = {"updated_ts": ref, "symbols": sym_entries}
    _atomic_write_json(path or DHAN_DEPTH_STREAM_PATH, payload)
    return payload


def load_fresh_depth_stream_entry(
    symbol: str = "NIFTY",
    *,
    max_age_s: float = 12.0,
    path: Optional[Path] = None,
    now_ts: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Load non-stale continuous DhanDepthStream entry from runtime JSON if active."""
    data = _read_json_safe(path or DHAN_DEPTH_STREAM_PATH)
    if not isinstance(data, dict):
        return None
    ref = float(now_ts if now_ts is not None else time.time())
    updated_ts = float(data.get("updated_ts") or 0.0)
    if updated_ts <= 0.0 or (ref - updated_ts) > max(1.0, float(max_age_s)):
        return None
    entry = (data.get("symbols") or {}).get(str(symbol or "").upper().strip())
    if not isinstance(entry, dict):
        return None
    frame_ts = float(entry.get("ts") or 0.0)
    if frame_ts <= 0.0 or (ref - frame_ts) > max(1.0, float(max_age_s)):
        return None
    return entry


def _update_flow_history_and_deltas(
    *,
    now_ts: float,
    date_ist: str,
    gen_weighted_avg: float,
    ad_ratio: float,
    sector_avgs: Dict[str, float],
    nifty_ltp: float,
    fut_imb: Optional[float] = None,
) -> Dict[str, Any]:
    """Persists circular intraday snapshots in RUNTIME_DIR/flow_history.json and computes 5m/15m deltas."""
    hist_path = RUNTIME_DIR / "flow_history.json"
    with _FLOW_HIST_LOCK:
        raw = _read_json_safe(hist_path) or {}
        rows: List[Dict[str, Any]] = []
        if raw.get("date_ist") == date_ist and isinstance(raw.get("rows"), list):
            rows = [r for r in raw["rows"] if isinstance(r, dict) and r.get("ts")]

        cur_row: Dict[str, Any] = {
            "ts": round(float(now_ts), 2),
            "gen": round(float(gen_weighted_avg), 4),
            "ad": round(float(ad_ratio), 4),
            "nifty": round(float(nifty_ltp or 0.0), 2),
            "sectors": {k: round(float(v), 4) for k, v in sector_avgs.items()},
        }
        if fut_imb is not None:
            cur_row["fut_imb"] = round(float(fut_imb), 4)

        # Keep only snapshots at least 20s apart (or update latest if < 20s) and prune > 3 hours
        cutoff = float(now_ts) - 10800.0
        rows = [r for r in rows if float(r.get("ts") or 0.0) >= cutoff]
        if rows and abs(float(now_ts) - float(rows[-1]["ts"])) < 20.0:
            rows[-1] = cur_row
        else:
            rows.append(cur_row)
        rows = rows[-240:]
        try:
            _atomic_write_json(hist_path, {"date_ist": date_ist, "rows": rows})
        except Exception:
            pass

    def _nearest(target_age_s: float, max_tol_s: float) -> Optional[Dict[str, Any]]:
        best: Optional[Dict[str, Any]] = None
        best_diff = max_tol_s
        for r in rows[:-1]:
            age = float(now_ts) - float(r.get("ts") or 0.0)
            diff = abs(age - target_age_s)
            if age >= 60.0 and diff <= best_diff:
                best_diff = diff
                best = r
        return best

    ref_5m = _nearest(300.0, 240.0)
    ref_15m = _nearest(900.0, 480.0)
    if ref_5m is None and len(rows) >= 2 and (float(now_ts) - float(rows[0]["ts"])) >= 45.0:
        ref_5m = rows[0]

    def _deltas(ref: Optional[Dict[str, Any]]) -> Tuple[Optional[float], Optional[float], Dict[str, float]]:
        if ref is None:
            return None, None, {}
        gd = round(float(gen_weighted_avg) - float(ref.get("gen") or 0.0), 3)
        ad_d = round(float(ad_ratio) - float(ref.get("ad") or 1.0), 3)
        sec_ref = ref.get("sectors") if isinstance(ref.get("sectors"), dict) else {}
        sd: Dict[str, float] = {}
        for sec, cur_v in sector_avgs.items():
            if sec in sec_ref:
                sd[sec] = round(float(cur_v) - float(sec_ref[sec]), 3)
        return gd, ad_d, sd

    g5, ad5, sec5 = _deltas(ref_5m)
    g15, ad15, sec15 = _deltas(ref_15m)
    g_ref = g15 if g15 is not None else g5
    ad_ref = ad15 if ad15 is not None else ad5
    if g_ref is not None and g_ref >= 0.08 and (ad_ref is None or ad_ref >= 0.0):
        gen_turning = "ACCELERATING_BULL"
    elif g_ref is not None and g_ref <= -0.08 and (ad_ref is None or ad_ref <= 0.0):
        gen_turning = "ACCELERATING_BEAR"
    else:
        gen_turning = "FLAT"

    # Compute rolling Z_OFI over buffered futures depth imbalance samples
    fut_samples = [float(r["fut_imb"]) for r in rows[-30:] if r.get("fut_imb") is not None]
    dhan_fut_ofi_z: Optional[float] = None
    if fut_imb is not None and len(fut_samples) >= 5:
        mean_f = sum(fut_samples) / len(fut_samples)
        var_f = sum((x - mean_f) ** 2 for x in fut_samples) / max(1, len(fut_samples) - 1)
        std_f = math.sqrt(max(1e-4, var_f))
        dhan_fut_ofi_z = round(max(-4.0, min(4.0, (float(fut_imb) - mean_f) / std_f)), 2)

    return {
        "history_samples": len(rows),
        "gen_delta_5m": g5,
        "gen_delta_15m": g15,
        "gen_turning": gen_turning,
        "ad_delta_5m": ad5,
        "ad_delta_15m": ad15,
        "sector_delta_5m": sec5,
        "sector_delta_15m": sec15,
        "dhan_fut_ofi_z": dhan_fut_ofi_z,
    }


def _compute_flow_alpha_drift(
    *,
    direction: str,
    spot_price: float,
    vwap: float,
    gen_weighted_avg: float = 0.0,
    gen_delta_15m: float = 0.0,
    ad_ratio: float = 1.0,
    fut_depth_imb: float = 0.0,
    l1_imb: float = 0.0,
) -> float:
    """Computes bounded per-5m-bar Sharpe tilt alpha_drift in [-0.045, +0.045] only when aligned."""
    if spot_price <= 0.0 or vwap <= 0.0:
        return 0.0
    is_ce = str(direction).upper() == "CE"
    # Positive drift pushes spot UP (helps CE, hurts PE); negative pushes spot DOWN (helps PE).
    spot_above = spot_price > vwap
    tilt = 0.0
    if is_ce and spot_above:
        if gen_weighted_avg >= 0.15 or gen_delta_15m >= 0.08:
            tilt += 0.015
        if ad_ratio >= 1.15:
            tilt += 0.010
        if fut_depth_imb >= 0.12 or l1_imb >= 0.18:
            tilt += 0.015
    elif (not is_ce) and (not spot_above):
        if gen_weighted_avg <= -0.15 or gen_delta_15m <= -0.08:
            tilt -= 0.015
        if 0.0 < ad_ratio <= 0.85:
            tilt -= 0.010
        if fut_depth_imb <= -0.12 or l1_imb <= -0.18:
            tilt -= 0.015
    return round(max(-0.045, min(0.045, tilt)), 4)


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False, default=str)
        tmp.replace(path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _read_json_safe(path: Path) -> Optional[Dict[str, Any]]:
    try:
        if not path.exists():
            return None
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


_MARKS_CACHE_LOCK = threading.RLock()


def _marks_cache_file(path: Optional[Path] = None) -> Path:
    return path if path is not None else (RUNTIME_DIR / "last_known_marks.json")


def load_last_known_marks_for_trades(
    open_trades: List[Dict[str, Any]],
    *,
    mem_cache: Optional[Dict[int, Tuple[float, Optional[float]]]] = None,
    path: Optional[Path] = None,
) -> Dict[int, Tuple[float, Optional[float]]]:
    """Loads validated (mark, short_mark) fallback tuples keyed by trade_id across memory and disk."""
    out: Dict[int, Tuple[float, Optional[float]]] = {}
    if not open_trades:
        return out
    disk = _read_json_safe(_marks_cache_file(path)) or {}
    for t in open_trades:
        raw_tid = t.get("trade_id")
        if raw_tid is None:
            continue
        tid = int(raw_tid)
        sym = str(t.get("symbol") or "").upper()
        ssym = str(t.get("short_contract") or "").upper()
        rec = disk.get(sym) if isinstance(disk, dict) else None
        if isinstance(rec, dict):
            rec_tid = rec.get("trade_id")
            rec_short = str(rec.get("short_contract") or "").upper()
            try:
                mk = float(rec.get("mark") or 0.0)
            except (TypeError, ValueError):
                mk = 0.0
            if (rec_tid is None or int(rec_tid) == tid) and rec_short == ssym and mk > 0.0:
                raw_sm = rec.get("short_mark")
                try:
                    sm_val = float(raw_sm) if raw_sm is not None else None
                except (TypeError, ValueError):
                    sm_val = None
                out[tid] = (round(mk, 2), round(sm_val, 2) if (sm_val is not None and sm_val > 0.0) else None)
        if mem_cache and tid in mem_cache:
            m_val, sm_val = mem_cache[tid]
            if m_val and float(m_val) > 0.0:
                out[tid] = (
                    round(float(m_val), 2),
                    round(float(sm_val), 2) if (sm_val is not None and float(sm_val) > 0.0) else None,
                )
    return out


def sync_last_known_marks_cache(
    open_trades: List[Dict[str, Any]],
    quotes: Optional[Dict[str, Dict[str, Any]]],
    *,
    mem_cache: Optional[Dict[int, Tuple[float, Optional[float]]]] = None,
    path: Optional[Path] = None,
    prune_closed: bool = True,
) -> Dict[int, Tuple[float, Optional[float]]]:
    """Updates in-memory + atomic on-disk last_known_marks.json with valid live quotes for open trades."""
    target = _marks_cache_file(path)
    q_map = quotes or {}
    with _MARKS_CACHE_LOCK:
        disk_raw = _read_json_safe(target) or {}
        fb = load_last_known_marks_for_trades(open_trades, mem_cache=mem_cache, path=target)
        open_ids = {int(t["trade_id"]) for t in open_trades if t.get("trade_id") is not None}
        if mem_cache is not None and prune_closed:
            for stale_tid in [k for k in mem_cache if k not in open_ids]:
                mem_cache.pop(stale_tid, None)

        next_disk: Dict[str, Any] = {} if prune_closed else {k: dict(v) if isinstance(v, dict) else v for k, v in disk_raw.items()}
        now_ts = round(time.time(), 3)

        for t in open_trades:
            raw_tid = t.get("trade_id")
            if raw_tid is None:
                continue
            tid = int(raw_tid)
            sym = str(t.get("symbol") or "").upper()
            ssym = str(t.get("short_contract") or "").upper()
            lq = q_map.get(sym) or {}
            sq = q_map.get(ssym) or {} if ssym else {}
            try:
                long_ok = bool(lq) and float(lq.get("mark") or lq.get("bid") or lq.get("ltp") or 0.0) > 0.0
            except (TypeError, ValueError):
                long_ok = False
            try:
                short_ok = (not ssym) or (bool(sq) and float(sq.get("ask") or sq.get("mark") or sq.get("ltp") or 0.0) > 0.0)
            except (TypeError, ValueError):
                short_ok = False

            if long_ok and short_ok:
                m, sm = resolve_trade_mark_from_quotes(t, q_map)
                if m > 0.0:
                    entry = (round(float(m), 2), round(float(sm), 2) if (sm is not None and float(sm) > 0.0) else None)
                    fb[tid] = entry
                    if mem_cache is not None:
                        mem_cache[tid] = entry
                    prev_rec = disk_raw.get(sym) if isinstance(disk_raw.get(sym), dict) else {}
                    next_disk[sym] = {
                        "trade_id": tid,
                        "symbol": sym,
                        "short_contract": ssym or None,
                        "mark": entry[0],
                        "short_mark": entry[1],
                        "ts": prev_rec.get("ts") if (
                            prev_rec.get("trade_id") == tid and prev_rec.get("mark") == entry[0] and prev_rec.get("short_mark") == entry[1]
                        ) else now_ts,
                    }
                    continue

            if tid in fb:
                m_fb, sm_fb = fb[tid]
                if mem_cache is not None:
                    mem_cache[tid] = (m_fb, sm_fb)
                prev_rec = disk_raw.get(sym) if isinstance(disk_raw.get(sym), dict) else {}
                next_disk[sym] = {
                    "trade_id": tid,
                    "symbol": sym,
                    "short_contract": ssym or None,
                    "mark": m_fb,
                    "short_mark": sm_fb,
                    "ts": prev_rec.get("ts") if prev_rec.get("trade_id") == tid else now_ts,
                }

        if next_disk != disk_raw and (next_disk or target.exists()):
            try:
                _atomic_write_json(target, next_disk)
            except Exception:
                pass
        return fb


SAFE_MODE_PATH = RUNTIME_DIR / "safe_mode.json"
SAFE_MODE_CLEARED_PATH = RUNTIME_DIR / "safe_mode_cleared.json"
RECONCILIATION_REQUIRED_PATH = RUNTIME_DIR / "reconciliation_required.json"


def read_safe_mode(path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Reads the SAFE MODE latch. A missing file means normal operation; a corrupt one means active."""
    p = path or SAFE_MODE_PATH
    if not p.exists():
        return None
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {"reason_code": "CORRUPT_SAFE_MODE_FILE"}
    except (OSError, ValueError):
        # Never fail open on a corrupt latch: an unreadable latch must still block entries.
        return {"reason_code": "CORRUPT_SAFE_MODE_FILE"}


def is_safe_mode_active(path: Optional[Path] = None) -> bool:
    return read_safe_mode(path=path) is not None


def read_safe_mode_cleared(path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Reads the last SAFE MODE clear record. A missing file means no cooldown."""
    p = path or SAFE_MODE_CLEARED_PATH
    if not p.exists():
        return None
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {"reason_code": "CORRUPT_SAFE_MODE_CLEAR_FILE"}
    except (OSError, ValueError):
        return {"reason_code": "CORRUPT_SAFE_MODE_CLEAR_FILE"}


def entry_cooldown_remaining_minutes(
    policy: Optional[TradingPolicy] = None,
    now_ist: Optional[datetime] = None,
    path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Account-wide entry cooldown that starts when a latched SAFE MODE is cleared.

    Clearing the latch is a human judgement that the fault is gone, not evidence that it is.
    Exits and risk reduction are always allowed; only new risk has to wait.
    """
    pol = policy or get_trading_policy()
    cleared = read_safe_mode_cleared(path=path)
    if not cleared:
        return {"active": False, "remaining_minutes": 0.0, "operator": None, "reason": None}
    full = float(getattr(pol, "safe_mode_exit_cooldown_minutes", 30.0) or 0.0)
    now = now_ist or datetime.now(timezone.utc).astimezone(IST)
    try:
        cleared_at = datetime.fromisoformat(str(cleared.get("cleared_at_ist")))
        if cleared_at.tzinfo is None:
            cleared_at = cleared_at.replace(tzinfo=IST)
        elapsed = max(0.0, (now - cleared_at).total_seconds() / 60.0)
    except (TypeError, ValueError):
        # An unreadable clear record must not fail open: charge the full cooldown.
        elapsed = 0.0
    remaining = max(0.0, full - elapsed)
    return {
        "active": remaining > 0.0,
        "remaining_minutes": round(remaining, 1),
        "operator": cleared.get("operator"),
        "reason": cleared.get("reason"),
        "cleared_at_ist": cleared.get("cleared_at_ist"),
        "corrupt": str(cleared.get("reason_code") or "") == "CORRUPT_SAFE_MODE_CLEAR_FILE",
    }


def read_reconciliation_required(path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Reads the unreconciled spread-legging flag. Missing or corrupt means BLOCKED (fail closed)."""
    p = path or RECONCILIATION_REQUIRED_PATH
    if not p.exists():
        return None
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {"reason_code": "CORRUPT_RECONCILIATION_FILE"}
    except (OSError, ValueError):
        return {"reason_code": "CORRUPT_RECONCILIATION_FILE"}


def is_reconciliation_required(path: Optional[Path] = None) -> bool:
    return read_reconciliation_required(path=path) is not None


def append_alert(
    level: str,
    code: str,
    message: str,
    details: Optional[Dict[str, Any]] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Appends a timestamped alert event to `execution/runtime/alerts.jsonl`."""
    ts_val = float(now_ts) if now_ts is not None else time.time()
    now_dt = datetime.fromtimestamp(ts_val, tz=timezone.utc).astimezone(IST)
    entry = {
        "ts": ts_val,
        "timestamp_ist": now_dt.isoformat(),
        "level": str(level).upper(),
        "code": str(code).upper(),
        "message": message,
        "details": details or {},
    }
    with _ALERTS_LOCK:
        ALERTS_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(ALERTS_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
    return entry


def check_alerts(mark_read: bool = False, limit: int = 25, alerts_path: Optional[Path] = None) -> Dict[str, Any]:
    """Reads Guardian/execution alerts (unread-first when unread exist), optionally advancing cursor."""
    path = alerts_path or ALERTS_LOG_PATH
    cursor_path = path.with_name("alerts_cursor.json")
    with _ALERTS_LOCK:
        if not path.exists():
            return {"unread_count": 0, "total_count": 0, "unread_severity_counts": {}, "severity_counts": {}, "alerts": []}

        with open(path, "r", encoding="utf-8") as f:
            lines = [ln.strip() for ln in f if ln.strip()]

        cursor_data = _read_json_safe(cursor_path) or {}
        last_read_line = int(cursor_data.get("last_read_line", 0) or 0)
        if last_read_line > len(lines):
            last_read_line = 0

        parsed: List[Dict[str, Any]] = []
        sev_all: Dict[str, int] = {}
        sev_unread: Dict[str, int] = {}
        for idx, ln in enumerate(lines, start=1):
            try:
                item = json.loads(ln)
                item["seq"] = idx
                is_unr = idx > last_read_line
                item["unread"] = is_unr
                lvl = str(item.get("level") or "INFO").upper()
                sev_all[lvl] = sev_all.get(lvl, 0) + 1
                if is_unr:
                    sev_unread[lvl] = sev_unread.get(lvl, 0) + 1
                parsed.append(item)
            except Exception:
                continue

        unread = [a for a in parsed if a.get("unread")]
        cap = max(1, int(limit))
        if unread:
            # Guarantee ERROR/CRITICAL unread alerts stay visible even when hundreds of WARN/INFO pile up.
            crit_unread = [a for a in unread if str(a.get("level") or "").upper() in ("ERROR", "CRITICAL")]
            other_unread = [a for a in unread if str(a.get("level") or "").upper() not in ("ERROR", "CRITICAL")]
            crit_keep = crit_unread[-cap:]
            rem = max(0, cap - len(crit_keep))
            selected = crit_keep + (other_unread[-rem:] if rem else [])
        else:
            selected = parsed[-cap:]
        if mark_read and parsed:
            _atomic_write_json(cursor_path, {"last_read_line": len(lines), "updated_ist": datetime.now(IST).isoformat()})

    return {
        "unread_count": len(unread),
        "total_count": len(parsed),
        "unread_severity_counts": sev_unread,
        "severity_counts": sev_all,
        "alerts": selected,
    }


ORDER_REJECTION_STREAK_LIMIT = 3
ORDER_REJECTION_WINDOW_SECONDS = 600.0


def count_recent_order_rejections(
    now_ts: Optional[float] = None,
    window_seconds: float = ORDER_REJECTION_WINDOW_SECONDS,
    alerts_path: Optional[Path] = None,
    cleared_path: Optional[Path] = None,
) -> int:
    """Counts LIVE_ORDER_REJECTED alerts inside `[max(now-window, last_clear), now]`."""
    ref_ts = float(now_ts) if now_ts is not None else time.time()
    cutoff = ref_ts - max(1.0, float(window_seconds))
    cleared = read_safe_mode_cleared(path=cleared_path)
    if isinstance(cleared, dict) and cleared.get("cleared_at_ist"):
        try:
            c_dt = datetime.fromisoformat(str(cleared["cleared_at_ist"]))
            if c_dt.tzinfo is None:
                c_dt = c_dt.replace(tzinfo=IST)
            cutoff = max(cutoff, c_dt.timestamp())
        except (TypeError, ValueError):
            pass

    path = alerts_path or ALERTS_LOG_PATH
    with _ALERTS_LOCK:
        if not path.exists():
            return 0
        count = 0
        try:
            with open(path, "r", encoding="utf-8") as f:
                for ln in f:
                    ln_s = ln.strip()
                    if not ln_s:
                        continue
                    try:
                        item = json.loads(ln_s)
                    except Exception:
                        continue
                    if str(item.get("code") or "").upper() != "LIVE_ORDER_REJECTED":
                        continue
                    try:
                        ev_ts = float(item.get("ts") or 0.0)
                    except (TypeError, ValueError):
                        ev_ts = 0.0
                    if cutoff <= ev_ts <= ref_ts + 5.0:
                        count += 1
        except OSError:
            return 0
    return count


def latch_safe_mode(
    reason_code: str,
    detail: str,
    failures: int = 0,
    path: Optional[Path] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Writes SAFE MODE latch on disk atomically unless already active."""
    sm_path = path or SAFE_MODE_PATH
    existing = read_safe_mode(path=sm_path)
    if existing is not None:
        return existing
    ts_val = float(now_ts) if now_ts is not None else time.time()
    now_dt = datetime.fromtimestamp(ts_val, tz=timezone.utc).astimezone(IST)
    payload: Dict[str, Any] = {
        "reason_code": str(reason_code).upper(),
        "consecutive_failures": int(failures),
        "detail": detail,
        "entered_at": ts_val,
        "entered_at_ist": now_dt.isoformat(),
    }
    _atomic_write_json(sm_path, payload)
    return payload


def _latch_order_rejection_streak(n_rej: int, *, now_ts: float) -> Dict[str, Any]:
    """Latches SAFE_MODE and logs a CRITICAL alert when order rejections hit streak limit."""
    safe = latch_safe_mode(
        "ORDER_REJECTION_STREAK",
        f"{n_rej} LIVE_ORDER_REJECTED alerts within {int(ORDER_REJECTION_WINDOW_SECONDS // 60)}m",
        failures=n_rej,
        now_ts=now_ts,
    )
    append_alert(
        "CRITICAL",
        "ORDER_REJECTION_STREAK",
        (
            f"Latched SAFE MODE: {n_rej} broker order rejections inside "
            f"{int(ORDER_REJECTION_WINDOW_SECONDS // 60)}m window."
        ),
        {"recent_rejections": n_rej, "window_seconds": ORDER_REJECTION_WINDOW_SECONDS},
        now_ts=now_ts,
    )
    return safe


def count_trading_days(
    start_date: date,
    end_date: date,
    holidays: Optional[frozenset[date]] = None,
) -> int:
    """Counts NSE trading days between start_date (exclusive) and end_date (inclusive)."""
    if start_date >= end_date:
        return 0
    h = holidays or frozenset()
    cur = start_date + timedelta(days=1)
    count = 0
    while cur <= end_date:
        if cur.weekday() < 5 and cur not in h:
            count += 1
        cur += timedelta(days=1)
    return count


def _calendar_holidays() -> frozenset[date]:
    try:
        import execution.core.trading_calendar as trading_calendar

        return trading_calendar.holidays()
    except Exception:
        return frozenset()


def compute_trading_days_to_expiry(expiry_str: Optional[str], today: Optional[date] = None) -> Optional[int]:
    if not expiry_str:
        return None
    try:
        exp_d = datetime.strptime(str(expiry_str)[:10], "%Y-%m-%d").date()
        ref = today or datetime.now(IST).date()
        return count_trading_days(ref, exp_d, holidays=_calendar_holidays())
    except Exception:
        return None


def is_delivery_restricted_stock(symbol: str, expiry_str: Optional[str], today: Optional[date] = None) -> Tuple[bool, Optional[int]]:
    """
    Physical delivery ban rule for single-stock options:
    - Cash-settled index underlyings: allowed until expiry.
    - Stock options: blocked from new entry when trading_days_to_expiry <= 4 (E-4).
    """
    sym = str(symbol or "").upper().strip()
    if sym in INDEX_UNDERLYINGS:
        t_days = compute_trading_days_to_expiry(expiry_str, today)
        return False, t_days
    t_days = compute_trading_days_to_expiry(expiry_str, today)
    if t_days is not None and t_days <= 4:
        return True, t_days
    return False, t_days


def compute_european_session_schedule(today: date) -> Dict[str, Any]:
    """Computes exact IST times for European market milestones dynamically accounting for Daylight Saving Time (DST)."""
    try:
        from zoneinfo import ZoneInfo
        berlin_tz = ZoneInfo("Europe/Berlin")
        london_tz = ZoneInfo("Europe/London")
        ist_tz = ZoneInfo("Asia/Kolkata")

        # 08:00 CET Frankfurt specialist floor / early trading
        berlin_floor = datetime(today.year, today.month, today.day, 8, 0, tzinfo=berlin_tz)
        # 09:00 CET Xetra continuous cash trading open
        berlin_cash = datetime(today.year, today.month, today.day, 9, 0, tzinfo=berlin_tz)
        # 08:00 GMT/BST London Stock Exchange continuous cash trading open
        london_cash = datetime(today.year, today.month, today.day, 8, 0, tzinfo=london_tz)

        floor_ist = berlin_floor.astimezone(ist_tz).strftime("%H:%M")
        xetra_ist = berlin_cash.astimezone(ist_tz).strftime("%H:%M")
        lse_ist = london_cash.astimezone(ist_tz).strftime("%H:%M")
        is_dst = bool(berlin_floor.dst())
    except Exception:
        floor_ist = "12:30"
        xetra_ist = "13:30"
        lse_ist = "13:30"
        is_dst = False

    return {
        "is_european_dst": is_dst,
        "frankfurt_floor_hhmm": floor_ist,
        "xetra_cash_open_hhmm": xetra_ist,
        "lse_cash_open_hhmm": lse_ist,
    }


def check_venue_broker_match(policy: Any, broker: Any) -> Tuple[bool, str]:
    """Detects fatal target_venue vs instantiated broker class mismatch (e.g., LIVE YAML on PAPER process)."""
    venue = str(getattr(policy, "target_venue", "PAPER") or "PAPER").strip().upper()
    broker_cls = type(broker).__name__ if broker is not None else "None"
    live_classes = {"LiveDhanExecutionBroker", "LiveKiteExecutionBroker"}
    paper_classes = {"PaperExecutionBroker"}
    if venue == "LIVE" and broker_cls in paper_classes:
        return False, f"VENUE_BROKER_MISMATCH:policy=LIVE,broker={broker_cls}"
    if venue == "PAPER" and broker_cls in live_classes:
        return False, f"VENUE_BROKER_MISMATCH:policy=PAPER,broker={broker_cls}"
    return True, ""


def evaluate_session_clock(
    policy: Optional[TradingPolicy] = None,
    now_ist: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Computes live IST session phase, entry cutoff, and CAS-aware EOD square-off schedule."""
    pol = policy or get_trading_policy()
    now = now_ist or datetime.now(timezone.utc).astimezone(IST)
    today = now.date()
    is_exp = pol.is_expiry_day(today)
    close_t = pol.get_market_close(today)
    eod_t = pol.get_eod_square_off(today, is_expiry=is_exp)
    cutoff_t = pol.entry_cutoff

    hhmm = now.strftime("%H:%M")
    eod_str = f"{eod_t[0]:02d}:{eod_t[1]:02d}"
    close_str = f"{close_t[0]:02d}:{close_t[1]:02d}"
    cutoff_str = f"{cutoff_t[0]:02d}:{cutoff_t[1]:02d}"

    euro_sched = compute_european_session_schedule(today)
    floor_hhmm = str(euro_sched["frankfurt_floor_hhmm"])
    cash_hhmm = str(euro_sched["xetra_cash_open_hhmm"])

    if now.weekday() >= 5:
        phase = "WEEKEND_CLOSED"
        entries_allowed = False
    elif hasattr(pol, "is_trading_day") and not pol.is_trading_day(today):
        phase = "HOLIDAY_CLOSED"
        entries_allowed = False
    elif hhmm < "09:00":
        phase = "PRE_MARKET"
        entries_allowed = False
    elif hhmm < "09:15":
        phase = "OPEN_AUCTION"
        entries_allowed = False
    elif hhmm < "09:25":
        phase = "OPENING_QUARANTINE"
        entries_allowed = False
    elif hhmm < "11:15":
        phase = "MORNING_FLOW"
        entries_allowed = True
    elif hhmm < "12:00":
        phase = "MIDDAY_LULL"
        entries_allowed = True
    elif hhmm < floor_hhmm:
        phase = "PRE_EUROPE_SWEEP"
        entries_allowed = True
    elif hhmm < cash_hhmm:
        phase = "EUROPEAN_PRE_MARKET"
        entries_allowed = True
    elif hhmm <= cutoff_str:
        phase = "EUROPEAN_CASH_EXPANSION"
        entries_allowed = True
    elif hhmm < eod_str:
        phase = "ENTRY_CUTOFF_MANAGEMENT"
        entries_allowed = False
    elif hhmm <= close_str:
        phase = "EOD_SQUARE_OFF"
        entries_allowed = False
    else:
        phase = "POST_MARKET_CLOSED"
        entries_allowed = False

    return {
        "now_ist": now.isoformat(),
        "date_ist": today.isoformat(),
        "hhmm_ist": hhmm,
        "phase": phase,
        "entries_allowed": entries_allowed,
        "entry_start_hhmm": "09:15",
        "entry_cutoff_hhmm": cutoff_str,
        "eod_square_off_hhmm": eod_str,
        "market_close_hhmm": close_str,
        "is_expiry_day": is_exp,
        "expiry_regime": "EXPIRY_DAY" if is_exp else "NORMAL_DAY",
        "cas_regime_active": today >= date(2026, 12, 7),
        "session_bars": pol.get_session_bars(today, is_expiry=is_exp),
        "session_minutes": pol.get_session_minutes(today, is_expiry=is_exp),
        "expiry_settlement_note": (
            "NSE expiry closing settled on 15:00-15:30 IST constituent VWAP" if is_exp else None
        ),
        "european_schedule": euro_sched,
    }


def _snapshot_to_bars(snap: LiveMarketSnapshot, hist_bars: Optional[List[Dict[str, Any]]] = None) -> List[CandleBar]:
    if hist_bars and len(hist_bars) >= 42:
        bars: List[CandleBar] = []
        for idx, b in enumerate(hist_bars):
            c = float(b.get("close") or 0.0)
            if c <= 0:
                continue
            bars.append(
                CandleBar(
                    timestamp=str(b.get("date") or b.get("timestamp") or idx),
                    open=float(b.get("open") or c),
                    high=float(b.get("high") or c),
                    low=float(b.get("low") or c),
                    close=c,
                    volume=int(b.get("volume") or 0),
                )
            )
        if len(bars) >= 42:
            return bars

    closes = list(snap.price_history or [])
    highs = list(snap.high_history or [])
    lows = list(snap.low_history or [])
    vols = list(snap.volume_history or [])
    ts_list = list(getattr(snap, "bar_timestamps", None) or [])
    bars = []
    for i, c in enumerate(closes):
        prev_c = closes[i - 1] if i > 0 else c
        hi = highs[i] if i < len(highs) and highs[i] > 0 else round(max(prev_c, c) * 1.0005, 2)
        lo = lows[i] if i < len(lows) and lows[i] > 0 else round(min(prev_c, c) * 0.9995, 2)
        vol = int(vols[i]) if i < len(vols) else 0
        ts_val = str(ts_list[i]) if i < len(ts_list) and ts_list[i] else str(i)
        bars.append(CandleBar(timestamp=ts_val, open=prev_c, high=hi, low=lo, close=c, volume=vol))
    return bars


def _to_sensibull_chain(
    chain: List[Any],
    *,
    spot_price: float = 0.0,
    dte: float = 2.0,
    risk_free_rate: float = 0.053,
) -> List[SensibullStrikeData]:
    out: List[SensibullStrikeData] = []
    t_years = max(0.02 / 365.0, float(dte) / 365.0)
    disc_carry = risk_free_rate * math.exp(-risk_free_rate * t_years) / 365.0
    for s in chain:
        k = float(s.strike)
        c_iv = float(getattr(s, "call_iv", 0.0) or 0.0)
        p_iv = float(getattr(s, "put_iv", 0.0) or 0.0)
        c_delta = float(getattr(s, "call_delta", 0.50) or 0.50)
        p_delta = float(getattr(s, "put_delta", -0.50) or -0.50)
        c_gamma = float(getattr(s, "call_gamma", 0.0) or 0.0)
        p_gamma = float(getattr(s, "put_gamma", 0.0) or 0.0)
        c_theta = float(getattr(s, "call_theta_day", 0.0) or 0.0)
        p_theta = float(getattr(s, "put_theta_day", 0.0) or 0.0)
        if spot_price > 0.0 and k > 0.0:
            if c_iv > 0.01 and (c_gamma == 0.0 or c_theta == 0.0):
                gc = FrontierAnalyticsEngine.calculate_greeks(spot_price, k, dte, iv=c_iv, r=risk_free_rate)
                c_delta = gc.delta_call or c_delta
                c_gamma = gc.gamma
                c_theta = gc.theta_call
            if p_iv > 0.01 and (p_gamma == 0.0 or p_theta == 0.0):
                gp = FrontierAnalyticsEngine.calculate_greeks(spot_price, k, dte, iv=p_iv, r=risk_free_rate)
                p_delta = gp.delta_put or p_delta
                p_gamma = gp.gamma
                # Exact BS put-call theta parity: theta_put = theta_call + r*K*exp(-rT)/365
                p_theta = round(gp.theta_call + disc_carry * k, 2)
        out.append(
            SensibullStrikeData(
                strike=k,
                call_oi=int(s.call_oi),
                put_oi=int(s.put_oi),
                call_ltp=float(s.call_ltp),
                put_ltp=float(s.put_ltp),
                call_change_oi=int(s.call_change_oi),
                put_change_oi=int(s.put_change_oi),
                call_volume=int(s.call_volume),
                put_volume=int(s.put_volume),
                call_bid=float(s.call_bid),
                call_ask=float(s.call_ask),
                put_bid=float(s.put_bid),
                put_ask=float(s.put_ask),
                call_iv=c_iv,
                put_iv=p_iv,
                call_delta=c_delta,
                put_delta=p_delta,
                call_gamma=c_gamma,
                put_gamma=p_gamma,
                call_theta_day=c_theta,
                put_theta_day=p_theta,
                call_bid_qty=int(getattr(s, "call_bid_qty", 0) or 0),
                call_ask_qty=int(getattr(s, "call_ask_qty", 0) or 0),
                put_bid_qty=int(getattr(s, "put_bid_qty", 0) or 0),
                put_ask_qty=int(getattr(s, "put_ask_qty", 0) or 0),
            )
        )
    return out


class TraderCockpit:
    """
    Coordinated execution & intelligence layer owned by the AI Trader.
    Accepts dependency injection so unit tests run cleanly offline without touching live Kite.
    """

    def __init__(
        self,
        policy: Optional[TradingPolicy] = None,
        ledger: Optional[AIPaperLedger] = None,
        feed: Optional[LiveKiteFeed] = None,
        broker: Optional[BaseExecutionBroker] = None,
        bridge: Optional[LocalTelemetryBridge] = None,
        telemetry_engine: Optional[TelemetryEngine] = None,
        varuma: Optional[VarumaEngine] = None,
        coiled: Optional[CoiledEmaEngine] = None,
        sensibull: Optional[SensibullEngine] = None,
        telemetry_solver: Optional[Any] = None,
        nse_mcp: Optional[NseOfficialMcpClient] = None,
        now_fn: Optional[Callable[[], Optional[datetime]]] = None,
        dhan_feed: Optional[DhanFeed] = None,
    ) -> None:
        self._explicit_policy = policy is not None
        self._explicit_broker = broker is not None
        self.policy = policy or get_trading_policy()
        self.bridge = bridge or LocalTelemetryBridge()
        self.ledger = ledger or AIPaperLedger()
        self.feed = feed or LiveKiteFeed(bridge=self.bridge)
        self.dhan_feed = dhan_feed if dhan_feed is not None else (DhanFeed() if feed is None else None)
        self.broker = broker or get_execution_broker(
            policy=self.policy, ledger=self.ledger, feed=self.feed, dhan_feed=self.dhan_feed
        )
        self.telemetry_engine = telemetry_engine or LocalTelemetryEngine(feed=self.feed, ledger=self.ledger)
        # The local bridge reads its pulse and open positions from these two providers.
        if hasattr(self.bridge, "pulse_provider"):
            self.bridge.pulse_provider = self.telemetry_engine.read_pulse
        if hasattr(self.bridge, "positions_provider"):
            self.bridge.positions_provider = self.ledger.get_open_trades
        self.nse_mcp = nse_mcp or NseOfficialMcpClient()
        self.varuma = varuma or VarumaEngine(mcp_client=self.nse_mcp)
        self.coiled = coiled or CoiledEmaEngine()
        self.sensibull = sensibull or SensibullEngine()
        self._telemetry_solver = telemetry_solver
        self._telemetry_solver_attempted = telemetry_solver is not None
        self._mc_engine = None
        self._mc_engines: Dict[int, Any] = {}
        self._mc_engines_by_horizon: Dict[Tuple[int, int], Any] = {}
        self._mc_engine_attempted = False
        self._mc_lock = threading.RLock()
        self._entry_lock = threading.RLock()
        self._last_briefing_snapshots: Dict[str, LiveMarketSnapshot] = {}
        self._last_known_marks: Dict[int, Tuple[float, Optional[float]]] = {}
        self.now_fn = now_fn

    def _runtime_file_path(self, current_path: Optional[Path], default_name: str) -> Optional[Path]:
        default_rt = (EXECUTION_DIR / "runtime").resolve()
        try:
            default_file = (default_rt / default_name).resolve()
            if current_path is not None and Path(current_path).resolve() != default_file:
                return Path(current_path)
            if RUNTIME_DIR.resolve() != default_rt:
                return RUNTIME_DIR / default_name
            raw_db = getattr(self.ledger, "db_path", None)
            if not raw_db or str(raw_db) == ":memory:":
                return None
            db_p = Path(raw_db).resolve()
            if str(db_p).startswith(str(PROJECT_ROOT.resolve())):
                return RUNTIME_DIR / default_name
            return db_p.parent / default_name
        except Exception:
            return current_path if current_path is not None else (RUNTIME_DIR / default_name)

    def _marks_cache_path(self) -> Optional[Path]:
        return self._runtime_file_path(None, "last_known_marks.json")

    def _briefing_cache_path(self) -> Optional[Path]:
        return self._runtime_file_path(BRIEFING_CACHE_PATH, "cockpit_briefing.json")

    def _current_ist(self) -> Optional[datetime]:
        fn = getattr(self, "now_fn", None)
        return fn() if fn else None

    def _session_date_str(self) -> str:
        """Today's session date in IST from the cockpit clock (replay-safe).

        The ledger stamps entries with this same clock, so realized PnL must be
        grouped by this date: reading the machine's wall-clock date instead made
        a pinned-clock session report zero realized PnL.
        """
        now = self._current_ist() or datetime.now(timezone.utc).astimezone(IST)
        return now.astimezone(IST).date().isoformat()

    def _sync_policy_and_broker(self) -> None:
        """Refreshes policy from strategy.yaml when non-explicit and keeps broker aligned with venue."""
        if getattr(self, "_explicit_policy", False):
            return
        old_venue = getattr(getattr(self, "policy", None), "target_venue", None)
        old_live = getattr(getattr(self, "policy", None), "live_broker", None)
        new_pol = get_trading_policy()
        self.policy = new_pol
        if (
            not getattr(self, "_explicit_broker", False)
            and (new_pol.target_venue != old_venue or new_pol.live_broker != old_live)
        ):
            self.broker = get_execution_broker(
                policy=self.policy, ledger=self.ledger, feed=self.feed, dhan_feed=self.dhan_feed
            )
        elif getattr(self, "broker", None) is not None and hasattr(self.broker, "policy"):
            self.broker.policy = self.policy

    def _resolve_contract_meta(
        self, symbol: str, contract: Optional[str] = None
    ) -> Dict[str, Any]:
        """Resolves contract-specific expiry, lot_size, and dte_days without assuming nearest expiry."""
        sym_u = str(symbol or "").upper().strip()
        tsym = str(contract or "").upper().strip()
        now_d = (self._current_ist() or datetime.now(IST)).date()
        base_meta: Dict[str, Any] = {}
        if tsym and hasattr(self.feed, "get_contract_meta"):
            try:
                base_meta = dict(self.feed.get_contract_meta(tsym, fallback_symbol=sym_u) or {})
            except Exception:
                base_meta = {}
        if not base_meta:
            base_meta = dict(self.feed.get_symbol_meta(sym_u) or {})

        exp_str = str(base_meta.get("expiry") or "") or None
        lot_raw = base_meta.get("lot_size")
        lot_size = int(lot_raw) if lot_raw else 1

        parsed = None
        if tsym:
            try:
                from execution.data.dhan_feed import parse_kite_fno_symbol
                parsed = parse_kite_fno_symbol(tsym)
            except Exception:
                parsed = None

        dhan_feed = getattr(self, "dhan_feed", None)
        if parsed:
            expected_prefix = str(parsed.get("expiry_date") or parsed.get("expiry_month") or "")
            if parsed.get("expiry_date"):
                exp_str = str(parsed["expiry_date"])
            elif parsed.get("expiry_month"):
                exp_mo = str(parsed["expiry_month"])
                if not exp_str or not exp_str.startswith(exp_mo):
                    resolved_exp = None
                    if dhan_feed is not None and hasattr(dhan_feed, "resolve_contract_expiry"):
                        try:
                            resolved_exp = dhan_feed.resolve_contract_expiry(tsym)
                        except Exception:
                            resolved_exp = None
                    if not resolved_exp:
                        try:
                            from execution.data.dhan_feed import infer_monthly_expiry_date
                            resolved_exp = infer_monthly_expiry_date(exp_mo)
                        except Exception:
                            resolved_exp = None
                    exp_str = resolved_exp or exp_str

            base_exp = str(base_meta.get("expiry") or "")
            series_mismatch = bool(expected_prefix and not base_exp.startswith(expected_prefix))
            if dhan_feed is not None and hasattr(dhan_feed, "get_lot_size") and ((not lot_raw) or series_mismatch):
                try:
                    d_lot = dhan_feed.get_lot_size(sym_u, expiry=exp_str, contract=tsym)
                    if d_lot:
                        lot_size = int(d_lot)
                except Exception:
                    pass

        dte_days = base_meta.get("dte_days")
        if exp_str and (dte_days is None or (parsed and series_mismatch)):
            try:
                dte_days = max(0, (date.fromisoformat(exp_str) - now_d).days)
            except ValueError:
                pass
        elif exp_str and not parsed:
            dte_days = base_meta.get("dte_days")
            if dte_days is None:
                try:
                    dte_days = max(0, (date.fromisoformat(exp_str) - now_d).days)
                except ValueError:
                    pass
        out = dict(base_meta)
        out["expiry"] = exp_str
        out["lot_size"] = lot_size
        out["dte_days"] = dte_days
        return out

    @staticmethod
    def _mc_seed_kw(sim: Any) -> Dict[str, int]:
        """Returns a shared CRN seed dict when sim.simulate supports `seed`."""
        try:
            sim_fn = getattr(sim, "simulate", None)
            if sim_fn is None:
                return {}
            params = inspect.signature(sim_fn).parameters
            if "seed" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
                return {"seed": int(time.time_ns() & 0x7FFFFFFF) or 1}
        except (TypeError, ValueError):
            pass
        return {}

    def _get_telemetry_solver(self) -> Optional[Any]:
        # The old telemetry IV solver is gone. `greeks_gex.solve_effective_iv` has a pure-Python
        # BSM bisection fallback, so a missing solver only means that fallback is used.
        return self._telemetry_solver

    def _resolve_policy_eod_bar(
        self,
        now: datetime,
        target_bars: int,
        is_zero_dte: bool = False,
    ) -> int:
        if is_zero_dte:
            hh, mm = getattr(self.policy, "zero_dte_mandatory_flat", (14, 55))
        else:
            hh, mm = self.policy.get_eod_square_off(now.date())
        bar = ((int(hh) * 60 + int(mm)) - (9 * 60 + 15)) // 5
        return min(int(target_bars) - 1, max(2, bar))

    def _get_mc_engine(
        self,
        session_bars: Optional[int] = None,
        eod_bar: Optional[int] = None,
    ) -> Optional[Any]:
        lock = getattr(self, "_mc_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._mc_lock = lock
        with lock:
            now = self._current_ist() or datetime.now(timezone.utc).astimezone(IST)
            is_exp = self.policy.is_expiry_day(now.date())
            target_bars = int(session_bars or self.policy.get_session_bars(now.date(), is_expiry=is_exp))
            resolved_eod = (
                min(target_bars - 1, max(2, int(eod_bar)))
                if eod_bar is not None
                else self._resolve_policy_eod_bar(now, target_bars, is_zero_dte=False)
            )
            engines = getattr(self, "_mc_engines", None)
            if engines is None:
                engines = {}
                self._mc_engines = engines
            by_horizon = getattr(self, "_mc_engines_by_horizon", None)
            if by_horizon is None:
                by_horizon = {}
                self._mc_engines_by_horizon = by_horizon

            if eod_bar is None and self._mc_engine_attempted:
                if self._mc_engine is None:
                    return None
                cur_cfg = getattr(self._mc_engine, "cfg", None)
                cur_bars = getattr(cur_cfg, "session_bars", target_bars)
                cur_eod = getattr(cur_cfg, "eod_bar", resolved_eod)
                is_mock = type(self._mc_engine).__name__ != "EnhancedAPEXOptionMonteCarlo"
                if int(cur_bars) == target_bars and (is_mock or int(cur_eod) == resolved_eod):
                    return self._mc_engine

            if (target_bars, resolved_eod) in by_horizon:
                sim = by_horizon[(target_bars, resolved_eod)]
                if eod_bar is None:
                    self._mc_engine = sim
                return sim

            if eod_bar is None and target_bars in engines:
                cached = engines[target_bars]
                cur_eod = getattr(getattr(cached, "cfg", None), "eod_bar", resolved_eod)
                if type(cached).__name__ != "EnhancedAPEXOptionMonteCarlo" or int(cur_eod) == resolved_eod:
                    self._mc_engine = cached
                    return self._mc_engine

            self._mc_engine_attempted = True
            try:
                from simulator.mcuda import (
                    APEXConfig,
                    EnhancedAPEXOptionMonteCarlo,
                    variance_profile_from_calibration_file,
                )
                # Price the stop the way THIS executor fills it: guardian.py polls every
                # `executor_poll_seconds` and sends a market order, so it cannot fill at the
                # 5-minute bar's low. Without this the gate overstates stop losses ~2x on 0-DTE
                # and rejects trades whose true EV is positive.
                poll_s = float(getattr(self.policy, "executor_poll_seconds", 4.0))
                v_prof = None
                if MC_CALIBRATION_PATH.exists():
                    cfg = APEXConfig.from_calibration_file(
                        MC_CALIBRATION_PATH,
                        n_paths=10000,
                        use_cuda_graph=True,
                        executor_poll_seconds=poll_s,
                        session_bars=target_bars,
                        eod_bar=resolved_eod,
                    )
                    v_prof = variance_profile_from_calibration_file(MC_CALIBRATION_PATH, n_bars=target_bars)
                else:
                    cfg = APEXConfig(
                        n_paths=10000,
                        use_cuda_graph=True,
                        executor_poll_seconds=poll_s,
                        session_bars=target_bars,
                        eod_bar=resolved_eod,
                    )
                sim = EnhancedAPEXOptionMonteCarlo(config=cfg, variance_profile=v_prof)
                by_horizon[(target_bars, resolved_eod)] = sim
                if eod_bar is None:
                    engines[target_bars] = sim
                    self._mc_engine = sim
                return sim
            except Exception:
                if eod_bar is None:
                    self._mc_engine = None
                return None

    def _get_mc_engine_for_dte(
        self,
        cal_dte_days: Optional[float] = None,
        trading_dte_days: Optional[float] = None,
    ) -> Optional[Any]:
        """Selects 14:55 (eod_bar=68) MC engine for 0-DTE contracts without breaking test mocks."""
        base = self._get_mc_engine()
        if base is None or type(base).__name__ != "EnhancedAPEXOptionMonteCarlo":
            return base
        is_zero_dte = (
            (trading_dte_days is not None and float(trading_dte_days) <= 0.0)
            or (cal_dte_days is not None and float(cal_dte_days) < 0.5)
        )
        if not is_zero_dte:
            return base
        now = self._current_ist() or datetime.now(timezone.utc).astimezone(IST)
        is_exp = self.policy.is_expiry_day(now.date())
        target_bars = int(self.policy.get_session_bars(now.date(), is_expiry=is_exp))
        want_eod = self._resolve_policy_eod_bar(now, target_bars, is_zero_dte=True)
        cur_eod = getattr(getattr(base, "cfg", None), "eod_bar", None)
        if cur_eod is not None and int(cur_eod) == want_eod:
            return base
        return self._get_mc_engine(session_bars=target_bars, eod_bar=want_eod)

    def _estimate_current_bar_index(
        self,
        session_bars: Optional[int] = None,
        eod_bar: Optional[int] = None,
    ) -> int:
        now = self._current_ist() or datetime.now(timezone.utc).astimezone(IST)
        is_exp = self.policy.is_expiry_day(now.date())
        sess_bars = int(session_bars or self.policy.get_session_bars(now.date(), is_expiry=is_exp))
        resolved_eod = (
            int(eod_bar)
            if eod_bar is not None
            else self._resolve_policy_eod_bar(now, sess_bars, is_zero_dte=False)
        )
        max_bar = max(0, resolved_eod - 1)
        open_time = now.replace(hour=9, minute=15, second=0, microsecond=0)
        diff_minutes = (now - open_time).total_seconds() / 60.0
        if diff_minutes <= 0:
            return 0
        bar = int(diff_minutes // 5)
        return max(0, min(max_bar, bar))

    @staticmethod
    def _implied_daily_vol_fallback(
        sim: Any,
        *,
        ask_px: float,
        spot: float,
        strike: float,
        cal_dte: float,
        eff_dte: Optional[float],
        opt: str,
    ) -> Optional[float]:
        """Converts calendar-B76 option IV into trading-day volatility when <20 5m bars exist."""
        if eff_dte is None or float(eff_dte) <= 0.0 or ask_px <= 0.0 or spot <= 0.0 or strike <= 0.0:
            return None
        cal_val = max(1e-4, float(cal_dte))
        iv_cal = FrontierAnalyticsEngine.solve_effective_iv(
            market_price=float(ask_px),
            spot=float(spot),
            strike=float(strike),
            dte=cal_val,
            option_type=opt,
            r=0.053,
            default_iv=0.0,
        )
        if iv_cal <= 0.0:
            return None
        sig_rem = float(iv_cal) * math.sqrt(cal_val / 365.0)
        rv_iv = float(getattr(getattr(sim, "cfg", None), "rv_iv_ratio", 0.85) or 0.85)
        return round(max(0.0025, min(0.08, rv_iv * sig_rem / math.sqrt(max(0.02, float(eff_dte))))), 6)

    def _run_option_monte_carlo(
        self,
        snap: LiveMarketSnapshot,
        contract_info: Dict[str, Any],
        direction: str,
        vwap: float,
        call_wall: Optional[float],
        put_wall: Optional[float],
        atr_5m: float,
        t_days: float,
        lots: int = 1,
        realized_vol_annual: Optional[float] = None,
        target_pct: float = 0.35,
        stop_loss_pct: float = 0.18,
        alpha_drift: float = 0.0,
        eff_dte_days: Optional[float] = None,
        trading_days_to_expiry: Optional[int] = None,
    ) -> Dict[str, Any]:
        sim = self._get_mc_engine_for_dte(
            cal_dte_days=t_days,
            trading_dte_days=trading_days_to_expiry,
        )
        if sim is None:
            return {"status": "UNAVAILABLE", "reason": "MC_ENGINE_NOT_AVAILABLE"}

        spot_px = float(snap.spot_price)
        strike = float(contract_info.get("strike") or spot_px)
        ask_px = float(contract_info.get("ask") or contract_info.get("premium") or 1.0)
        lot_sz = int(contract_info.get("lot_size") or snap.lot_size or 1)
        dte = max(0.005, float(t_days))
        opt = "CE" if str(direction).upper() == "CE" else "PE"

        valid_cw = float(call_wall) if (call_wall is not None and float(call_wall) > spot_px) else None
        valid_pw = float(put_wall) if (put_wall is not None and float(put_wall) < spot_px) else None
        daily_vol = (
            round(max(0.0025, float(realized_vol_annual) / math.sqrt(252.0)), 6)
            if (realized_vol_annual is not None and float(realized_vol_annual) > 0.04)
            else self._implied_daily_vol_fallback(
                sim,
                ask_px=ask_px,
                spot=spot_px,
                strike=strike,
                cal_dte=dte,
                eff_dte=eff_dte_days,
                opt=opt,
            )
        )
        cfg_eod = int(getattr(getattr(sim, "cfg", None), "eod_bar", 72))
        entry_bar = min(max(0, cfg_eod - 1), self._estimate_current_bar_index(eod_bar=cfg_eod))

        base_kw = dict(
            spot=spot_px,
            strike=strike,
            option_type=opt,
            days_to_expiry=dte,
            entry_premium=ask_px,
            vwap=float(vwap or spot_px),
            daily_vol=daily_vol,
            call_wall=valid_cw,
            put_wall=valid_pw,
            call_oi_density=1.0 if valid_cw is not None else 0.0,
            put_oi_density=1.0 if valid_pw is not None else 0.0,
            lot_size=lot_sz,
            lots=int(lots),
            target_pct=float(target_pct),
            stop_loss_pct=float(stop_loss_pct),
            entry_bar=entry_bar,
        )
        drift = max(-0.045, min(0.045, float(alpha_drift or 0.0)))
        seed_kw = self._mc_seed_kw(sim)
        res0 = sim.simulate(**base_kw, alpha_drift=0.0, **seed_kw)
        res = sim.simulate(**base_kw, alpha_drift=drift, **seed_kw) if abs(drift) >= 0.002 else res0
        return {
            "status": "OK",
            "expected_value_inr": round(float(res["expected_value_inr"]), 2),
            "ev_0drift_inr": round(float(res0["expected_value_inr"]), 2),
            "alpha_drift_used": round(drift, 4),
            "target_pct_used": round(float(target_pct), 4),
            "p_win_target": round(float(res["p_win_target"]) * 100, 1),
            "p_breakeven_scratch": round(float(res["p_breakeven_scratch"]) * 100, 1),
            "p_loss_hard_stop": round(float(res["p_loss_hard_stop"]) * 100, 1),
            "p_intrabar_wick_stop": round(float(res["p_intrabar_wick_stop"]) * 100, 1),
            "cvar5_inr": round(float(res["cvar5_inr"]), 2),
            "profit_factor": round(float(res["profit_factor"]), 3),
            "win_loss_ratio": round(float(res["win_loss_ratio"]), 3),
            "gpu_execution_ms": round(float(res["gpu_execution_ms"]), 2),
        }

    # ------------------------------------------------------------------
    # 1. Authority & Session Control
    # ------------------------------------------------------------------
    def _compute_open_trades_pnl_and_capital(
        self,
        open_trades: List[Dict[str, Any]],
        quotes: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Computes unified live MTM unrealized PnL, deployed capital, and quotes across single-leg & debit spreads."""
        q_map = quotes
        if q_map is None:
            syms: List[str] = []
            for t in open_trades:
                syms.append(str(t["symbol"]))
                if t.get("short_contract"):
                    syms.append(str(t["short_contract"]))
            q_map = self.feed.fetch_contract_quotes(list(dict.fromkeys(syms))) if syms else {}

        marks_path = self._marks_cache_path()
        mem_cache = getattr(self, "_last_known_marks", None)
        if mem_cache is None:
            mem_cache = {}
            self._last_known_marks = mem_cache
        fb_marks = (
            sync_last_known_marks_cache(open_trades, q_map, mem_cache=mem_cache, path=marks_path)
            if marks_path is not None
            else dict(mem_cache)
        )

        total_unr = 0.0
        capital_used = 0.0
        marks_by_tid: Dict[int, float] = {}
        for t in open_trades:
            entry_p = float(t["entry_price"])
            qty = int(t["quantity"])
            mark, _ = resolve_trade_mark_from_quotes(t, q_map, last_known_marks=fb_marks)
            marks_by_tid[int(t["trade_id"])] = mark
            total_unr += round((mark - entry_p) * qty, 2)
            capital_used += entry_p * qty

        return {
            "quotes": q_map,
            "marks_by_trade_id": marks_by_tid,
            "total_unrealized_pnl_inr": round(total_unr, 2),
            "capital_deployed_inr": round(capital_used, 2),
        }

    def get_trading_authority(self) -> Dict[str, Any]:
        self._sync_policy_and_broker()
        now_ist = self._current_ist()
        clock = evaluate_session_clock(self.policy, now_ist=now_ist)
        open_trades = self.ledger.get_open_trades()
        today_pnl = self.ledger.get_today_pnl(date_str=self._session_date_str())
        drawdown_limit = round(-float(self.policy.daily_loss_limit_inr), 2)

        mtm = self._compute_open_trades_pnl_and_capital(open_trades)
        total_unr = mtm["total_unrealized_pnl_inr"]
        combined_pnl = round(today_pnl + total_unr, 2)
        streak = self.ledger.get_today_loss_streak(now_dt=now_ist)

        from execution.trade.armed_triggers import list_triggers
        active_triggers = list_triggers(active_only=True)

        telemetry_pulse = self.telemetry_engine.read_pulse()
        return {
            "execution_authority_mode": self.policy.execution_mode,
            "master_trader": "IDE_AGENT_SOLE_TRADER",
            "autonomous_entry_enabled": False,
            "autonomous_management_enabled": False,
            "venue": self.policy.target_venue,
            "live_broker": getattr(self.policy, "live_broker", "dhan"),
            "guardian_auto_trail_enabled": bool(getattr(self.policy, "guardian_auto_trail_enabled", True)),
            "product": self.policy.exchange_product,
            "session": clock,
            "budget": {
                "demat_budget_inr": self.policy.demat_budget_inr,
                "tier_1_super_setup_budget_inr": self.policy.tier_1_super_setup_budget_inr,
                "max_single_trade_risk_inr": self.policy.max_single_trade_risk_inr,
                "max_concurrent_positions": self.policy.max_concurrent_positions,
                "daily_drawdown_hard_halt_inr": drawdown_limit,
                "today_realized_pnl_inr": today_pnl,
                "total_unrealized_pnl_inr": total_unr,
                "combined_daily_pnl_inr": combined_pnl,
                "drawdown_halted": combined_pnl <= drawdown_limit,
                "cooldown_50pct_breached": combined_pnl <= round(drawdown_limit * 0.5, 2),
                "today_consecutive_losses": streak["consecutive_losses"],
                "minutes_since_last_loss": streak["minutes_since_last_loss"],
                "cooldown_active": bool(streak["cooldown_active"] or combined_pnl <= round(drawdown_limit * 0.5, 2)),
                # Sum of every open trade's remaining loss at its CURRENT stop. This is what the
                # book can still lose, which is not the same as the premium it has deployed.
                "open_risk_inr": round(sum(open_risk_inr(t) for t in open_trades), 2),
                "remaining_risk_inr": round(
                    max(0.0, float(self.policy.daily_loss_limit_inr)
                        - max(0.0, -float(today_pnl))
                        - sum(open_risk_inr(t) for t in open_trades)), 2
                ),
            },
            "state": {
                "open_positions_count": len(open_trades),
                "open_symbols": [t["underlying"] for t in open_trades],
                "active_armed_triggers": len(active_triggers),
                "telemetry_open_symbols": telemetry_pulse.open_symbols,
                "india_vix": telemetry_pulse.india_vix,
                "telemetry_macro_regime": telemetry_pulse.macro_regime,
            },
            "guardian_safety_rules": [
                "HARD_OPTION_STOP_LOSS",
                "HARD_SPOT_STOP_LOSS",
                "E5_T4_PHYSICAL_DELIVERY_EXIT",
                f"CAS_EOD_SQUARE_OFF_{clock['eod_square_off_hhmm']}",
                "ARMED_SPOT_TRIGGER_DISPATCH_ONLY",
            ],
        }

    # ------------------------------------------------------------------
    # 2. Cached NSE MCP Sector/Movers & Morning Prep
    # ------------------------------------------------------------------
    def _get_cached_nse_sector_movers(self, ttl_seconds: float = 60.0, force: bool = False) -> Dict[str, Any]:
        cached = _read_json_safe(NSE_MOVERS_CACHE_PATH)
        if not force and cached:
            age = time.time() - float(cached.get("ts") or 0.0)
            if 0.0 <= age <= ttl_seconds:
                return cached

        out: Dict[str, Any] = {
            "ts": time.time(),
            "fetched_ist": datetime.now(IST).isoformat(),
            "index_movers": None,
            "live_indices": None,
            "market_movers": None,
        }
        calls = (
            ("index_movers", self.nse_mcp.get_index_movers, {}),
            ("live_indices", self.nse_mcp.get_live_indices, {"group": "sectoral"}),
            ("market_movers", self.nse_mcp.get_market_movers, {"index_name": "", "limit": 15}),
        )
        with ThreadPoolExecutor(max_workers=3) as pool:
            futs = {key: pool.submit(fn, **kw) for key, fn, kw in calls}
            for key, fut in futs.items():
                try:
                    out[key] = fut.result(timeout=4.5)
                except Exception:
                    out[key] = None
        _atomic_write_json(NSE_MOVERS_CACHE_PATH, out)
        return out

    @staticmethod
    def _telemetry_macro_from_raw_pulse(raw_pulse: Dict[str, Any]) -> Dict[str, Any]:
        """Extracts nested Telemetry macro_tide/frontier fields with legacy flat-key fallback.

        The local telemetry pulse returns NESTED keys (macro_tide.INDIA_VIX.ltp,
        frontier.regime); reading flat keys silently yields fake defaults (VIX 14.5).
        """
        rp = raw_pulse or {}
        macro_tide = rp.get("macro_tide") if isinstance(rp.get("macro_tide"), dict) else {}
        nifty_tide = macro_tide.get("NIFTY") if isinstance(macro_tide.get("NIFTY"), dict) else {}
        bnf_tide = macro_tide.get("BANKNIFTY") if isinstance(macro_tide.get("BANKNIFTY"), dict) else {}
        vix_tide = macro_tide.get("INDIA_VIX") if isinstance(macro_tide.get("INDIA_VIX"), dict) else {}
        frontier = rp.get("frontier") if isinstance(rp.get("frontier"), dict) else {}
        return {
            "macro_regime": frontier.get("regime") or rp.get("macro_regime") or rp.get("regime"),
            "india_vix": vix_tide.get("ltp") or rp.get("india_vix") or rp.get("vix"),
            "nifty_ltp": nifty_tide.get("spot") or rp.get("nifty_ltp") or rp.get("spot"),
            "banknifty_ltp": bnf_tide.get("spot") or rp.get("banknifty_ltp") or rp.get("bnf_spot"),
            "nifty_fut_ofi_z": nifty_tide.get("fut_ofi_z"),
            "nifty_aggressor_imb_z": nifty_tide.get("aggressor_imb_z"),
            "nifty_basis": nifty_tide.get("basis"),
            "nifty_vwap_bps": nifty_tide.get("vwap_bps"),
            "daily_regime": rp.get("daily_regime"),
            "frontier_age_iso": frontier.get("iso_time") or frontier.get("timestamp"),
        }

    def _live_kite_vix_fallback(self) -> Optional[float]:
        """Fetches live INDIA VIX straight from Kite (~80ms batch) when Telemetry lacks it."""
        try:
            breadth = self.feed.fetch_live_market_breadth([])
            vix = ((breadth.get("indices") or {}).get("INDIA VIX") or {}).get("ltp")
            return round(float(vix), 2) if vix and float(vix) > 0 else None
        except Exception:
            return None

    def _fetch_dhan_pro_movers(self, limit: int = 5) -> Dict[str, List[Dict[str, Any]]]:
        """Fetches cached Dhan Pro F&O price/OI movers concurrently (never raises)."""
        if self.dhan_feed is None or not hasattr(self.dhan_feed, "fetch_market_movers"):
            return {}
        try:
            def _pull(cat: str) -> List[Dict[str, Any]]:
                try:
                    rows = self.dhan_feed.fetch_market_movers(
                        category=cat, universe="FNO_STOCKS", limit=limit
                    )
                    return list(rows) if rows else []
                except Exception:
                    return []

            with ThreadPoolExecutor(max_workers=3) as pool:
                fg = pool.submit(_pull, "PRICE_GAINERS")
                fl = pool.submit(_pull, "PRICE_LOSERS")
                foi = pool.submit(_pull, "OI_GAINERS")
                gainers = fg.result(timeout=5.0)
                losers = fl.result(timeout=5.0)
                oi_raw = foi.result(timeout=5.0)

            def _fmt(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
                out_rows: List[Dict[str, Any]] = []
                for m in rows[:limit]:
                    if not m.get("tradingSymbol"):
                        continue
                    item: Dict[str, Any] = {
                        "symbol": m.get("tradingSymbol"),
                        "chg_pct": round(float(m.get("changePercent") or 0.0), 2),
                        "ltp": m.get("ltp"),
                        "turnover_cr": round(float(m.get("tradedValue") or 0.0) / 1e7, 1),
                    }
                    oi_val = m.get("oiChangePercent") if m.get("oiChangePercent") is not None else m.get("oiChange")
                    if oi_val is not None:
                        item["oi_chg"] = round(float(oi_val), 2)
                    out_rows.append(item)
                return out_rows

            g_fmt = _fmt(gainers)
            l_fmt = _fmt(losers)
            oi_has_fields = any(
                k in r for r in oi_raw if isinstance(r, dict)
                for k in ("oiChange", "openInterest", "oiChangePercent")
            )
            oi_fmt = _fmt(oi_raw) if (oi_raw and (oi_has_fields or (oi_raw != losers and oi_raw != gainers))) else []
            if not g_fmt and not l_fmt and not oi_fmt:
                return {}
            res: Dict[str, List[Dict[str, Any]]] = {"gainers": g_fmt, "losers": l_fmt}
            if oi_fmt:
                res["oi_gainers"] = oi_fmt
            return res
        except Exception:
            return {}

    def build_morning_prep(
        self,
        force_refresh_nse: bool = False,
        refresh_screener: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Combines Telemetry morning_intel + daily_regime + Varuma delivery + NSE Open Bell + Screener."""
        clock = evaluate_session_clock(self.policy, now_ist=self._current_ist())
        pulse = self.bridge.get_market_pulse()
        daily_regime = self.bridge.get_daily_regime()
        morning_intel = self.bridge.get_morning_intel()
        screener = screener_bridge.load_latest_screener_intel()

        varuma_res = None
        try:
            varuma_res = self.varuma.scan(allow_live_call_auction=force_refresh_nse)
        except Exception:
            varuma_res = None

        # NSE is the exception, not the heartbeat: open bell / auction / market mood are
        # PRE-OPEN facts nothing else can supply, so they are fetched only on an explicit
        # pre-market refresh (`force_refresh_nse=True`) or when no capture exists yet.
        # Every later prep reuses the last capture instead of re-polling the server.
        _prev_nse = (_read_json_safe(MORNING_PREP_PATH) or {}).get("nse_mcp") or {}
        open_bell = _prev_nse.get("open_bell")
        call_auction = _prev_nse.get("call_auction")
        market_mood = _prev_nse.get("market_mood")
        if force_refresh_nse or not _prev_nse:
            try:
                open_bell = self.nse_mcp.get_open_bell()
            except Exception:
                pass
            try:
                call_auction = self.nse_mcp.get_call_auction(limit=30)
            except Exception:
                pass
            try:
                market_mood = self.nse_mcp.get_market_mood()
            except Exception:
                pass
        sector_movers = self._get_cached_nse_sector_movers(ttl_seconds=120.0, force=force_refresh_nse)

        cand_list = getattr(varuma_res, "top_candidates", getattr(varuma_res, "candidates", [])) if varuma_res else []
        # Only DIRECTIONAL Varuma hoppers (|score| >= 0.25) may reach Stage 1 weighting;
        # 194 neutral score-0.0 rows from a stale legacy folder must never contaminate ranking.
        directional_varuma = [c for c in cand_list if abs(float(getattr(c, "conviction_score", 0.0) or 0.0)) >= 0.25]
        top_varuma = [c.to_dict() for c in directional_varuma[:8]]

        telemetry_macro = self._telemetry_macro_from_raw_pulse(pulse)
        if not telemetry_macro.get("india_vix") or float(telemetry_macro["india_vix"]) <= 0:
            kite_vix = self._live_kite_vix_fallback()
            if kite_vix:
                telemetry_macro["india_vix"] = kite_vix
                telemetry_macro["india_vix_source"] = "LIVE_KITE_FALLBACK"
        dhan_movers = self._fetch_dhan_pro_movers(limit=6)

        is_live_authenticated_feed = (
            type(self.feed) is LiveKiteFeed and getattr(self.feed, "kite", None) is not None
        )
        should_warm_screener = bool(
            refresh_screener
            if refresh_screener is not None
            else (is_live_authenticated_feed and (force_refresh_nse or bool(screener.get("is_stale"))))
        )
        screener_warm_summary: Optional[Dict[str, Any]] = None
        if should_warm_screener:
            priority_syms: List[str] = [
                "HDFCBANK", "ICICIBANK", "RELIANCE", "BHARTIARTL", "LT", "SBIN", "INFY", "AXISBANK",
            ]
            priority_syms.extend(str(c.get("symbol") or "").upper() for c in top_varuma)
            for grp in ("gainers", "losers", "oi_gainers"):
                priority_syms.extend(str(r.get("symbol") or "").upper() for r in (dhan_movers.get(grp) or []))
            priority_syms = [
                s for s in dict.fromkeys(priority_syms) if s and s not in INDEX_UNDERLYINGS
            ][:24]
            try:
                screener_warm_summary = screener_bridge.refresh_companies_direct(
                    priority_syms, max_workers=6, timeout_s=3.5
                )
                screener = screener_bridge.load_latest_screener_intel()
            except Exception:
                screener_warm_summary = None

        top_screener = (screener.get("screen_candidates") or [])[:8]
        if not top_screener:
            top_screener = screener_bridge.run_local_screen(limit=8)
        screener_age_h = screener_bridge.screener_intel_age_hours(screener)
        dhan_news: List[Dict[str, Any]] = []
        if self.dhan_feed is not None:
            try:
                raw_news = self.dhan_feed.fetch_news_headlines(limit=6)
                for item in raw_news[:6]:
                    no = item.get("newsObject") if isinstance(item.get("newsObject"), dict) else {}
                    title = str(no.get("title") or "").strip()
                    if title:
                        dhan_news.append({
                            "title": title,
                            "sentiment": no.get("overallSentiment"),
                            "stock": item.get("stockName"),
                            "category": item.get("category"),
                        })
            except Exception:
                dhan_news = []

        prep = {
            "status": "OK",
            "generated_at_ist": datetime.now(IST).isoformat(),
            "session": clock,
            "telemetry": {
                "macro_regime": telemetry_macro.get("macro_regime"),
                "india_vix": telemetry_macro.get("india_vix"),
                "india_vix_source": telemetry_macro.get("india_vix_source", "TELEMETRY_BRIDGE"),
                "nifty_ltp": telemetry_macro.get("nifty_ltp"),
                "banknifty_ltp": telemetry_macro.get("banknifty_ltp"),
                "nifty_fut_ofi_z": telemetry_macro.get("nifty_fut_ofi_z"),
                "nifty_aggressor_imb_z": telemetry_macro.get("nifty_aggressor_imb_z"),
                "nifty_basis": telemetry_macro.get("nifty_basis"),
                "frontier_age_iso": telemetry_macro.get("frontier_age_iso"),
                "daily_regime": daily_regime,
                "morning_intel": morning_intel,
                "open_symbols": self.telemetry_engine.get_open_symbols(),
            },
            "varuma": {
                "status": getattr(varuma_res, "status", "UNAVAILABLE") if varuma_res else "UNAVAILABLE",
                "regime": getattr(varuma_res, "regime", getattr(varuma_res, "macro_regime", "UNKNOWN")) if varuma_res else "UNKNOWN",
                "candidates": top_varuma,
                "bullish_hopper_pool": getattr(varuma_res, "bullish_hopper_pool", [])[:5] if varuma_res else [],
                "bearish_hopper_pool": getattr(varuma_res, "bearish_hopper_pool", [])[:5] if varuma_res else [],
                "formatted_report": getattr(varuma_res, "formatted_report", "") if varuma_res else "",
            },
            "nse_mcp": {
                "open_bell": open_bell,
                "call_auction": call_auction,
                "market_mood": market_mood,
                "sector_movers": sector_movers,
            },
            "dhan_pro": {
                "market_movers": dhan_movers,
                "news_headlines": dhan_news,
            },
            "screener": {
                "source_path": screener.get("source_path"),
                "age_hours": screener_age_h,
                "is_stale": bool(screener_age_h is None or screener_age_h > 24.0),
                "top_candidates": top_screener,
                "python_warm_summary": screener_warm_summary,
            },
        }
        prep["formatted_text"] = self._format_morning_prep(prep)
        _atomic_write_json(MORNING_PREP_PATH, prep)
        return prep

    # ------------------------------------------------------------------
    # 3. Single-Symbol Deep Setup Synthesis (Modules + Execution Engines)
    # ------------------------------------------------------------------
    def _extract_contract_candidates(
        self,
        snap: LiveMarketSnapshot,
        direction: str,
        spot: float,
        lot_size: int,
        atr_5m: float,
        dte_days: float,
    ) -> List[Dict[str, Any]]:
        """Collects ATM & 1-2 strikes OTM for the chosen direction with April 2026 friction math."""
        d_upper = direction.upper()
        chain_sorted = sorted(snap.chain, key=lambda s: abs(s.strike - spot))
        if not chain_sorted:
            return []

        atm_strike = chain_sorted[0].strike
        candidates: List[Dict[str, Any]] = []
        solver = self._get_telemetry_solver()

        for row in snap.chain:
            if d_upper == "CE":
                if row.strike < atm_strike - snap.strike_step:
                    continue
                if row.strike > atm_strike + (3 * snap.strike_step):
                    continue
                tsym = snap.contract_map.get((row.strike, "CE"))
                ltp = float(row.call_ltp or 0.0)
                bid = float(row.call_bid or 0.0)
                ask = float(row.call_ask or 0.0)
                oi = int(row.call_oi or 0)
                oi_chg = int(row.call_change_oi or 0)
                iv = float(getattr(row, "call_iv", 0.0) or 0.0)
                delta = float(getattr(row, "call_delta", 0.50) or 0.50)
            else:
                if row.strike > atm_strike + snap.strike_step:
                    continue
                if row.strike < atm_strike - (3 * snap.strike_step):
                    continue
                tsym = snap.contract_map.get((row.strike, "PE"))
                ltp = float(row.put_ltp or 0.0)
                bid = float(row.put_bid or 0.0)
                ask = float(row.put_ask or 0.0)
                oi = int(row.put_oi or 0)
                oi_chg = int(row.put_change_oi or 0)
                iv = float(getattr(row, "put_iv", 0.0) or 0.0)
                delta = float(getattr(row, "put_delta", -0.50) or -0.50)

            ref_px = ask if ask > 0 else ltp
            if not tsym or ref_px <= 0:
                continue

            spread_pts = round(max(0.0, ask - bid), 2) if (ask > 0 and bid > 0) else 0.0
            mid_px = ((ask + bid) / 2.0) if (ask > 0 and bid > 0) else ref_px
            spread_pct = round((spread_pts / max(0.05, mid_px)) * 100.0, 2)

            fric = self.telemetry_engine.calculate_friction_2026(ref_px, ref_px, lot_size)
            solved_iv = iv
            if solved_iv <= 0 and solver is not None:
                try:
                    t_yr = max(1.0 / 365.0, float(dte_days) / 365.0)
                    iv_val = solver.solve_iv(ref_px, spot, row.strike, t_yr, option_type=d_upper)
                    if iv_val:
                        solved_iv = round(float(iv_val), 4)
                except Exception:
                    pass

            ticket_1lot = round(ref_px * lot_size, 2)
            max_cap = float(getattr(self.policy, "max_position_deployment_inr", self.policy.tier_1_super_setup_budget_inr) or self.policy.tier_1_super_setup_budget_inr)
            max_affordable_lots = int(max_cap // max(1.0, ticket_1lot)) if ticket_1lot > 0 else 0
            friction_pct = round((float(fric.total_friction) / max(1.0, ticket_1lot)) * 100.0, 2)
            low_prem_floor = float(
                getattr(self.policy, "low_premium_index_floor_inr", 25.0)
                if str(snap.symbol).upper() in INDEX_UNDERLYINGS
                else getattr(self.policy, "low_premium_stock_floor_inr", 30.0)
            )
            is_low_prem = bool(low_prem_floor > 0.0 and ref_px < low_prem_floor)
            moneyness = "ATM" if abs(row.strike - atm_strike) < 1e-6 else ("ITM" if ((d_upper == "CE" and row.strike < atm_strike) or (d_upper == "PE" and row.strike > atm_strike)) else "OTM")

            candidates.append({
                "tradingsymbol": tsym,
                "underlying": snap.symbol,
                "contract_id": tsym,
                "direction": d_upper,
                "strike": row.strike,
                "moneyness": moneyness,
                "lot_size": lot_size,
                "ltp": round(ltp, 2),
                "bid": round(bid, 2),
                "ask": round(ask, 2),
                "premium": round(ref_px, 2),
                "spread_pts": spread_pts,
                "spread_pct": spread_pct,
                "oi": oi,
                "oi_chg": oi_chg,
                "iv": round(solved_iv, 4),
                "delta": round(delta, 3),
                "ticket_1lot_inr": ticket_1lot,
                "max_affordable_lots": max_affordable_lots,
                "within_super_budget": ticket_1lot <= self.policy.tier_1_super_setup_budget_inr,
                "low_premium_flag": is_low_prem,
                "friction_1lot_inr": fric.total_friction,
                "friction_pct": friction_pct,
                "breakeven_pts": fric.friction_per_share,
                "hurdle_3x_pts": fric.hurdle_3x_pts,
                "spot_atr_ratio": round(atr_5m * abs(delta) / max(0.05, fric.friction_per_share), 2),
            })

        # Rank with Telemetry's FrictionAwareContractSelector when available
        if candidates and solver is not None:
            try:
                res = solver.select_optimal_contract(
                    candidates,
                    lots=1,
                    e_df_pts=max(1.0, atr_5m * 1.5),
                    sigma_f_pts=max(1.0, atr_5m),
                    capital_cap_rs=self.policy.tier_1_super_setup_budget_inr,
                )
                best_id = getattr(getattr(res, "best_contract", None), "contract_id", None) if res else None
                for c in candidates:
                    c["telemetry_recommended"] = c["tradingsymbol"] == best_id
            except Exception:
                pass

        # Capital-efficient ranking: affordable inside budget first, healthy delta band [0.35..0.75],
        # premium >= low-premium drag floor when available, lowest spread+friction drag, closest to ATM.
        def _rank_key(c: Dict[str, Any]) -> Tuple[Any, ...]:
            abs_d = abs(float(c.get("delta") or 0.0))
            in_liquid_delta = 0.35 <= abs_d <= 0.75
            affordable = bool(c.get("within_super_budget"))
            total_drag = float(c.get("spread_pct") or 0.0) + float(c.get("friction_pct") or 0.0)
            return (
                not affordable,
                not in_liquid_delta,
                bool(c.get("low_premium_flag", False)),
                not c.get("telemetry_recommended", False) and total_drag > 3.0,
                round(total_drag, 2),
                abs(float(c["strike"]) - atm_strike),
            )

        candidates.sort(key=_rank_key)
        return candidates[:4]

    def _suggest_vertical_spread(
        self,
        snap: LiveMarketSnapshot,
        primary: Dict[str, Any],
        now_ist: Optional[datetime] = None,
    ) -> Optional[Dict[str, Any]]:
        d_upper = primary["direction"]
        p_strike = float(primary["strike"])
        ref_dt = now_ist or self._current_ist() or datetime.now(IST)
        is_exp = self.policy.is_expiry_day(ref_dt.date())
        is_idx = str(snap.symbol).upper() in INDEX_UNDERLYINGS
        for row in sorted(snap.chain, key=lambda s: abs(s.strike - p_strike)):
            if d_upper == "CE" and row.strike <= p_strike:
                continue
            if d_upper == "PE" and row.strike >= p_strike:
                continue
            tsym = snap.contract_map.get((row.strike, d_upper))
            short_bid = float((row.call_bid if d_upper == "CE" else row.put_bid) or 0.0)
            short_ask = float((row.call_ask if d_upper == "CE" else row.put_ask) or 0.0)
            short_ltp = float((row.call_ltp if d_upper == "CE" else row.put_ltp) or 0.0)
            ref_bid = short_bid if short_bid > 0 else short_ltp
            if tsym and ref_bid > 0:
                net_debit = round(max(0.05, primary["premium"] - ref_bid), 2)
                net_ticket = round(net_debit * snap.lot_size, 2)
                short_spread_pts = round(max(0.0, short_ask - short_bid), 2) if (short_ask >= short_bid > 0) else 0.0
                fric_4leg = self.ledger.calculate_vertical_spread_friction(
                    long_entry=float(primary["premium"]),
                    long_exit=float(primary["premium"]),
                    short_entry=ref_bid,
                    short_exit=ref_bid,
                    quantity=int(snap.lot_size),
                )
                margin_est = estimate_spread_margin_inr(
                    spot=float(snap.spot_price),
                    quantity=int(snap.lot_size),
                    net_debit=net_debit,
                    is_expiry_day=is_exp,
                    is_index=is_idx,
                )
                return {
                    "long_contract": primary["tradingsymbol"],
                    "short_contract": tsym,
                    "short_strike": row.strike,
                    "short_bid": round(ref_bid, 2),
                    "long_spread_pts": float(primary.get("spread_pts") or 0.0),
                    "short_spread_pts": short_spread_pts,
                    "net_debit": net_debit,
                    "net_ticket_1lot_inr": net_ticket,
                    "estimated_margin_1lot_inr": margin_est["total_required_inr"],
                    "short_exposure_margin_inr": margin_est["short_exposure_margin_inr"],
                    "expiry_elm_surcharge_inr": margin_est["expiry_elm_surcharge_inr"],
                    "is_expiry_elm_active": bool(is_exp and is_idx),
                    "friction_4leg_inr": fric_4leg,
                    "friction_to_debit_pct": round((fric_4leg / max(1.0, net_ticket)) * 100.0, 2),
                }
        return None

    @staticmethod
    def _is_ema_pullback(
        *,
        coiled_eval: Optional[Any],
        spot_price: float,
        bias: str,
        vwap_aligned: bool,
        er: float,
        chg_pct: float,
        atr_5m: float,
    ) -> bool:
        """True when an intact trend (beyond 09:15 VWAP) pulls back cleanly to the 9/20 EMA."""
        if not coiled_eval or spot_price <= 0 or not vwap_aligned:
            return False
        if abs(chg_pct) >= 3.2 or er < 0.25:
            return False
        norm_vol = max(float(atr_5m or 0.0), 0.001 * float(spot_price))
        e9 = float(coiled_eval.ema_9)
        e20 = float(coiled_eval.ema_20)
        e40 = float(coiled_eval.ema_40)
        near_e20 = abs(spot_price - e20) <= 1.25 * norm_vol
        # Clean ordered trends retest EMA9 without touching EMA20; cap stretch vs EMA20 at 3 ATR to reject blow-offs.
        near_e9_trend = er >= 0.30 and abs(spot_price - e9) <= 0.85 * norm_vol and abs(spot_price - e20) <= 3.0 * norm_vol
        if not (near_e20 or near_e9_trend):
            return False
        if bias == "CE":
            return (
                e9 > e20 > e40
                and float(coiled_eval.slope_20) > 0.0
                and (e20 - 0.35 * norm_vol) <= spot_price <= (e9 + 0.85 * norm_vol)
            )
        if bias == "PE":
            return (
                e9 < e20 < e40
                and float(coiled_eval.slope_20) < 0.0
                and (e9 - 0.85 * norm_vol) <= spot_price <= (e20 + 0.35 * norm_vol)
            )
        return False

    @staticmethod
    def _is_trap_reversal(
        *,
        bars: List[CandleBar],
        coiled_eval: Optional[Any],
        spot_price: float,
        bias: str,
        vwap_aligned: bool,
        chg_pct: float,
        atr_5m: float,
        sensi: Optional[Any] = None,
        macro_flow_ctx: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """True on a sharp V-turn off a failed 10-bar swing breaking VWAP and EMA9/EMA20 together.

        Standard 14-bar Efficiency Ratio drops near 0 on V/U turns (e.g. a morning rally
        followed by a sharp breakdown sums both legs in the path denominator), hiding real
        reversals as WATCH until Spot=LATE. Require strong 10-bar rejection, 3-bar momentum,
        and non-chop breadth/Sensibull confirmation so sideways chop never triggers.
        """
        if not coiled_eval or not bars or len(bars) < 12 or spot_price <= 0 or not vwap_aligned:
            return False
        if abs(chg_pct) >= 3.2 or bool(coiled_eval.is_overextended):
            return False
        norm_vol = max(float(atr_5m or 0.0), 0.001 * float(spot_price))
        if norm_vol <= 0:
            return False

        e9 = float(coiled_eval.ema_9)
        e20 = float(coiled_eval.ema_20)
        recent = bars[-10:]
        hi10 = max(float(b.high) for b in recent)
        lo10 = min(float(b.low) for b in recent)
        ref_close = float(bars[-4].close)
        disp3 = float(spot_price) - ref_close

        if bias == "PE":
            swing_ok = (hi10 - spot_price) >= 1.8 * norm_vol and disp3 <= -0.85 * norm_vol
            ribbon_ok = bool(coiled_eval.is_fan_opening_bearish) and spot_price <= min(e9, e20)
        elif bias == "CE":
            swing_ok = (spot_price - lo10) >= 1.8 * norm_vol and disp3 >= 0.85 * norm_vol
            ribbon_ok = bool(coiled_eval.is_fan_opening_bullish) and spot_price >= max(e9, e20)
        else:
            return False

        if not (swing_ok and ribbon_ok):
            return False

        mfc = macro_flow_ctx if isinstance(macro_flow_ctx, dict) else {}
        ad_raw = mfc.get("ad_ratio")
        ad = float(ad_raw) if ad_raw is not None else None
        sensi_ok = bool(sensi and ((bias == "CE" and sensi.is_viable_ce) or (bias == "PE" and sensi.is_viable_pe)))
        if ad is not None:
            if bias == "PE" and ad <= 0.30:
                return False
            if bias == "CE" and ad >= 3.30:
                return False
            if 0.85 <= ad <= 1.20:
                return sensi_ok and abs(disp3) >= 1.2 * norm_vol
            breadth_ok = (ad < 0.85) if bias == "PE" else (ad > 1.20)
            return breadth_ok or sensi_ok
        return sensi_ok or abs(disp3) >= 1.0 * norm_vol

    @staticmethod
    def _callable_accepts_kwarg(fn: Any, kw: str) -> bool:
        try:
            sig = inspect.signature(fn)
            return kw in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _snapshot_has_option_quotes(snap: Optional[LiveMarketSnapshot]) -> bool:
        if snap is None or not getattr(snap, "chain", None):
            return False
        return any(
            float(getattr(c, "call_ltp", 0.0) or 0.0) > 0.0
            or float(getattr(c, "put_ltp", 0.0) or 0.0) > 0.0
            for c in snap.chain
        )

    def _resolve_actionable_stock_expiry(self, symbol: str, ref_date: date) -> Optional[str]:
        """Returns next non-delivery-restricted expiry for single stocks when front month is in E-4 ban."""
        sym = str(symbol or "").upper().strip()
        if not sym or sym in INDEX_UNDERLYINGS or not hasattr(self.feed, "get_symbol_meta"):
            return None
        meta = self.feed.get_symbol_meta(sym) or {}
        exp0 = str(meta.get("expiry") or "") or None
        blocked, _ = is_delivery_restricted_stock(sym, exp0, today=ref_date)
        if not blocked:
            return None
        candidates: List[str] = []
        raw_cands = list(meta.get("all_expiries") or [])
        if meta.get("next_expiry"):
            raw_cands.append(meta.get("next_expiry"))
        for cand in raw_cands:
            s_cand = str(cand or "").strip()
            if s_cand and s_cand != exp0 and s_cand not in candidates:
                candidates.append(s_cand)
        for cand in candidates:
            c_blocked, _ = is_delivery_restricted_stock(sym, cand, today=ref_date)
            if not c_blocked:
                return cand
        return None

    def _get_symbol_meta_for_expiry(self, symbol: str, expiry_str: Optional[str]) -> Dict[str, Any]:
        if not hasattr(self.feed, "get_symbol_meta"):
            return {}
        if expiry_str and self._callable_accepts_kwarg(self.feed.get_symbol_meta, "target_expiry"):
            try:
                meta = self.feed.get_symbol_meta(symbol, target_expiry=expiry_str)
                if isinstance(meta, dict):
                    return meta
            except Exception:
                pass
        return self.feed.get_symbol_meta(symbol) or {}

    def _fetch_actionable_snapshot(
        self,
        symbol: str,
        num_strikes: int = 6,
        ref_date: Optional[date] = None,
    ) -> Optional[LiveMarketSnapshot]:
        """Fetches next non-banned stock expiry chain cleanly during E-4 week when liquid, else nearest expiry."""
        sym = str(symbol or "").upper().strip()
        today_d = ref_date or (self._current_ist() or datetime.now(IST)).date()
        roll_exp = self._resolve_actionable_stock_expiry(sym, today_d)
        if roll_exp and self._callable_accepts_kwarg(self.feed.fetch_spot_and_option_chain, "target_expiry"):
            try:
                rolled = self.feed.fetch_spot_and_option_chain(sym, num_strikes=num_strikes, target_expiry=roll_exp)
                if self._snapshot_has_option_quotes(rolled):
                    return rolled
            except Exception:
                pass
        return self.feed.fetch_spot_and_option_chain(sym, num_strikes=num_strikes)

    def analyze_symbol_setup(
        self,
        symbol: str,
        snapshot: Optional[LiveMarketSnapshot] = None,
        hist_bars: Optional[List[Dict[str, Any]]] = None,
        breadth_row: Optional[Dict[str, Any]] = None,
        screener_intel: Optional[Dict[str, Any]] = None,
        _snapshot_out: Optional[Dict[str, LiveMarketSnapshot]] = None,
        macro_flow_ctx: Optional[Dict[str, Any]] = None,
        skip_non_actionable_mc: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Runs Coiled EMA + TechnicalLens + Sensibull + Nuvama/GEX + Telemetry selection on a single symbol."""
        sym = str(symbol or "").upper().strip()
        now_ist = self._current_ist() or datetime.now(IST)
        snap = snapshot or self._fetch_actionable_snapshot(sym, num_strikes=6, ref_date=now_ist.date())
        if snap is None or snap.spot_price <= 0:
            return None
        if _snapshot_out is not None:
            _snapshot_out[sym] = snap

        meta = self._get_symbol_meta_for_expiry(sym, getattr(snap, "expiry", None))
        expiry = snap.expiry or meta.get("expiry")
        t_days = compute_trading_days_to_expiry(expiry, today=now_ist.date())
        raw_dte = t_days if t_days is not None else meta.get("dte_days")
        sess_minutes = self.policy.get_session_minutes(now_ist.date())
        eff_dte = effective_dte_days(raw_dte, now_ist=now_ist, session_minutes=sess_minutes)
        cal_dte = calendar_session_dte(raw_dte, now_ist=now_ist, session_minutes=sess_minutes)
        delivery_blocked, _ = is_delivery_restricted_stock(sym, expiry, today=now_ist.date())

        bars = _snapshot_to_bars(snap, hist_bars=hist_bars)
        coiled_eval = self.coiled.evaluate(sym, bars, vwap_live=snap.vwap_live) if len(bars) >= 42 else None
        snap_ts = getattr(snap, "bar_timestamps", None) or (
            [str(b.get("date") or b.get("timestamp") or "") for b in hist_bars]
            if (hist_bars and len(hist_bars) == len(snap.price_history))
            else None
        )

        tech = TechnicalLensEngine.analyze_technicals(
            symbol=sym,
            current_price=snap.spot_price,
            price_history=snap.price_history,
            volume_history=snap.volume_history,
            vwap_override=snap.vwap_live or None,
            high_history=snap.high_history or None,
            low_history=snap.low_history or None,
            timestamps=snap_ts,
        )

        atr_5m = float(coiled_eval.atr_5m if coiled_eval and coiled_eval.atr_5m > 0 else max(tech.atr_5m, snap.spot_price * 0.002))
        atr_15m = TechnicalLensEngine.calculate_atr_15m(
            closes=snap.price_history,
            highs=snap.high_history or None,
            lows=snap.low_history or None,
            timestamps=snap_ts,
            period=14,
        )
        if atr_15m <= 0:
            atr_15m = round(atr_5m * math.sqrt(3.0), 2) if atr_5m > 0 else round(snap.spot_price * 0.0025, 2)
        sensi_chain = _to_sensibull_chain(snap.chain, spot_price=snap.spot_price, dte=eff_dte)
        spot_chg = round(snap.spot_price - snap.prev_close, 2) if snap.prev_close > 0 else 0.0
        sensi = self.sensibull.analyze(
            symbol=sym,
            spot_price=snap.spot_price,
            chain=sensi_chain,
            lot_size=snap.lot_size,
            atr_5m=atr_5m,
            dte=eff_dte,
            spot_px_chg=spot_chg,
        )
        frontier = FrontierAnalyticsEngine.evaluate_frontier_landscape(
            symbol=sym,
            underlying_price=snap.spot_price,
            chain=snap.chain,
            dte=eff_dte,
            lot_size=snap.lot_size,
            strike_step=snap.strike_step,
        )

        # Bias synthesis
        chg_pct = round(((snap.spot_price - snap.prev_close) / snap.prev_close) * 100.0, 2) if snap.prev_close > 0 else 0.0
        bull_pts = 0
        bear_pts = 0
        if coiled_eval:
            if coiled_eval.is_fan_opening_bullish:
                bull_pts += 2
            if coiled_eval.is_fan_opening_bearish:
                bear_pts += 2
        if tech.is_above_vwap:
            bull_pts += 1
        elif vwap_val_tmp := (coiled_eval.vwap if coiled_eval else tech.vwap):
            if snap.spot_price < vwap_val_tmp:
                bear_pts += 1
        if tech.is_triple_ribbon_bull or tech.is_golden_ema_cross:
            bull_pts += 1
        else:
            # Reaching here already implies `is_golden_ema_cross` is False, so the old
            # `is_triple_ribbon_bear or not is_golden_ema_cross` was always True (dead term).
            bear_pts += 1
        if sensi:
            if sensi.is_viable_ce:
                bull_pts += 1
            if sensi.is_viable_pe:
                bear_pts += 1
        if frontier.actionable_signal == "BUY_CE":
            bull_pts += 1
        elif frontier.actionable_signal == "BUY_PE":
            bear_pts += 1

        if bull_pts > bear_pts:
            bias = "CE"
        elif bear_pts > bull_pts:
            bias = "PE"
        else:
            bias = "CE" if chg_pct >= 0 else "PE"

        vwap_ref = float(coiled_eval.vwap if coiled_eval else tech.vwap)
        # UNIT TRAP: coiled_eval.z_vwap is |spot - vwap| / max(ATR_5m, 0.1% * spot) in **ATR units**
        # (and is already capped at MAX_Z_VWAP = 1.20 ATR by its own veto). tech.z_vwap is
        # (spot - vwap) / max(6 * ATR_5m, 0.9% * spot) in **sigma units**. The 1.8 gate below is a
        # sigma threshold, so it must read tech.z_vwap; the ATR-unit value made that gate inert
        # (always true once the coiled overextension veto had passed).
        z_vwap_val = float(tech.z_vwap)
        er = float(tech.efficiency_ratio or 0.0)
        # Unknown VWAP (no live bars) must read as NOT aligned instead of silently favouring CE.
        vwap_aligned = (
            ((snap.spot_price >= vwap_ref) if bias == "CE" else (snap.spot_price <= vwap_ref))
            if vwap_ref > 0
            else False
        )

        # Setup classification: pre-move COILED_READY vs live FLOW_BREAKOUT vs TRAP_REVERSAL vs EMA_PULLBACK vs OVEREXTENDED vs WATCH
        is_coiled = bool(coiled_eval and coiled_eval.is_compressed and not coiled_eval.is_overextended)
        is_pullback = self._is_ema_pullback(
            coiled_eval=coiled_eval,
            spot_price=snap.spot_price,
            bias=bias,
            vwap_aligned=vwap_aligned,
            er=er,
            chg_pct=chg_pct,
            atr_5m=atr_5m,
        )
        is_trap = self._is_trap_reversal(
            bars=bars,
            coiled_eval=coiled_eval,
            spot_price=snap.spot_price,
            bias=bias,
            vwap_aligned=vwap_aligned,
            chg_pct=chg_pct,
            atr_5m=atr_5m,
            sensi=sensi,
            macro_flow_ctx=macro_flow_ctx,
        )
        is_overextended = bool(
            (coiled_eval and coiled_eval.is_overextended and not is_pullback)
            or abs(chg_pct) >= 3.2
        )
        fan_active = bool(coiled_eval and (coiled_eval.is_fan_opening_bullish or coiled_eval.is_fan_opening_bearish))
        if is_overextended:
            setup_type = "OVEREXTENDED"
        elif is_coiled:
            setup_type = "COILED_READY"
        elif abs(z_vwap_val) <= 1.8 and vwap_aligned and (fan_active or frontier.gamma_squeeze_score >= 55.0) and (len(bars) < 12 or er >= 0.25 or frontier.gamma_squeeze_score >= 60.0):
            setup_type = "FLOW_BREAKOUT"
        elif is_trap:
            setup_type = "TRAP_REVERSAL"
        elif is_pullback:
            setup_type = "EMA_PULLBACK"
        else:
            setup_type = "WATCH"

        # Spot barriers & 1.25x 15m-ATR SL hint synced with sl-audit / strategy.yaml
        if coiled_eval:
            ce_barrier = coiled_eval.spot_ceiling
            pe_barrier = coiled_eval.spot_floor
        else:
            ce_barrier = round(snap.spot_price + (0.20 * atr_5m), 2)
            pe_barrier = round(snap.spot_price - (0.20 * atr_5m), 2)
        sl_dist = max(atr_15m * float(getattr(self.policy, "atr_trail_multiple", 1.25)), atr_5m)
        spot_sl_hint = round(snap.spot_price - sl_dist, 2) if bias == "CE" else round(snap.spot_price + sl_dist, 2)

        ce_contracts = self._extract_contract_candidates(snap, "CE", snap.spot_price, snap.lot_size, atr_5m, eff_dte)
        pe_contracts = self._extract_contract_candidates(snap, "PE", snap.spot_price, snap.lot_size, atr_5m, eff_dte)
        primary_list = ce_contracts if bias == "CE" else pe_contracts
        ce_spread_hint = self._suggest_vertical_spread(snap, ce_contracts[0], now_ist=now_ist) if ce_contracts else None
        pe_spread_hint = self._suggest_vertical_spread(snap, pe_contracts[0], now_ist=now_ist) if pe_contracts else None
        spread_hint = ce_spread_hint if bias == "CE" else pe_spread_hint

        atm_iv = float(primary_list[0].get("iv") or 0.0) if primary_list else 0.0
        if atm_iv <= 0.0 and primary_list:
            atm_iv = FrontierAnalyticsEngine.solve_effective_iv(
                market_price=float(primary_list[0].get("premium") or 0.0),
                spot=snap.spot_price,
                strike=float(primary_list[0].get("strike") or snap.spot_price),
                dte=eff_dte,
                option_type=bias,
                default_iv=0.0,
            )
        rv_iv_ratio = round(tech.realized_vol_annual / atm_iv, 2) if atm_iv > 0 else None
        session_vrp = compute_session_vrp(
            atm_iv=atm_iv,
            realized_vol_annual=tech.realized_vol_annual,
            t_days=raw_dte,
            now_ist=now_ist,
            session_minutes=sess_minutes,
        )
        ivr_percentile = None
        ivr_sessions = 0
        if self.dhan_feed is not None:
            try:
                iv_hist = self.dhan_feed.get_cached_iv_history(sym, include_iv=atm_iv if atm_iv > 0 else None)
                ivr_sessions = len(iv_hist)
                ivr_percentile = resolve_ivr_percentile(iv_hist)
            except Exception:
                ivr_percentile = None
                ivr_sessions = 0

        sc_match = screener_bridge.lookup_symbol_intel(sym, screener_intel)
        score = 50.0
        if setup_type == "COILED_READY":
            score += 20.0
        elif setup_type == "FLOW_BREAKOUT":
            score += 18.0
        elif setup_type == "TRAP_REVERSAL":
            score += 16.0
        elif setup_type == "EMA_PULLBACK":
            score += 15.0
        elif setup_type == "OVEREXTENDED":
            score -= 20.0
        if sensi and ((bias == "CE" and sensi.is_viable_ce) or (bias == "PE" and sensi.is_viable_pe)):
            score += 12.0
        if frontier.gex_regime in ("SHORT_GAMMA_VOLATILITY", "SHORT_GAMMA_VOL"):
            score += 8.0
        score += min(10.0, frontier.gamma_squeeze_score * 0.1)
        if not is_coiled and setup_type != "TRAP_REVERSAL" and 0.0 < er < 0.25:
            score -= 12.0  # Choppy low-efficiency tape penalty
        if not is_coiled and not vwap_aligned:
            score -= 10.0  # Counter-VWAP penalty
        if primary_list:
            top_p = primary_list[0]
            if top_p["spread_pct"] <= 1.5:
                score += 5.0
            elif top_p["spread_pct"] > 3.5:
                score -= 10.0
            sigma_15m = spot_sigma_15m_from_atr(atr_15m)
            opt_move_15m = adverse_option_move_pts(
                spot=float(snap.spot_price),
                strike=float(top_p.get("strike") or snap.spot_price),
                t_years=max(0.02, float(eff_dte)) / 365.0,
                iv=float(top_p.get("iv") or 0.0),
                spot_move_pts=sigma_15m,
                option_type=bias,
                delta_fallback=max(0.15, abs(float(top_p.get("delta") or 0.5))),
            )
            if opt_move_15m < max(0.1, float(top_p.get("hurdle_3x_pts") or 0.0)):
                score -= 8.0
        else:
            score -= 10.0
        if sc_match and not sc_match.get("is_stale"):
            sc_bucket = str(sc_match.get("risk_bucket") or "").upper()
            if sc_bucket == "BLOCKED":
                score -= 40.0
            elif sc_bucket == "HIGH_RISK":
                score -= 15.0
            elif sc_bucket == "ELEVATED_RISK":
                score -= 8.0
        if delivery_blocked:
            score -= 35.0

        wall_room_real: Optional[float] = None
        if sensi:
            wall_px = sensi.call_wall_strike if bias == "CE" else sensi.put_wall_strike
            if wall_px is not None:
                wall_room_real = max(
                    0.0,
                    (float(wall_px) - float(snap.spot_price)) if bias == "CE" else (float(snap.spot_price) - float(wall_px)),
                )

        scalp_plan: Optional[Dict[str, Any]] = None
        risk_top: float = 0.0
        if primary_list:
            top_p = primary_list[0]
            top_ask = float(top_p.get("premium") or 0.0)
            top_delta = max(0.15, abs(float(top_p.get("delta") or 0.5)))
            top_iv = float(top_p.get("iv") or atm_iv or 0.14)
            top_spread = float(top_p.get("spread_pts") or 0.0)
            top_strike = float(top_p.get("strike") or snap.spot_price)
            opt_atr_top = (
                adverse_option_move_pts(
                    spot=float(snap.spot_price),
                    strike=top_strike,
                    t_years=max(0.02, float(eff_dte)) / 365.0,
                    iv=top_iv,
                    spot_move_pts=atr_15m,
                    option_type=bias,
                    delta_fallback=top_delta,
                )
                if atr_15m > 0
                else max(top_spread, top_ask * 0.05)
            )
            opt_atr_top = max(top_spread, opt_atr_top)
            atr_mult_p = float(getattr(self.policy, "atr_trail_multiple", 1.25))
            spread_mult_p = float(getattr(self.policy, "microstructure_spread_multiple", 2.0))
            risk_top = max(
                atr_mult_p * opt_atr_top,
                spread_mult_p * top_spread,
                top_delta * abs(float(snap.spot_price) - float(spot_sl_hint)),
                0.05,
            )
            top_qty = max(1, int(top_p.get("lot_size") or snap.lot_size or 1))
            if top_ask > 0:
                scalp_plan = estimate_scalp_target_plan(
                    entry_px=top_ask,
                    risk_per_share=risk_top,
                    option_atr_15m=opt_atr_top,
                    hurdle_3x_pts=float(top_p.get("hurdle_3x_pts") or 0.0),
                    spot=float(snap.spot_price),
                    strike=top_strike,
                    dte_days=eff_dte,
                    iv=top_iv,
                    direction=bias,
                    wall_room_pts=wall_room_real,
                    quantity=top_qty,
                    delta_fallback=top_delta,
                )

        mc_summary = None
        run_mc = bool(primary_list) and (
            (not skip_non_actionable_mc)
            or (setup_type in ("COILED_READY", "FLOW_BREAKOUT", "EMA_PULLBACK"))
            or (sym in ("NIFTY", "BANKNIFTY", "FINNIFTY"))
        )
        if run_mc:
            top_c = primary_list[0]
            try:
                mfc = macro_flow_ctx or {}
                b_row = breadth_row or {}
                flow_drift = (
                    _compute_flow_alpha_drift(
                        direction=bias,
                        spot_price=float(snap.spot_price),
                        vwap=float(vwap_ref or 0.0),
                        gen_weighted_avg=float(mfc.get("gen_weighted_avg") or 0.0),
                        gen_delta_15m=float(mfc.get("gen_delta_15m") or 0.0),
                        ad_ratio=float(mfc.get("ad_ratio") or 1.0),
                        fut_depth_imb=float(mfc.get("fut_depth_imb") or 0.0),
                        l1_imb=float(b_row.get("spot_l1_imb") or 0.0),
                    )
                    if bool(getattr(self.policy, "heuristic_flow_drift_enabled", False))
                    else 0.0
                )
                top_ask_mc = float(top_c.get("ask") or top_c.get("premium") or 0.0)
                mc_tgt_pct = 0.35
                mc_sl_pct = 0.18
                if top_ask_mc > 0.0:
                    if isinstance(scalp_plan, dict) and float(scalp_plan.get("scalp_target") or 0.0) > top_ask_mc:
                        mc_tgt_pct = round(max(0.03, (float(scalp_plan["scalp_target"]) - top_ask_mc) / top_ask_mc), 4)
                    if risk_top > 0.0:
                        mc_sl_pct = round(max(0.04, min(0.65, risk_top / top_ask_mc)), 4)
                mc_summary = self._run_option_monte_carlo(
                    snap=snap,
                    contract_info=top_c,
                    direction=bias,
                    vwap=vwap_ref,
                    call_wall=sensi.call_wall_strike if sensi else None,
                    put_wall=sensi.put_wall_strike if sensi else None,
                    atr_5m=atr_5m,
                    t_days=cal_dte,
                    realized_vol_annual=tech.realized_vol_annual if len(snap.price_history) >= 20 else None,
                    target_pct=mc_tgt_pct,
                    stop_loss_pct=mc_sl_pct,
                    alpha_drift=flow_drift,
                    eff_dte_days=eff_dte,
                    trading_days_to_expiry=t_days,
                )
            except Exception as e:
                mc_summary = {"status": "ERROR", "error": str(e)}

        # Where in the leg is this entry? LOG ONLY: this field must never veto an entry
        # until a replay over stored sessions shows it improves the entry distribution.
        # Measured from the leg extreme, never from VWAP (a put bottom is a spot high, the
        # opposite side of the VWAP z-score the telemetry Q8 guard uses).
        top_contract = primary_list[0] if primary_list else {}
        placement = assess_entry_placement(
            side=bias,
            spot=float(snap.spot_price),
            price_history=snap.price_history,
            high_history=snap.high_history or None,
            low_history=snap.low_history or None,
            atr=atr_5m,
            efficiency_ratio=er,
            premium=float(top_contract.get("premium") or 0.0) or None,
            delta=float(top_contract.get("delta") or 0.0) or None,
            lot_size=snap.lot_size,
            max_risk_inr=float(getattr(self.policy, "max_single_trade_risk_inr", 2500.0) or 2500.0),
        )
        # A late entry is not a rejected entry: it ranks lower, and the penalty is visible in
        # the returned score. Hard blocking stays behind VETO_ENABLED in entry_placement.py
        # until a replay over stored sessions proves the cut is worth the lost triggers.
        score -= placement_score_penalty(placement)

        flow_shadow: Optional[Dict[str, Any]] = None
        try:
            from execution.analytics.flow_predictor import predict_flow_alpha

            b_row = breadth_row or {}
            stream_sym = sym if sym in ("NIFTY", "BANKNIFTY", "FINNIFTY") else "NIFTY"
            sess_open = float(getattr(snap, "open_price", 0.0) or 0.0) or (
                float(snap.price_history[0]) if getattr(snap, "price_history", None) else None
            )
            eod_hh, eod_mm = self.policy.get_eod_square_off(now_ist.date())
            eod_dt = now_ist.replace(hour=eod_hh, minute=eod_mm, second=0, microsecond=0)
            rem_flat_min = max(0.0, (eod_dt - now_ist).total_seconds() / 60.0)
            flow_shadow = predict_flow_alpha(
                direction=bias,
                spot=float(snap.spot_price),
                session_open=sess_open,
                stream_entry=load_fresh_depth_stream_entry(stream_sym, max_age_s=12.0),
                l1_imb=float(b_row.get("spot_l1_imb") or 0.0),
                observed_volume=float(b_row.get("volume") or 0.0),
                expected_bar_volume=float(b_row.get("expected_volume") or 0.0),
                minutes_to_flat=rem_flat_min,
                is_halted=bool(read_safe_mode() is not None),
                gate_passed=False,  # Strict default until >=20d passes P0.4 OOS gate
            )
        except Exception:
            flow_shadow = None

        entry_timing_shadow: Optional[Dict[str, Any]] = None
        remaining_edge_out: Optional[Dict[str, Any]] = None
        strike_grid_shadow: List[Dict[str, Any]] = []
        try:
            from execution.analytics.entry_timing import evaluate_entry_timing_shadow
            from execution.analytics.offline_edge import remaining_edge_shadow, score_strike_grid

            exp_move = max(atr_5m * 1.5, atr_15m)
            wall_room = wall_room_real if wall_room_real is not None else max(0.0, exp_move * 2.0)
            entry_timing_shadow = evaluate_entry_timing_shadow(
                spot=float(snap.spot_price),
                prices_midquote=snap.price_history,
                atr_5m=atr_5m,
                expected_move_pts=exp_move,
                cost_pts=float(placement.overpay_pts or 0.0),
            )
            if top_contract:
                sensi_by_k = {round(float(s.strike), 2): s for s in sensi_chain}

                def _gamma_theta_for(cand: Dict[str, Any]) -> Tuple[float, float]:
                    kc = float(cand.get("strike") or snap.spot_price)
                    sc_row = sensi_by_k.get(round(kc, 2))
                    if sc_row is not None:
                        g_val = float(sc_row.call_gamma if bias == "CE" else sc_row.put_gamma)
                        t_val = float(sc_row.call_theta_day if bias == "CE" else sc_row.put_theta_day)
                        if g_val > 0.0 and t_val != 0.0:
                            return g_val, t_val
                    ivc = float(cand.get("iv") or atm_iv or 0.14)
                    dte_c = max(0.02, float(eff_dte))
                    gkc = FrontierAnalyticsEngine.calculate_greeks(
                        float(snap.spot_price), kc, dte_c, iv=max(0.04, ivc)
                    )
                    if bias == "CE":
                        return float(gkc.gamma), float(gkc.theta_call)
                    r_rf = 0.053
                    disc_carry = (r_rf * math.exp(-r_rf * (dte_c / 365.0)) / 365.0) * kc
                    return float(gkc.gamma), round(float(gkc.theta_call) + disc_carry, 2)

                g_top, th_top = _gamma_theta_for(top_contract)
                remaining_edge_out = remaining_edge_shadow(
                    expected_move_pts=exp_move,
                    wall_room_pts=wall_room,
                    dt_exec_s=10.0,
                    tau_s=180.0,
                    delta=float(top_contract.get("delta") or 0.5),
                    gamma=g_top,
                    theta_day=th_top,
                    hold_minutes=20.0,
                    overpay_pts=float(placement.overpay_pts or 0.0),
                    quantity=int(snap.lot_size or 1),
                    rt_friction_inr=float(top_contract.get("friction_1lot_inr") or 65.0),
                    session_minutes=float(sess_minutes or 375.0),
                )
                grid_in = []
                for cand in primary_list:
                    g_c, th_c = _gamma_theta_for(cand)
                    grid_in.append(
                        {
                            "tradingsymbol": cand.get("tradingsymbol"),
                            "ask": cand.get("ask"),
                            "bid": cand.get("bid"),
                            "delta": cand.get("delta"),
                            "gamma": g_c,
                            "theta_day": th_c,
                        }
                    )
                strike_grid_shadow = score_strike_grid(
                    grid_in,
                    expected_move_pts=exp_move,
                    wall_room_pts=wall_room,
                    lot_size=int(snap.lot_size or 65),
                    max_budget_inr=float(getattr(self.policy, "demat_budget_inr", 20000.0) or 20000.0),
                    rt_friction_per_lot_inr=float(top_contract.get("friction_1lot_inr") or 70.0),
                    session_minutes=float(sess_minutes or 375.0),
                )
        except Exception:
            pass

        return {
            "symbol": sym,
            "score": round(max(0.0, min(100.0, score)), 1),
            "setup_type": setup_type,
            "bias": bias,
            "spot": round(snap.spot_price, 2),
            "prev_close": round(snap.prev_close, 2),
            "chg_pct": chg_pct,
            "vwap": round(vwap_ref, 2),
            "atr_5m": round(atr_5m, 2),
            "atr_15m": round(atr_15m, 2),
            "expiry": expiry,
            "trading_days_to_expiry": t_days,
            "effective_dte_days": eff_dte,
            "delivery_blocked": delivery_blocked,
            "lot_size": snap.lot_size,
            "spot_barriers": {
                "ce_trigger": ce_barrier,
                "pe_trigger": pe_barrier,
                "spot_sl_hint": spot_sl_hint,
            },
            "coiled_ema": coiled_eval.to_dict() if coiled_eval else None,
            "technicals": {
                "trend_regime": tech.trend_regime,
                "z_vwap": z_vwap_val,
                "ribbon_width_atr": coiled_eval.ribbon_width_atr if coiled_eval else tech.ribbon_spread_atr,
                "efficiency_ratio": er,
                "vwap_aligned": vwap_aligned,
                "realized_vol_annual": tech.realized_vol_annual,
                "is_above_vwap": tech.is_above_vwap,
                "is_golden_ema_cross": tech.is_golden_ema_cross,
                "ema_9": coiled_eval.ema_9 if coiled_eval else tech.ema_9,
                "ema_20": coiled_eval.ema_20 if coiled_eval else tech.ema_20,
                "ema_40": coiled_eval.ema_40 if coiled_eval else tech.ema_40,
                "spot_l1_imb": breadth_row.get("spot_l1_imb") if breadth_row else None,
            },
            "sensibull": {
                "call_wall": sensi.call_wall_strike,
                "put_wall": sensi.put_wall_strike,
                "call_headroom_atr": sensi.call_wall_headroom_atr,
                "put_headroom_atr": sensi.put_wall_headroom_atr,
                "max_pain": sensi.max_pain_strike,
                "pcr": sensi.pcr,
                "ce_state": sensi.ce_state,
                "pe_state": sensi.pe_state,
                "ce_rolling_state": sensi.ce_rolling_state,
                "pe_rolling_state": sensi.pe_rolling_state,
                "sample_count": sensi.sample_count,
                "ewma_delta_flow": sensi.ewma_delta_flow,
                "rolling_windows": sensi.rolling_windows,
                "wall_dynamics": sensi.wall_dynamics,
                "is_viable_ce": sensi.is_viable_ce,
                "is_viable_pe": sensi.is_viable_pe,
                "veto_reasons": sensi.veto_reasons,
            } if sensi else None,
            "gex_nuvama": {
                "net_gex_crores": frontier.net_gex_crores,
                "gex_regime": frontier.gex_regime,
                "gex_flip_strike": frontier.gex_flip_strike,
                "gamma_squeeze_score": frontier.gamma_squeeze_score,
                "actionable_signal": frontier.actionable_signal,
                "atm_straddle_premium": frontier.nuvama.atm_straddle_premium,
                "atm_iv": round(atm_iv, 4) if atm_iv > 0 else None,
                "rv_iv_ratio": rv_iv_ratio,
                "session_vrp_ratio": session_vrp.get("session_vrp_ratio"),
                "session_vrp_regime": session_vrp.get("session_vrp_regime"),
                "breakeven_iv_pct": session_vrp.get("breakeven_iv_pct"),
                "ivr_percentile": ivr_percentile,
                "ivr_label": ivr_label(ivr_percentile),
                "ivr_sessions": ivr_sessions,
            },
            "session_vrp": session_vrp,
            "contracts": {
                "recommended": primary_list[:2],
                "ce_top": ce_contracts[:2],
                "pe_top": pe_contracts[:2],
                "vertical_spread_hint": spread_hint,
                "ce_spread_hint": ce_spread_hint,
                "pe_spread_hint": pe_spread_hint,
            },
            "monte_carlo": mc_summary,
            "scalp_plan": scalp_plan,
            "flow_predictor_shadow": flow_shadow,
            "entry_timing_shadow": entry_timing_shadow,
            "remaining_edge_shadow": remaining_edge_out,
            "score_strike_grid_shadow": strike_grid_shadow,
            "entry_placement": placement.to_dict(),
            "screener": sc_match,
        }

    # ------------------------------------------------------------------
    # 4. Fast Pre-Move Briefing (Stage 1: 80ms Kite batch -> Stage 2: top 8-10)
    # ------------------------------------------------------------------
    def _select_stage1_finalists(
        self,
        breadth: Dict[str, Any],
        varuma_symbols: List[str],
        telemetry_open: List[str],
        max_finalists: int = 8,
    ) -> List[Dict[str, Any]]:
        moves = list(breadth.get("stock_moves") or [])
        by_sym = {str(m["symbol"]).upper(): m for m in moves}
        telemetry_set = set(s.upper() for s in telemetry_open)
        varuma_set = set(s.upper() for s in varuma_symbols)

        scored: List[Tuple[float, str, Dict[str, Any]]] = []
        for sym, row in by_sym.items():
            if sym in telemetry_set:
                continue
            chg = float(row.get("chg_pct") or 0.0)
            ltp = float(row.get("ltp") or 0.0)
            vwap = float(row.get("vwap") or ltp)
            turnover = float(row.get("turnover_cr") or 0.0)
            imb = float(row.get("spot_l1_imb") or 0.0)
            vwap_dist = abs(ltp - vwap) / max(0.05, ltp)

            # Ignore dead illiquid tails or already-exhausted +3.5% moves
            if ltp <= 0 or turnover < 2.0 or abs(chg) > 3.5:
                continue

            stage1 = min(18.0, turnover * 0.18) + min(14.0, math.log1p(max(0.0, turnover - 100.0)) * 2.2)
            # Favor tight-VWAP coiled accumulation with hidden order-book imbalance first, then early-mid flow; penalize >2% chase
            if abs(chg) <= 0.35 and vwap_dist <= 0.005 and turnover >= 5.0 and abs(imb) >= 0.15:
                stage1 += 24.0 + min(14.0, abs(imb) * 20.0)
            elif 0.15 <= abs(chg) <= 1.60:
                vwap_side_ok = (chg > 0 and ltp >= vwap) or (chg < 0 and ltp <= vwap)
                stage1 += 22.0 if vwap_side_ok else 6.0
                if chg * imb > 0:
                    stage1 += min(12.0, abs(imb) * 20.0)
            elif 1.60 < abs(chg) <= 2.00:
                vwap_side_ok = (chg > 0 and ltp >= vwap) or (chg < 0 and ltp <= vwap)
                stage1 += 14.0 if vwap_side_ok else 4.0
            elif abs(chg) > 2.0:
                vwap_side_ok = (chg > 0 and ltp >= vwap) or (chg < 0 and ltp <= vwap)
                stage1 += (10.0 if vwap_side_ok else 2.0) - min(18.0, (abs(chg) - 2.0) * 10.0)
            elif abs(chg) < 0.15 and vwap_dist <= 0.005 and turnover >= 5.0:
                stage1 += 18.0

            if sym in varuma_set:
                stage1 += 18.0
            scored.append((stage1, sym, row))

        scored.sort(key=lambda x: x[0], reverse=True)
        chosen: List[Dict[str, Any]] = []
        seen: set = set()
        for _, sym, row in scored:
            if len(chosen) >= max_finalists:
                break
            chosen.append(row)
            seen.add(sym)

        # Guarantee Varuma leaders appear if liquidity row wasn't in scored (e.g. pre-move flat)
        for vsym in varuma_symbols[:4]:
            if len(chosen) >= max_finalists:
                break
            u = vsym.upper()
            if u not in seen and u not in telemetry_set:
                chosen.append(by_sym.get(u, {"symbol": u, "chg_pct": 0.0}))
                seen.add(u)
        return chosen

    @staticmethod
    def _extract_fresh_macro_briefing(
        briefing: Optional[Dict[str, Any]],
        *,
        max_age_s: float = 180.0,
    ) -> Optional[Dict[str, float]]:
        """Extracts fresh Generals and A/D breadth floats from briefing cache; None if missing or stale."""
        if not isinstance(briefing, dict) or not briefing:
            return None
        if max_age_s > 0.0:
            try:
                gen_ts = float(briefing.get("generated_ts") or 0.0)
            except (TypeError, ValueError):
                gen_ts = 0.0
            if gen_ts <= 0.0 or not (0.0 <= (time.time() - gen_ts) <= max_age_s):
                return None

        b_gen = briefing.get("six_generals") if isinstance(briefing.get("six_generals"), dict) else {}
        b_mb = briefing.get("market_breadth") if isinstance(briefing.get("market_breadth"), dict) else {}
        b_dm = briefing.get("telemetry_macro") if isinstance(briefing.get("telemetry_macro"), dict) else {}
        if b_gen.get("weighted_avg_chg_pct") is None or b_mb.get("ad_ratio") is None:
            return None
        try:
            gen_avg = float(b_gen["weighted_avg_chg_pct"])
            ad_ratio = float(b_mb["ad_ratio"])
        except (TypeError, ValueError):
            return None
        return {
            "gen_avg": gen_avg,
            "ad_ratio": ad_ratio,
            "fut_depth_imb": float(b_dm.get("dhan_fut_depth_imb") or 0.0),
            "nifty_fut_ofi_z": float(b_dm.get("nifty_fut_ofi_z") or 0.0),
        }

    @staticmethod
    def _assess_regime_d_rangebound(
        briefing: Optional[Dict[str, Any]],
        setup: Optional[Dict[str, Any]] = None,
        *,
        realized_today: float = 0.0,
        max_age_s: float = 180.0,
    ) -> Optional[Dict[str, Any]]:
        """Detects Regime D (flat Generals + neutral A/D + pinning GEX / post-loss / rotating ER chop) via regime_router."""
        macro = TraderCockpit._extract_fresh_macro_briefing(briefing, max_age_s=max_age_s)
        if not macro:
            return None
        gen_avg = macro["gen_avg"]
        ad_ratio = macro["ad_ratio"]

        if not (abs(gen_avg) <= 0.25 and 0.80 <= ad_ratio <= 1.20):
            return None

        ref_setup = setup if isinstance(setup, dict) else {}
        gex_box = ref_setup.get("gex_nuvama") if isinstance(ref_setup.get("gex_nuvama"), dict) else {}
        tech_box = ref_setup.get("technicals") if isinstance(ref_setup.get("technicals"), dict) else {}
        gex_regime = str(gex_box.get("gex_regime") or "").upper()
        ivr_raw = gex_box.get("ivr_percentile")
        try:
            ivr_val = float(ivr_raw) if ivr_raw is not None else None
        except (TypeError, ValueError):
            ivr_val = None
        try:
            er_val = float(tech_box["efficiency_ratio"]) if tech_box.get("efficiency_ratio") is not None else None
        except (TypeError, ValueError):
            er_val = None

        triggers: List[str] = []
        if gex_regime == "LONG_GAMMA_PINNING":
            triggers.append("long_gamma_pinning")
        if float(realized_today) < 0.0:
            triggers.append(f"post_loss_chop(realized=₹{float(realized_today):.2f})")
        if 0.85 <= ad_ratio <= 1.15 and er_val is not None and er_val < 0.25:
            triggers.append(f"rotating_er({er_val:.3f}<0.25)")
        if not triggers:
            return None

        routed = route_regime("D_RANGEBOUND_PIN", ivr_percentile=ivr_val)
        return {
            **routed,
            "gen_weighted_avg_chg_pct": round(gen_avg, 2),
            "ad_ratio": round(ad_ratio, 2),
            "gex_regime": gex_regime or None,
            "efficiency_ratio": er_val,
            "triggers": triggers,
            "detail": (
                f"Generals={gen_avg:+.2f}% in [-0.25,+0.25], AD={ad_ratio:.2f} in [0.80,1.20], "
                f"triggers={','.join(triggers)}"
            ),
        }

    @staticmethod
    def _assess_counter_trend_stock(
        symbol: str,
        direction: str,
        briefing: Optional[Dict[str, Any]],
        *,
        mc_eval: Optional[Dict[str, Any]] = None,
        screener_match: Optional[Dict[str, Any]] = None,
        max_age_s: float = 180.0,
    ) -> Optional[Dict[str, Any]]:
        """Blocks weak/elevated-risk single-stock entries fighting broad market breadth & Generals."""
        sym = str(symbol or "").upper().strip()
        d_upper = str(direction or "").upper().strip()
        if sym in INDEX_UNDERLYINGS or d_upper not in ("CE", "PE"):
            return None

        macro = TraderCockpit._extract_fresh_macro_briefing(briefing, max_age_s=max_age_s)
        if not macro:
            return None

        gen_avg = macro["gen_avg"]
        ad_ratio = macro["ad_ratio"]
        fut_imb = macro["fut_depth_imb"]
        ofi_z = macro["nifty_fut_ofi_z"]

        # Symmetric headwind thresholds: negative means macro flow opposes option direction.
        is_ce = d_upper == "CE"
        signed_gen = gen_avg if is_ce else -gen_avg
        signed_imb = fut_imb if is_ce else -fut_imb
        signed_ofi = ofi_z if is_ce else -ofi_z
        opposing_breadth = (ad_ratio <= 0.65) if is_ce else (ad_ratio >= 1.50)
        steep_opposing_breadth = (ad_ratio <= 0.55) if is_ce else (ad_ratio >= 1.80)
        order_flow_against = (signed_imb <= -0.10) or (signed_ofi <= -0.35)
        macro_headwind = opposing_breadth and (
            signed_gen <= -0.20 or ((ad_ratio <= 0.60 if is_ce else ad_ratio >= 1.65) and order_flow_against)
        )
        if not macro_headwind:
            return None

        triggers: List[str] = []
        if isinstance(mc_eval, dict) and mc_eval.get("expected_value_inr") is not None:
            mc_ev = float(mc_eval["expected_value_inr"])
            if mc_ev <= 0.0:
                triggers.append(f"non_positive_mc_ev(₹{mc_ev:.2f}<=0)")
        if isinstance(screener_match, dict) and not screener_match.get("is_stale"):
            sc_bucket = str(screener_match.get("risk_bucket") or "").upper()
            if sc_bucket in ("BLOCKED", "HIGH_RISK", "ELEVATED_RISK"):
                triggers.append(f"screener_{sc_bucket.lower()}(score={screener_match.get('bot_score')})")
        if steep_opposing_breadth and signed_gen <= -0.30 and order_flow_against:
            triggers.append("extreme_3way_macro_headwind")
        if not triggers:
            return None

        return {
            "stand_aside": True,
            "reason_code": "COUNTER_TREND_STOCK_VETO",
            "symbol": sym,
            "direction": d_upper,
            "ad_ratio": round(ad_ratio, 2),
            "gen_weighted_avg_chg_pct": round(gen_avg, 2),
            "fut_depth_imb": round(fut_imb, 3),
            "nifty_fut_ofi_z": round(ofi_z, 2),
            "triggers": triggers,
            "detail": (
                f"{sym} {d_upper} counter-trend vs AD={ad_ratio:.2f}, Generals={gen_avg:+.2f}%, "
                f"FutImb={fut_imb:+.2f}, OFI_Z={ofi_z:+.2f} [{','.join(triggers)}]"
            ),
        }

    @staticmethod
    def _assess_breadth_exhaustion(
        symbol: str,
        direction: str,
        briefing: Optional[Dict[str, Any]],
        *,
        setup: Optional[Dict[str, Any]] = None,
        max_age_s: float = 180.0,
    ) -> Optional[Dict[str, Any]]:
        """Blocks climax chasing when >77% of F&O breadth has already dumped/squeezed without a value pullback."""
        sym = str(symbol or "").upper().strip()
        d_upper = str(direction or "").upper().strip()
        if d_upper not in ("CE", "PE"):
            return None

        macro = TraderCockpit._extract_fresh_macro_briefing(briefing, max_age_s=max_age_s)
        if not macro:
            return None

        b_mb = briefing.get("market_breadth") if isinstance(briefing, dict) and isinstance(briefing.get("market_breadth"), dict) else {}
        adv = int(b_mb.get("advances") or 0)
        dec = int(b_mb.get("declines") or 0)
        ad_ratio = float(macro["ad_ratio"])
        has_counts = (adv + dec) > 0
        pe_climax = d_upper == "PE" and ad_ratio <= 0.30 and (ad_ratio > 0.0 or has_counts)
        ce_climax = d_upper == "CE" and ad_ratio >= 3.30
        if not (pe_climax or ce_climax):
            return None

        setup_box = setup if isinstance(setup, dict) else {}
        setup_type = str(setup_box.get("setup_type") or "").upper()
        place_box = setup_box.get("entry_placement") if isinstance(setup_box.get("entry_placement"), dict) else {}
        place_verdict = str(place_box.get("verdict") or "").upper()

        is_pullback_or_coil = setup_type in ("COILED_READY", "EMA_PULLBACK", "TRAP_REVERSAL")
        is_value_retest = place_verdict == "AT_EXTREME"
        if (is_pullback_or_coil or is_value_retest) and place_verdict != "LATE":
            return None

        return {
            "stand_aside": True,
            "reason_code": "BREADTH_EXHAUSTION_VETO",
            "symbol": sym,
            "direction": d_upper,
            "ad_ratio": round(ad_ratio, 2),
            "advances": adv,
            "declines": dec,
            "setup_type": setup_type or None,
            "placement_verdict": place_verdict or None,
            "detail": (
                f"{sym} {d_upper} chasing climax breadth AD={ad_ratio:.2f} ({adv}/{dec}) "
                f"[setup={setup_type or 'NONE'}, place={place_verdict or 'UNKNOWN'}]"
            ),
        }

    def build_briefing(
        self,
        top_n: int = 8,
        force_refresh: bool = False,
        max_cache_age_s: float = 25.0,
        include_indices: bool = True,
        allow_live_auction: bool = False,
    ) -> Dict[str, Any]:
        """
        Builds a compact, pre-move ready market & setup briefing:
        1. Returns fresh cached briefing (<=25s, aligned with Guardian 20s rebuild) unless `force_refresh=True`.
        2. Stage 1: single ~80ms batched LiveKiteFeed breadth scan across F&O universe + Telemetry + NSE sectors.
        3. Stage 2: deep module scoring (Coiled EMA + Sensibull + GEX + Telemetry friction) ONLY on top finalists.
        4. NSE is never polled here unless `allow_live_auction=True`: this rebuild is a
           background heartbeat, and the official auction book has no intraday substitute.
        """
        briefing_cache_p = self._briefing_cache_path()
        if not force_refresh:
            cached = _read_json_safe(briefing_cache_p) if briefing_cache_p is not None else None
            if cached:
                age = time.time() - float(cached.get("generated_ts") or 0.0)
                if 0.0 <= age <= max_cache_age_s:
                    cached["cache_hit"] = True
                    cached["cache_age_s"] = round(age, 2)
                    return cached

        clock = evaluate_session_clock(self.policy, now_ist=self._current_ist())
        pulse = self.telemetry_engine.read_pulse()
        screener_intel = screener_bridge.load_latest_screener_intel()
        nse_sectors = self._get_cached_nse_sector_movers(ttl_seconds=60.0, force=False)

        varuma_symbols: List[str] = []
        try:
            v_res = self.varuma.scan(top_n=8, allow_live_call_auction=allow_live_auction)
            cand_list = getattr(v_res, "top_candidates", getattr(v_res, "candidates", []))
            # Only DIRECTIONAL hoppers (|conviction| >= 0.25) earn the Stage-1 bonus;
            # neutral score-0.0 rows from stale/legacy folders must not distort ranking.
            varuma_symbols = [
                c.symbol
                for c in cand_list[:8]
                if abs(float(getattr(c, "conviction_score", 0.0) or 0.0)) >= 0.25
            ][:8]
        except Exception:
            varuma_symbols = []

        universe = self.feed.get_full_fno_universe(include_indices=False)
        breadth = self.feed.fetch_live_market_breadth(universe) if universe else {"status": "NO_UNIVERSE", "stock_moves": []}

        # 8 Generals Composite (commands 48.95% of NIFTY 50 weight, Nov 30 2026 factsheet)
        moves = list(breadth.get("stock_moves") or [])
        by_sym = {str(m["symbol"]).upper(): m for m in moves}

        generals_weights = {
            "HDFCBANK": 11.09,
            "ICICIBANK": 9.99,
            "RELIANCE": 7.65,
            "BHARTIARTL": 5.40,
            "LT": 4.07,
            "SBIN": 3.98,
            "INFY": 3.46,
            "AXISBANK": 3.31,
        }
        gen_tot_wt = 0.0
        gen_w_chg = 0.0
        gen_above_vwap = 0
        gen_details = []
        for g_sym, wt in generals_weights.items():
            g_row = by_sym.get(g_sym)
            if g_row:
                g_chg = float(g_row.get("chg_pct", 0.0) or 0.0)
                g_above = bool(g_row.get("above_vwap", False))
                gen_tot_wt += wt
                gen_w_chg += wt * g_chg
                if g_above:
                    gen_above_vwap += 1
                gen_details.append({
                    "symbol": g_sym,
                    "weight_pct": wt,
                    "chg_pct": g_chg,
                    "above_vwap": g_above,
                    "ltp": g_row.get("ltp"),
                    "turnover_cr": g_row.get("turnover_cr"),
                })
        gen_weighted_avg = round(gen_w_chg / max(1.0, gen_tot_wt), 2) if gen_tot_wt > 0 else 0.0
        if gen_weighted_avg >= 0.35 and gen_above_vwap >= 5:
            gen_regime = "STRONG_INSTITUTIONAL_BULLISH"
        elif gen_weighted_avg <= -0.35 and gen_above_vwap <= 3:
            gen_regime = "STRONG_INSTITUTIONAL_BEARISH"
        elif gen_weighted_avg > 0:
            gen_regime = "MILD_BULLISH_BIAS"
        elif gen_weighted_avg < 0:
            gen_regime = "MILD_BEARISH_BIAS"
        else:
            gen_regime = "NEUTRAL_CHOP"

        # Sector Heatmap (+ dynamic 5m/15m inflow/outflow acceleration)
        sector_defs = {
            "BANKING": ["HDFCBANK", "ICICIBANK", "SBIN", "KOTAKBANK", "AXISBANK"],
            "IT": ["INFY", "TCS", "HCLTECH", "TECHM", "WIPRO"],
            "AUTO": ["TATAMOTORS", "MARUTI", "M&M", "BAJAJ-AUTO"],
            "METALS": ["TATASTEEL", "JSWSTEEL", "HINDALCO"],
            "ENERGY": ["RELIANCE", "ONGC", "BPCL", "NTPC"],
            "PHARMA": ["SUNPHARMA", "CIPLA", "DRREDDY", "DIVISLAB"],
            "FINANCE": ["BAJFINANCE", "JIOFIN", "PFC", "RECLTD", "IRFC"],
            "PSU_BANKS": ["SBIN", "BANKBARODA", "PNB", "CANBK"],
        }
        sector_index_map = {
            "BANKING": "NIFTY BANK",
            "IT": "NIFTY IT",
            "AUTO": "NIFTY AUTO",
            "METALS": "NIFTY METAL",
            "ENERGY": "NIFTY ENERGY",
            "PHARMA": "NIFTY PHARMA",
            "FINANCE": "NIFTY FIN SERVICE",
            "PSU_BANKS": "NIFTY PSU BANK",
        }
        indices_snap = breadth.get("indices") or {}
        sector_summary: Dict[str, Dict[str, Any]] = {}
        sector_avgs: Dict[str, float] = {}
        for sec_name, sec_syms in sector_defs.items():
            sec_moves = [by_sym[s]["chg_pct"] for s in sec_syms if s in by_sym and "chg_pct" in by_sym[s]]
            sec_turnover = sum(float(by_sym[s].get("turnover_cr", 0.0) or 0.0) for s in sec_syms if s in by_sym)
            idx_row = indices_snap.get(sector_index_map.get(sec_name, "")) or {}
            has_idx = float(idx_row.get("ltp") or 0.0) > 0.0
            if has_idx:
                avg_move = round(float(idx_row.get("chg_pct") or 0.0), 2)
                src_tag = "KITE_INDEX"
            elif sec_moves:
                avg_move = round(sum(sec_moves) / len(sec_moves), 2)
                src_tag = "STOCK_BASKET"
            else:
                continue
            sector_avgs[sec_name] = avg_move
            sector_summary[sec_name] = {
                "avg_chg_pct": avg_move,
                "turnover_cr": round(sec_turnover, 2),
                "bias": "BULLISH" if avg_move >= 0.25 else ("BEARISH" if avg_move <= -0.25 else "NEUTRAL"),
                "source": src_tag,
            }

        nifty_spot_cur = float(
            pulse.nifty_ltp or ((breadth.get("indices") or {}).get("NIFTY 50") or {}).get("ltp") or 0.0
        )
        fut_depth_imb: Optional[float] = None
        dhan_fut_cks_ofi: Optional[float] = None
        dhan_fut_spoof_bid: Optional[float] = None
        dhan_fut_spoof_ask: Optional[float] = None
        dhan_depth_source: Optional[str] = None
        dhan_ofi_status = "OFI_OFFLINE"
        if (
            self.dhan_feed is not None
            and clock.get("phase") not in ("POST_MARKET_CLOSED", "WEEKEND_CLOSED")
        ):
            stream_entry = load_fresh_depth_stream_entry("NIFTY", max_age_s=12.0)
            if stream_entry is not None and stream_entry.get("dhan_fut_depth_imb") is not None:
                fut_depth_imb = float(stream_entry["dhan_fut_depth_imb"])
                dhan_fut_cks_ofi = stream_entry.get("cks_ofi_norm")
                dhan_fut_spoof_bid = stream_entry.get("pulled_bid_ratio")
                dhan_fut_spoof_ask = stream_entry.get("pulled_ask_ratio")
                dhan_depth_source = "stream_20"
                dhan_ofi_status = "OK"
            elif (
                hasattr(self.dhan_feed, "fetch_depth_20_snapshot")
                and hasattr(self.dhan_feed, "resolve_index_future_id")
            ):
                try:
                    fut_info = self.dhan_feed.resolve_index_future_id("NIFTY")
                    if fut_info:
                        d20 = self.dhan_feed.fetch_depth_20_snapshot("NIFTY", timeout_s=1.5, cache_ttl_s=4.0)
                        fut_depth_imb = _compute_depth_imbalance(d20)
                        if fut_depth_imb is not None:
                            dhan_depth_source = "ws_snapshot"
                            dhan_ofi_status = "OK"
                except Exception:
                    fut_depth_imb = None
                    dhan_ofi_status = "OFI_OFFLINE"

        flow_acc = _update_flow_history_and_deltas(
            now_ts=time.time(),
            date_ist=str(clock.get("date_ist") or datetime.now(IST).date().isoformat()),
            gen_weighted_avg=gen_weighted_avg,
            ad_ratio=float(breadth.get("ad_ratio") or 1.0),
            sector_avgs=sector_avgs,
            nifty_ltp=nifty_spot_cur,
            fut_imb=fut_depth_imb,
        )
        sec5_map = flow_acc.get("sector_delta_5m") or {}
        sec15_map = flow_acc.get("sector_delta_15m") or {}
        for sec_name, sec_d in sector_summary.items():
            d5 = sec5_map.get(sec_name)
            d15 = sec15_map.get(sec_name)
            d_ref = d15 if d15 is not None else d5
            sec_d["delta_5m_pct"] = d5
            sec_d["delta_15m_pct"] = d15
            if d_ref is not None and d_ref >= 0.08:
                sec_d["money_flowing_now"] = "INFLOW"
            elif d_ref is not None and d_ref <= -0.08:
                sec_d["money_flowing_now"] = "OUTFLOW"
            else:
                sec_d["money_flowing_now"] = "FLAT"

        flowing_ranked = sorted(
            [
                {"sector": k, "delta_15m_pct": v.get("delta_15m_pct"), "delta_5m_pct": v.get("delta_5m_pct"), "avg_chg_pct": v["avg_chg_pct"], "turnover_cr": v["turnover_cr"]}
                for k, v in sector_summary.items()
                if (v.get("delta_15m_pct") is not None or v.get("delta_5m_pct") is not None)
            ],
            key=lambda x: float(x["delta_15m_pct"] if x["delta_15m_pct"] is not None else (x["delta_5m_pct"] or 0.0)),
            reverse=True,
        )
        flowing_in_now = [x for x in flowing_ranked if float((x["delta_15m_pct"] if x["delta_15m_pct"] is not None else x["delta_5m_pct"]) or 0.0) > 0.03][:3]
        flowing_out_now = [x for x in reversed(flowing_ranked) if float((x["delta_15m_pct"] if x["delta_15m_pct"] is not None else x["delta_5m_pct"]) or 0.0) < -0.03][:3]

        finalists = self._select_stage1_finalists(
            breadth=breadth,
            varuma_symbols=varuma_symbols,
            telemetry_open=pulse.open_symbols,
            max_finalists=max(4, min(10, int(top_n))),
        )

        # Always keep NIFTY / BANKNIFTY visible if requested
        symbols_to_inspect: List[Tuple[str, Optional[Dict[str, Any]]]] = [
            (str(f["symbol"]).upper(), f) for f in finalists
        ]
        if include_indices:
            seen_syms = {s for s, _ in symbols_to_inspect}
            for idx_sym in ("NIFTY", "BANKNIFTY"):
                if idx_sym not in seen_syms and idx_sym not in set(pulse.open_symbols):
                    symbols_to_inspect.append((idx_sym, None))

        macro_flow_ctx = {
            "gen_weighted_avg": gen_weighted_avg,
            "gen_delta_15m": flow_acc.get("gen_delta_15m") or flow_acc.get("gen_delta_5m") or 0.0,
            "ad_ratio": float(breadth.get("ad_ratio") or 1.0),
            "fut_depth_imb": fut_depth_imb if fut_depth_imb is not None else 0.0,
            "ofi_status": dhan_ofi_status,
        }
        prefetched_snaps: Dict[str, Optional[LiveMarketSnapshot]] = {}
        if len(symbols_to_inspect) > 1 and hasattr(self.feed, "fetch_spot_and_option_chain"):
            brief_ref_date = (self._current_ist() or datetime.now(IST)).date()

            def _fetch_snap(s: str) -> Optional[LiveMarketSnapshot]:
                try:
                    return self._fetch_actionable_snapshot(s, num_strikes=6, ref_date=brief_ref_date)
                except Exception:
                    return None

            with ThreadPoolExecutor(max_workers=min(4, len(symbols_to_inspect))) as pool:
                futs = [(sym, pool.submit(_fetch_snap, sym)) for sym, _ in symbols_to_inspect]
                for sym, fut in futs:
                    try:
                        prefetched_snaps[sym] = fut.result(timeout=12.0)
                    except Exception:
                        prefetched_snaps[sym] = None

        setups: List[Dict[str, Any]] = []
        snap_map: Dict[str, LiveMarketSnapshot] = {}
        for sym, b_row in symbols_to_inspect:
            res = self.analyze_symbol_setup(
                sym,
                snapshot=prefetched_snaps.get(sym),
                breadth_row=b_row,
                screener_intel=screener_intel,
                _snapshot_out=snap_map,
                macro_flow_ctx=macro_flow_ctx,
                skip_non_actionable_mc=True,
            )
            if res:
                setups.append(res)
        self._last_briefing_snapshots = snap_map

        setups.sort(key=lambda x: float(x.get("score") or 0.0), reverse=True)
        coiled_ready = [s for s in setups if s["setup_type"] == "COILED_READY"]
        flow_breakouts = [s for s in setups if s["setup_type"] == "FLOW_BREAKOUT"]
        trap_reversals = [s for s in setups if s["setup_type"] == "TRAP_REVERSAL"]
        ema_pullbacks = [s for s in setups if s["setup_type"] == "EMA_PULLBACK"]

        portfolio = self.get_portfolio_status()
        alerts = check_alerts(mark_read=False, limit=5)
        raw_pulse = self.bridge.get_market_pulse() or {}
        macro_tide = raw_pulse.get("macro_tide") if isinstance(raw_pulse.get("macro_tide"), dict) else {}
        nifty_tide = macro_tide.get("NIFTY") if isinstance(macro_tide.get("NIFTY"), dict) else {}
        recent_bursts = list(raw_pulse.get("recent_scanner_bursts") or [])[:4]
        recent_zmq = (
            list(self.bridge.get_recent_alerts()[:4])
            if hasattr(self.bridge, "get_recent_alerts")
            else []
        )
        eff_ofi_z = nifty_tide.get("fut_ofi_z") if (pulse.is_fresh and nifty_tide.get("fut_ofi_z") is not None) else flow_acc.get("dhan_fut_ofi_z")
        dhan_movers = (
            self._fetch_dhan_pro_movers(limit=5)
            if clock.get("phase") not in ("POST_MARKET_CLOSED", "WEEKEND_CLOSED", "HOLIDAY_CLOSED")
            else {}
        )
        top_turnover = list(breadth.get("top_turnover") or [])[:5]
        if not top_turnover and moves:
            top_turnover = sorted(moves, key=lambda x: float(x.get("turnover_cr") or 0.0), reverse=True)[:5]

        gen_block = {
            "regime": gen_regime,
            "weighted_avg_chg_pct": gen_weighted_avg,
            "delta_5m_pct": flow_acc.get("gen_delta_5m"),
            "delta_15m_pct": flow_acc.get("gen_delta_15m"),
            "turning": flow_acc.get("gen_turning"),
            "above_vwap_count": f"{gen_above_vwap}/{len(gen_details)}",
            "generals": gen_details,
        }
        breadth_block = {
            "status": breadth.get("status"),
            "advances": breadth.get("advances", 0),
            "declines": breadth.get("declines", 0),
            "ad_ratio": breadth.get("ad_ratio", 1.0),
            "ad_delta_5m": flow_acc.get("ad_delta_5m"),
            "ad_delta_15m": flow_acc.get("ad_delta_15m"),
            "scanned_count": len(breadth.get("stock_moves") or []),
        }
        idx_ref_setup = next((s for s in setups if s.get("symbol") == "NIFTY"), setups[0] if setups else {})
        regime_route = self._assess_regime_d_rangebound(
            {"six_generals": gen_block, "market_breadth": breadth_block},
            idx_ref_setup,
            realized_today=float(portfolio.get("today_realized_pnl_inr", 0.0) or 0.0),
            max_age_s=0.0,
        )

        briefing = {
            "status": "OK",
            "cache_hit": False,
            "generated_ts": time.time(),
            "generated_at_ist": datetime.now(IST).isoformat(),
            "session": clock,
            "telemetry_macro": {
                "nifty_ltp": nifty_spot_cur,
                "banknifty_ltp": pulse.banknifty_ltp or ((breadth.get("indices") or {}).get("NIFTY BANK") or {}).get("ltp", 0.0),
                "india_vix": pulse.india_vix or ((breadth.get("indices") or {}).get("INDIA VIX") or {}).get("ltp", 0.0),
                "macro_regime": pulse.macro_regime,
                "macro_confidence": pulse.macro_confidence,
                "is_vix_viable": pulse.is_vix_viable,
                "pulse_fresh": pulse.is_fresh,
                "open_symbols": pulse.open_symbols,
                "nifty_fut_ofi_z": eff_ofi_z,
                "dhan_fut_depth_imb": fut_depth_imb,
                "dhan_fut_ofi_z": flow_acc.get("dhan_fut_ofi_z"),
                "dhan_fut_cks_ofi": dhan_fut_cks_ofi,
                "dhan_fut_spoof_bid": dhan_fut_spoof_bid,
                "dhan_fut_spoof_ask": dhan_fut_spoof_ask,
                "dhan_depth_source": dhan_depth_source,
                "dhan_ofi_status": dhan_ofi_status,
                "nifty_aggressor_imb_z": nifty_tide.get("aggressor_imb_z"),
                "nifty_basis": nifty_tide.get("basis"),
                "nifty_vwap_bps": nifty_tide.get("vwap_bps"),
                "nifty_velocity_persistence": nifty_tide.get("velocity_persistence"),
                "z_vecm_bnf": nifty_tide.get("z_vecm_bnf"),
                "recent_scanner_bursts": recent_bursts,
                "recent_zmq_alerts": recent_zmq,
            },
            "market_breadth": breadth_block,
            "six_generals": gen_block,
            "regime_route": regime_route,
            "money_flowing_now": {
                "flowing_in": flowing_in_now,
                "flowing_out": flowing_out_now,
                "history_samples": flow_acc.get("history_samples", 0),
            },
            "sector_heatmap": sector_summary,
            "dhan_movers": dhan_movers,
            "top_turnover": top_turnover,
            "nse_sector_snapshot": nse_sectors.get("index_movers"),
            "nse_live_indices": nse_sectors.get("live_indices"),
            "coiled_ready": coiled_ready,
            "flow_breakouts": flow_breakouts,
            "trap_reversals": trap_reversals,
            "ema_pullbacks": ema_pullbacks,
            "all_finalists": setups,
            "portfolio_summary": {
                "open_count": len(portfolio.get("open_trades") or []),
                "today_realized_pnl": portfolio.get("today_realized_pnl_inr", 0.0),
                "unrealized_pnl": portfolio.get("total_unrealized_pnl_inr", 0.0),
                "active_triggers": portfolio.get("active_armed_triggers", 0),
                "unread_alerts": alerts.get("unread_count", 0),
            },
        }
        briefing["formatted_text"] = self._format_briefing(briefing)
        if briefing_cache_p is not None:
            _atomic_write_json(briefing_cache_p, briefing)
        return briefing

    # ------------------------------------------------------------------
    # 5. Deep Single-Symbol Inspection
    # ------------------------------------------------------------------
    def _fetch_nse_deep_context(self, sym: str) -> Dict[str, Any]:
        """Fetches all 5 NSE stock context calls concurrently (bounded timeout, fail-safe)."""
        calls = (
            ("quote", self.nse_mcp.get_stock_quote, {"symbol": sym}),
            ("relative_vs_nifty", self.nse_mcp.get_stock_vs_index, {"symbol": sym}),
            ("volume_profile", self.nse_mcp.get_volume_analysis, {"symbol": sym, "days": 20}),
            ("corporate_actions", self.nse_mcp.get_corporate_actions, {"symbol": sym}),
            ("range_52w", self.nse_mcp.get_52w_range, {"symbol": sym}),
        )
        out: Dict[str, Any] = {}
        with ThreadPoolExecutor(max_workers=len(calls)) as pool:
            futs = {key: pool.submit(fn, **kwargs) for key, fn, kwargs in calls}
            for key, fut in futs.items():
                try:
                    out[key] = fut.result(timeout=6.0)
                except Exception:
                    out[key] = None
        return out

    def inspect_symbol(
        self,
        symbol: str,
        query_screener_live: bool = False,
        query_nse_mcp: bool = True,
        include_dhan_depth: bool = True,
    ) -> Dict[str, Any]:
        sym = str(symbol or "").upper().strip()
        if not sym:
            return {"status": "ERROR", "error": "INVALID_SYMBOL"}

        dhan_ready = bool(self.dhan_feed is not None and self.dhan_feed.is_configured())
        need_nse = bool(query_nse_mcp and sym not in INDEX_UNDERLYINGS)
        need_depth = bool(dhan_ready and include_dhan_depth)
        stream_d20: Optional[Dict[str, Any]] = None
        if need_depth and sym in ("NIFTY", "BANKNIFTY", "FINNIFTY"):
            stream_entry = load_fresh_depth_stream_entry(sym, max_age_s=12.0)
            if isinstance(stream_entry, dict) and isinstance(stream_entry.get("depth_20"), dict):
                stream_d20 = dict(stream_entry["depth_20"])
                if stream_entry.get("cks_ofi_norm") is not None:
                    stream_d20["cks_ofi_norm"] = stream_entry.get("cks_ofi_norm")
                if stream_entry.get("pulled_bid_ratio") is not None:
                    stream_d20["pulled_bid_ratio"] = stream_entry.get("pulled_bid_ratio")
                if stream_entry.get("pulled_ask_ratio") is not None:
                    stream_d20["pulled_ask_ratio"] = stream_entry.get("pulled_ask_ratio")

        # Overlap independent network I/O (parallel NSE stock queries + Dhan 20-depth WS)
        # with primary Kite bar/chain fetch + CUDA MC setup evaluation.
        need_ws_depth = bool(need_depth and stream_d20 is None and self.dhan_feed is not None)
        side_pool = ThreadPoolExecutor(max_workers=2) if (need_nse or need_ws_depth) else None
        nse_fut = side_pool.submit(self._fetch_nse_deep_context, sym) if (side_pool and need_nse) else None
        depth_fut = (
            side_pool.submit(self.dhan_feed.fetch_depth_20_snapshot, sym, timeout_s=2.0)
            if (side_pool and need_ws_depth and self.dhan_feed is not None)
            else None
        )

        try:
            hist_bars: Optional[List[Dict[str, Any]]] = None
            if hasattr(self.feed, "fetch_historical_5m_bars"):
                try:
                    hist_bars = self.feed.fetch_historical_5m_bars(sym, days=15, use_cache=True)
                except Exception:
                    hist_bars = None

            is_live_authenticated_feed = (
                type(self.feed) is LiveKiteFeed and getattr(self.feed, "kite", None) is not None
            )
            sc_intel = screener_bridge.load_latest_screener_intel(symbol=sym)
            if sym not in INDEX_UNDERLYINGS:
                sc_sm = sc_intel.get("symbol_match") if isinstance(sc_intel, dict) else None
                needs_direct_refresh = bool(
                    query_screener_live
                    or (
                        is_live_authenticated_feed
                        and (
                            not isinstance(sc_sm, dict)
                            or sc_sm.get("is_stale")
                            or (
                                sc_sm.get("data_origin") != "DIRECT_PYTHON_SCREENER"
                                and (sc_sm.get("metrics") or {}).get("pledged_pct") is None
                            )
                        )
                    )
                )
                if needs_direct_refresh:
                    try:
                        sc_intel = screener_bridge.query_company(
                            sym,
                            force_refresh=bool(query_screener_live),
                        )
                    except Exception:
                        pass

            dhan_meta: Optional[Dict[str, Any]] = None
            depth_20: Optional[Dict[str, Any]] = stream_d20
            data_source = "kite"
            inspect_briefing_p = self._briefing_cache_path()
            cached_b = (_read_json_safe(inspect_briefing_p) if inspect_briefing_p is not None else None) or {}
            b_gen = cached_b.get("six_generals") or {}
            b_mb = cached_b.get("market_breadth") or {}
            b_dm = cached_b.get("telemetry_macro") or {}
            macro_flow_ctx = {
                "gen_weighted_avg": float(b_gen.get("weighted_avg_chg_pct") or 0.0),
                "gen_delta_15m": float(b_gen.get("delta_15m_pct") or b_gen.get("delta_5m_pct") or 0.0),
                "ad_ratio": float(b_mb.get("ad_ratio") or 1.0),
                "fut_depth_imb": float(b_dm.get("dhan_fut_depth_imb") or 0.0),
                "ofi_status": b_dm.get("dhan_ofi_status") or ("OK" if b_dm.get("dhan_fut_depth_imb") is not None else "OFI_OFFLINE"),
            }
            today_d = (self._current_ist() or datetime.now(IST)).date()
            if dhan_ready and self.dhan_feed is not None:
                snap = self._fetch_actionable_snapshot(sym, num_strikes=6, ref_date=today_d)
                if snap is not None:
                    try:
                        dhan_meta = self.dhan_feed.enrich_snapshot(snap)
                    except Exception:
                        dhan_meta = None
                else:
                    try:
                        d_exp = self._resolve_actionable_stock_expiry(sym, today_d)
                        if (
                            not d_exp
                            and sym not in INDEX_UNDERLYINGS
                            and hasattr(self.dhan_feed, "fetch_expiry_list")
                        ):
                            exps = [str(e) for e in (self.dhan_feed.fetch_expiry_list(sym) or []) if e]
                            if exps and is_delivery_restricted_stock(sym, exps[0], today=today_d)[0]:
                                d_exp = next(
                                    (e for e in exps[1:] if not is_delivery_restricted_stock(sym, e, today=today_d)[0]),
                                    None,
                                )
                        snap = (
                            self.dhan_feed.fetch_spot_and_option_chain_readonly(sym, num_strikes=6, target_expiry=d_exp)
                            if d_exp and self._callable_accepts_kwarg(
                                self.dhan_feed.fetch_spot_and_option_chain_readonly, "target_expiry"
                            )
                            else self.dhan_feed.fetch_spot_and_option_chain_readonly(sym, num_strikes=6)
                        )
                        if snap is not None:
                            data_source = "dhan_readonly"
                            if not hist_bars:
                                hist_bars = self.dhan_feed.fetch_intraday_5m_bars(sym, days=5)
                    except Exception:
                        snap = None
                setup = self.analyze_symbol_setup(
                    sym, snapshot=snap, hist_bars=hist_bars, screener_intel=sc_intel, macro_flow_ctx=macro_flow_ctx
                )
            else:
                setup = self.analyze_symbol_setup(
                    sym, hist_bars=hist_bars, screener_intel=sc_intel, macro_flow_ctx=macro_flow_ctx
                )

            nse_deep: Dict[str, Any] = {}
            if nse_fut is not None:
                try:
                    nse_deep = nse_fut.result(timeout=8.0) or {}
                except Exception:
                    nse_deep = {}
            if setup and depth_fut is not None:
                try:
                    depth_20 = depth_fut.result(timeout=3.0)
                except Exception:
                    depth_20 = None
        finally:
            if side_pool is not None:
                side_pool.shutdown(wait=False)

        if not setup:
            offline_brief = {
                "status": "OFFLINE_NO_LIVE_FEED",
                "symbol": sym,
                "screener": sc_intel,
                "nse_mcp": nse_deep,
                "book_collision": sym in set(self.telemetry_engine.get_open_symbols()),
                "message": f"Kite live feed for {sym} is offline or market is closed. Displaying fundamental & historical NSE intelligence.",
            }
            offline_brief["formatted_text"] = self._format_symbol_inspection(offline_brief)
            return offline_brief

        setup["status"] = "OK"
        setup["data_source"] = data_source
        if dhan_meta is not None or depth_20 is not None:
            setup["dhan"] = {
                "data_source": data_source,
                "enrichment": dhan_meta,
                "depth_20": depth_20,
            }
        setup["nse_mcp"] = nse_deep
        setup["book_collision"] = sym in set(self.telemetry_engine.get_open_symbols())
        setup["formatted_text"] = self._format_symbol_inspection(setup)
        return setup

    # ------------------------------------------------------------------
    # 6. Discretionary Trade Execution (Master Authorizes -> Slave Executes)
    # ------------------------------------------------------------------
    def _resolve_live_fill_and_book(
        self,
        contract: str,
        short_contract: Optional[str],
        quotes: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Tuple[float, Optional[float], float, str]:
        """Returns (net_exec_px, short_exec_px, spread_pct, err_msg)."""
        syms = [contract] + ([short_contract] if short_contract else [])
        has_all = bool(quotes and all(s in quotes and quotes[s] for s in syms))
        if has_all and quotes is not None:
            q_map = quotes
        else:
            q_map = self.feed.fetch_contract_quotes(syms) or {}
        lq = q_map.get(contract)
        if not lq:
            return 0.0, None, 0.0, f"NO_LIVE_QUOTE_FOR_{contract}"

        l_ask = float(lq.get("ask") or 0.0)
        l_bid = float(lq.get("bid") or 0.0)
        l_ltp = float(lq.get("ltp") or lq.get("mark") or 0.0)
        long_exec = l_ask if l_ask > 0 else l_ltp
        if long_exec <= 0:
            return 0.0, None, 0.0, f"ZERO_PRICE_FOR_{contract}"

        mid = ((l_ask + l_bid) / 2.0) if (l_ask > 0 and l_bid > 0) else long_exec
        spread_pct = round(((l_ask - l_bid) / max(0.05, mid)) * 100.0, 2) if (l_ask > 0 and l_bid > 0) else 0.0

        if short_contract:
            sq = q_map.get(short_contract)
            if not sq:
                return 0.0, None, spread_pct, f"NO_LIVE_QUOTE_FOR_{short_contract}"
            s_bid = float(sq.get("bid") or 0.0)
            s_ltp = float(sq.get("ltp") or sq.get("mark") or 0.0)
            short_exec = s_bid if s_bid > 0 else s_ltp
            if short_exec <= 0:
                return 0.0, None, spread_pct, f"ZERO_SHORT_BID_FOR_{short_contract}"
            net_exec = round(max(0.05, long_exec - short_exec), 2)
            return round_nse_tick(net_exec), round_nse_tick(short_exec), spread_pct, ""

        return round_nse_tick(long_exec), None, spread_pct, ""

    def _check_price_source_skew(
        self,
        sym: str,
        live_spot: float,
        *,
        cross_check_spot: Optional[float] = None,
        cross_check_source: str = "cross_check",
    ) -> Optional[Dict[str, Any]]:
        """Checks Kite executable spot vs fresh secondary spot sources against `price_source_max_skew_pct`."""
        max_skew_pct = float(getattr(self.policy, "price_source_max_skew_pct", 0.05) or 0.0)
        if live_spot <= 0.0 or max_skew_pct <= 0.0:
            return None

        refs: List[Tuple[str, float]] = []
        if cross_check_spot is not None and float(cross_check_spot) > 0.0:
            refs.append((cross_check_source, float(cross_check_spot)))

        sym_u = str(sym or "").upper().strip()
        if sym_u in ("NIFTY", "BANKNIFTY"):
            try:
                pulse = self.telemetry_engine.read_pulse()
            except Exception:
                pulse = None
            if pulse is not None and bool(getattr(pulse, "is_fresh", False)):
                src_tag = str(((getattr(pulse, "metadata", None) or {}).get("source")) or "telemetry")
                if src_tag != "local_kite":
                    p_spot = float(
                        getattr(pulse, "nifty_ltp", 0.0)
                        if sym_u == "NIFTY"
                        else getattr(pulse, "banknifty_ltp", 0.0)
                    )
                    if p_spot > 0.0:
                        refs.append((src_tag, p_spot))

        for src_name, ref_px in refs:
            skew_pct = abs(live_spot - ref_px) / live_spot * 100.0
            if skew_pct > max_skew_pct:
                msg = (
                    f"{sym_u} Kite spot {live_spot:.2f} vs {src_name} {ref_px:.2f} "
                    f"skew {skew_pct:.3f}% > {max_skew_pct:.3f}%"
                )
                append_alert(
                    "WARN",
                    "PRICE_SOURCE_DISAGREEMENT",
                    msg,
                    {
                        "symbol": sym_u,
                        "kite_spot": round(live_spot, 2),
                        "reference_source": src_name,
                        "reference_spot": round(ref_px, 2),
                        "skew_pct": round(skew_pct, 4),
                        "max_skew_pct": max_skew_pct,
                    },
                )
                return {
                    "status": "REJECTED",
                    "reason": f"PRICE_SOURCE_DISAGREEMENT:{msg}",
                    "reason_code": "PRICE_SOURCE_DISAGREEMENT",
                }
        return None

    def authorize_entry(
        self,
        symbol: str,
        direction: str,
        contract: str,
        lots: int = 1,
        stop_loss_option: Optional[float] = None,
        spot_stop_loss: Optional[float] = None,
        target_option: Optional[float] = None,
        short_contract: Optional[str] = None,
        thesis: str = "",
        allow_after_hours: bool = False,
        allow_telemetry_overlap: bool = False,
        max_spread_pct: float = 2.5,
        now_ist: Optional[datetime] = None,
        ref_price_override: Optional[float] = None,
        allow_cooldown_override: bool = False,
        prefetched_quotes: Optional[Dict[str, Dict[str, Any]]] = None,
        prefetched_spot_ltps: Optional[Dict[str, float]] = None,
        cross_check_spot: Optional[float] = None,
        arm_target_exit: bool = False,
        exit_giveback_activate_inr: Optional[float] = None,
        exit_giveback_pct: float = 0.40,
        exit_giveback_floor_inr: Optional[float] = None,
        exit_spot_condition: Optional[str] = None,
        exit_spot_target: Optional[float] = None,
        exit_path: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """Validates hard safety invariants and executes Master-authorized single or vertical-spread option trade."""
        sym = str(symbol or "").upper().strip()
        d_upper = str(direction or "").upper().strip()
        long_tsym = str(contract or "").upper().strip()
        short_tsym = str(short_contract or "").upper().strip() or None

        if d_upper not in ("CE", "PE"):
            return {"status": "REJECTED", "reason": f"INVALID_DIRECTION:{d_upper}"}
        if not sym or not long_tsym:
            return {"status": "REJECTED", "reason": "MISSING_SYMBOL_OR_CONTRACT"}
        if int(lots) <= 0:
            return {"status": "REJECTED", "reason": "INVALID_LOTS"}

        import execution.trade.armed_exits as armed_exits

        exit_plan, exit_plan_err = armed_exits.validate_exit_plan(
            target_option=target_option,
            reference_entry_px=ref_price_override,
            arm_target_exit=arm_target_exit,
            exit_giveback_activate_inr=exit_giveback_activate_inr,
            exit_giveback_pct=exit_giveback_pct,
            exit_giveback_floor_inr=exit_giveback_floor_inr,
            exit_spot_condition=exit_spot_condition,
            exit_spot_target=exit_spot_target,
        )
        if exit_plan_err:
            return {"status": "REJECTED", "reason": exit_plan_err}

        # 0. Hard entry blocks, checked before any risk arithmetic so nothing can slip past them:
        #    SAFE MODE (a component died), an unreconciled legging event, and spread entries
        #    while the legging protocol is disabled in strategy.yaml.
        active_now = now_ist or self._current_ist()
        ref_now = active_now or datetime.now(timezone.utc).astimezone(IST)
        ref_ts = ref_now.timestamp()

        safe = read_safe_mode()
        if not safe:
            n_rej_pre = count_recent_order_rejections(now_ts=ref_ts)
            if n_rej_pre >= ORDER_REJECTION_STREAK_LIMIT:
                safe = _latch_order_rejection_streak(n_rej_pre, now_ts=ref_ts)
        if safe:
            return {
                "status": "REJECTED",
                "reason": f"SAFE_MODE_ACTIVE:{safe.get('reason_code', 'UNKNOWN')}_{safe.get('entered_at_ist', '')}",
            }
        if is_reconciliation_required():
            return {
                "status": "REJECTED",
                "reason": "RECONCILIATION_REQUIRED:spread legging must be reconciled before new entries",
            }
        vb_ok, vb_err = check_venue_broker_match(self.policy, getattr(self, "broker", None))
        if not vb_ok:
            return {"status": "REJECTED", "reason": vb_err, "reason_code": "VENUE_BROKER_MISMATCH"}
        if short_tsym and not getattr(self.policy, "spread_entry_enabled", False):
            return {
                "status": "REJECTED",
                "reason": (
                    "SPREAD_ENTRIES_DISABLED:spread_entry_enabled=false in strategy.yaml "
                    "until the legging protocol is verified"
                ),
            }

        clock = evaluate_session_clock(self.policy, now_ist=active_now)
        if not allow_after_hours and not clock["entries_allowed"]:
            return {"status": "REJECTED", "reason": f"OUTSIDE_ENTRY_WINDOW:{clock['phase']}_{clock['hhmm_ist']}"}

        # 0b. SAFE MODE exit cooldown. Clearing the latch proves a human looked at the fault,
        #     not that it is gone; re-entering immediately turns one bad cycle into a losing day.
        cooldown = entry_cooldown_remaining_minutes(self.policy, now_ist=ref_now)
        if cooldown["active"]:
            return {
                "status": "REJECTED",
                "reason": f"SAFE_MODE_EXIT_COOLDOWN:{cooldown['remaining_minutes']:.1f}m_remaining",
            }

        # 0c. On expiry day, no NEW 0-DTE index entries after the cutoff. Existing 0-DTE
        #     positions are still closed by 14:55, which is a separate clock and rule.
        cutoff = getattr(self.policy, "zero_dte_new_entry_cutoff", (14, 30))
        cutoff_hhmm = f"{int(cutoff[0]):02d}:{int(cutoff[1]):02d}"
        if clock["is_expiry_day"] and sym in INDEX_UNDERLYINGS and clock["hhmm_ist"] >= cutoff_hhmm:
            return {"status": "REJECTED", "reason": f"ZERO_DTE_ENTRY_CUTOFF:{clock['hhmm_ist']}>={cutoff_hhmm}"}

        entry_lock = getattr(self, "_entry_lock", None) or threading.RLock()
        with entry_lock, trade_action_lock(self.ledger.db_path):
            return self._execute_authorize_entry_locked(
                sym=sym,
                d_upper=d_upper,
                long_tsym=long_tsym,
                short_tsym=short_tsym,
                lots=lots,
                stop_loss_option=stop_loss_option,
                spot_stop_loss=spot_stop_loss,
                target_option=target_option,
                thesis=thesis,
                allow_telemetry_overlap=allow_telemetry_overlap,
                max_spread_pct=max_spread_pct,
                active_now=active_now,
                ref_now=ref_now,
                ref_ts=ref_ts,
                ref_price_override=ref_price_override,
                allow_cooldown_override=allow_cooldown_override,
                prefetched_quotes=prefetched_quotes,
                prefetched_spot_ltps=prefetched_spot_ltps,
                cross_check_spot=cross_check_spot,
                exit_plan=exit_plan,
                exit_path=exit_path,
                clock=clock,
            )

    def _execute_authorize_entry_locked(
        self,
        *,
        sym: str,
        d_upper: str,
        long_tsym: str,
        short_tsym: Optional[str],
        lots: int,
        stop_loss_option: Optional[float],
        spot_stop_loss: Optional[float],
        target_option: Optional[float],
        thesis: str,
        allow_telemetry_overlap: bool,
        max_spread_pct: float,
        active_now: Optional[datetime],
        ref_now: datetime,
        ref_ts: float,
        ref_price_override: Optional[float],
        allow_cooldown_override: bool,
        prefetched_quotes: Optional[Dict[str, Dict[str, Any]]],
        prefetched_spot_ltps: Optional[Dict[str, float]],
        cross_check_spot: Optional[float],
        exit_plan: Optional[Dict[str, Any]],
        exit_path: Optional[Path],
        clock: Dict[str, Any],
    ) -> Dict[str, Any]:
        # 1. Combined Drawdown hard halt & 2-loss 30-min Cooldown guard
        # The policy is NOT reloaded here: one entry decision must use exactly one policy, or the
        # limits can change between gates (and an injected policy would be silently discarded).
        today_realized = self.ledger.get_today_pnl(date_str=self._session_date_str())
        open_trades = self.ledger.get_open_trades()
        open_q = (
            prefetched_quotes
            if (
                prefetched_quotes
                and all(
                    str(t["symbol"]) in prefetched_quotes
                    and (not t.get("short_contract") or str(t["short_contract"]) in prefetched_quotes)
                    for t in open_trades
                )
            )
            else None
        )
        mtm = self._compute_open_trades_pnl_and_capital(open_trades, quotes=open_q)
        total_unrealized = mtm["total_unrealized_pnl_inr"]
        combined_drawdown = round(today_realized + total_unrealized, 2)
        drawdown_limit = -float(self.policy.daily_loss_limit_inr)
        if combined_drawdown <= drawdown_limit:
            return {
                "status": "REJECTED",
                "reason": (
                    f"DAILY_DRAWDOWN_HARD_HALT:combined_pnl_₹{combined_drawdown:.2f}<={drawdown_limit:.2f} "
                    f"(Realized: ₹{today_realized:.2f}, Unrealized: ₹{total_unrealized:.2f})"
                ),
            }

        streak = self.ledger.get_today_loss_streak(now_dt=active_now)
        if streak.get("cooldown_active") and not allow_cooldown_override:
            return {
                "status": "REJECTED",
                "reason": (
                    f"COOLDOWN_30M_ACTIVE:{streak['consecutive_losses']}_consecutive_losses_"
                    f"{streak['minutes_since_last_loss']}m_ago"
                ),
            }

        # 2. Max concurrent positions & same-underlying dedup
        if len(open_trades) >= self.policy.max_concurrent_positions:
            return {"status": "REJECTED", "reason": f"MAX_CONCURRENT_POSITIONS:{len(open_trades)}/{self.policy.max_concurrent_positions}"}
        if any(str(t["underlying"]).upper() == sym for t in open_trades):
            return {"status": "REJECTED", "reason": f"DUPLICATE_OPEN_UNDERLYING:{sym}"}

        # 3. Telemetry collision check
        if not allow_telemetry_overlap:
            telemetry_syms = set(self.telemetry_engine.get_open_symbols())
            if sym in telemetry_syms:
                return {"status": "REJECTED", "reason": f"TELEMETRY_COLLISION:{sym}"}

        # 4. E-4 single-stock physical delivery protection + contract-specific expiry/lot_size resolution
        meta = self._resolve_contract_meta(sym, long_tsym)
        lot_size = int(meta.get("lot_size") or 1)
        expiry_str = meta.get("expiry")
        ref_date = (active_now or datetime.now(IST)).date()
        blocked_deliv, t_days = is_delivery_restricted_stock(sym, expiry_str, today=ref_date)
        if blocked_deliv:
            return {"status": "REJECTED", "reason": f"T_MINUS_{t_days}_PHYSICAL_DELIVERY_BAN:{sym}"}
        if short_tsym:
            short_exp = self._resolve_contract_meta(sym, short_tsym).get("expiry")
            s_blocked, s_days = is_delivery_restricted_stock(sym, short_exp, today=ref_date)
            if s_blocked:
                return {"status": "REJECTED", "reason": f"T_MINUS_{s_days}_PHYSICAL_DELIVERY_BAN:{sym}"}

        thesis_text = str(thesis or "").strip()

        # 5. Written-thesis gate. Runs BEFORE the stop/liquidity arithmetic so that a missing
        #    invalidation level is reported as THESIS_NO_INVALIDATION rather than as a generic
        #    INVALID_OPTION_SL. A discretionary entry without a replayable thesis is not a decision:
        #    it cannot be reviewed, journaled or counterfactually scored. No thesis is ever
        #    auto-authored, and this fails closed when the policy says a thesis is required.
        if getattr(self.policy, "require_written_thesis", True):
            min_chars = int(getattr(self.policy, "thesis_min_chars", 40) or 40)
            needs_invalidation = bool(getattr(self.policy, "thesis_requires_invalidation", True))
            has_invalidation = (
                (stop_loss_option is not None and float(stop_loss_option) > 0)
                or (spot_stop_loss is not None and float(spot_stop_loss) > 0)
            )
            thesis_code = ""
            if not thesis_text:
                thesis_code = "THESIS_REQUIRED"
            elif len(thesis_text) < min_chars:
                thesis_code = "THESIS_TOO_SHORT"
            elif needs_invalidation and not has_invalidation:
                thesis_code = "THESIS_NO_INVALIDATION"
            if thesis_code:
                reason = (
                    f"{thesis_code}:{len(thesis_text)}chars(min_{min_chars}) "
                    f"invalidation={'yes' if has_invalidation else 'no'}"
                )
                try:
                    self.ledger.log_cio_decision(
                        action="STAND_ASIDE",
                        underlying=sym,
                        contract=long_tsym,
                        regime=clock.get("expiry_regime"),
                        reasoning=reason,
                        context={
                            "reason_code": thesis_code,
                            "rejected_by": "THESIS_GATE",
                            "thesis_chars": len(thesis_text),
                            "invalidation_given": has_invalidation,
                            "proposed_action": f"ENTER_{d_upper}",
                        },
                    )
                except Exception:
                    pass
                append_alert("WARN", thesis_code, f"Entry rejected for {long_tsym}: {reason}")
                return {"status": "REJECTED", "reason": reason, "reason_code": thesis_code}

        # 5b. Live quote & bid-ask liquidity verification
        if ref_price_override is not None and float(ref_price_override) > 0:
            exec_px = round_nse_tick(float(ref_price_override))
            short_exec_px = None
            spread_pct = 0.5
        else:
            exec_px, short_exec_px, spread_pct, q_err = self._resolve_live_fill_and_book(
                long_tsym, short_tsym, quotes=prefetched_quotes
            )
            if q_err:
                return {"status": "REJECTED", "reason": q_err}
            if spread_pct > max_spread_pct:
                return {"status": "REJECTED", "reason": f"WIDE_BID_ASK_SPREAD:{spread_pct:.2f}%>{max_spread_pct:.2f}%"}

        # 6. Mandatory hard Option SL & Risk-Budget cap validation
        if stop_loss_option is None or float(stop_loss_option) <= 0 or float(stop_loss_option) >= exec_px:
            return {"status": "REJECTED", "reason": f"INVALID_OPTION_SL:{stop_loss_option}_FOR_ENTRY_{exec_px}"}

        sl_px = round_nse_tick(float(stop_loss_option))
        qty = int(lots) * lot_size
        ticket = round(exec_px * qty, 2)
        risk_per_share = max(0.05, exec_px - sl_px)
        max_risk = round(risk_per_share * qty, 2)

        # 6a. Low-premium friction-drag guard (default shadow WARN; hard block only when owner flips flag).
        low_prem_floor = float(
            getattr(self.policy, "low_premium_index_floor_inr", 25.0)
            if sym in INDEX_UNDERLYINGS
            else getattr(self.policy, "low_premium_stock_floor_inr", 30.0)
        )
        low_prem_warning: Optional[Dict[str, Any]] = None
        if not short_tsym and low_prem_floor > 0.0 and exec_px < low_prem_floor:
            try:
                est_rt_fric = float(AIPaperLedger.calculate_indian_friction(exec_px, exec_px, qty))
            except Exception:
                est_rt_fric = 69.0
            drag_pct = round(est_rt_fric / max(1.0, ticket) * 100.0, 2)
            low_prem_warning = {
                "exec_px": exec_px,
                "floor_inr": low_prem_floor,
                "est_rt_friction_inr": round(est_rt_fric, 2),
                "friction_to_ticket_pct": drag_pct,
                "hard_blocked": bool(getattr(self.policy, "low_premium_hard_block", False)),
            }
            if low_prem_warning["hard_blocked"]:
                return {
                    "status": "REJECTED",
                    "reason": (
                        f"LOW_PREMIUM_DRAG:{exec_px:.2f}<₹{low_prem_floor:.2f} "
                        f"(est_fric=₹{est_rt_fric:.2f}, {drag_pct:.2f}% of ticket)"
                    ),
                    "reason_code": "LOW_PREMIUM_DRAG",
                    "low_premium_warning": low_prem_warning,
                }
            append_alert(
                "WARN",
                "LOW_PREMIUM_DRAG_WARN",
                f"{long_tsym} @ ₹{exec_px:.2f} < floor ₹{low_prem_floor:.2f} (est RT fric ₹{est_rt_fric:.2f}, {drag_pct:.2f}%)",
                low_prem_warning,
            )

        spot_map: Optional[Dict[str, float]] = (
            dict(prefetched_spot_ltps)
            if (prefetched_spot_ltps and float(prefetched_spot_ltps.get(sym) or 0.0) > 0.0)
            else None
        )
        required_capital = ticket
        if short_tsym:
            if spot_map is None:
                spot_map = self.feed.fetch_spot_ltps([sym]) or {}
            spot_for_margin = float(spot_map.get(sym) or parse_option_strike(short_tsym) or 0.0)
            margin_est = estimate_spread_margin_inr(
                spot=spot_for_margin,
                quantity=qty,
                net_debit=exec_px,
                is_expiry_day=self.policy.is_expiry_day(ref_date),
                is_index=(sym in INDEX_UNDERLYINGS),
            )
            required_capital = float(margin_est["total_required_inr"])

        existing_deployed = mtm["capital_deployed_inr"]
        if (
            self.policy.target_venue == "LIVE"
            and str(getattr(self.policy, "live_broker", "dhan")).lower() == "dhan"
            and getattr(self, "dhan_feed", None) is not None
        ):
            try:
                fl = self.dhan_feed.fetch_fundlimit()
                avail_live = fl.get("available_balance") if isinstance(fl, dict) else None
                if isinstance(avail_live, (int, float)) and not isinstance(avail_live, bool):
                    if required_capital > float(avail_live) + 1e-6:
                        return {
                            "status": "REJECTED",
                            "reason": f"INSUFFICIENT_LIVE_MARGIN:req_₹{required_capital:.2f}>dhan_avail_₹{float(avail_live):.2f}",
                        }
            except Exception:
                pass
        if (existing_deployed + required_capital) > self.policy.demat_budget_inr:
            elm_tag = "_WITH_ELM" if (short_tsym and self.policy.is_expiry_day(ref_date) and sym in INDEX_UNDERLYINGS) else ""
            return {
                "status": "REJECTED",
                "reason": (
                    f"EXCEEDS_DEMAT_BUDGET{elm_tag}:{(existing_deployed + required_capital):.2f}"
                    f">{self.policy.demat_budget_inr:.2f} (Existing: ₹{existing_deployed:.2f}, ReqCap: ₹{required_capital:.2f}, Debit: ₹{ticket:.2f})"
                ),
            }
        max_spread_debit = float(getattr(self.policy, "max_spread_net_debit_inr", 0.0) or 0.0)
        if short_tsym and max_spread_debit > 0.0 and ticket > (max_spread_debit + 1e-6):
            return {
                "status": "REJECTED",
                "reason": f"EXCEEDS_DEMAT_BUDGET:spread_debit_₹{ticket:.2f}>max_spread_net_debit_₹{max_spread_debit:.2f}",
            }
        max_pos_deploy = float(getattr(self.policy, "max_position_deployment_inr", 0.0) or 0.0)
        if max_pos_deploy > 0.0 and ticket > (max_pos_deploy + 1e-6):
            return {
                "status": "REJECTED",
                "reason": f"EXCEEDS_DEMAT_BUDGET:ticket_₹{ticket:.2f}>max_position_deployment_₹{max_pos_deploy:.2f}",
            }
        if max_risk > (self.policy.max_single_trade_risk_inr * 1.05):
            return {"status": "REJECTED", "reason": f"EXCEEDS_MAX_TRADE_RISK:{max_risk:.2f}>{self.policy.max_single_trade_risk_inr:.2f}"}

        # 6b. Total book risk. A per-trade cap plus a position-count cap does not bound the book:
        # 3 positions x Rs 3,000 open risk is Rs 9,000 of possible loss against a Rs 6,000 daily
        # limit. Sum live risk at each position's CURRENT stop (a trailed stop has already reduced
        # it) and require the new trade to fit inside the daily limit.
        book_risk = round(sum(open_risk_inr(t) for t in open_trades), 2)
        # Already-realised losses today also consume the daily limit; otherwise a flat book
        # could re-open full risk after a -Rs4,000 morning (-Rs7,000 worst case vs Rs6,000 cap).
        try:
            realized_today = float(self.ledger.get_today_pnl(date_str=self._session_date_str()) or 0.0)
        except Exception:
            realized_today = 0.0
        realized_loss = max(0.0, -realized_today)
        if (book_risk + realized_loss + max_risk) > (float(self.policy.daily_loss_limit_inr) + 1e-9):
            return {
                "status": "REJECTED",
                "reason": (
                    f"BOOK_RISK_CAP_EXCEEDED:open_₹{book_risk:.2f}+realized_loss_₹{realized_loss:.2f}+new_₹{max_risk:.2f}"
                    f">daily_loss_limit_₹{self.policy.daily_loss_limit_inr:.2f}"
                ),
            }

        if exit_plan and exit_plan.get("arm_target_exit") and (target_option is None or float(target_option) <= exec_px):
            return {"status": "REJECTED", "reason": f"INVALID_EXIT_TARGET:{target_option}<=entry_{exec_px}"}
        tgt_px = round_nse_tick(float(target_option)) if (target_option and float(target_option) > exec_px) else round_nse_tick(exec_px + (2.2 * risk_per_share))

        if spot_map is None:
            spot_map = self.feed.fetch_spot_ltps([sym]) or {}
        live_spot = float(spot_map.get(sym) or 0.0)
        skew_rej = self._check_price_source_skew(sym, live_spot, cross_check_spot=cross_check_spot)
        if skew_rej is not None:
            return skew_rej
        if spot_stop_loss is not None and live_spot > 0:
            if d_upper == "CE" and float(spot_stop_loss) >= live_spot:
                return {"status": "REJECTED", "reason": f"CE_SPOT_SL_{spot_stop_loss}>=SPOT_{live_spot}"}
            if d_upper == "PE" and float(spot_stop_loss) <= live_spot:
                return {"status": "REJECTED", "reason": f"PE_SPOT_SL_{spot_stop_loss}<=SPOT_{live_spot}"}

        sess_minutes = self.policy.get_session_minutes(ref_date)
        dte = effective_dte_days(t_days, now_ist=active_now, session_minutes=sess_minutes)
        cal_dte = calendar_session_dte(t_days, now_ist=active_now, session_minutes=sess_minutes)
        real_spot = live_spot
        vwap_val = real_spot
        rv_daily: Optional[float] = None
        strike_val_for_noise = parse_option_strike(long_tsym)
        atr_15m_hist = 0.0
        if hasattr(self.feed, "fetch_historical_5m_bars"):
            try:
                hist_bars = self.feed.fetch_historical_5m_bars(sym, days=2, use_cache=True) or []
                if len(hist_bars) >= 12:
                    valid_bars = [b for b in hist_bars if float(b.get("close") or 0.0) > 0]
                    closes = [float(b.get("close") or 0.0) for b in valid_bars]
                    highs = [float(b.get("high") or b.get("close") or 0.0) for b in valid_bars]
                    lows = [float(b.get("low") or b.get("close") or 0.0) for b in valid_bars]
                    vols = [int(b.get("volume") or 0) for b in valid_bars]
                    bar_ts = [str(b.get("date") or b.get("timestamp") or "") for b in valid_bars]
                    if len(closes) >= 12:
                        atr_5m_hist, rv_ann = TechnicalLensEngine.calculate_atr_and_vol(
                            closes,
                            highs,
                            lows,
                            timestamps=bar_ts if any(bar_ts) else None,
                        )
                        atr_15m_hist = round(atr_5m_hist * math.sqrt(3.0), 2) if atr_5m_hist > 0 else 0.0
                        if rv_ann > 0.04:
                            rv_daily = round(max(0.0025, rv_ann / math.sqrt(252.0)), 6)
                    today_iso = ref_date.strftime("%Y-%m-%d")
                    today_rows = [
                        (
                            float(b.get("high") or b.get("close") or 0.0),
                            float(b.get("low") or b.get("close") or 0.0),
                            float(b.get("close") or 0.0),
                            max(0, int(b.get("volume") or 0)),
                        )
                        for b in hist_bars
                        if str(b.get("date") or "").startswith(today_iso) and float(b.get("close") or 0.0) > 0
                    ]
                    today_c = [c for _, _, c, _ in today_rows]
                    today_v = [v for _, _, _, v in today_rows]
                    if today_c and sum(today_v) > 0:
                        vwap_val = TechnicalLensEngine.calculate_vwap(today_c, today_v)
                    elif closes and sum(vols) > 0:
                        vwap_val = TechnicalLensEngine.calculate_vwap(closes[-75:], vols[-75:])
                    elif today_rows:
                        vwap_val = round(sum((h + l + c) / 3.0 for h, l, c, _ in today_rows) / len(today_rows), 2)
            except Exception:
                pass

        briefing_p = self._briefing_cache_path()
        cached_b_pre = (_read_json_safe(briefing_p) if briefing_p is not None else None) or {}
        cached_setup_pre = next(
            (
                s for s in (cached_b_pre.get("all_finalists") or [])
                if isinstance(s, dict) and str(s.get("symbol") or "").upper() == sym
            ),
            {},
        )
        if vwap_val == real_spot and float(cached_setup_pre.get("vwap") or 0.0) > 0.0:
            vwap_val = float(cached_setup_pre["vwap"])

        if bool(getattr(self.policy, "rangebound_pin_hard_block", True)):
            reg_ref_setup = cached_setup_pre or next(
                (
                    s for s in (cached_b_pre.get("all_finalists") or [])
                    if isinstance(s, dict) and str(s.get("symbol") or "").upper() == "NIFTY"
                ),
                {},
            )
            regime_d = self._assess_regime_d_rangebound(
                cached_b_pre,
                reg_ref_setup,
                realized_today=realized_today,
                max_age_s=180.0,
            )
            if regime_d and regime_d.get("stand_aside"):
                r_detail = str(regime_d.get("detail") or "Regime D rangebound chop")
                try:
                    self.ledger.log_cio_decision(
                        action="STAND_ASIDE",
                        underlying=sym,
                        contract=long_tsym,
                        regime=clock.get("expiry_regime"),
                        reasoning=f"RANGEBOUND_STAND_ASIDE:{r_detail}",
                        context={"reason_code": "RANGEBOUND_STAND_ASIDE", "regime_route": regime_d},
                    )
                except Exception:
                    pass
                return {
                    "status": "REJECTED",
                    "reason": f"RANGEBOUND_STAND_ASIDE:{r_detail}",
                    "reason_code": "RANGEBOUND_STAND_ASIDE",
                    "regime_route": regime_d,
                }

        # 6c. A stop that sits inside 15-minute spot or option noise is a guaranteed noise whip
        # regardless of thesis quality. Enforce BOTH spot_stop_loss >= 0.65 x 15m ATR (matching
        # Guardian's trail chandelier noise floor) and option risk >= 0.5 x 1-sigma 15m move.
        # Enforced only when real 5m history exists (ATR known); never guessed when history is missing.
        if spot_stop_loss is not None and live_spot > 0 and atr_15m_hist > 0:
            min_spot_room = round(0.65 * float(atr_15m_hist), 2)
            actual_spot_room = round(abs(float(live_spot) - float(spot_stop_loss)), 2)
            if min_spot_room > 0 and actual_spot_room < min_spot_room:
                return {
                    "status": "REJECTED",
                    "reason": (
                        f"STOP_INSIDE_SPOT_NOISE:spot_room_{actual_spot_room:.2f}<0.65×15mATR_{min_spot_room:.2f} "
                        f"(15mATR={atr_15m_hist})"
                    ),
                }

        iv_now = 0.0
        if not short_tsym and live_spot > 0 and atr_15m_hist > 0 and strike_val_for_noise > 0:
            iv_now = FrontierAnalyticsEngine.solve_effective_iv(
                market_price=exec_px,
                spot=live_spot,
                strike=strike_val_for_noise,
                dte=max(0.02, float(dte)),
                option_type=d_upper,
                default_iv=0.0,
            )
            if iv_now > 0:
                noise_pts = one_sigma_option_move_pts(
                    spot=live_spot,
                    strike=strike_val_for_noise,
                    t_years=max(0.02, float(dte)) / 365.0,
                    iv=iv_now,
                    spot_sigma_pts=spot_sigma_15m_from_atr(atr_15m_hist),
                    option_type=d_upper,
                )["one_sigma_pts"]
                if noise_pts > 0 and (exec_px - sl_px) < 0.5 * noise_pts:
                    return {
                        "status": "REJECTED",
                        "reason": (
                            f"STOP_INSIDE_OPTION_NOISE:risk_₹{exec_px - sl_px:.2f}<0.5×1σ_₹{noise_pts:.2f} "
                            f"(15mATR={atr_15m_hist}, IV={iv_now:.2f}, single leg)"
                        ),
                    }

        # 7. GPU Monte Carlo Pre-Flight Sanity Check (single-leg only; net debit spread has bounded payoff)
        mc_eval: Optional[Dict[str, Any]] = None
        sim = self._get_mc_engine_for_dte(cal_dte_days=cal_dte, trading_dte_days=t_days)
        if short_tsym:
            mc_eval = {
                "status": "SKIPPED_VERTICAL_SPREAD",
                "reason": "Single-leg Black-76 IV inversion inapplicable to capped vertical spread net debit.",
            }
        elif sim is not None:
            try:
                strike_val = parse_option_strike(long_tsym)
                sim_spot = real_spot if real_spot > 0.0 else (strike_val if strike_val > 0.0 else 100.0)
                if strike_val <= 0.0:
                    strike_val = sim_spot
                sim_vwap = vwap_val if vwap_val > 0.0 else sim_spot
                tgt_pct = round(max(0.05, (tgt_px - exec_px) / max(0.1, exec_px)), 3)
                sl_pct = round(min(0.90, max(0.05, (exec_px - sl_px) / max(0.1, exec_px))), 3)
                cfg_eod = int(getattr(getattr(sim, "cfg", None), "eod_bar", 72))
                entry_bar = min(max(0, cfg_eod - 1), self._estimate_current_bar_index(eod_bar=cfg_eod))

                cached_b = cached_b_pre
                b_gen = cached_b.get("six_generals") or {}
                b_mb = cached_b.get("market_breadth") or {}
                b_dm = cached_b.get("telemetry_macro") or {}
                cached_setup = cached_setup_pre
                cached_sens = cached_setup.get("sensibull") or {}
                cached_tech = cached_setup.get("technicals") or {}
                raw_cw = cached_sens.get("call_wall")
                raw_pw = cached_sens.get("put_wall")
                auth_cw = float(raw_cw) if (raw_cw is not None and float(raw_cw) > sim_spot) else None
                auth_pw = float(raw_pw) if (raw_pw is not None and float(raw_pw) < sim_spot) else None

                auth_drift = (
                    _compute_flow_alpha_drift(
                        direction=d_upper,
                        spot_price=sim_spot,
                        vwap=sim_vwap,
                        gen_weighted_avg=float(b_gen.get("weighted_avg_chg_pct") or 0.0),
                        gen_delta_15m=float(b_gen.get("delta_15m_pct") or b_gen.get("delta_5m_pct") or 0.0),
                        ad_ratio=float(b_mb.get("ad_ratio") or 1.0),
                        fut_depth_imb=float(b_dm.get("dhan_fut_depth_imb") or 0.0),
                        l1_imb=float(cached_tech.get("spot_l1_imb") or 0.0),
                    )
                    if bool(getattr(self.policy, "heuristic_flow_drift_enabled", False))
                    else 0.0
                )
                sim_daily_vol = rv_daily if rv_daily is not None else self._implied_daily_vol_fallback(
                    sim,
                    ask_px=exec_px,
                    spot=sim_spot,
                    strike=strike_val,
                    cal_dte=cal_dte,
                    eff_dte=dte,
                    opt=d_upper,
                )

                base_kw = dict(
                    spot=sim_spot,
                    strike=strike_val,
                    option_type=d_upper,
                    days_to_expiry=cal_dte,
                    entry_premium=exec_px,
                    vwap=sim_vwap,
                    daily_vol=sim_daily_vol,
                    call_wall=auth_cw,
                    put_wall=auth_pw,
                    call_oi_density=1.0 if auth_cw is not None else 0.0,
                    put_oi_density=1.0 if auth_pw is not None else 0.0,
                    lot_size=lot_size,
                    lots=int(lots),
                    target_pct=tgt_pct,
                    stop_loss_pct=sl_pct,
                    entry_bar=entry_bar,
                )
                seed_kw = self._mc_seed_kw(sim)
                mc0 = sim.simulate(**base_kw, alpha_drift=0.0, **seed_kw)
                mc_res = sim.simulate(**base_kw, alpha_drift=auth_drift, **seed_kw) if abs(auth_drift) >= 0.002 else mc0
                mc_eval = {
                    "expected_value_inr": round(float(mc_res["expected_value_inr"]), 2),
                    "ev_0drift_inr": round(float(mc0["expected_value_inr"]), 2),
                    "alpha_drift_used": round(auth_drift, 4),
                    "target_pct_used": tgt_pct,
                    "p_win_target": round(float(mc_res["p_win_target"]) * 100, 1),
                    "p_loss_hard_stop": round(float(mc_res["p_loss_hard_stop"]) * 100, 1),
                    "p_intrabar_wick_stop": round(float(mc_res["p_intrabar_wick_stop"]) * 100, 1),
                    "cvar5_inr": round(float(mc_res["cvar5_inr"]), 2),
                    "profit_factor": round(float(mc_res["profit_factor"]), 3),
                    "gpu_execution_ms": round(float(mc_res["gpu_execution_ms"]), 2),
                }
                # Negative EV circuit breaker governed by strategy.yaml (defaults: max(150, 15% of max_risk))
                ev_floor_inr = max(
                    float(getattr(self.policy, "mc_max_negative_ev_inr", 150.0)),
                    max_risk * float(getattr(self.policy, "mc_max_negative_ev_risk_frac", 0.15)),
                )
                if float(mc_res["expected_value_inr"]) < -ev_floor_inr:
                    return {
                        "status": "REJECTED",
                        "reason": (
                            f"SEVERELY_NEGATIVE_MONTE_CARLO_EV:{mc_res['expected_value_inr']:.2f}_INR"
                            f"<-₹{ev_floor_inr:.2f} (P_Wick_Stop: {mc_res['p_intrabar_wick_stop']*100:.1f}%)"
                        ),
                        "monte_carlo": mc_eval,
                    }
            except Exception:
                mc_eval = None

        sc_match_auth = (
            screener_bridge.lookup_symbol_intel(sym)
            if sym not in INDEX_UNDERLYINGS
            else None
        )
        ct_veto = self._assess_counter_trend_stock(
            sym,
            d_upper,
            cached_b_pre,
            mc_eval=mc_eval,
            screener_match=sc_match_auth,
            max_age_s=180.0,
        )
        if ct_veto and ct_veto.get("stand_aside"):
            ct_detail = str(ct_veto.get("detail") or f"Counter-trend {sym} {d_upper} vetoed")
            try:
                self.ledger.log_cio_decision(
                    action="STAND_ASIDE",
                    underlying=sym,
                    contract=long_tsym,
                    regime=clock.get("expiry_regime"),
                    reasoning=f"COUNTER_TREND_STOCK_VETO:{ct_detail}",
                    context={
                        "reason_code": "COUNTER_TREND_STOCK_VETO",
                        "counter_trend_veto": ct_veto,
                        "monte_carlo": mc_eval,
                    },
                )
            except Exception:
                pass
            append_alert("WARN", "COUNTER_TREND_STOCK_VETO", f"Entry rejected for {long_tsym}: {ct_detail}")
            rej_out: Dict[str, Any] = {
                "status": "REJECTED",
                "reason": f"COUNTER_TREND_STOCK_VETO:{ct_detail}",
                "reason_code": "COUNTER_TREND_STOCK_VETO",
                "counter_trend_veto": ct_veto,
            }
            if mc_eval is not None:
                rej_out["monte_carlo"] = mc_eval
            return rej_out

        exh_veto = self._assess_breadth_exhaustion(
            sym,
            d_upper,
            cached_b_pre,
            setup=cached_setup_pre,
            max_age_s=180.0,
        )
        if exh_veto and exh_veto.get("stand_aside"):
            exh_detail = str(exh_veto.get("detail") or f"Breadth climax {sym} {d_upper} vetoed")
            try:
                self.ledger.log_cio_decision(
                    action="STAND_ASIDE",
                    underlying=sym,
                    contract=long_tsym,
                    regime=clock.get("expiry_regime"),
                    reasoning=f"BREADTH_EXHAUSTION_VETO:{exh_detail}",
                    context={
                        "reason_code": "BREADTH_EXHAUSTION_VETO",
                        "breadth_exhaustion_veto": exh_veto,
                    },
                )
            except Exception:
                pass
            append_alert("WARN", "BREADTH_EXHAUSTION_VETO", f"Entry rejected for {long_tsym}: {exh_detail}")
            return {
                "status": "REJECTED",
                "reason": f"BREADTH_EXHAUSTION_VETO:{exh_detail}",
                "reason_code": "BREADTH_EXHAUSTION_VETO",
                "breadth_exhaustion_veto": exh_veto,
            }

        broker_kw: Dict[str, Any] = dict(
            symbol=sym,
            direction=d_upper,
            contract=long_tsym,
            lots=int(lots),
            lot_size=lot_size,
            exec_px=exec_px,
            sl=sl_px,
            target=tgt_px,
            thesis=thesis_text,
            clock=clock,
            max_risk=max_risk,
            ticket=ticket,
            spot_stop_loss=round(float(spot_stop_loss), 2) if spot_stop_loss is not None else None,
            short_contract=short_tsym,
            short_exec_px=short_exec_px,
        )
        if prefetched_quotes is not None:
            import inspect
            try:
                sig = inspect.signature(self.broker.execute_entry)
                if "prefetched_quotes" in sig.parameters:
                    broker_kw["prefetched_quotes"] = prefetched_quotes
            except (TypeError, ValueError):
                pass
        result = self.broker.execute_entry(**broker_kw)
        if result.get("status") == "LIVE_ORDER_REJECTED":
            n_rej = count_recent_order_rejections(now_ts=ref_ts)
            if n_rej >= ORDER_REJECTION_STREAK_LIMIT:
                _latch_order_rejection_streak(n_rej, now_ts=ref_ts)
                result["safe_mode_latched"] = True
                result["reason_code"] = "ORDER_REJECTION_STREAK"
        if mc_eval is not None:
            result["monte_carlo"] = mc_eval
        if low_prem_warning is not None:
            result["low_premium_warning"] = low_prem_warning
        if result.get("status") == "OPENED_TRADE":
            if result.get("trade_id") and hasattr(self.ledger, "set_entry_context"):
                try:
                    dp = self.telemetry_engine.read_pulse()
                    cached_b = cached_b_pre
                    b_dm = cached_b.get("telemetry_macro") or {}
                    exp_mv_pct = (
                        round(float(iv_now) * math.sqrt(max(0.02, float(dte)) / 365.0) * 100.0, 2)
                        if iv_now > 0
                        else None
                    )
                    self.ledger.set_entry_context(
                        int(result["trade_id"]),
                        {
                            "spot": real_spot or None,
                            "vwap": vwap_val or None,
                            "rv_daily": rv_daily,
                            "atr_15m": atr_15m_hist or None,
                            "iv_now": round(float(iv_now), 4) if iv_now > 0 else None,
                            "expected_move_pct": exp_mv_pct,
                            "effective_dte": dte,
                            "spread_pct": spread_pct,
                            "max_risk_inr": max_risk,
                            "mc_ev_inr": (mc_eval or {}).get("expected_value_inr"),
                            "mc_ev_0drift_inr": (mc_eval or {}).get("ev_0drift_inr"),
                            "ofi_status": b_dm.get("dhan_ofi_status") or "OFI_OFFLINE",
                            "dhan_fut_depth_imb": b_dm.get("dhan_fut_depth_imb"),
                            "dhan_fut_ofi_z": b_dm.get("dhan_fut_ofi_z"),
                            "india_vix": dp.india_vix if dp else None,
                            "macro_regime": dp.macro_regime if dp else None,
                            "phase": clock.get("phase"),
                            "thesis_chars": len(thesis_text),
                            "low_premium_warning": low_prem_warning,
                        },
                    )
                except Exception:
                    pass
            append_alert("INFO", "TRADE_OPENED", f"Opened #{result.get('trade_id')} {long_tsym} @ ₹{exec_px:.2f} SL ₹{sl_px:.2f}", result)
            if exit_plan is not None and result.get("trade_id"):
                import execution.trade.armed_exits as armed_exits
                auto_ex = armed_exits.apply_exit_plan_on_fill(
                    trade_id=int(result["trade_id"]),
                    actual_entry_price=float(result.get("entry_price") or exec_px),
                    target_option=result.get("target") or tgt_px,
                    plan=exit_plan,
                    source_tag=f"[AUTO_EXIT_ON_ENTRY] {thesis_text}".strip(),
                    exit_path=exit_path,
                    ledger=self.ledger,
                )
                if isinstance(auto_ex, dict):
                    result["armed_exit"] = auto_ex
                    if auto_ex.get("status") == "ARMED_EXIT":
                        ex_id = (auto_ex.get("exit_rule") or {}).get("exit_id")
                        append_alert("INFO", "AUTO_EXIT_ARMED_ON_FILL", f"Auto-armed exit {ex_id} on entry #{result.get('trade_id')} ({sym})", auto_ex)
                    else:
                        append_alert("WARN", "AUTO_EXIT_ARM_FAILED", f"Auto-exit failed on entry #{result.get('trade_id')}: {auto_ex.get('reason')}", auto_ex)
        return result

    # ------------------------------------------------------------------
    # 7. Active Position Management & Stand-Aside Journal
    # ------------------------------------------------------------------
    def _position_math(
        self,
        trade: Dict[str, Any],
        mark: float,
        trail_ctx: Optional[Dict[str, Any]],
        spot: Optional[float],
        quotes: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Hold-vs-exit arithmetic for one open trade (never raises; UNAVAILABLE on bad input)."""
        try:
            direction = "PE" if "PE" in str(trade.get("direction") or "").upper() else "CE"
            strike = parse_option_strike(str(trade.get("symbol") or ""))
            short_sym = trade.get("short_contract")
            short_strike = parse_option_strike(str(short_sym)) if short_sym else None
            meta = self._resolve_contract_meta(
                str(trade.get("underlying") or ""),
                str(trade.get("symbol") or ""),
            )
            # Decision horizon is time left before the hard flat, not the option's expiry.
            now_ist = self._current_ist() or datetime.now(IST)
            sess_minutes = self.policy.get_session_minutes(now_ist.date())
            dte_days = effective_dte_days(
                meta.get("dte_days"), now_ist=self._current_ist(), session_minutes=sess_minutes
            )
            ctx = trail_ctx or {}
            live_spot = float(spot or ctx.get("spot_price") or 0.0)
            atr_15m = float(ctx.get("atr_15m") or 0.0)
            if live_spot <= 0 or atr_15m <= 0 or strike <= 0:
                return {"status": "UNAVAILABLE", "reason": "NO_LIVE_SPOT_OR_ATR"}
            horizon_minutes = sess_minutes
            if now_ist is not None:
                eod_hh, eod_mm = self.policy.get_eod_square_off(now_ist.date())
                eod_dt = now_ist.replace(hour=eod_hh, minute=eod_mm, second=0, microsecond=0)
                horizon_minutes = max(1.0, min(sess_minutes, (eod_dt - now_ist).total_seconds() / 60.0))
            short_mark = None
            if short_sym:
                q_map = quotes
                if q_map is None:
                    q_map = self.feed.fetch_contract_quotes([str(short_sym)]) or {}
                sq = (q_map or {}).get(str(short_sym)) or {}
                # Matches resolve_trade_mark_from_quotes which values spread mark using short ask.
                short_mark = float(sq.get("ask") or sq.get("mark") or sq.get("ltp") or 0.0) or None
            pm = analyze_position(
                direction=direction,
                entry_price=float(trade.get("entry_price") or 0.0),
                mark=float(mark or 0.0),
                stop_loss=float(trade.get("stop_loss") or 0.0),
                target=float(trade.get("target") or 0.0),
                quantity=int(trade.get("quantity") or 0),
                spot=live_spot,
                strike=strike,
                dte_days=dte_days,
                atr_15m=atr_15m,
                horizon_minutes=horizon_minutes,
                short_strike=short_strike,
                short_mark=short_mark,
                spot_stop=trade.get("spot_stop_loss"),
                max_mark_seen=trade.get("max_mark_seen"),
                session_minutes=sess_minutes,
            )
            if isinstance(pm, dict) and pm.get("status") == "OK":
                try:
                    from execution.analytics.dynamic_exit import evaluate_dynamic_exit_shadow

                    qty_i = max(1, int(trade.get("quantity") or 1))
                    lots_i = max(1, int(trade.get("lots") or 1))
                    ls_i = max(1, qty_i // lots_i)
                    pm["dynamic_exit_shadow"] = evaluate_dynamic_exit_shadow(
                        spot=live_spot,
                        mark=float(mark or 0.0),
                        entry_price=float(trade.get("entry_price") or 0.0),
                        gamma=float(pm.get("gamma") or 0.0),
                        delta=float(pm.get("delta") or 0.0),
                        theta_per_day=float(pm.get("theta_inr_per_day") or 0.0) / qty_i,
                        atr_15m=atr_15m,
                        lot_size=ls_i,
                        n_open_lots=lots_i,
                        horizon_min=float(pm.get("horizon_minutes") or horizon_minutes),
                        capital_inr=float(getattr(self.policy, "demat_budget_inr", 20000.0) or 20000.0),
                        spread_pts=float(ctx.get("spread_width") or 0.25),
                        confirmed_peak=trade.get("max_mark_seen"),
                    )
                except Exception:
                    pass
            return pm
        except Exception as exc:  # pragma: no cover - defensive: never break the portfolio view
            return {"status": "ERROR", "reason": str(exc)}

    def _book_greeks(
        self,
        open_trades: List[Dict[str, Any]],
        quotes: Dict[str, Any],
        spots: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Net rupee greeks across the open book: the single bet possibly hiding inside 3 positions."""
        net = {
            "delta": 0.0,
            "gamma": 0.0,
            "theta_inr_per_day": 0.0,
            "vega_inr_per_vol_pt": 0.0,
            "delta_inr_per_1pct": 0.0,
        }
        priced = 0
        now_ist = self._current_ist() or datetime.now(IST)
        sess_minutes = self.policy.get_session_minutes(now_ist.date())
        for t in open_trades:
            under = str(t.get("underlying") or "").upper()
            spot = float(spots.get(under) or 0.0)
            if spot <= 0:
                continue
            long_sym = str(t.get("symbol") or "").upper()
            meta = self._resolve_contract_meta(under, long_sym)
            dte = effective_dte_days(
                meta.get("dte_days"), now_ist=self._current_ist(), session_minutes=sess_minutes
            )
            t_yr = max(0.02, float(dte)) / 365.0
            direction = "PE" if "PE" in str(t.get("direction") or "").upper() else "CE"
            qty = int(t.get("quantity") or 0)
            if qty <= 0:
                continue
            leg_priced = False
            strike = parse_option_strike(long_sym)
            lq = quotes.get(long_sym) or {}
            px = float(lq.get("mark") or lq.get("ltp") or lq.get("bid") or 0.0)
            if strike > 0 and px > 0:
                iv = FrontierAnalyticsEngine.solve_effective_iv(
                    px, spot, strike, max(0.02, float(dte)), direction, default_iv=0.0
                ) or 0.14
                add = leg_exposure(
                    spot=spot, strike=strike, t_years=t_yr, iv=iv,
                    option_type=direction, quantity=qty, side=1,
                )
                for k in net:
                    net[k] += add[k]
                leg_priced = True
            short_sym = t.get("short_contract")
            if leg_priced and short_sym:
                s_strike = parse_option_strike(str(short_sym))
                sq = quotes.get(str(short_sym).upper()) or {}
                s_px = float(sq.get("ask") or sq.get("mark") or sq.get("ltp") or 0.0)
                if s_strike > 0 and s_px > 0:
                    iv_s = FrontierAnalyticsEngine.solve_effective_iv(
                        s_px, spot, s_strike, max(0.02, float(dte)), direction, default_iv=0.0
                    ) or 0.14
                    sub = leg_exposure(
                        spot=spot, strike=s_strike, t_years=t_yr, iv=iv_s,
                        option_type=direction, quantity=qty, side=-1,
                    )
                    for k in net:
                        net[k] += sub[k]
            if leg_priced:
                priced += 1
        out: Dict[str, Any] = {
            "status": "OK" if priced else "UNAVAILABLE",
            "positions_priced": priced,
            "net_delta": round(net["delta"], 2),
            "net_gamma": round(net["gamma"], 6),
            "net_theta_inr_per_day": round(net["theta_inr_per_day"], 2),
            "net_vega_inr_per_vol_pt": round(net["vega_inr_per_vol_pt"], 2),
            "net_delta_inr_per_1pct": round(net["delta_inr_per_1pct"], 2),
        }
        if net["delta_inr_per_1pct"] > 0:
            out["bias"] = "LONG_DELTA"
        elif net["delta_inr_per_1pct"] < 0:
            out["bias"] = "SHORT_DELTA"
        else:
            out["bias"] = "FLAT"
        return out

    def _live_mark_for_trade(
        self,
        trade: Dict[str, Any],
        *,
        open_trades: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[float, Optional[float]]:
        long_sym = str(trade["symbol"]).upper()
        short_sym = str(trade.get("short_contract") or "").upper() or None
        syms = [long_sym] + ([short_sym] if short_sym else [])
        quotes: Dict[str, Any] = {}
        try:
            quotes = dict(self.feed.fetch_contract_quotes(syms) or {})
        except Exception:
            quotes = {}
        missing = [s for s in syms if not quotes.get(s)]
        if missing:
            try:
                retry_q = self.feed.fetch_contract_quotes(missing) or {}
                quotes.update(retry_q)
            except Exception:
                pass

        marks_path = self._marks_cache_path()
        mem_cache = getattr(self, "_last_known_marks", None)
        if mem_cache is None:
            mem_cache = {}
            self._last_known_marks = mem_cache
        cur_open = open_trades if open_trades is not None else (self.ledger.get_open_trades() or [trade])
        fb_marks = (
            load_last_known_marks_for_trades(cur_open, mem_cache=mem_cache, path=marks_path)
            if marks_path is not None
            else dict(mem_cache)
        )
        mark, short_mark = resolve_trade_mark_from_quotes(trade, quotes, last_known_marks=fb_marks)
        has_all_legs = bool(quotes.get(long_sym)) and (not short_sym or bool(quotes.get(short_sym)))
        if has_all_legs:
            if marks_path is not None:
                sync_last_known_marks_cache(cur_open, quotes, mem_cache=mem_cache, path=marks_path)
            elif trade.get("trade_id") is not None and mark > 0.0:
                mem_cache[int(trade["trade_id"])] = (float(mark), float(short_mark) if short_mark is not None else None)
        else:
            tid = int(trade.get("trade_id") or 0)
            src = "LAST_KNOWN_MARK" if tid in fb_marks else "ENTRY_FALLBACK"
            append_alert(
                "WARN",
                "MISSING_EXIT_QUOTE_FALLBACK",
                f"Live quote missing on manage_position for #{tid} {long_sym}; using {src} mark ₹{mark:.2f}",
                {"trade_id": tid, "symbol": long_sym, "mark": mark, "source": src},
            )
        return mark, short_mark

    def manage_position(
        self,
        trade_id: int,
        action: str,
        new_sl: Optional[float] = None,
        exit_lots: Optional[int] = None,
        reason: str = "",
        new_spot_sl: Optional[float] = None,
    ) -> Dict[str, Any]:
        self._sync_policy_and_broker()
        act = str(action or "").upper().strip()
        if act not in ("TRAIL_SL", "PARTIAL_BOOK", "BOOK_PROFIT", "EXIT"):
            return {"status": "REJECTED", "reason": f"UNSUPPORTED_ACTION:{act}"}

        with trade_action_lock(self.ledger.db_path, int(trade_id)):
            open_trades = self.ledger.get_open_trades()
            trade = next((t for t in open_trades if int(t["trade_id"]) == int(trade_id)), None)
            if not trade:
                return {"status": "REJECTED", "reason": f"OPEN_TRADE_NOT_FOUND:{trade_id}"}

            mark, short_mark = self._live_mark_for_trade(trade, open_trades=open_trades)
            clock = evaluate_session_clock(self.policy, now_ist=self._current_ist())
            exit_kw: Dict[str, Any] = dict(
                trade=trade,
                mark=mark,
                action=act,
                reason=reason or f"Master {act}",
                regime=clock["expiry_regime"],
                exit_lots=exit_lots,
                new_sl=round_nse_tick(float(new_sl)) if new_sl is not None else None,
                short_mark=short_mark,
                new_spot_sl=round_nse_tick(float(new_spot_sl)) if new_spot_sl is not None else None,
            )
            try:
                sig = inspect.signature(self.broker.execute_exit)
                if "exit_ts" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                ):
                    exit_kw["exit_ts"] = clock.get("now_ist")
            except (TypeError, ValueError):
                pass
            res = self.broker.execute_exit(**exit_kw)
            if str(res.get("status") or "").upper() == "CLOSED":
                marks_path = self._marks_cache_path()
                if marks_path is not None:
                    sync_last_known_marks_cache(
                        self.ledger.get_open_trades(),
                        {},
                        mem_cache=getattr(self, "_last_known_marks", None),
                        path=marks_path,
                        prune_closed=True,
                    )
            return res

    def log_stand_aside(
        self,
        reason: str,
        symbol: str = "",
        regime: Optional[str] = None,
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        clock = evaluate_session_clock(self.policy, now_ist=self._current_ist())
        did = self.ledger.log_cio_decision(
            action="STAND_ASIDE",
            reasoning=reason,
            underlying=symbol.upper().strip() if symbol else None,
            regime=regime or clock["expiry_regime"],
            context=context or {},
        )
        return {"status": "LOGGED_STAND_ASIDE", "decision_id": did, "symbol": symbol.upper().strip() if symbol else None, "reason": reason}

    # ------------------------------------------------------------------
    # 8. Live Portfolio Valuation
    # ------------------------------------------------------------------
    def get_portfolio_status(self) -> Dict[str, Any]:
        open_trades = self.ledger.get_open_trades()
        spot_underlyings = list(dict.fromkeys(t["underlying"] for t in open_trades if t.get("underlying")))
        mtm = self._compute_open_trades_pnl_and_capital(open_trades)
        quotes = mtm["quotes"]
        spots = self.feed.fetch_spot_ltps(spot_underlyings) if spot_underlyings else {}

        enriched: List[Dict[str, Any]] = []
        for t in open_trades:
            tid = int(t["trade_id"])
            entry_p = float(t["entry_price"])
            qty = int(t["quantity"])
            mark = mtm["marks_by_trade_id"][tid]
            unr = round((mark - entry_p) * qty, 2)
            trail_ctx = None
            if hasattr(self.broker, "compute_trail_context"):
                try:
                    trail_ctx = self.broker.compute_trail_context(t, mark, quotes=quotes)
                except Exception:
                    trail_ctx = None
            item = {
                **t,
                "live_mark": round(mark, 2),
                "live_spot": spots.get(t["underlying"]),
                "unrealized_pnl_inr": unr,
                "unrealized_pct": round(((mark - entry_p) / max(0.05, entry_p)) * 100.0, 2),
            }
            if trail_ctx is not None:
                item["trailing_guidance"] = trail_ctx
            item["position_math"] = self._position_math(
                t, mark, trail_ctx, spots.get(t["underlying"]), quotes=quotes
            )
            enriched.append(item)

        from execution.trade.armed_exits import list_exits
        from execution.trade.armed_triggers import list_triggers
        active_triggers = list_triggers(active_only=True)
        open_tid_set = {int(t["trade_id"]) for t in open_trades if t.get("trade_id")}
        active_exits = list_exits(active_only=True, open_trade_ids=open_tid_set)
        book_risk_inr = round(sum(open_risk_inr(t) for t in open_trades), 2)
        book_greeks = self._book_greeks(open_trades, quotes, spots)
        summary = self.ledger.get_summary()
        today_realized = self.ledger.get_today_pnl(date_str=self._session_date_str())
        total_unr = mtm["total_unrealized_pnl_inr"]
        capital_used = mtm["capital_deployed_inr"]
        combined_pnl = round(today_realized + total_unr, 2)
        drawdown_limit = round(-float(self.policy.daily_loss_limit_inr), 2)
        streak = self.ledger.get_today_loss_streak(now_dt=self._current_ist())

        return {
            "venue": self.policy.target_venue,
            "open_trades": enriched,
            "total_unrealized_pnl_inr": total_unr,
            "today_realized_pnl_inr": today_realized,
            "combined_daily_pnl_inr": combined_pnl,
            "drawdown_halted": combined_pnl <= drawdown_limit,
            "today_consecutive_losses": streak["consecutive_losses"],
            "minutes_since_last_loss": streak["minutes_since_last_loss"],
            "cooldown_active": bool(streak["cooldown_active"] or combined_pnl <= round(drawdown_limit * 0.5, 2)),
            "capital_deployed_inr": capital_used,
            "remaining_budget_inr": round(max(0.0, self.policy.demat_budget_inr - capital_used), 2),
            "book_risk": {
                "open_risk_inr": book_risk_inr,
                "daily_loss_limit_inr": round(float(self.policy.daily_loss_limit_inr), 2),
                "remaining_risk_inr": round(max(0.0, float(self.policy.daily_loss_limit_inr)
                    - max(0.0, -float(self.ledger.get_today_pnl(date_str=self._session_date_str()) or 0.0))
                    - book_risk_inr), 2),
                "open_risk_pct_of_limit": round(
                    book_risk_inr / max(1.0, float(self.policy.daily_loss_limit_inr)) * 100.0, 2
                ),
            },
            "portfolio_greeks": book_greeks,
            "active_armed_triggers": len(active_triggers),
            "armed_triggers": active_triggers,
            "active_armed_exits": len(active_exits),
            "armed_exits": active_exits,
            "recent_decisions": self.ledger.get_recent_cio_decisions(limit=8),
            "ledger_summary": summary,
        }

    # ------------------------------------------------------------------
    # 9. Concise Agent-Readable Formatters
    # ------------------------------------------------------------------
    @staticmethod
    def _format_morning_prep(prep: Dict[str, Any]) -> str:
        telemetry = prep.get("telemetry", {})
        s = prep.get("session", {})
        cands = prep.get("varuma", {}).get("candidates") or []
        lines = [
            f"=== MORNING PREP ({s.get('date_ist')} {s.get('hhmm_ist')} IST | {s.get('expiry_regime')}) ===",
            f"Telemetry Macro: {telemetry.get('macro_regime')} | VIX: {telemetry.get('india_vix')} | Nifty: {telemetry.get('nifty_ltp')} | BNF: {telemetry.get('banknifty_ltp')} | Open Symbols: {telemetry.get('open_symbols')}",
            f"Top Varuma Candidates ({len(cands)}): " + ", ".join(f"{c['symbol']}({c.get('direction')},{c.get('conviction_score')})" for c in cands[:6]),
            f"Screener Top ({len(prep.get('screener', {}).get('top_candidates') or [])}): " + ", ".join(str(x.get('symbol')) for x in (prep.get('screener', {}).get('top_candidates') or [])[:6]),
        ]
        dp = prep.get("dhan_pro") or {}
        mv = dp.get("market_movers") or {}
        if mv.get("gainers") or mv.get("losers"):
            g_s = ", ".join(f"{x.get('symbol')}({x.get('chg_pct'):+}%)" for x in (mv.get("gainers") or [])[:4])
            l_s = ", ".join(f"{x.get('symbol')}({x.get('chg_pct'):+}%)" for x in (mv.get("losers") or [])[:4])
            lines.append(f"Dhan FNO Movers: Up=[{g_s}] | Down=[{l_s}]")
        news = dp.get("news_headlines") or []
        if news:
            lines.append("Dhan News: " + " | ".join(str(n.get("title"))[:70] for n in news[:3]))
        return "\n".join(lines)

    @staticmethod
    def _format_briefing(b: Dict[str, Any]) -> str:
        s = b["session"]
        dm = b["telemetry_macro"]
        mb = b["market_breadth"]
        ps = b["portfolio_summary"]
        ad_d15 = mb.get("ad_delta_15m")
        ad_tag = f" d15={ad_d15:+.2f}" if ad_d15 is not None else ""
        ofi_val = dm.get("nifty_fut_ofi_z")
        fut_imb = dm.get("dhan_fut_depth_imb")
        cks_val = dm.get("dhan_fut_cks_ofi")
        ofi_s = f" | FutOFI={ofi_val}" if ofi_val is not None else ""
        fimb_s = f" FutImb={fut_imb:+.2f}" if fut_imb is not None else ""
        cks_s = f" CKS={cks_val:+.2f}" if cks_val is not None else ""
        lines = [
            f"=== TRADER BRIEFING ({s['hhmm_ist']} IST | {s['phase']} | EOD={s['eod_square_off_hhmm']}) ===",
            f"Macro: Nifty {dm['nifty_ltp']} | BNF {dm['banknifty_ltp']} | VIX {dm['india_vix']} | Regime {dm['macro_regime']} | Breadth {mb['advances']}A/{mb['declines']}D (AD={mb['ad_ratio']}{ad_tag}){ofi_s}{fimb_s}{cks_s}",
            f"Book: Open={ps['open_count']} | Unrealized=₹{ps['unrealized_pnl']} | Today Realized=₹{ps['today_realized_pnl']} | Triggers={ps['active_triggers']} | Alerts={ps['unread_alerts']}",
        ]
        gen = b.get("six_generals") or {}
        if gen.get("regime"):
            d15 = gen.get("delta_15m_pct")
            d15_s = f", d15m={d15:+.2f}% {gen.get('turning', '')}" if d15 is not None else ""
            lines.append(
                f"6 Generals (~42% NIFTY): {gen.get('regime')} ({gen.get('weighted_avg_chg_pct', 0.0):+0.2f}% | VWAP: {gen.get('above_vwap_count')}{d15_s})"
            )
        rr = b.get("regime_route") or {}
        if isinstance(rr, dict) and rr.get("stand_aside"):
            lines.append(f"RegimeGate: {rr.get('reason_code')} ({rr.get('detail')})")
        mfn = b.get("money_flowing_now") or {}
        if mfn.get("flowing_in") or mfn.get("flowing_out"):
            in_s = ", ".join(f"{x['sector']}({(x.get('delta_15m_pct') if x.get('delta_15m_pct') is not None else x.get('delta_5m_pct')):+.2f}%)" for x in (mfn.get("flowing_in") or []))
            out_s = ", ".join(f"{x['sector']}({(x.get('delta_15m_pct') if x.get('delta_15m_pct') is not None else x.get('delta_5m_pct')):+.2f}%)" for x in (mfn.get("flowing_out") or []))
            lines.append(f"FlowingNow: IN=[{in_s or '-'}] | OUT=[{out_s or '-'}]")
        sec = b.get("sector_heatmap") or {}
        if sec:
            sec_strs = [f"{k}: {v['bias']} ({v['avg_chg_pct']:+}%, ₹{v['turnover_cr']}Cr)" for k, v in sec.items()]
            lines.append("Sectors: " + " | ".join(sec_strs))
        live_idx = ((b.get("nse_live_indices") or {}).get("data") or [])
        if live_idx:
            movers = sorted(
                [x for x in live_idx if isinstance(x, dict) and x.get("percentChange") is not None],
                key=lambda x: abs(float(x.get("percentChange") or 0.0)),
                reverse=True,
            )[:5]
            if movers:
                lines.append(
                    "NSE Live Sectors: "
                    + " | ".join(f"{m.get('index', '?')} {float(m.get('percentChange') or 0.0):+.2f}%" for m in movers)
                )
        for bucket_name, items in (
            ("COILED_READY", b.get("coiled_ready") or []),
            ("FLOW_BREAKOUT", b.get("flow_breakouts") or []),
            ("TRAP_REVERSAL", b.get("trap_reversals") or []),
            ("EMA_PULLBACK", b.get("ema_pullbacks") or []),
        ):
            if items:
                lines.append(f"-- {bucket_name} --")
                for st in items[:4]:
                    rec = (st.get("contracts", {}).get("recommended") or [{}])[0]
                    sens = st.get("sensibull") or {}
                    tech = st.get("technicals") or {}
                    gex = st.get("gex_nuvama") or {}
                    er_s = f" ER={tech.get('efficiency_ratio')}" if tech.get("efficiency_ratio") is not None else ""
                    rviv_s = f" RV/IV={gex.get('rv_iv_ratio')}" if gex.get("rv_iv_ratio") is not None else ""
                    place = st.get("entry_placement") or {}
                    inr_part = f"/₹{place['overpay_inr_per_lot']:.0f}" if place.get("overpay_inr_per_lot") is not None else ""
                    place_s = (
                        f" Place={place.get('verdict')} dATR={place.get('d_atr')}"
                        f"/{place.get('max_distance_atr')} overpay={place.get('overpay_pct')}%{inr_part}"
                        if place.get("verdict")
                        else ""
                    )
                    re_s = (
                        f" RE=₹{st['remaining_edge_shadow'].get('remaining_edge_inr')}"
                        if isinstance(st.get("remaining_edge_shadow"), dict) and st["remaining_edge_shadow"].get("remaining_edge_inr") is not None
                        else ""
                    )
                    tm_s = (
                        f" Timing={st['entry_timing_shadow'].get('timing_hint')}"
                        if isinstance(st.get("entry_timing_shadow"), dict) and st["entry_timing_shadow"].get("timing_hint")
                        else ""
                    )
                    lines.append(
                        f"  {st['symbol']} [{st['bias']}] score={st['score']} spot={st['spot']} ({st['chg_pct']:+}%) "
                        f"W_atr={tech.get('ribbon_width_atr')} Zvw={tech.get('z_vwap')}{er_s}{rviv_s}{place_s}{re_s}{tm_s} "
                        f"GEX={gex.get('gex_regime')} Walls={sens.get('put_wall')}/{sens.get('call_wall')} "
                        f"Best={rec.get('tradingsymbol','-')} @₹{rec.get('premium','-')} (3xHurdle={rec.get('hurdle_3x_pts','-')})"
                    )
        return "\n".join(lines)

    @staticmethod
    def _format_symbol_inspection(st: Dict[str, Any]) -> str:
        if st.get("status") == "OFFLINE_NO_LIVE_FEED":
            sym = st.get("symbol", "UNKNOWN")
            msg = st.get("message", "Offline")
            lines = [
                f"=== INSPECT {sym} (OFFLINE / NO LIVE FEED) ===",
                f"Status: {msg}",
                f"Book Collision: {st.get('book_collision', False)}",
            ]
            sc = st.get("screener") or {}
            if sc:
                lines.append(f"Screener: Sector={sc.get('sector')} | IndPE={sc.get('industry_pe')} | PEG={sc.get('peg_ratio')} | PromoterHold={sc.get('promoter_holding')}%")
            nse = st.get("nse_mcp") or {}
            if nse and nse.get("quote"):
                q = nse["quote"]
                lines.append(f"NSE Quote: PrevClose={q.get('prev_close')} | 52W_High={q.get('week52_high')} | 52W_Low={q.get('week52_low')}")
            return "\n".join(lines)

        barriers = st.get("spot_barriers", {})
        sens = st.get("sensibull") or {}
        gex = st.get("gex_nuvama") or {}
        tech = st.get("technicals") or {}
        ivr_str = f", IVR={gex.get('ivr_label')}" if gex.get("ivr_label") not in (None, "", "UNKNOWN") else ""
        lines = [
            f"=== INSPECT {st.get('symbol')} ({st.get('setup_type')} | Bias={st.get('bias')} | Score={st.get('score')}) ===",
            f"Spot: {st.get('spot')} ({st.get('chg_pct', 0.0):+}%) | VWAP: {st.get('vwap')} | 5m ATR: {st.get('atr_5m')} | 15m ATR: {st.get('atr_15m')} | Lot: {st.get('lot_size')} | DTE_trading: {st.get('trading_days_to_expiry')} | EffDTE: {st.get('effective_dte_days')} | DeliveryBan: {st.get('delivery_blocked')}",
            f"Coiled Barriers: CE>{barriers.get('ce_trigger')} | PE<{barriers.get('pe_trigger')} | SpotSL={barriers.get('spot_sl_hint')} | W_atr={tech.get('ribbon_width_atr')} | Z_vwap={tech.get('z_vwap')} | ER={tech.get('efficiency_ratio')} | VWAP_Aligned={tech.get('vwap_aligned')}",
            f"Sensibull/GEX: PutWall={sens.get('put_wall')} ({sens.get('put_headroom_atr')}ATR) | CallWall={sens.get('call_wall')} ({sens.get('call_headroom_atr')}ATR) | MaxPain={sens.get('max_pain')} | PCR={sens.get('pcr')} | GEX={gex.get('net_gex_crores')}Cr ({gex.get('gex_regime')}) | RV/IV={gex.get('rv_iv_ratio')} (IV={gex.get('atm_iv')}{ivr_str}) | SessVRP={gex.get('session_vrp_ratio')} ({gex.get('session_vrp_regime')})",
        ]
        sc_raw = st.get("screener") or {}
        sc_box = sc_raw.get("symbol_match") or sc_raw.get("company_snapshot") or sc_raw
        if isinstance(sc_box, dict) and (sc_box.get("risk_bucket") or sc_box.get("bot_score") is not None):
            sc_age = sc_box.get("age_hours")
            age_s = f"{sc_age:.1f}h" if isinstance(sc_age, (int, float)) else "?"
            stale_s = " STALE" if sc_box.get("is_stale") else ""
            orig_s = "DirectPy" if sc_box.get("data_origin") == "DIRECT_PYTHON_SCREENER" else "Screener"
            flags_s = f" flags={','.join(sc_box['risk_flags'])}" if sc_box.get("risk_flags") else ""
            warns_s = f" warn={'; '.join((sc_box.get('warnings') or [])[:2])}" if sc_box.get("warnings") else ""
            lines.append(
                f"Screener ({orig_s}, age={age_s}{stale_s}): {sc_box.get('risk_bucket', 'UNKNOWN')} "
                f"(score={sc_box.get('bot_score')}){flags_s}{warns_s}"
            )
            live_news = sc_raw.get("live_news") or sc_box.get("live_news") or []
            if live_news:
                top_headlines = "; ".join(str(n.get("title") or "")[:90] for n in live_news[:2] if isinstance(n, dict))
                if top_headlines:
                    lines.append(f"LiveNews (RSS/Dhan): {top_headlines}")
        dhan_box = st.get("dhan") or {}
        if dhan_box:
            enr = dhan_box.get("enrichment") or {}
            d20 = dhan_box.get("depth_20") or {}
            d_parts = [f"Src={dhan_box.get('data_source', 'kite')}"]
            if enr.get("spot_skew_pct") is not None:
                d_parts.append(f"SpotSkew={enr['spot_skew_pct']}%")
            if enr.get("oi_change_hydrated"):
                d_parts.append(f"HydratedOI={enr['oi_change_hydrated']}")
            if d20:
                cks_s = f" CKS={d20['cks_ofi_norm']:+.2f}" if d20.get("cks_ofi_norm") is not None else ""
                pb = d20.get("pulled_bid_ratio")
                pa = d20.get("pulled_ask_ratio")
                spoof_s = (
                    f" PullB={pb:.2f}/A={pa:.2f}"
                    if (pb is not None and pa is not None and (float(pb) >= 0.45 or float(pa) >= 0.45))
                    else ""
                )
                d_parts.append(
                    f"Depth20: Imb20={d20.get('l2_imb_20')} (Top5={d20.get('l2_imb_5')}) "
                    f"Bid20={d20.get('bid_qty20')} Ask20={d20.get('ask_qty20')}{cks_s}{spoof_s}"
                )
                dbw = d20.get("deep_bid_wall") or {}
                daw = d20.get("deep_ask_wall") or {}
                if dbw or daw:
                    d_parts.append(
                        f"DeepWalls={dbw.get('price', '-') }x{dbw.get('quantity', '-')}/{daw.get('price', '-') }x{daw.get('quantity', '-')}"
                    )
            lines.append("DhanPro: " + " | ".join(d_parts))
        place = st.get("entry_placement") or {}
        if place.get("verdict"):
            inr_txt = f" (₹{place['overpay_inr_per_lot']:.0f}/lot" if place.get("overpay_inr_per_lot") is not None else ""
            if inr_txt and place.get("overpay_risk_frac") is not None:
                inr_txt += f", {float(place['overpay_risk_frac']) * 100.0:.1f}% risk)"
            elif inr_txt:
                inr_txt += ")"
            lines.append(
                f"Entry Placement: {place.get('verdict')} | shape={place.get('shape')} "
                f"dATR={place.get('d_atr')} (cap {place.get('max_distance_atr')}) | "
                f"leg extreme={place.get('extreme')} | premium now={place.get('premium')} "
                f"vs at-extreme={place.get('premium_at_extreme')} (overpay {place.get('overpay_pct')}%{inr_txt}) | "
                f"bars_since_extreme={place.get('bars_since_extreme')} | {','.join(place.get('reasons') or []) or 'none'}"
            )
        shadow_bits: List[str] = []
        re_sh = st.get("remaining_edge_shadow") or {}
        if re_sh.get("remaining_edge_inr") is not None:
            shadow_bits.append(f"RE=₹{re_sh['remaining_edge_inr']:.0f}(m_eff={re_sh.get('m_eff_pts')}pts)")
        fp_sh = st.get("flow_predictor_shadow") or {}
        if fp_sh:
            shadow_bits.append(
                f"FlowP_up={fp_sh.get('p_up_unclipped')}(alphaEff={fp_sh.get('effective_alpha_drift')}/sh={fp_sh.get('shadow_alpha_drift')})"
            )
        tm_sh = st.get("entry_timing_shadow") or {}
        if tm_sh:
            shadow_bits.append(
                f"Timing={tm_sh.get('timing_hint')}(pb={tm_sh.get('pullback_depth_pts')}pts,spitzer={tm_sh.get('spitzer_recommended_polls')})"
            )
        if shadow_bits:
            lines.append("ShadowAnalytics: " + " | ".join(shadow_bits))
        sg_sh = st.get("score_strike_grid_shadow") or []
        if isinstance(sg_sh, list) and sg_sh:
            top_g = ", ".join(
                f"{g.get('tradingsymbol')}@₹{g.get('ask')}:J=₹{g.get('j_score_inr')}(x{g.get('affordable_lots')})"
                for g in sg_sh[:2]
            )
            lines.append(f"StrikeGrid(shadow): {top_g}")
        sc_plan = st.get("scalp_plan") or {}
        if isinstance(sc_plan, dict) and sc_plan.get("scalp_target") is not None:
            w_tag = " [WALL_BOXED]" if sc_plan.get("scalp_wall_boxed") else (" [WALL_CAPPED]" if sc_plan.get("scalp_wall_capped") else "")
            gb_tag = f" | AutoExit(giveback@+₹{sc_plan['scalp_giveback_activate_inr']:.0f})" if sc_plan.get("scalp_giveback_activate_inr") else ""
            lines.append(
                f"ScalpPlan: Tgt=₹{sc_plan['scalp_target']} (+₹{sc_plan['scalp_net_profit_inr']:.0f} net, {sc_plan['scalp_r_multiple']}R, +{sc_plan['scalp_gain_pct']}%{w_tag}) "
                f"| RunnerTgt=₹{sc_plan['runner_target']} (+₹{sc_plan['runner_net_profit_inr']:.0f}){gb_tag}"
            )
        for c in (st.get("contracts", {}).get("recommended") or [])[:2]:
            lines.append(
                f"  Opt {c['tradingsymbol']} ({c['moneyness']}): ask=₹{c['premium']} spread={c['spread_pct']}% IV={c['iv']} Δ={c['delta']} 1Lot=₹{c['ticket_1lot_inr']} 3xHurdle={c['hurdle_3x_pts']}pts"
            )
        sp = (st.get("contracts") or {}).get("vertical_spread_hint")
        if sp and sp.get("friction_to_debit_pct") is not None:
            margin_note = (
                f" EstMargin=₹{sp['estimated_margin_1lot_inr']:.0f}"
                + (f" (+₹{sp['expiry_elm_surcharge_inr']:.0f} 0DTE_ELM)" if sp.get("expiry_elm_surcharge_inr") else "")
                if sp.get("estimated_margin_1lot_inr") is not None
                else ""
            )
            lines.append(
                f"  SpreadHint {sp['long_contract']} / -{sp['short_contract']}: netDebit=₹{sp['net_debit']} (1Lot=₹{sp['net_ticket_1lot_inr']}{margin_note}) 4LegFric=₹{sp.get('friction_4leg_inr')} ({sp.get('friction_to_debit_pct')}% of debit)"
            )
        return "\n".join(lines)


_DEFAULT_COCKPIT: Optional[TraderCockpit] = None


def get_cockpit() -> TraderCockpit:
    global _DEFAULT_COCKPIT
    if _DEFAULT_COCKPIT is None:
        _DEFAULT_COCKPIT = TraderCockpit()
    return _DEFAULT_COCKPIT
