"""Causal FAST_500 entry-quality evaluation, structural setup detection, and strike selection engine.

Strictly offline and zero-lookahead:
- All structural setups, swing pivots, VWAP-side state, compression boxes,
  indicative RSI/EMA state, and option IV changes depend ONLY on ticks and
  completed intervals strictly prior to evaluation time ``t``.
- Entry-quality metrics (`FAST_500`, `MAE_BEFORE_500`, `+₹500 before -₹500`,
  and uncapped runner preservation) evaluate executable L1-L5 bid/ask sweeps
  and exact statutory `TradingCalcy` fees chronologically forward from ``t + ε``.
"""
from __future__ import annotations

import bisect
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime
import math
from statistics import median
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

from src.math.greeks import GreeksCalculator, MIN_T
from src.math.trading_calcy import TradingCalcy
from src.microstructure.timing_classifier import CausalTimingClassifier, CompletedBar
from src.scanner.microstructure import calculate_execution_impact

IST = ZoneInfo("Asia/Kolkata")
SECONDS_PER_YEAR = 365.25 * 24.0 * 60.0 * 60.0
RISK_FREE_RATE = 0.065

FAST_HORIZONS_SEC: tuple[int, ...] = (10, 20, 30, 60, 120, 300)
BARRIER_HORIZONS_SEC: tuple[int, ...] = (30, 60, 120, 300)
RUNNER_HORIZONS_SEC: tuple[int, ...] = (120, 300, 900, 1800)

SETUP_FAMILIES: tuple[str, ...] = (
    "COMPRESSION_BREAK",
    "OPENING_RANGE_BREAK",
    "SWING_HL_BREAK",
    "LIQUIDITY_SWEEP_RECLAIM",
    "VOL_CONTRACTION_EXPANSION",
    "TREND_PULLBACK_VWAP",
)

ENTRY_MODES: tuple[str, ...] = (
    "ORIGINAL_DESK_PROMOTED",
    "ORIGINAL_DESK_ALL",
    "INITIAL_DETECTION",
    "ONSET_ENTRY",
    "FIRST_STALL",
    "PULLBACK_30S",
    "PULLBACK_60S",
    "COMPRESSION_ACCEPTANCE",
    "LATER_CONFIRMATION",
)

STRIKE_BUCKETS: tuple[str, ...] = ("ITM_2", "ITM_1", "ATM", "OTM_1_NTM", "OTM_2")


def sweep_book_levels(depth: Mapping[str, Any] | None, side: str, qty: int) -> tuple[float | None, float, float, bool]:
    """Compute exact L1-L5 swept VWAP price plus L1/L5 ask or bid depth coverage.

    Reuses `calculate_execution_impact` semantics cleanly without mutating inputs.
    Returns ``(vwap_exec, l1_qty, l5_qty, complete)``.
    """
    if not isinstance(depth, Mapping) or qty <= 0:
        return None, 0.0, 0.0, False
    side_u = str(side).upper()
    levels = depth.get("sell" if side_u == "BUY" else "buy") or []
    l1_qty = 0.0
    l5_qty = 0.0
    has_valid = False
    for lvl in levels[:5]:
        if not isinstance(lvl, Mapping):
            continue
        try:
            p = float(lvl.get("price", 0.0) or 0.0)
            q = float(lvl.get("quantity", 0.0) or 0.0)
        except (TypeError, ValueError, OverflowError):
            continue
        if not (math.isfinite(p) and math.isfinite(q)) or p <= 0.0 or q <= 0.0:
            continue
        if not has_valid:
            l1_qty = q
            has_valid = True
        l5_qty += q

    if not has_valid:
        return None, 0.0, 0.0, False

    impact = calculate_execution_impact(dict(depth), side_u, int(qty))
    if impact is None:
        return None, round(l1_qty, 2), round(l5_qty, 2), False
    vwap_px = impact.get("vwap_exec")
    complete = bool(impact.get("complete"))
    if vwap_px is None or not math.isfinite(float(vwap_px)):
        return None, round(l1_qty, 2), round(l5_qty, 2), False
    return round(float(vwap_px), 4), round(l1_qty, 2), round(l5_qty, 2), complete


@dataclass(frozen=True)
class Fast500Outcome:
    """Exact chronological execution outcome without automatic +500 exit capping."""

    entry_ask_exec: float
    exact_buy_fee: float
    approx_rt_friction: float
    # Primary FAST_500 labels
    reached_500_10s: bool
    reached_500_20s: bool
    reached_500_30s: bool
    reached_500_60s: bool
    reached_500_120s: bool
    reached_500_300s: bool
    reached_500_900s: bool
    reached_500_eod: bool
    time_to_500_5m_sec: float | None
    time_to_500_15m_sec: float | None
    time_to_500_eod_sec: float | None
    # MAE before +500
    mae_before_500_5m: float | None
    mae_before_500_eod: float | None
    # Barrier metrics across H in {30, 60, 120, 300}
    p500_before_n250_30s: bool
    p500_before_n250_60s: bool
    p500_before_n250_120s: bool
    p500_before_n250_300s: bool
    p500_before_n500_30s: bool
    p500_before_n500_60s: bool
    p500_before_n500_120s: bool
    p500_before_n500_300s: bool
    p500_before_n750_30s: bool
    p500_before_n750_60s: bool
    p500_before_n750_120s: bool
    p500_before_n750_300s: bool
    p500_before_n1000_30s: bool
    p500_before_n1000_60s: bool
    p500_before_n1000_120s: bool
    p500_before_n1000_300s: bool
    p500_before_n500_15m: bool
    # Failure diagnostics
    failed_500_30s: bool
    failed_500_60s: bool
    failed_500_120s: bool
    failed_500_300s: bool
    hit_n500_before_p500_5m: bool
    hit_n1000_before_p500_5m: bool
    mfe_5m: float | None
    mae_5m: float | None
    mfe_15m: float | None
    mae_15m: float | None
    # Uncapped runner preservation labels
    max_net_after_500_30m: float | None
    max_net_after_500_eod: float | None
    net_2m: float | None
    net_5m: float | None
    net_15m: float | None
    net_30m: float | None
    reached_1000_after_500: bool
    reached_2000_after_500: bool
    reached_5000_after_500: bool
    reached_10000_after_500: bool
    giveback_after_peak_30m: float | None
    fut_pts_5m: float | None
    fut_pts_15m: float | None
    thesis_valid_5m: bool | None
    thesis_valid_15m: bool | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def evaluate_fast500_path(
    *,
    t0: float,
    d_sign: int,
    qty: int,
    fut_ltp0: float,
    entry_ask_exec: float,
    opt_times: Sequence[float],
    opt_bids: Sequence[float],
    fut_times: Sequence[float],
    fut_prices: Sequence[float],
    session_end_ts: float,
    fee_cache: dict[tuple[int, float], float] | None = None,
) -> Fast500Outcome | None:
    """Compute chronological FAST_500, MAE_BEFORE_500, barriers, and runner stats.

    Reads ONLY option and futures observations strictly after ``t0`` up to ``session_end_ts``.
    """
    if entry_ask_exec <= 0.0 or qty <= 0 or not opt_times or t0 >= session_end_ts:
        return None

    local_cache = fee_cache if fee_cache is not None else {}

    def _sell_fee(bid_px: float) -> float:
        key = (qty, round(bid_px, 2))
        cached = local_cache.get(key)
        if cached is None:
            cached = float(TradingCalcy.calculate_fo_leg_fees(bid_px, qty, "SELL", "OPT")["total_friction"])
            local_cache[key] = cached
        return cached

    buy_fee = float(TradingCalcy.calculate_fo_leg_fees(entry_ask_exec, qty, "BUY", "OPT")["total_friction"])
    approx_rt_friction = round(buy_fee + _sell_fee(entry_ask_exec), 2)

    def _net_at(bid_px: float) -> float:
        return (bid_px - entry_ask_exec) * qty - (buy_fee + _sell_fee(bid_px))

    i_start = bisect.bisect_right(opt_times, t0)
    i_end_eod = bisect.bisect_right(opt_times, session_end_ts)
    if i_end_eod <= i_start:
        return None

    first_500_dt: float | None = None
    first_500_idx: int | None = None
    min_before_500: float = 0.0
    mfe_5m: float | None = None
    mae_5m: float | None = None
    mfe_15m: float | None = None
    mae_15m: float | None = None

    # Barrier tracking up to H=300s (and H=900s for +500/-500 comparison)
    barriers = (250.0, 500.0, 750.0, 1000.0)
    # State for each barrier magnitude B: "PENDING", "WIN", "LOSS"
    barrier_status: dict[tuple[float, int], str] = {
        (b, h): "PENDING" for b in barriers for h in BARRIER_HORIZONS_SEC
    }
    p500_n500_15m_status = "PENDING"
    min_seen_so_far = 0.0
    mae_before_500_eod: float | None = None

    for idx in range(i_start, i_end_eod):
        dt = float(opt_times[idx]) - t0
        pnl = _net_at(float(opt_bids[idx]))
        if pnl < min_seen_so_far:
            min_seen_so_far = pnl

        if dt <= 300.0:
            mfe_5m = pnl if mfe_5m is None or pnl > mfe_5m else mfe_5m
            mae_5m = pnl if mae_5m is None or pnl < mae_5m else mae_5m
        if dt <= 900.0:
            mfe_15m = pnl if mfe_15m is None or pnl > mfe_15m else mfe_15m
            mae_15m = pnl if mae_15m is None or pnl < mae_15m else mae_15m

            if p500_n500_15m_status == "PENDING":
                if pnl <= -500.0:
                    p500_n500_15m_status = "LOSS"
                elif pnl >= 500.0:
                    p500_n500_15m_status = "WIN"

        if first_500_idx is None:
            if pnl >= 500.0:
                first_500_dt = dt
                first_500_idx = idx
                mae_before_500_eod = round(min_before_500, 2)
            elif pnl < min_before_500:
                min_before_500 = pnl

        for b in barriers:
            for h in BARRIER_HORIZONS_SEC:
                if dt <= float(h) and barrier_status[(b, h)] == "PENDING":
                    if pnl <= -b:
                        barrier_status[(b, h)] = "LOSS"
                    elif pnl >= 500.0:
                        barrier_status[(b, h)] = "WIN"

    t500_5m = round(first_500_dt, 3) if (first_500_dt is not None and first_500_dt <= 300.0) else None
    t500_15m = round(first_500_dt, 3) if (first_500_dt is not None and first_500_dt <= 900.0) else None
    t500_eod = round(first_500_dt, 3) if first_500_dt is not None else None
    mae_before_500_5m = mae_before_500_eod if t500_5m is not None else None

    def _reached_by(sec: float) -> bool:
        return first_500_dt is not None and first_500_dt <= sec

    # Runner preservation strictly AFTER first +500 touch within EOD
    max_after_30m: float | None = None
    max_after_eod: float | None = None
    r1000 = r2000 = r5000 = r10000 = False
    if first_500_idx is not None:
        i_end_30m = bisect.bisect_right(opt_times, min(t0 + 1800.0, session_end_ts))
        peak_eod = -1e18
        peak_30m = -1e18
        for idx in range(first_500_idx, i_end_eod):
            pnl = _net_at(float(opt_bids[idx]))
            if pnl > peak_eod:
                peak_eod = pnl
            if idx < i_end_30m and pnl > peak_30m:
                peak_30m = pnl
        if peak_eod > -1e17:
            max_after_eod = round(peak_eod, 2)
            r1000 = peak_eod >= 1000.0
            r2000 = peak_eod >= 2000.0
            r5000 = peak_eod >= 5000.0
            r10000 = peak_eod >= 10000.0
        if peak_30m > -1e17:
            max_after_30m = round(peak_30m, 2)

    def _opt_mark(sec: float) -> float | None:
        th = min(t0 + sec, session_end_ts)
        if t0 + sec > session_end_ts and opt_times[i_end_eod - 1] < t0 + min(60.0, sec):
            return None
        j = bisect.bisect_left(opt_times, th)
        if j < i_end_eod:
            return round(_net_at(float(opt_bids[j])), 2)
        if i_end_eod > i_start:
            return round(_net_at(float(opt_bids[i_end_eod - 1])), 2)
        return None

    def _fut_mark(sec: float) -> float | None:
        th = min(t0 + sec, session_end_ts)
        j = bisect.bisect_left(fut_times, th)
        if j < len(fut_times) and fut_times[j] <= session_end_ts:
            return round(d_sign * (float(fut_prices[j]) - fut_ltp0), 2)
        return None

    net_2m = _opt_mark(120.0)
    net_5m = _opt_mark(300.0)
    net_15m = _opt_mark(900.0)
    net_30m = _opt_mark(1800.0)
    giveback_30m = (
        round(max(0.0, max_after_30m - net_30m), 2)
        if (max_after_30m is not None and net_30m is not None)
        else None
    )
    fut_5m = _fut_mark(300.0)
    fut_15m = _fut_mark(900.0)

    return Fast500Outcome(
        entry_ask_exec=round(entry_ask_exec, 4),
        exact_buy_fee=round(buy_fee, 2),
        approx_rt_friction=approx_rt_friction,
        reached_500_10s=_reached_by(10.0),
        reached_500_20s=_reached_by(20.0),
        reached_500_30s=_reached_by(30.0),
        reached_500_60s=_reached_by(60.0),
        reached_500_120s=_reached_by(120.0),
        reached_500_300s=_reached_by(300.0),
        reached_500_900s=_reached_by(900.0),
        reached_500_eod=(first_500_dt is not None),
        time_to_500_5m_sec=t500_5m,
        time_to_500_15m_sec=t500_15m,
        time_to_500_eod_sec=t500_eod,
        mae_before_500_5m=mae_before_500_5m,
        mae_before_500_eod=mae_before_500_eod,
        p500_before_n250_30s=(barrier_status[(250.0, 30)] == "WIN"),
        p500_before_n250_60s=(barrier_status[(250.0, 60)] == "WIN"),
        p500_before_n250_120s=(barrier_status[(250.0, 120)] == "WIN"),
        p500_before_n250_300s=(barrier_status[(250.0, 300)] == "WIN"),
        p500_before_n500_30s=(barrier_status[(500.0, 30)] == "WIN"),
        p500_before_n500_60s=(barrier_status[(500.0, 60)] == "WIN"),
        p500_before_n500_120s=(barrier_status[(500.0, 120)] == "WIN"),
        p500_before_n500_300s=(barrier_status[(500.0, 300)] == "WIN"),
        p500_before_n750_30s=(barrier_status[(750.0, 30)] == "WIN"),
        p500_before_n750_60s=(barrier_status[(750.0, 60)] == "WIN"),
        p500_before_n750_120s=(barrier_status[(750.0, 120)] == "WIN"),
        p500_before_n750_300s=(barrier_status[(750.0, 300)] == "WIN"),
        p500_before_n1000_30s=(barrier_status[(1000.0, 30)] == "WIN"),
        p500_before_n1000_60s=(barrier_status[(1000.0, 60)] == "WIN"),
        p500_before_n1000_120s=(barrier_status[(1000.0, 120)] == "WIN"),
        p500_before_n1000_300s=(barrier_status[(1000.0, 300)] == "WIN"),
        p500_before_n500_15m=(p500_n500_15m_status == "WIN"),
        failed_500_30s=not _reached_by(30.0),
        failed_500_60s=not _reached_by(60.0),
        failed_500_120s=not _reached_by(120.0),
        failed_500_300s=not _reached_by(300.0),
        hit_n500_before_p500_5m=(barrier_status[(500.0, 300)] == "LOSS"),
        hit_n1000_before_p500_5m=(barrier_status[(1000.0, 300)] == "LOSS"),
        mfe_5m=round(mfe_5m, 2) if mfe_5m is not None else None,
        mae_5m=round(mae_5m, 2) if mae_5m is not None else None,
        mfe_15m=round(mfe_15m, 2) if mfe_15m is not None else None,
        mae_15m=round(mae_15m, 2) if mae_15m is not None else None,
        max_net_after_500_30m=max_after_30m,
        max_net_after_500_eod=max_after_eod,
        net_2m=net_2m,
        net_5m=net_5m,
        net_15m=net_15m,
        net_30m=net_30m,
        reached_1000_after_500=r1000,
        reached_2000_after_500=r2000,
        reached_5000_after_500=r5000,
        reached_10000_after_500=r10000,
        giveback_after_peak_30m=giveback_30m,
        fut_pts_5m=fut_5m,
        fut_pts_15m=fut_15m,
        thesis_valid_5m=(fut_5m >= 0.0) if fut_5m is not None else None,
        thesis_valid_15m=(fut_15m >= 0.0) if fut_15m is not None else None,
    )


def _ema_step(prev: float | None, val: float, period: int) -> float:
    alpha = 2.0 / (float(period) + 1.0)
    return val if prev is None else (alpha * val + (1.0 - alpha) * prev)


def _compute_rsi(closes: Sequence[float], period: int = 14) -> float | None:
    if len(closes) < period + 1:
        return None
    gains = 0.0
    losses = 0.0
    sub = closes[-(period + 1):]
    for i in range(1, len(sub)):
        diff = float(sub[i]) - float(sub[i - 1])
        if diff >= 0.0:
            gains += diff
        else:
            losses += -diff
    if losses <= 1e-12:
        return 100.0 if gains > 0.0 else 50.0
    rs = (gains / period) / (losses / period)
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


@dataclass(frozen=True)
class StructuralSetupEvent:
    """Strictly causal Layer-A setup + Layer-B trigger detection event."""

    setup_family: str
    direction: str  # BUY / SELL
    trigger_type: str  # FRESH_ONSET / CONTROLLED_PULLBACK / COMPRESSION_BREAK / LIQUIDITY_SWEEP
    ts_setup: float
    edge_level: float
    fut_ltp: float
    vwap_fut: float
    z_dir: float
    atr_5m: float
    breakout_distance: float
    rsi_14_1m: float | None
    ema_9_1m: float | None
    ema_20_1m: float | None
    ema_40_1m: float | None


class CausalStructureEngine:
    """Strictly zero-lookahead multi-minute structural setup & descriptive indicator detector.

    Wraps `CausalTimingClassifier` so bar finalization, compression boxes, and trailing
    displacements share one exact source of truth.
    """

    def __init__(self, *, tick_size: float = 0.05) -> None:
        self.tick_size = max(float(tick_size or 0.05), 0.05)
        self.timing = CausalTimingClassifier(tick_size=self.tick_size)
        self._last_completed_1m_count: int = 0
        self._last_completed_5m_count: int = 0

        # Descriptive-only indicators on COMPLETED 1m closes (never used as crossover triggers)
        self._closes_1m: deque[float] = deque(maxlen=120)
        self._ema9: float | None = None
        self._ema20: float | None = None
        self._ema40: float | None = None
        self._rsi14: float | None = None

        # Opening range [09:15, 09:30) completed strictly at/after 09:30 IST
        self._orb_day: Any = None
        self._orb_high: float | None = None
        self._orb_low: float | None = None
        self._orb_ready: bool = False
        self._orb_triggered: set[str] = set()

        # Confirmed 1m swing highs/lows (pivot bar k requires 2 completed bars k+1, k+2!)
        self._swing_high: float | None = None
        self._swing_low: float | None = None
        self._broken_swings: set[tuple[str, float]] = set()

        # Liquidity sweep reclaim tracking (failed break outside completed edge)
        self._pending_sweep: dict[str, tuple[float, float, float]] = {}  # side -> (ts, level, extreme)

        # Volatility contraction -> expansion state
        self._was_vol_contracted: bool = False

        # VWAP-side trend pullback state
        self._vwap_streak: dict[str, int] = {"BUY": 0, "SELL": 0}
        self._pullback_armed: dict[str, tuple[float, float]] = {}  # dir -> (ts_arm, low/high ref)

        # Last fired timestamps per (setup_family, direction)
        self._last_setup_ts: dict[tuple[str, str], float] = {}
        self._latest_vwap: float = 0.0
        self._latest_ts: float = 0.0
        self._latest_ltp: float = 0.0

    def _on_1m_bar_close(self, bar: CompletedBar, vwap_fut: float) -> None:
        c = float(bar.close)
        self._closes_1m.append(c)
        self._ema9 = _ema_step(self._ema9, c, 9)
        self._ema20 = _ema_step(self._ema20, c, 20)
        self._ema40 = _ema_step(self._ema40, c, 40)
        self._rsi14 = _compute_rsi(list(self._closes_1m), 14)

        bars_1m = list(self.timing.completed_1m)
        # Confirmed 5-bar fractal pivot (k-2 confirmed strictly AFTER k closes -> zero lookahead)
        if len(bars_1m) >= 5:
            win = bars_1m[-5:]
            mid = win[2]
            if mid.high == max(b.high for b in win) and mid.high > max(win[3].high, win[4].high):
                self._swing_high = mid.high
            if mid.low == min(b.low for b in win) and mid.low < min(win[3].low, win[4].low):
                self._swing_low = mid.low

        # 1m realized range contraction tracker strictly on prior completed bars
        if len(bars_1m) >= 12:
            prior_r = [b.range_pts for b in bars_1m[:-1][-30:]]
            med_r = max(median(prior_r), self.tick_size)
            if bar.range_pts < 0.65 * med_r:
                self._was_vol_contracted = True
            elif bar.range_pts > 1.50 * med_r:
                self._was_vol_contracted = False

        # Liquidity sweep watch: previous 1m bar poked past prior swing/ORB edge, now closed back inside!
        if self._swing_high is not None and bar.high > self._swing_high + 2 * self.tick_size and bar.close < self._swing_high:
            self._pending_sweep["SELL"] = (bar.end_ts, self._swing_high, bar.high)
        if self._swing_low is not None and bar.low < self._swing_low - 2 * self.tick_size and bar.close > self._swing_low:
            self._pending_sweep["BUY"] = (bar.end_ts, self._swing_low, bar.low)

        # VWAP trend acceptance streak
        if vwap_fut > 0.0:
            if c > vwap_fut:
                self._vwap_streak["BUY"] += 1
                self._vwap_streak["SELL"] = 0
                if self._vwap_streak["BUY"] >= 3 and self._ema20 is not None and bar.low <= max(vwap_fut, self._ema20) + 4 * self.tick_size and bar.close >= vwap_fut:
                    self._pullback_armed["BUY"] = (bar.end_ts, bar.high)
            elif c < vwap_fut:
                self._vwap_streak["SELL"] += 1
                self._vwap_streak["BUY"] = 0
                if self._vwap_streak["SELL"] >= 3 and self._ema20 is not None and bar.high >= min(vwap_fut, self._ema20) - 4 * self.tick_size and bar.close <= vwap_fut:
                    self._pullback_armed["SELL"] = (bar.end_ts, bar.low)

    def on_futures_tick(
        self,
        *,
        ts: float,
        price: float,
        vwap_fut: float,
        z_dir_fn: Any = None,
        cooldown_sec: float = 180.0,
    ) -> list[StructuralSetupEvent]:
        """Update chronological causal state and return any Layer-A/B structural triggers at `ts`."""
        if not math.isfinite(ts) or not math.isfinite(price) or price <= 0.0:
            return []
        self._latest_ts = float(ts)
        self._latest_ltp = float(price)
        if vwap_fut > 0.0 and math.isfinite(vwap_fut):
            self._latest_vwap = float(vwap_fut)

        dt_now = datetime.fromtimestamp(ts, IST)
        d_date = dt_now.date()
        if self._orb_day != d_date:
            self._orb_day = d_date
            self._orb_high = None
            self._orb_low = None
            self._orb_ready = False
            self._orb_triggered.clear()

        hm_sec = dt_now.hour * 3600 + dt_now.minute * 60 + dt_now.second
        # Accumulate Opening Range strictly in [09:15:00, 09:30:00)
        if 9 * 3600 + 15 * 60 <= hm_sec < 9 * 3600 + 30 * 60:
            self._orb_high = price if self._orb_high is None else max(self._orb_high, price)
            self._orb_low = price if self._orb_low is None else min(self._orb_low, price)
        elif hm_sec >= 9 * 3600 + 30 * 60 and self._orb_high is not None and self._orb_low is not None:
            self._orb_ready = True

        self.timing.on_futures_tick(ts=ts, price=price, tick_size=self.tick_size)

        # Finalize any newly completed 1m bars strictly in order
        bars_1m = list(self.timing.completed_1m)
        if len(bars_1m) > self._last_completed_1m_count:
            new_n = len(bars_1m) - self._last_completed_1m_count
            for b in bars_1m[-new_n:]:
                self._on_1m_bar_close(b, self._latest_vwap)
            self._last_completed_1m_count = len(bars_1m)

        # Require warmup & regular hours (09:20..15:05 IST)
        if hm_sec < 9 * 3600 + 20 * 60 or hm_sec >= 15 * 3600 + 5 * 60:
            return []

        vw_use = self._latest_vwap if self._latest_vwap > 0.0 else price
        events: list[StructuralSetupEvent] = []

        # Helper to construct event only if causally trend-aligned & off cooldown
        def _maybe_emit(family: str, direction: str, trig_type: str, edge: float, z_override: float | None = None) -> None:
            key = (family, direction)
            if (ts - self._last_setup_ts.get(key, -1e9)) < cooldown_sec:
                return
            d_sign = 1 if direction == "BUY" else -1
            cls = self.timing.classify_candidate(ts=ts, price=price, direction=direction, vwap_fut=vw_use, z_dir=z_override)
            atr_v = float(cls.atr_5m or 0.0)
            if atr_v <= 0.0 or cls.z_dir is None:
                return
            # Strictly trend-aligned VWAP-side check (unless liquidity sweep near VWAP)
            if family != "LIQUIDITY_SWEEP_RECLAIM" and cls.z_dir < 0.0:
                return
            b_dist = d_sign * (price - edge)
            if b_dist <= 0.0:
                return
            self._last_setup_ts[key] = ts
            events.append(
                StructuralSetupEvent(
                    setup_family=family,
                    direction=direction,
                    trigger_type=trig_type,
                    ts_setup=round(ts, 3),
                    edge_level=round(edge, 4),
                    fut_ltp=round(price, 4),
                    vwap_fut=round(vw_use, 4),
                    z_dir=float(cls.z_dir),
                    atr_5m=atr_v,
                    breakout_distance=round(b_dist, 4),
                    rsi_14_1m=self._rsi14,
                    ema_9_1m=round(self._ema9, 4) if self._ema9 is not None else None,
                    ema_20_1m=round(self._ema20, 4) if self._ema20 is not None else None,
                    ema_40_1m=round(self._ema40, 4) if self._ema40 is not None else None,
                )
            )

        def _z(dir_str: str) -> float | None:
            return float(z_dir_fn(dir_str, price, vw_use)) if callable(z_dir_fn) else None

        # 1. MULTI_MIN_COMPRESSION break
        if self.timing._comp_box_id is not None and self.timing._comp_high is not None and self.timing._comp_low is not None:
            if price > self.timing._comp_high + self.tick_size:
                age = ts - self.timing._comp_break_ts.get(1, ts)
                if age <= 10.0:
                    _maybe_emit("COMPRESSION_BREAK", "BUY", "COMPRESSION_BREAK", self.timing._comp_high, _z("BUY"))
            elif price < self.timing._comp_low - self.tick_size:
                age = ts - self.timing._comp_break_ts.get(-1, ts)
                if age <= 10.0:
                    _maybe_emit("COMPRESSION_BREAK", "SELL", "COMPRESSION_BREAK", self.timing._comp_low, _z("SELL"))

        # 2. OPENING_RANGE_BREAK (15m ORB)
        if self._orb_ready and self._orb_high is not None and self._orb_low is not None:
            if price > self._orb_high + 2 * self.tick_size and "BUY" not in self._orb_triggered:
                self._orb_triggered.add("BUY")
                _maybe_emit("OPENING_RANGE_BREAK", "BUY", "FRESH_ONSET", self._orb_high, _z("BUY"))
            elif price < self._orb_low - 2 * self.tick_size and "SELL" not in self._orb_triggered:
                self._orb_triggered.add("SELL")
                _maybe_emit("OPENING_RANGE_BREAK", "SELL", "FRESH_ONSET", self._orb_low, _z("SELL"))

        # 3. SWING_HL_BREAK (completed 5-bar pivot fracture)
        if self._swing_high is not None and price > self._swing_high + 2 * self.tick_size:
            sw_k = ("BUY", round(self._swing_high, 2))
            if sw_k not in self._broken_swings:
                self._broken_swings.add(sw_k)
                _maybe_emit("SWING_HL_BREAK", "BUY", "FRESH_ONSET", self._swing_high, _z("BUY"))
        if self._swing_low is not None and price < self._swing_low - 2 * self.tick_size:
            sw_k = ("SELL", round(self._swing_low, 2))
            if sw_k not in self._broken_swings:
                self._broken_swings.add(sw_k)
                _maybe_emit("SWING_HL_BREAK", "SELL", "FRESH_ONSET", self._swing_low, _z("SELL"))

        # 4. LIQUIDITY_SWEEP_RECLAIM
        for side in ("BUY", "SELL"):
            pend = self._pending_sweep.get(side)
            if pend is not None:
                t_sw, lvl_sw, _ext = pend
                if (ts - t_sw) > 180.0:
                    self._pending_sweep.pop(side, None)
                elif side == "BUY" and price > lvl_sw and price >= vw_use:
                    self._pending_sweep.pop(side, None)
                    _maybe_emit("LIQUIDITY_SWEEP_RECLAIM", "BUY", "LIQUIDITY_SWEEP", lvl_sw, _z("BUY"))
                elif side == "SELL" and price < lvl_sw and price <= vw_use:
                    self._pending_sweep.pop(side, None)
                    _maybe_emit("LIQUIDITY_SWEEP_RECLAIM", "SELL", "LIQUIDITY_SWEEP", lvl_sw, _z("SELL"))

        # 5. VOL_CONTRACTION_EXPANSION (first break out of open 1m bar following tight contraction)
        if self._was_vol_contracted and len(bars_1m) >= 2:
            prev1 = bars_1m[-1]
            if price > prev1.high + 2 * self.tick_size:
                _maybe_emit("VOL_CONTRACTION_EXPANSION", "BUY", "FRESH_ONSET", prev1.high, _z("BUY"))
                self._was_vol_contracted = False
            elif price < prev1.low - 2 * self.tick_size:
                _maybe_emit("VOL_CONTRACTION_EXPANSION", "SELL", "FRESH_ONSET", prev1.low, _z("SELL"))
                self._was_vol_contracted = False

        # 6. TREND_PULLBACK_VWAP (pullback near VWAP/EMA20, now breaking back above pullback bar extreme)
        for side in ("BUY", "SELL"):
            arm = self._pullback_armed.get(side)
            if arm is not None:
                t_arm, ref_px = arm
                if (ts - t_arm) > 180.0:
                    self._pullback_armed.pop(side, None)
                elif side == "BUY" and price > ref_px + self.tick_size and price >= vw_use:
                    self._pullback_armed.pop(side, None)
                    _maybe_emit("TREND_PULLBACK_VWAP", "BUY", "CONTROLLED_PULLBACK", ref_px, _z("BUY"))
                elif side == "SELL" and price < ref_px - self.tick_size and price <= vw_use:
                    self._pullback_armed.pop(side, None)
                    _maybe_emit("TREND_PULLBACK_VWAP", "SELL", "CONTROLLED_PULLBACK", ref_px, _z("SELL"))

        return events


def evaluate_chain_strikes_at_entry(
    *,
    t_entry: float,
    direction: str,
    fut_ltp: float,
    atr_5m: float,
    strike_step: float,
    qty: int,
    capital_limit: float,
    max_spread_pct_of_500: float,
    option_meta: dict[str, tuple[str, str, str, float]],  # sym -> (underlying, opt_type, expiry, strike)
    option_books: dict[str, tuple[list[float], list[tuple[float, float, float, float, float, float, float, float]]]],
    # row = (bid_ex, ask_ex, b0, a0, l1_ask_q, l5_ask_q, vol, oi)
    underlying_short: str,
    target_expiry: str,
    max_quote_age_sec: float = 5.0,
    fut_times: Sequence[float] | None = None,
    fut_prices: Sequence[float] | None = None,
) -> list[dict[str, Any]]:
    """Evaluate all liquid same-side strikes at causal entry `t_entry`.

    Returns candidate dicts for `ITM_2`, `ITM_1`, `ATM`, `OTM_1_NTM`, `OTM_2` with Greeks,
    2m causal IV change, L1-L5 swept costs, hard feasibility flags, and un-fitted EntryUtility(K) components.
    """
    side = "CE" if str(direction).upper() in ("BUY", "CE", "LONG") else "PE"
    atm_strike = round(round(fut_ltp / strike_step) * strike_step, 2)
    sign_dir = 1.0 if side == "CE" else -1.0

    # Parse expiry close 15:30 IST
    exp_dt = datetime.strptime(target_expiry, "%Y-%m-%d").replace(hour=15, minute=30, tzinfo=IST)
    tau_years = max(MIN_T, (exp_dt.timestamp() - t_entry) / SECONDS_PER_YEAR)
    spot_equiv = fut_ltp * math.exp(-RISK_FREE_RATE * tau_years)
    tau_prev_2m = max(MIN_T, tau_years + 120.0 / SECONDS_PER_YEAR)
    fut_prev_2m = fut_ltp
    if fut_times and fut_prices:
        if_prev = bisect.bisect_right(fut_times, t_entry - 120.0) - 1
        if if_prev >= 0 and (t_entry - 120.0 - float(fut_times[if_prev])) <= 60.0:
            fut_prev_2m = float(fut_prices[if_prev])
    spot_prev_2m = fut_prev_2m * math.exp(-RISK_FREE_RATE * tau_prev_2m)

    bucket_offsets = {
        "ITM_2": -2 * sign_dir * strike_step,
        "ITM_1": -1 * sign_dir * strike_step,
        "ATM": 0.0,
        "OTM_1_NTM": 1 * sign_dir * strike_step,
        "OTM_2": 2 * sign_dir * strike_step,
    }
    strike_to_bucket = {round(atm_strike + off, 2): lbl for lbl, off in bucket_offsets.items()}

    out: list[dict[str, Any]] = []
    for sym, (u_name, o_type, exp_str, k_val) in option_meta.items():
        if u_name != underlying_short or o_type != side or exp_str != target_expiry:
            continue
        k_round = round(float(k_val), 2)
        bucket = strike_to_bucket.get(k_round)
        if bucket is None:
            continue
        book = option_books.get(sym)
        if not book or not book[0]:
            continue
        o_ts, o_rows = book
        idx = bisect.bisect_right(o_ts, t_entry) - 1
        if idx < 0:
            continue
        quote_age = t_entry - float(o_ts[idx])
        if quote_age > max_quote_age_sec:
            continue

        bid_ex, ask_ex, b0, a0, l1_q, l5_q, vol, oi = o_rows[idx]
        if bid_ex <= 0.0 or ask_ex <= 0.0 or b0 <= 0.0 or a0 < b0:
            continue
        mid0 = 0.5 * (b0 + a0)
        spread = max(0.0, a0 - b0)
        outlay = ask_ex * qty
        buy_fee = float(TradingCalcy.calculate_fo_leg_fees(ask_ex, qty, "BUY", "OPT")["total_friction"])
        sell_fee = float(TradingCalcy.calculate_fo_leg_fees(bid_ex, qty, "SELL", "OPT")["total_friction"])
        rt_friction = round(buy_fee + sell_fee, 2)
        spread_rs = spread * qty
        spread_pct_500 = round(spread_rs / 500.0, 4)

        iv_now = GreeksCalculator.implied_volatility(
            market_price=mid0,
            spot=spot_equiv,
            strike=k_round,
            time_to_expiry_years=tau_years,
            option_type=side,
            risk_free_rate=RISK_FREE_RATE,
            forward=fut_ltp,
        )
        iv_prev_2m = None
        idx_2m = bisect.bisect_right(o_ts, t_entry - 120.0) - 1
        if idx_2m >= 0 and (t_entry - 120.0 - float(o_ts[idx_2m])) <= 30.0:
            _, _, pb0, pa0, *_ = o_rows[idx_2m]
            if pb0 > 0.0 and pa0 >= pb0:
                iv_prev_2m = GreeksCalculator.implied_volatility(
                    market_price=0.5 * (pb0 + pa0),
                    spot=spot_prev_2m,
                    strike=k_round,
                    time_to_expiry_years=tau_prev_2m,
                    option_type=side,
                    risk_free_rate=RISK_FREE_RATE,
                    forward=fut_prev_2m,
                )
        iv_chg_2m = round(iv_now - iv_prev_2m, 6) if (iv_now is not None and iv_prev_2m is not None) else None

        delta = gamma = theta_day = vega_pct = None
        if iv_now is not None and math.isfinite(iv_now) and iv_now > 0.0:
            g = GreeksCalculator.calculate_greeks(
                spot=spot_equiv,
                strike=k_round,
                time_to_expiry_years=tau_years,
                risk_free_rate=RISK_FREE_RATE,
                volatility=iv_now,
                option_type=side,
                forward=fut_ltp,
            )
            delta = round(float(g.delta), 4)
            gamma = round(float(g.gamma), 6)
            theta_day = round(float(g.theta_per_day), 2)
            vega_pct = round(float(g.vega_per_pct), 2)

        abs_delta = abs(delta) if delta is not None else 0.0
        fut_pts_needed = round(
            (500.0 + rt_friction + (ask_ex - bid_ex) * qty) / (max(abs_delta, 0.05) * qty),
            2,
        )
        req_move_over_atr = round(fut_pts_needed / atr_5m, 3) if atr_5m > 0.0 else None

        # Raw un-fitted penalty components per Section 5
        friction_ratio = round(rt_friction / 500.0, 4)
        spread_ratio = round(spread_rs / 500.0, 4)
        iv_expansion_penalty = round(max(0.0, iv_chg_2m), 6) if iv_chg_2m is not None else 0.0
        insufficient_delta_penalty = round(max(0.0, 0.35 - abs_delta), 4)
        liquidity_penalty = round(1.0 - min(1.0, l1_q / max(float(3 * qty), 1.0)), 4)

        reasons: list[str] = []
        if outlay > capital_limit:
            reasons.append("EXCEEDS_50K_CAPITAL")
        if l5_q < qty:
            reasons.append("INSUFFICIENT_L5_DEPTH")
        if spread_pct_500 > max_spread_pct_of_500:
            reasons.append("EXCESSIVE_SPREAD_VS_500")
        if abs_delta < 0.15 or delta is None:
            reasons.append("INSUFFICIENT_DELTA_OR_IV")
        if iv_chg_2m is not None and iv_chg_2m > 0.04:
            reasons.append("EXTREME_IV_EXPANSION")

        out.append({
            "option_symbol": sym,
            "strike": k_round,
            "strike_bucket": bucket,
            "option_type": side,
            "atm_strike": atm_strike,
            "qty": qty,
            "ask_exec": round(ask_ex, 4),
            "bid_exec": round(bid_ex, 4),
            "mid0": round(mid0, 4),
            "spread_pts": round(spread, 4),
            "spread_pct_500": spread_pct_500,
            "capital_outlay_rs": round(outlay, 2),
            "rt_friction_rs": rt_friction,
            "l1_ask_qty": round(l1_q, 2),
            "l5_ask_qty": round(l5_q, 2),
            "volume": round(vol, 0),
            "oi": round(oi, 0),
            "iv": round(iv_now, 6) if iv_now is not None else None,
            "iv_change_2m": iv_chg_2m,
            "delta": delta,
            "gamma": gamma,
            "theta_per_day": theta_day,
            "vega_per_pct": vega_pct,
            "fut_pts_needed_500": fut_pts_needed,
            "req_move_over_atr": req_move_over_atr,
            "friction_ratio": friction_ratio,
            "spread_ratio": spread_ratio,
            "iv_expansion_penalty": iv_expansion_penalty,
            "insufficient_delta_penalty": insufficient_delta_penalty,
            "liquidity_penalty": liquidity_penalty,
            "strike_feasible": len(reasons) == 0,
            "strike_infeasible_reason": ";".join(reasons) if reasons else "",
        })

    order = {lbl: idx for idx, lbl in enumerate(STRIKE_BUCKETS)}
    out.sort(key=lambda r: order.get(r["strike_bucket"], 99))
    return out


def resolve_causal_entry_modes(
    *,
    t_ref: float,
    d_sign: int,
    qty: int,
    atr_5m: float,
    edge_level: float | None,
    require_vwap_aligned: bool,
    fut_times: Sequence[float],
    fut_prices: Sequence[float],
    fut_vwaps: Sequence[float],
    opt_times: Sequence[float],
    opt_rows: Sequence[tuple[float, float, float, float, float, float, float, float]],
    session_end_ts: float,
    max_spread_rs: float = 150.0,
    max_expansion_rs: float = 250.0,
) -> dict[str, dict[str, Any]]:
    """Resolve causal entry timestamps strictly chronologically from `t_ref`.

    Modes resolved:
      - ONSET_ENTRY: first tick in [t_ref, t_ref + 45s] with small breakout dist,
        trend alignment (if required), acceptable spread, and < 50% of 500 consumed vs 60s prior mid.
      - FIRST_STALL: first 5s pause within 30s after ONSET without structure failure.
      - PULLBACK_30S / PULLBACK_60S: first tick inside fixed 30s / 60s post-onset window
        with causal pre_30s <= 0, intact structure, and ask <= onset_ask + spread + 1 tick.
      - COMPRESSION_ACCEPTANCE: holds beyond edge across >= 2 checks spaced >= 15s (<= 90s max).
      - LATER_CONFIRMATION: earliest tick in (t_onset, t_onset + 180s] where move >= 0.40 * atr_5m.
    """
    resolved: dict[str, dict[str, Any]] = {}
    if not fut_times or not opt_times or t_ref >= session_end_ts:
        return resolved

    i_f0 = bisect.bisect_left(fut_times, t_ref)
    if i_f0 >= len(fut_times):
        return resolved

    atr_use = max(float(atr_5m or 10.0), 1.0)
    f_ref = float(fut_prices[i_f0])
    edge = float(edge_level) if edge_level is not None else f_ref

    def _opt_at(tk: float) -> tuple[float, float, float, float] | None:
        j = bisect.bisect_right(opt_times, tk) - 1
        if j < 0 or (tk - float(opt_times[j])) > 10.0:
            return None
        bid_ex, ask_ex, b0, a0, *_ = opt_rows[j]
        if ask_ex <= 0.0 or b0 <= 0.0 or a0 < b0:
            return None
        return float(bid_ex), float(ask_ex), float(b0), float(a0)

    def _prior_mid_60s(tk: float) -> float | None:
        j = bisect.bisect_right(opt_times, tk - 60.0) - 1
        if j < 0 or (tk - 60.0 - float(opt_times[j])) > 60.0:
            return None
        _, _, pb0, pa0, *_ = opt_rows[j]
        return 0.5 * (float(pb0) + float(pa0)) if (pb0 > 0.0 and pa0 >= pb0) else None

    def _fut_lookback(tk: float, lag_sec: float) -> float | None:
        j = bisect.bisect_right(fut_times, tk - lag_sec) - 1
        if j < 0 or (tk - lag_sec - float(fut_times[j])) > 60.0:
            return None
        return float(fut_prices[j])

    def _rec(mode: str, tk: float, fk: float, vw_k: float, ob: tuple[float, float, float, float]) -> dict[str, Any]:
        return {
            "entry_mode": mode,
            "t_entry": round(tk, 3),
            "delay_from_ref_sec": round(tk - t_ref, 3),
            "fut_ltp": round(fk, 4),
            "vwap_fut": round(vw_k, 4),
            "entry_bid_exec": round(ob[0], 4),
            "entry_ask_exec": round(ob[1], 4),
            "entry_spread_pts": round(max(0.0, ob[3] - ob[2]), 4),
        }

    # 1. ONSET_ENTRY within [t_ref, t_ref + 45s]
    i_end_45 = bisect.bisect_right(fut_times, min(t_ref + 45.0, session_end_ts))
    onset: dict[str, Any] | None = None
    for k in range(i_f0, i_end_45):
        tk = float(fut_times[k])
        fk = float(fut_prices[k])
        vw_k = float(fut_vwaps[k]) if fut_vwaps[k] > 0.0 else fk
        dist = d_sign * (fk - edge)
        if dist < -0.10 * atr_use or dist > 0.35 * atr_use:
            continue
        if require_vwap_aligned and d_sign * (fk - vw_k) < 0.0:
            continue
        ob = _opt_at(tk)
        if ob is None:
            continue
        spread_rs = max(0.0, ob[3] - ob[2]) * qty
        if spread_rs > max_spread_rs:
            continue
        mid60 = _prior_mid_60s(tk)
        if mid60 is not None and ((ob[1] - mid60) * qty) >= max_expansion_rs:
            continue
        onset = _rec("ONSET_ENTRY", tk, fk, vw_k, ob)
        resolved["ONSET_ENTRY"] = onset
        break

    # 2. COMPRESSION_ACCEPTANCE within [t_ref, t_ref + 90s] (chronological >= 15s hold above edge)
    i_end_90 = bisect.bisect_right(fut_times, min(t_ref + 90.0, session_end_ts))
    first_hold_ts: float | None = None
    for k in range(i_f0, i_end_90):
        tk = float(fut_times[k])
        fk = float(fut_prices[k])
        vw_k = float(fut_vwaps[k]) if fut_vwaps[k] > 0.0 else fk
        dist = d_sign * (fk - edge)
        if dist <= 0.10:  # slipped back inside edge (> 0.10 tolerance)
            if first_hold_ts is not None and dist < -0.15 * atr_use:
                first_hold_ts = None
            continue
        if first_hold_ts is None:
            first_hold_ts = tk
            continue
        if (tk - first_hold_ts) >= 15.0:
            if require_vwap_aligned and d_sign * (fk - vw_k) < 0.0:
                continue
            ob = _opt_at(tk)
            if ob is None or (max(0.0, ob[3] - ob[2]) * qty) > max_spread_rs:
                continue
            mid60 = _prior_mid_60s(tk)
            if mid60 is not None and ((ob[1] - mid60) * qty) >= max_expansion_rs:
                continue
            resolved["COMPRESSION_ACCEPTANCE"] = _rec("COMPRESSION_ACCEPTANCE", tk, fk, vw_k, ob)
            break

    anchor = onset if onset is not None else {
        "t_entry": t_ref,
        "fut_ltp": f_ref,
        "entry_ask_exec": (_opt_at(t_ref) or (0.0, 0.0, 0.0, 0.0))[1],
        "entry_spread_pts": 0.0,
    }
    t_anc = float(anchor["t_entry"])
    ask_anc = float(anchor["entry_ask_exec"])
    i_anc = bisect.bisect_right(fut_times, t_anc)

    # 3. FIRST_STALL within 30s after anchor
    i_end_stall = bisect.bisect_right(fut_times, min(t_anc + 30.0, session_end_ts))
    for k in range(i_anc, i_end_stall):
        tk = float(fut_times[k])
        if (tk - t_anc) < 3.0:
            continue
        fk = float(fut_prices[k])
        vw_k = float(fut_vwaps[k]) if fut_vwaps[k] > 0.0 else fk
        if d_sign * (fk - edge) < -0.25 * atr_use:
            break
        if require_vwap_aligned and d_sign * (fk - vw_k) < 0.0:
            break
        f5 = _fut_lookback(tk, 5.0)
        if f5 is None or d_sign * (fk - f5) > 0.5:
            continue
        ob = _opt_at(tk)
        if ob is None or (max(0.0, ob[3] - ob[2]) * qty) > max_spread_rs:
            continue
        if ask_anc > 0.0 and ob[1] > ask_anc + max(ob[3] - ob[2], 0.5):
            continue
        resolved["FIRST_STALL"] = _rec("FIRST_STALL", tk, fk, vw_k, ob)
        break

    # 4. PULLBACK_30S and PULLBACK_60S (fixed observation windows)
    for w_sec in (30.0, 60.0):
        lbl = f"PULLBACK_{int(w_sec)}S"
        i_end_pb = bisect.bisect_right(fut_times, min(t_anc + w_sec, session_end_ts))
        for k in range(i_anc, i_end_pb):
            tk = float(fut_times[k])
            if (tk - t_anc) < 2.0:
                continue
            fk = float(fut_prices[k])
            vw_k = float(fut_vwaps[k]) if fut_vwaps[k] > 0.0 else fk
            if d_sign * (fk - edge) < -0.25 * atr_use:
                break
            if require_vwap_aligned and d_sign * (fk - vw_k) < 0.0:
                break
            f30 = _fut_lookback(tk, 30.0)
            if f30 is None or (d_sign * (fk - f30)) > 0.0:
                continue
            ob = _opt_at(tk)
            if ob is None or (max(0.0, ob[3] - ob[2]) * qty) > max_spread_rs:
                continue
            if ask_anc > 0.0 and ob[1] > ask_anc + max(1.0, ob[3] - ob[2]):
                continue
            resolved[lbl] = _rec(lbl, tk, fk, vw_k, ob)
            break

    # 5. LATER_CONFIRMATION (>= 0.40 * ATR_5m move from anchor within 180s)
    i_end_late = bisect.bisect_right(fut_times, min(t_anc + 180.0, session_end_ts))
    f_anc = float(anchor["fut_ltp"])
    for k in range(i_anc, i_end_late):
        tk = float(fut_times[k])
        fk = float(fut_prices[k])
        vw_k = float(fut_vwaps[k]) if fut_vwaps[k] > 0.0 else fk
        if (d_sign * (fk - f_anc)) < 0.40 * atr_use:
            continue
        ob = _opt_at(tk)
        if ob is None:
            continue
        resolved["LATER_CONFIRMATION"] = _rec("LATER_CONFIRMATION", tk, fk, vw_k, ob)
        break

    return resolved

