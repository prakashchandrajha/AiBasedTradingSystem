"""Causal timing-state feature extractor and mutually exclusive classifier.

Strictly zero-lookahead: all volatility baselines, trailing highs/lows,
multi-minute bars, and compression boxes are built exclusively from ticks and
completed intervals strictly prior to candidate timestamp ``t``.

Observational only: emits diagnostic timing telemetry and state labels without
gating live order promotion.
"""
from __future__ import annotations

import bisect
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime
import math
from statistics import median
from typing import Any
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

TIMING_STATES: tuple[str, ...] = (
    "POST_BURST_CHASE",
    "FRESH_COMPRESSION_BREAK",
    "PULLBACK_OR_STALL",
    "COUNTER_VWAP_FADE",
    "LOW_VOL_CHOP",
    "UNCLASSIFIED",
)


@dataclass(frozen=True)
class CompletedBar:
    """One completed OHLC interval whose end boundary is strictly <= t_now."""

    bucket_id: int
    start_ts: float
    end_ts: float
    open: float
    high: float
    low: float
    close: float
    tick_count: int

    @property
    def range_pts(self) -> float:
        return max(0.0, self.high - self.low)


@dataclass
class _OpenBar:
    bucket_id: int
    interval_sec: int
    open: float
    high: float
    low: float
    close: float
    tick_count: int = 1

    def update(self, price: float) -> None:
        if price > self.high:
            self.high = price
        if price < self.low:
            self.low = price
        self.close = price
        self.tick_count += 1

    def finalize(self) -> CompletedBar:
        start_ts = float(self.bucket_id * self.interval_sec)
        return CompletedBar(
            bucket_id=self.bucket_id,
            start_ts=start_ts,
            end_ts=start_ts + float(self.interval_sec),
            open=self.open,
            high=self.high,
            low=self.low,
            close=self.close,
            tick_count=self.tick_count,
        )


@dataclass
class TimingClassification:
    """Causal diagnostic features and mutually exclusive timing state."""

    timing_state: str
    price_action_substate: str
    unclassified_reason: str | None
    direction_sign: int
    ist_time: str
    fut_ltp: float
    pre_15s: float | None
    pre_30s: float | None
    pre_2m: float | None
    pre_5m: float | None
    pos2: float | None
    pos5: float | None
    pos10: float | None
    pos10_raw: float | None
    low10: float | None
    high10: float | None
    atr_5m: float | None
    completed_bars_1m: int
    completed_bars_5m: int
    realized_range_1m: float | None
    realized_range_5m: float | None
    partial_range_1m: float | None
    partial_range_5m: float | None
    median_range_1m_30m: float | None
    median_range_5m_60m: float | None
    expansion_ratio_1m: float | None
    expansion_ratio_5m: float | None
    range_5m_over_med60: float | None
    range_10m_over_med60: float | None
    compression_valid: bool
    breakout_distance: float | None
    breakout_age_sec: float | None
    is_first_compression_break: bool
    is_late_continuation: bool
    vwap_fut: float | None
    vwap_dist_dir: float | None
    z_dir: float | None
    trend_aligned: bool | None
    counter_vwap: bool | None
    runway_to_vwap: float | None
    is_chase_rule_a: bool
    is_chase_rule_b: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _lookup_price_at_or_before(
    times: list[float],
    prices: list[float],
    target_ts: float,
    *,
    max_staleness_sec: float = 120.0,
) -> float | None:
    """Return latest price with timestamp <= target_ts, never interpolating forward."""
    if not times:
        return None
    idx = bisect.bisect_right(times, target_ts) - 1
    if idx < 0:
        return None
    if (target_ts - times[idx]) > max_staleness_sec:
        return None
    return prices[idx]


def _trailing_range_pos(
    times: list[float],
    prices: list[float],
    *,
    t_now: float,
    price_now: float,
    window_sec: float,
    direction_sign: int,
    tick_size: float,
) -> tuple[float | None, float | None, float | None, float | None]:
    """Compute (clamped_pos, raw_pos, low, high) over [t_now - window_sec, t_now)."""
    lo_t = t_now - float(window_sec)
    i0 = bisect.bisect_left(times, lo_t)
    i1 = bisect.bisect_left(times, t_now)
    if (i1 - i0) < 2:
        return None, None, None, None
    win = prices[i0:i1]
    low = min(win)
    high = max(win)
    span = max(high - low, max(tick_size, 0.05))
    raw = (
        (price_now - low) / span
        if direction_sign > 0
        else (high - price_now) / span
    )
    clamped = min(1.0, max(0.0, raw))
    return round(clamped, 4), round(raw, 4), round(low, 4), round(high, 4)


def _compute_atr(bars: list[CompletedBar], period: int = 14) -> float | None:
    """Compute simple mean True Range over last `period` completed bars."""
    if len(bars) < 2:
        return None
    sample = bars[-period:]
    start_idx = max(1, len(bars) - len(sample))
    trs: list[float] = []
    for idx in range(start_idx, len(bars)):
        b = bars[idx]
        prev_c = bars[idx - 1].close
        tr = max(b.range_pts, abs(b.high - prev_c), abs(b.low - prev_c))
        trs.append(tr)
    if not trs:
        return None
    return sum(trs) / float(len(trs))


class CausalTimingClassifier:
    """Maintains causal futures history and classifies candidate timing states."""

    def __init__(self, *, tick_size: float = 0.05) -> None:
        self.tick_size = max(float(tick_size or 0.05), 0.05)
        self._tick_times: list[float] = []
        self._tick_prices: list[float] = []
        self._open_1m: _OpenBar | None = None
        self._open_5m: _OpenBar | None = None
        self.completed_1m: deque[CompletedBar] = deque(maxlen=120)
        self.completed_5m: deque[CompletedBar] = deque(maxlen=60)
        self._comp_box_id: int | None = None
        self._comp_low: float | None = None
        self._comp_high: float | None = None
        self._comp_break_ts: dict[int, float] = {}
        self._comp_break_seq: dict[int, int] = {}

    def on_futures_tick(self, *, ts: float, price: float, tick_size: float | None = None) -> None:
        """Ingest one futures observation strictly chronologically."""
        if not math.isfinite(ts) or ts <= 0.0 or not math.isfinite(price) or price <= 0.0:
            return
        if tick_size is not None and math.isfinite(tick_size) and tick_size > 0.0:
            self.tick_size = float(tick_size)
        if self._tick_times:
            if ts < self._tick_times[-1]:
                return
            if ts == self._tick_times[-1] and price == self._tick_prices[-1]:
                return

        self._tick_times.append(float(ts))
        self._tick_prices.append(float(price))
        # Prune ticks older than 75 minutes once buffer grows large
        if len(self._tick_times) > 4000 and (ts - self._tick_times[0]) > 4500.0:
            cutoff = ts - 4500.0
            cut_idx = bisect.bisect_left(self._tick_times, cutoff)
            if cut_idx > 0:
                self._tick_times = self._tick_times[cut_idx:]
                self._tick_prices = self._tick_prices[cut_idx:]

        b1 = int(ts // 60.0)
        if self._open_1m is None:
            self._open_1m = _OpenBar(b1, 60, price, price, price, price)
        elif b1 > self._open_1m.bucket_id:
            self.completed_1m.append(self._open_1m.finalize())
            self._open_1m = _OpenBar(b1, 60, price, price, price, price)
        else:
            self._open_1m.update(price)

        b5 = int(ts // 300.0)
        if self._open_5m is None:
            self._open_5m = _OpenBar(b5, 300, price, price, price, price)
        elif b5 > self._open_5m.bucket_id:
            self.completed_5m.append(self._open_5m.finalize())
            self._open_5m = _OpenBar(b5, 300, price, price, price, price)
            self._refresh_completed_compression_box()
        else:
            self._open_5m.update(price)

        self._track_active_compression_break(ts=ts, price=price)

    def _refresh_completed_compression_box(self) -> None:
        """Identify completed multi-minute compression box on 5m bar rollover."""
        bars = list(self.completed_5m)
        if len(bars) < 4:
            self._comp_box_id = None
            self._comp_low = None
            self._comp_high = None
            self._comp_break_ts.clear()
            self._comp_break_seq.clear()
            return
        last_two = bars[-2:]
        box_low = min(b.low for b in last_two)
        box_high = max(b.high for b in last_two)
        range_10m = max(0.0, box_high - box_low)
        range_5m = last_two[-1].range_pts

        hist_before_box = bars[:-2][-12:]
        hist_ranges_5m = [b.range_pts for b in hist_before_box]
        hist_ranges_10m = [
            max(hist_before_box[i - 1].high, hist_before_box[i].high)
            - min(hist_before_box[i - 1].low, hist_before_box[i].low)
            for i in range(1, len(hist_before_box))
        ]
        if len(hist_ranges_5m) < 2 or not hist_ranges_10m:
            self._comp_box_id = None
            return
        med5 = max(median(hist_ranges_5m), self.tick_size)
        med10 = max(median(hist_ranges_10m), self.tick_size)
        if (range_10m / med10) < 0.75 or (range_5m / med5) < 0.75:
            self._comp_box_id = last_two[-1].bucket_id
            self._comp_low = box_low
            self._comp_high = box_high
            self._comp_break_ts = {}
            self._comp_break_seq = {}
        else:
            self._comp_box_id = None
            self._comp_low = None
            self._comp_high = None
            self._comp_break_ts = {}
            self._comp_break_seq = {}

    def _track_active_compression_break(self, *, ts: float, price: float) -> None:
        if self._comp_box_id is None or self._comp_high is None or self._comp_low is None:
            return
        if price > (self._comp_high + self.tick_size):
            if 1 not in self._comp_break_ts:
                self._comp_break_ts[1] = ts
                self._comp_break_seq[1] = 1
            else:
                self._comp_break_seq[1] = self._comp_break_seq.get(1, 1) + 1
        elif price < (self._comp_low - self.tick_size):
            if -1 not in self._comp_break_ts:
                self._comp_break_ts[-1] = ts
                self._comp_break_seq[-1] = 1
            else:
                self._comp_break_seq[-1] = self._comp_break_seq.get(-1, 1) + 1

    def classify_candidate(
        self,
        *,
        ts: float,
        price: float,
        direction: str,
        vwap_fut: float | None = None,
        z_dir: float | None = None,
        tick_size: float | None = None,
    ) -> TimingClassification:
        """Classify candidate at (ts, price) strictly from causal history."""
        ts = float(ts)
        price = float(price)
        if tick_size is not None and math.isfinite(tick_size) and tick_size > 0.0:
            self.tick_size = float(tick_size)
        d = 1 if str(direction).strip().upper() in ("BUY", "CE", "LONG") else -1
        ist_str = datetime.fromtimestamp(ts, IST).strftime("%H:%M:%S")

        p15 = _lookup_price_at_or_before(self._tick_times, self._tick_prices, ts - 15.0)
        p30 = _lookup_price_at_or_before(self._tick_times, self._tick_prices, ts - 30.0)
        p120 = _lookup_price_at_or_before(self._tick_times, self._tick_prices, ts - 120.0)
        p300 = _lookup_price_at_or_before(self._tick_times, self._tick_prices, ts - 300.0)

        pre_15s = round(d * (price - p15), 4) if p15 is not None else None
        pre_30s = round(d * (price - p30), 4) if p30 is not None else None
        pre_2m = round(d * (price - p120), 4) if p120 is not None else None
        pre_5m = round(d * (price - p300), 4) if p300 is not None else None

        pos2, _, _, _ = _trailing_range_pos(
            self._tick_times, self._tick_prices, t_now=ts, price_now=price,
            window_sec=120.0, direction_sign=d, tick_size=self.tick_size,
        )
        pos5, _, _, _ = _trailing_range_pos(
            self._tick_times, self._tick_prices, t_now=ts, price_now=price,
            window_sec=300.0, direction_sign=d, tick_size=self.tick_size,
        )
        pos10, pos10_raw, low10, high10 = _trailing_range_pos(
            self._tick_times, self._tick_prices, t_now=ts, price_now=price,
            window_sec=600.0, direction_sign=d, tick_size=self.tick_size,
        )

        bars_1m = list(self.completed_1m)
        if self._open_1m is not None and int(ts // 60.0) > self._open_1m.bucket_id:
            bars_1m.append(self._open_1m.finalize())
        bars_5m = list(self.completed_5m)
        if self._open_5m is not None and int(ts // 300.0) > self._open_5m.bucket_id:
            bars_5m.append(self._open_5m.finalize())
            # Refresh local view of compression box if bar rolled on time boundary
            if len(bars_5m) >= 4:
                last_two = bars_5m[-2:]
                box_low = min(b.low for b in last_two)
                box_high = max(b.high for b in last_two)
                hist_before = bars_5m[:-2][-12:]
                hr5 = [b.range_pts for b in hist_before]
                hr10 = [
                    max(hist_before[i - 1].high, hist_before[i].high)
                    - min(hist_before[i - 1].low, hist_before[i].low)
                    for i in range(1, len(hist_before))
                ]
                if len(hr5) >= 2 and hr10:
                    med5_b = max(median(hr5), self.tick_size)
                    med10_b = max(median(hr10), self.tick_size)
                    if ((box_high - box_low) / med10_b) < 0.75 or (last_two[-1].range_pts / med5_b) < 0.75:
                        self._comp_box_id = last_two[-1].bucket_id
                        self._comp_low = box_low
                        self._comp_high = box_high
        atr_5m_val = _compute_atr(bars_5m, period=14)
        atr_5m = round(atr_5m_val, 4) if atr_5m_val is not None else None

        realized_1m = round(bars_1m[-1].range_pts, 4) if bars_1m else None
        realized_5m = round(bars_5m[-1].range_pts, 4) if bars_5m else None
        partial_1m = (
            round(self._open_1m.high - self._open_1m.low, 4)
            if (self._open_1m is not None and int(ts // 60.0) == self._open_1m.bucket_id)
            else 0.0
        )
        partial_5m = (
            round(self._open_5m.high - self._open_5m.low, 4)
            if (self._open_5m is not None and int(ts // 300.0) == self._open_5m.bucket_id)
            else 0.0
        )

        prior_1m_30 = [b.range_pts for b in bars_1m[:-1][-30:]]
        prior_5m_60 = [b.range_pts for b in bars_5m[:-1][-12:]]
        med_1m_30 = round(median(prior_1m_30), 4) if len(prior_1m_30) >= 5 else None
        med_5m_60 = round(median(prior_5m_60), 4) if len(prior_5m_60) >= 3 else None

        exp_1m = (
            round(realized_1m / max(med_1m_30, self.tick_size), 4)
            if realized_1m is not None and med_1m_30 is not None else None
        )
        exp_5m = (
            round(realized_5m / max(med_5m_60, self.tick_size), 4)
            if realized_5m is not None and med_5m_60 is not None else None
        )

        range_10m_over_med60 = None
        if len(bars_5m) >= 5:
            last2 = bars_5m[-2:]
            r10 = max(b.high for b in last2) - min(b.low for b in last2)
            prev_bars = bars_5m[:-2][-12:]
            prev_10s = [
                max(prev_bars[i - 1].high, prev_bars[i].high)
                - min(prev_bars[i - 1].low, prev_bars[i].low)
                for i in range(1, len(prev_bars))
            ]
            if prev_10s:
                range_10m_over_med60 = round(r10 / max(median(prev_10s), self.tick_size), 4)

        comp_valid = (
            self._comp_box_id is not None
            and self._comp_low is not None
            and self._comp_high is not None
        )
        breakout_distance = None
        breakout_age = None
        is_first_break = False
        is_late_cont = False
        if comp_valid and self._comp_high is not None and self._comp_low is not None:
            edge = self._comp_high if d > 0 else self._comp_low
            raw_dist = d * (price - edge)
            if raw_dist > self.tick_size:
                breakout_distance = round(raw_dist, 4)
                first_t = self._comp_break_ts.get(d)
                breakout_age = round(max(0.0, ts - first_t), 3) if first_t is not None else 0.0
                is_first_break = breakout_age <= 60.0
                is_late_cont = breakout_age > 60.0
            else:
                breakout_distance = 0.0

        vwap_val = float(vwap_fut) if (vwap_fut is not None and math.isfinite(vwap_fut) and vwap_fut > 0.0) else None
        vwap_dist_dir = round(d * (price - vwap_val), 4) if vwap_val is not None else None
        if z_dir is None and vwap_dist_dir is not None and atr_5m_val is not None and atr_5m_val > 0.0:
            z_dir_clean = round(vwap_dist_dir / max(atr_5m_val, self.tick_size), 4)
        elif z_dir is not None and math.isfinite(z_dir):
            z_dir_clean = round(float(z_dir), 4)
        else:
            z_dir_clean = None
        trend_aligned = (z_dir_clean >= 0.0) if z_dir_clean is not None else None
        counter_vwap = (z_dir_clean < 0.0) if z_dir_clean is not None else None
        runway_to_vwap = round(max(0.0, -vwap_dist_dir), 4) if vwap_dist_dir is not None else None

        is_chase_a = bool(
            pre_30s is not None
            and atr_5m_val is not None
            and atr_5m_val > 0.0
            and pos10 is not None
            and pre_30s > (0.50 * atr_5m_val)
            and pos10 >= 0.75
        )
        is_chase_b = bool(
            pre_30s is not None
            and atr_5m_val is not None
            and atr_5m_val > 0.0
            and pos10 is not None
            and pre_30s > (0.40 * atr_5m_val)
            and pos10 >= 0.75
        )

        # Sub-state reflects price-action geometry independent of VWAP side
        unclassified_reason: str | None = None
        if atr_5m_val is None or pos10 is None or pre_30s is None or len(bars_5m) < 2:
            substate = "UNCLASSIFIED"
            unclassified_reason = "INSUFFICIENT_CAUSAL_HISTORY"
        elif is_first_break:
            substate = "FRESH_COMPRESSION_BREAK"
        elif is_chase_b:
            substate = "POST_BURST_CHASE"
        elif exp_5m is not None and exp_5m <= 1.0 and (exp_1m is None or exp_1m <= 1.0):
            substate = "LOW_VOL_CHOP"
        elif pre_30s <= (0.10 * atr_5m_val):
            substate = "PULLBACK_OR_STALL"
        else:
            substate = "UNCLASSIFIED"
            unclassified_reason = "MID_TREND_EXPANSION"

        # Mutually exclusive Step-5 classification
        if z_dir_clean is None or atr_5m_val is None or pos10 is None or pre_30s is None:
            timing_state = "UNCLASSIFIED"
            if unclassified_reason is None:
                unclassified_reason = "MISSING_TIMING_INPUTS"
        elif z_dir_clean < 0.0:
            timing_state = "COUNTER_VWAP_FADE"
        elif substate in ("FRESH_COMPRESSION_BREAK", "POST_BURST_CHASE", "LOW_VOL_CHOP", "PULLBACK_OR_STALL"):
            timing_state = substate
        else:
            timing_state = "UNCLASSIFIED"

        return TimingClassification(
            timing_state=timing_state,
            price_action_substate=substate,
            unclassified_reason=unclassified_reason,
            direction_sign=d,
            ist_time=ist_str,
            fut_ltp=round(price, 4),
            pre_15s=pre_15s,
            pre_30s=pre_30s,
            pre_2m=pre_2m,
            pre_5m=pre_5m,
            pos2=pos2,
            pos5=pos5,
            pos10=pos10,
            pos10_raw=pos10_raw,
            low10=low10,
            high10=high10,
            atr_5m=atr_5m,
            completed_bars_1m=len(bars_1m),
            completed_bars_5m=len(bars_5m),
            realized_range_1m=realized_1m,
            realized_range_5m=realized_5m,
            partial_range_1m=partial_1m,
            partial_range_5m=partial_5m,
            median_range_1m_30m=med_1m_30,
            median_range_5m_60m=med_5m_60,
            expansion_ratio_1m=exp_1m,
            expansion_ratio_5m=exp_5m,
            range_5m_over_med60=exp_5m,
            range_10m_over_med60=range_10m_over_med60,
            compression_valid=comp_valid,
            breakout_distance=breakout_distance,
            breakout_age_sec=breakout_age,
            is_first_compression_break=is_first_break,
            is_late_continuation=is_late_cont,
            vwap_fut=vwap_val,
            vwap_dist_dir=vwap_dist_dir,
            z_dir=z_dir_clean,
            trend_aligned=trend_aligned,
            counter_vwap=counter_vwap,
            runway_to_vwap=runway_to_vwap,
            is_chase_rule_a=is_chase_a,
            is_chase_rule_b=is_chase_b,
        )
