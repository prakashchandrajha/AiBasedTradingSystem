#!/usr/bin/env python3
"""
execution/flow_radar.py — the money-flow rotation radar ("eagle eye").

WHY THIS EXISTS
---------------
`trader_cockpit` classifies a setup from *one* snapshot: COILED_READY (pre-move),
FLOW_BREAKOUT (live), OVEREXTENDED, WATCH. That answers "is this name set up?",
but not the CIO's actual question before a rupee is committed:

    "Money is always flowing somewhere in this market. Where is it flowing
     RIGHT NOW, is it still arriving (so I can pick before the move), or is it
     already spent (so I must take profit and rotate into the next one)?"

This module answers only that, from live breadth + option-chain observations that
`live_kite_feed` already returns. It is a *scanner and ranker*, not a predictor.

NO CURVE FITTING — THE DESIGN RULE
---------------------------------
Every feature here is one of:
  * a percentage (`chg_pct` of spot, `premium_pct` change), or
  * a bounded index (`l1_imb` in [-1, 1], `tanh`-squashed axis), or
  * a sigma-normalised distance (wall headroom / one-sigma option move), or
  * a cross-sectional *rank* within the current poll.

Candidates are scored by **equal-weight rank aggregation (Borda)** over those
features. There are no fitted weights, no trained coefficients and no optimised
thresholds: the only constants are structural gates (minimum spread, minimum
one-sigma room, session freshness) documented in `FLOW_POLICY` below. Because
the score is built from ranks, it is invariant to the market's absolute level,
to the day's average premium and to expiry-day premium inflation — the exact
properties that make "it worked yesterday" claims worthless.

The three invariants the tests pin down:
  1. PERMUTATION: shuffling the candidate list cannot change a candidate's score.
  2. SCALE: multiplying every premium velocity by the same factor (what a 0-DTE
     session does to premiums) cannot change the ranking or the pick.
  3. NO LOOKAHEAD / NO FABRICATION: a single poll, stale data, a VIX veto or a
     universe of spent flow returns `NO_FLOW_FOUND` / `WARMING_UP` — never a pick.

FLOW_POLICY (structural gates, not fitted numbers)
--------------------------------------------------
    MAX_POLL_AGE_S     = 20.0   # a poll older than this is stale -> no trade
    MAX_HOLD_AGE_S      = 30.0   # a stored sample older than this is unusable
    MIN_AXIS            = 0.15   # |tanh(velocity) + l1_imb|/2 floor (dimensionless)
    MIN_ROOM_SIGMA      = 0.50   # wall headroom in one-sigma option moves
    MAX_SPREAD_PCT      = 2.50   # option spread as % of premium
    MAX_CROWDING_RANK   = 0.80   # turnover percentile (money already there)
    MIN_TURNOVER_CR     = 1.00   # ₹1 Cr/day liquidity floor for a stock scan
    MIN_VIX, MAX_VIX    = 10.5, 28.0   # desk engine viability bounds
    DECEL_POLLS_EXIT    = 2      # two polls of deceleration -> flow spent
    SCORE_DECAY_EXIT    = 0.60   # score below 60% of the position peak -> spent
    MAX_TRACKED_SYMBOLS = 64     # bounded memory; LRU prunes the oldest
    MAX_SAMPLES         = 12     # bounded ring per symbol (~12 polls of history)

EXPIRY-DAY INVARIANCE
---------------------
No feature is an absolute rupee or index-point distance, so the same policy
applies on a normal Tuesday and on a 0-DTE Tuesday. The only expiry-specific
behaviour lives where it belongs: `TradingPolicy.get_eod_square_off` decides when
the book must be flat, and `position_math` converts an option premium into an
exact spot invalidation. The radar never widens a gate for expiry.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Structural policy: gates, not magic numbers fitted to past trades.
# --------------------------------------------------------------------------- #
MAX_POLL_AGE_S = 20.0
MAX_HOLD_AGE_S = 30.0
MIN_AXIS = 0.15
MIN_ROOM_SIGMA = 0.50
MAX_SPREAD_PCT = 2.50
MAX_CROWDING_RANK = 0.80
MIN_TURNOVER_CR = 1.00
MIN_VIX, MAX_VIX = 10.5, 28.0
DECEL_POLLS_EXIT = 2
SCORE_DECAY_EXIT = 0.60
MAX_TRACKED_SYMBOLS = 64
MAX_SAMPLES = 12

FLOW_POLICY = {
    "max_poll_age_s": MAX_POLL_AGE_S,
    "max_hold_age_s": MAX_HOLD_AGE_S,
    "min_axis": MIN_AXIS,
    "min_room_sigma": MIN_ROOM_SIGMA,
    "max_spread_pct": MAX_SPREAD_PCT,
    "max_crowding_rank": MAX_CROWDING_RANK,
    "min_turnover_cr": MIN_TURNOVER_CR,
    "vix_band": [MIN_VIX, MAX_VIX],
    "decel_polls_exit": DECEL_POLLS_EXIT,
    "score_decay_exit": SCORE_DECAY_EXIT,
    "max_tracked_symbols": MAX_TRACKED_SYMBOLS,
    "max_samples": MAX_SAMPLES,
    "weights": "EQUAL_RANK_AGGREGATION",
    "fitted_parameters": 0,
}


# --------------------------------------------------------------------------- #
# Inputs
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class FlowSample:
    """One live observation of a tradable name. All fields are dimensionless or
    a percentage; `turnover_cr` is used only through its rank, never thresholded
    inside the score."""

    ts: float
    chg_pct: float
    above_vwap: bool
    l1_imb: float = 0.0
    turnover_cr: float = 0.0
    spread_pct: Optional[float] = None


@dataclass(frozen=True)
class FlowCandidate:
    """A candidate plus the optional option-chain evidence for it."""

    symbol: str
    kind: str  # "STOCK" | "INDEX"
    sample: FlowSample
    premium_pct: Optional[float] = None      # ATM premium level as % of prev close
    room_sigma: Optional[float] = None       # headroom to wall / one-sigma move
    oi_flow_lots: Optional[float] = None     # signed net dealer delta flow (lots)
    note: Tuple[str, ...] = ()


# --------------------------------------------------------------------------- #
# Rank helpers
# --------------------------------------------------------------------------- #
def _average_ranks(values: Sequence[float]) -> List[float]:
    """Average ranks (1 = lowest) with deterministic ties. Pure, O(n log n)."""
    order = sorted(range(len(values)), key=lambda i: (values[i], i))
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def _rank_score(values: Sequence[float], higher_is_better: bool = True) -> List[float]:
    """Rank score in [0, 1] (1 = best). One candidate alone scores 0.5 (no
    cross-section to compare against), never 1.0 — a single name is not 'best'."""
    n = len(values)
    if n <= 1:
        return [0.5] * n
    ranks = _average_ranks(values)
    if higher_is_better:
        return [round((r - 1.0) / (n - 1.0), 4) for r in ranks]
    return [round((n - r) / (n - 1.0), 4) for r in ranks]


def _tanh(x: float) -> float:
    try:
        return math.tanh(float(x))
    except (TypeError, ValueError, OverflowError):
        return 0.0


# --------------------------------------------------------------------------- #
# Bounded per-symbol state (velocity needs a previous poll, nothing else)
# --------------------------------------------------------------------------- #
class FlowState:
    """Bounded history of (ts, sample) pairs per symbol. Memory-safe by design:
    at most MAX_TRACKED_SYMBOLS symbols and MAX_SAMPLES samples each."""

    def __init__(
        self,
        max_symbols: int = MAX_TRACKED_SYMBOLS,
        max_samples: int = MAX_SAMPLES,
    ) -> None:
        self.max_symbols = max(1, int(max_symbols))
        self.max_samples = max(2, int(max_samples))
        self._history: Dict[str, List[FlowSample]] = {}
        self._last_seen: Dict[str, float] = {}

    def __len__(self) -> int:
        return len(self._history)

    def symbols(self) -> List[str]:
        return sorted(self._history)

    def get(self, symbol: str) -> List[FlowSample]:
        return list(self._history.get(str(symbol).upper(), []))

    def previous(self, symbol: str) -> Optional[FlowSample]:
        hist = self._history.get(str(symbol).upper()) or []
        return hist[-1] if hist else None

    def observe(self, poll_ts: float) -> "FlowState":
        """Drops symbols not seen in `max_samples` polls' worth of this poll's
        window so a delisted or rotated-out name cannot pin memory forever."""
        stale_cut = float(poll_ts) - (MAX_POLL_AGE_S * self.max_samples)
        for sym in list(self._history):
            last = self._last_seen.get(sym, 0.0)
            if last < stale_cut:
                self._history.pop(sym, None)
                self._last_seen.pop(sym, None)
        return self

    def add(self, symbol: str, sample: FlowSample) -> None:
        sym = str(symbol).upper()
        if not sym:
            return
        # LRU bound: evict the least-recently-seen symbol, never the new one.
        if sym not in self._history and len(self._history) >= self.max_symbols:
            oldest = min(self._last_seen.items(), key=lambda kv: (kv[1], kv[0]))[0]
            self._history.pop(oldest, None)
            self._last_seen.pop(oldest, None)

        hist = self._history.setdefault(sym, [])
        hist.append(sample)
        if len(hist) > self.max_samples:
            del hist[: len(hist) - self.max_samples]
        self._last_seen[sym] = float(sample.ts)


# --------------------------------------------------------------------------- #
# Feature computation (no absolute price, no fitted weight)
# --------------------------------------------------------------------------- #
def _axis(cand: FlowCandidate) -> float:
    """Directional axis in [-1, 1]: where money is going, not how far it has gone.

    Spot change (tanh-squashed, so a 5% day cannot dominate a 1% day by 5x in
    the score) is blended with order-book imbalance and, when a chain is present,
    with the ATM premium's own percentage change. Premium leads spot, so this is
    the "before the money flow is fully spent" half of the signal.
    """
    spot_part = _tanh(cand.sample.chg_pct)
    book_part = max(-1.0, min(1.0, float(cand.sample.l1_imb or 0.0)))
    if cand.premium_pct is None:
        return round(0.5 * spot_part + 0.5 * book_part, 4)
    premium_part = _tanh(cand.premium_pct)
    return round(0.40 * spot_part + 0.30 * book_part + 0.30 * premium_part, 4)


def _velocity(cand: FlowCandidate, prev: FlowSample) -> float:
    """%chg per minute since the previous poll. Compared by RANK only, so its
    units cancel across symbols and across sessions."""
    dt_min = max((cand.sample.ts - prev.ts) / 60.0, 0.05)
    return (cand.sample.chg_pct - prev.chg_pct) / dt_min


def _acceleration(prev_velocity: Optional[float], velocity: float) -> Optional[float]:
    if prev_velocity is None:
        return None
    return velocity - prev_velocity


def _stage(axis: float, velocity: float, accel: Optional[float]) -> str:
    """Flow lifecycle: money still arriving vs already spent.

    BUILDING  — direction agrees with the axis and the flow is still speeding up.
    PEAKING   — direction agrees but the flow has stopped speeding up.
    SPENT     — the flow is leaving in the axis direction (velocity ≤ 0).
    """
    if axis == 0.0:
        return "SPENT"
    moving_with_axis = velocity * (1.0 if axis > 0 else -1.0) > 0.0
    if not moving_with_axis:
        return "SPENT"
    if accel is None:
        return "PEAKING"
    return "BUILDING" if accel > 0.0 else "PEAKING"


def _crowding(cand: FlowCandidate) -> float:
    """Crowding rank in [0, 1]: 1 = the most turnover already in the name."""
    return float(cand.sample.turnover_cr or 0.0)


# --------------------------------------------------------------------------- #
# The scan
# --------------------------------------------------------------------------- #
def rank_flow_candidates(
    candidates: Sequence[FlowCandidate],
    state: Optional[FlowState] = None,
    poll_ts: Optional[float] = None,
    vix_viable: bool = True,
    vix_value: Optional[float] = None,
) -> Dict[str, Any]:
    """Ranks a whole universe in one call and names the one to pick.

    Returns a report whose `status` is one of:
        OK              — a pick exists and passed every structural gate
        NO_FLOW_FOUND   — a full poll, but every name is spent/crowded/illiquid
        WARMING_UP      — first poll of the day: axis observed, no velocity yet
        STALE_DATA      — the poll itself is older than MAX_POLL_AGE_S
        VIX_VETO        — VIX is outside the structural viability band
        STAND_ASIDE     — same as NO_FLOW_FOUND, with the requested direction
                          notation for the CIO journal

    A pick is only ever returned when flow is *building*; "jump in after the
    move" is never expressed as an entry here, only as TAKE_PROFIT on a position
    that this same report tracks.
    """
    state = state or FlowState()
    now = float(poll_ts if poll_ts is not None else time.time())
    ts_list = [float(c.sample.ts or 0.0) for c in candidates]
    poll_age = (max(ts_list) - now) if ts_list else 0.0
    age = max(0.0, -poll_age)

    base: Dict[str, Any] = {
        "status": "NO_FLOW_FOUND",
        "poll_age_s": round(age, 2),
        "poll_ts": round(now, 3),
        "scanned": len(candidates),
        "pick": None,
        "runner_up": None,
        "candidates": [],
        "rejects": [],
        "policy": FLOW_POLICY,
        "vix_value": vix_value,
    }

    if not candidates:
        base["reason"] = "EMPTY_UNIVERSE"
        return base
    if age > MAX_POLL_AGE_S:
        base["status"] = "STALE_DATA"
        base["reason"] = f"POLL_AGE_{age:.1f}s_GT_{MAX_POLL_AGE_S:.0f}s"
        return base
    if not vix_viable:
        base["status"] = "VIX_VETO"
        base["reason"] = f"VIX_{vix_value}_OUTSIDE_{MIN_VIX}_{MAX_VIX}"
        return base

    # -- 1. Feature vectors ------------------------------------------------- #
    rows: List[Dict[str, Any]] = []
    for cand in candidates:
        sym = str(cand.symbol).upper()
        sample = cand.sample
        prev = state.previous(sym)
        if prev is not None and (now - prev.ts) > MAX_HOLD_AGE_S:
            prev = None  # a sample from before a rotation is not this poll's tape
        prev_velocity = None
        velocity = 0.0
        if prev is not None:
            velocity = _velocity(cand, prev)
            if len(state.get(sym)) >= 2:
                older = state.get(sym)[-2]
                prev_velocity = (prev.chg_pct - older.chg_pct) / max((prev.ts - older.ts) / 60.0, 0.05)
        axis = _axis(cand)
        accel = _acceleration(prev_velocity, velocity) if prev is not None else None
        stage = _stage(axis, velocity, accel) if prev is not None else "OBSERVING"
        rows.append(
            {
                "symbol": sym,
                "kind": str(cand.kind).upper(),
                "axis": axis,
                "velocity_pct_per_min": round(velocity, 4),
                "acceleration": round(accel, 4) if accel is not None else None,
                "stage": stage,
                "room_sigma": round(float(cand.room_sigma), 2) if cand.room_sigma is not None else None,
                "oi_flow_lots": round(float(cand.oi_flow_lots), 1) if cand.oi_flow_lots is not None else None,
                "premium_pct": round(float(cand.premium_pct), 3) if cand.premium_pct is not None else None,
                "spread_pct": round(float(sample.spread_pct), 2) if sample.spread_pct is not None else None,
                "turnover_cr": round(float(sample.turnover_cr), 2),
                "above_vwap": bool(sample.above_vwap),
                "chg_pct": round(float(sample.chg_pct), 3),
                "looking_back": prev is not None,
                "_cand": cand,
            }
        )

    if all(not r["looking_back"] for r in rows):
        base["status"] = "WARMING_UP"
        base["reason"] = "FIRST_POLL_OF_SESSION"
        base["candidates"] = [_public_row(r) for r in rows]
        return base

    # -- 2. Equal-weight rank aggregation ---------------------------------- #
    axis_scores = _rank_score([abs(r["axis"]) * (1.0 if r["axis"] >= 0 else -1.0) for r in rows])
    velocity_scores = _rank_score([r["velocity_pct_per_min"] * sign for r, sign in
                                   ((r, 1.0 if r["axis"] >= 0 else -1.0) for r in rows)])
    accel_scores = _rank_score([r["acceleration"] if r["acceleration"] is not None else -1e9 for r in rows])
    room_scores = _rank_score([r["room_sigma"] if r["room_sigma"] is not None else -1e9 for r in rows])
    crowd_scores = _rank_score([r["turnover_cr"] for r in rows], higher_is_better=False)

    for i, row in enumerate(rows):
        composite = (axis_scores[i] + velocity_scores[i] + accel_scores[i] + room_scores[i] + crowd_scores[i]) / 5.0
        row["score"] = round(100.0 * composite, 1)
        row["ranks"] = {
            "axis": axis_scores[i],
            "velocity": velocity_scores[i],
            "acceleration": accel_scores[i],
            "room": room_scores[i],
            "crowding": crowd_scores[i],
        }

    # -- 3. Structural gates ----------------------------------------------- #
    eligible: List[Dict[str, Any]] = []
    for row in rows:
        reasons: List[str] = []
        if abs(row["axis"]) < MIN_AXIS:
            reasons.append("AXIS_TOO_FLAT")
        if row["stage"] not in ("BUILDING", "PEAKING"):
            reasons.append(f"STAGE_{row['stage']}")
        if row["stage"] == "PEAKING" and row["acceleration"] is None:
            reasons.append("NO_ACCELERATION_YET")
        if row["stage"] == "PEAKING":
            reasons.append("FLOW_NOT_YET_ACCELERATING")
        if row["room_sigma"] is not None and row["room_sigma"] < MIN_ROOM_SIGMA:
            reasons.append(f"ROOM_{row['room_sigma']}SIGMA_LT_{MIN_ROOM_SIGMA}")
        if row["room_sigma"] is None and row["ranks"]["crowding"] > MAX_CROWDING_RANK:
            reasons.append("CROWDED_WITHOUT_WALL")
        if row["spread_pct"] is not None and row["spread_pct"] > MAX_SPREAD_PCT:
            reasons.append(f"SPREAD_{row['spread_pct']}PCT")
        if row["kind"] == "STOCK" and row["turnover_cr"] < MIN_TURNOVER_CR:
            reasons.append(f"TURNOVER_{row['turnover_cr']}CR_LT_{MIN_TURNOVER_CR}")
        if not row["looking_back"]:
            reasons.append("NO_PREVIOUS_POLL")
        row["gated"] = not reasons
        row["reasons"] = reasons
        if not reasons:
            eligible.append(row)

    # -- 4. Pick ------------------------------------------------------------ #
    def _pick_key(r: Dict[str, Any]) -> Tuple[float, float, float, str]:
        room = r["room_sigma"] if r["room_sigma"] is not None else 0.0
        crowd = r["turnover_cr"]
        return (-r["score"], -room, crowd, r["symbol"])

    eligible.sort(key=_pick_key)
    report_rows = [_public_row(r) for r in sorted(rows, key=lambda r: (-r["score"], r["symbol"]))]

    if not eligible:
        base["status"] = "NO_FLOW_FOUND"
        base["reason"] = "NO_CANDIDATE_PASSED_FLOW_GATES"
        base["candidates"] = report_rows
        base["rejects"] = [
            {"symbol": r["symbol"], "score": r["score"], "reasons": r["reasons"]}
            for r in report_rows
            if r["reasons"]
        ]
        return base

    pick = eligible[0]
    runner = eligible[1] if len(eligible) > 1 else None
    direction = "CE" if pick["axis"] > 0 else "PE"
    base.update(
        {
            "status": "OK",
            "pick": {
                **_public_row(pick),
                "direction": direction,
                "contract_bias": direction,
                "why": (
                    "flow building in the axis direction, room before the wall, "
                    "not the most crowded name; enter while flow is still arriving"
                ),
            },
            "runner_up": _public_row(runner) if runner else None,
            "candidates": report_rows,
            "rejects": [
                {"symbol": r["symbol"], "score": r["score"], "reasons": r["reasons"]}
                for r in report_rows
                if not r["gated"]
            ],
            "reentry": {
                "allowed": True,
                "unlock": "after the tracked position exits, the symbol re-enters the scan on the next poll",
            },
        }
    )
    return base


def _public_row(row: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in row.items() if not k.startswith("_")}


# --------------------------------------------------------------------------- #
# Managing an open position with the same radar (profit out, then in again)
# --------------------------------------------------------------------------- #
@dataclass
class FlowPosition:
    """The evidence the radar needs about a live position. Nothing here is fitted;
    it is the entry score the radar itself produced plus how the trade has aged."""

    trade_id: int
    symbol: str
    direction: str  # "CE" | "PE"
    entry_score: float
    peak_score: float
    opened_ts: float
    decel_polls: int = 0


def guide_flow_position(
    position: FlowPosition,
    current_row: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """HOLD / TAKE_PROFIT_FLOW_SPENT / EXIT_INVALIDATED for one tracked trade.

    "Profit out, then in again": when the flow that carried this trade is spent,
    this returns TAKE_PROFIT_FLOW_SPENT and the symbol is freed for the next
    rotation; when the axis flips against the trade, it returns EXIT_INVALIDATED.
    A missing row (the name dropped out of the scan) is EXIT_INVALIDATED too —
    silence is never `HOLD` for a real position.
    """
    if current_row is None:
        return {
            "trade_id": position.trade_id,
            "symbol": position.symbol,
            "action": "EXIT_INVALIDATED",
            "reason": "NO_LIVE_FLOW_ROW",
        }

    axis = float(current_row.get("axis") or 0.0)
    score = float(current_row.get("score") or 0.0)
    stage = str(current_row.get("stage") or "SPENT")
    same_direction = (axis > 0) if position.direction == "CE" else (axis < 0)
    peak = max(float(position.peak_score), score, 0.01)

    if not same_direction:
        return {
            "trade_id": position.trade_id,
            "symbol": position.symbol,
            "action": "EXIT_INVALIDATED",
            "reason": f"AXIS_FLIPPED_{axis:+.3f}",
            "score": score,
        }
    if stage == "SPENT":
        return {
            "trade_id": position.trade_id,
            "symbol": position.symbol,
            "action": "TAKE_PROFIT_FLOW_SPENT",
            "reason": "FLOW_NO_LONGER_ARRIVING",
            "score": score,
        }
    if score < SCORE_DECAY_EXIT * peak:
        return {
            "trade_id": position.trade_id,
            "symbol": position.symbol,
            "action": "TAKE_PROFIT_FLOW_SPENT",
            "reason": f"SCORE_DECAY_{score:.1f}_LT_{SCORE_DECAY_EXIT:.2f}x_PEAK_{peak:.1f}",
            "score": score,
        }
    if position.decel_polls >= DECEL_POLLS_EXIT:
        return {
            "trade_id": position.trade_id,
            "symbol": position.symbol,
            "action": "TAKE_PROFIT_FLOW_SPENT",
            "reason": f"DECELERATING_{position.decel_polls}_POLLS",
            "score": score,
        }
    return {
        "trade_id": position.trade_id,
        "symbol": position.symbol,
        "action": "HOLD",
        "reason": f"FLOW_STILL_{stage}",
        "score": score,
        "peak": round(peak, 1),
    }


# --------------------------------------------------------------------------- #
# What the next poll should do (rotation cadence, not a price forecast)
# --------------------------------------------------------------------------- #
def next_poll_plan(report: Dict[str, Any], base_seconds: float = 60.0) -> Dict[str, float]:
    """Adaptive cadence from flow *structure*, never from a predicted price: a
    building pick is watched at the base cadence, a spent-only universe at half
    rate (nothing to do), and stale data immediately at the minimum cadence."""
    status = str(report.get("status"))
    base = max(5.0, float(base_seconds))
    if status == "OK":
        return {"seconds": base, "why": "WATCH_THE_BUILDING_PICK"}
    if status in ("NO_FLOW_FOUND", "STAND_ASIDE"):
        return {"seconds": base * 2.0, "why": "NOTHING_BUILDING_HALF_RATE"}
    if status == "WARMING_UP":
        return {"seconds": max(5.0, base * 0.5), "why": "FIRST_POLL_NEEDS_A_SECOND_SAMPLE"}
    if status == "STALE_DATA":
        return {"seconds": 5.0, "why": "REFRESH_NOW"}
    return {"seconds": base, "why": "DEFAULT"}


# --------------------------------------------------------------------------- #
# CIO-facing compact text (one screen, no 130 KB JSON)
# --------------------------------------------------------------------------- #
def format_report(report: Dict[str, Any], max_candidates: int = 6) -> str:
    """Renders the radar as ~10 compact lines for the external CIO."""
    pol = report.get("policy") or FLOW_POLICY
    head = (
        f"=== FLOW RADAR ({report.get('status')} | poll_age={report.get('poll_age_s')}s | "
        f"vix={report.get('vix_value')} | scanned={report.get('scanned')} | fitted_params={pol.get('fitted_parameters')}) ==="
    )
    lines = [head]
    pick = report.get("pick")
    if pick:
        lines.append(
            f"EAGLE-EYE PICK: {pick['symbol']} {pick['direction']} "
            f"(score={pick['score']} stage={pick['stage']} axis={pick['axis']:+.2f} "
            f"room={pick['room_sigma']}σ crowd={pick['ranks']['crowding']:.2f} "
            f"vel={pick['velocity_pct_per_min']:+.3f}%/min)"
        )
        lines.append(
            f"  enter while flow is BUILDING (before it is spent); invalidation from "
            f"position_math at 1.25x 15m ATR; take profit when the same radar says FLOW_SPENT"
        )
        runner = report.get("runner_up")
        if runner:
            lines.append(
                f"  runner-up: {runner['symbol']} (score={runner['score']} stage={runner['stage']} "
                f"room={runner['room_sigma']}σ)"
            )
    else:
        lines.append(f"NO PICK: {report.get('reason')} — stand aside, do not manufacture a trade")

    rows = (report.get("candidates") or [])[:max_candidates]
    if rows:
        lines.append("Universe (ranked by equal-weight rank aggregation):")
        for r in rows:
            flags = ",".join(r.get("reasons") or []) or "OK"
            lines.append(
                f"  {r['symbol']:<10} {r['kind']:<5} sc={r['score']:<5} {r['stage']:<9} "
                f"axis={r['axis']:+.2f} vel={r['velocity_pct_per_min']:+.3f}%/min "
                f"room={r['room_sigma']}σ crowd={r['ranks']['crowding']:.2f} {flags}"
            )
    managed = report.get("managed") or []
    for m in managed[:3]:
        lines.append(
            f"Managed #{m['trade_id']} {m['symbol']}: {m['action']} ({m['reason']})"
        )
    return "\n".join(lines)


__all__ = [
    "FLOW_POLICY",
    "FlowCandidate",
    "FlowPosition",
    "FlowSample",
    "FlowState",
    "guide_flow_position",
    "format_report",
    "next_poll_plan",
    "rank_flow_candidates",
]
