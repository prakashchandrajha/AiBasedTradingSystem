"""Strictly causal stream-gap and blackout health monitor for ~0.7s snapshot streams."""
from __future__ import annotations

from collections import deque
import math
import statistics
from typing import Any, Optional

from src.microstructure.v2_params import (
    GAP_MULTIPLIER_K,
    MICRO_VOL_HALFLIFE_SNAPS,
)


class StreamHealthMonitor:
    """Monitors inter-snapshot intervals and freezes estimators after blackouts.

    Warm-up length is derived directly from `GAP_MULTIPLIER_K` (zero extra free parameters).
    """

    __slots__ = (
        "gap_multiplier_k",
        "warmup_snaps",
        "_dt_window",
        "_prev_ts",
        "_healthy_streak",
        "blackout_count",
    )

    def __init__(
        self,
        *,
        gap_multiplier_k: float = GAP_MULTIPLIER_K,
        window_snaps: int = int(MICRO_VOL_HALFLIFE_SNAPS),
    ) -> None:
        self.gap_multiplier_k = float(gap_multiplier_k)
        self.warmup_snaps = max(2, int(round(self.gap_multiplier_k)))
        self._dt_window: deque[float] = deque(maxlen=max(2, int(window_snaps)))
        self._prev_ts: Optional[float] = None
        self._healthy_streak: int = 0
        self.blackout_count: int = 0

    def reset(self) -> None:
        self._dt_window.clear()
        self._prev_ts = None
        self._healthy_streak = 0

    def _median_dt(self) -> Optional[float]:
        n = len(self._dt_window)
        if n < 2:
            return None
        s = sorted(self._dt_window)
        mid = n // 2
        if n % 2 == 1:
            return s[mid]
        return (s[mid - 1] + s[mid]) / 2

    @property
    def staleness_bound_sec(self) -> Optional[float]:
        """Maximum tolerated interval before declaring stream/cache stale."""
        med = self._median_dt()
        if med is None or med <= 0.0:
            return None
        return self.gap_multiplier_k * med

    def update(self, ts: float) -> dict[str, Any]:
        """Advance monitor by one stream timestamp and report data-health status."""
        if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts):
            self._healthy_streak = 0
            return {
                "valid": False,
                "reason": "NON_FINITE_TS",
                "dt": None,
                "median_dt": self._median_dt(),
                "warmup_remaining": self.warmup_snaps,
            }

        cur_ts = float(ts)
        if self._prev_ts is None:
            self._prev_ts = cur_ts
            self._healthy_streak = 1
            return {
                "valid": False,
                "reason": "INIT_WARMUP",
                "dt": None,
                "median_dt": None,
                "warmup_remaining": max(0, self.warmup_snaps - self._healthy_streak),
            }

        dt = cur_ts - self._prev_ts
        if not math.isfinite(dt) or dt <= 0.0:
            self._healthy_streak = 0
            return {
                "valid": False,
                "reason": "NON_MONOTONIC_TS",
                "dt": dt if math.isfinite(dt) else None,
                "median_dt": self._median_dt(),
                "warmup_remaining": self.warmup_snaps,
            }

        median_dt = self._median_dt()
        if median_dt is not None and median_dt > 0.0 and dt > self.gap_multiplier_k * median_dt:
            self.blackout_count += 1
            self._prev_ts = cur_ts
            self._healthy_streak = 1
            return {
                "valid": False,
                "reason": "STREAM_GAP_BLACKOUT",
                "dt": dt,
                "median_dt": median_dt,
                "warmup_remaining": max(0, self.warmup_snaps - self._healthy_streak),
            }

        self._prev_ts = cur_ts
        self._dt_window.append(dt)
        self._healthy_streak += 1
        is_valid = self._healthy_streak >= self.warmup_snaps
        return {
            "valid": is_valid,
            "reason": "OK" if is_valid else "WARMUP",
            "dt": dt,
            "median_dt": self._median_dt(),
            "warmup_remaining": 0 if is_valid else (self.warmup_snaps - self._healthy_streak),
        }


class FeedHealthScorer:
    """Causal 0.0-1.0 feed health scorer for conflated Kite MODE_FULL snapshots.

    Evaluates five microstructure health signals without lookahead:
      1) age_score: live wall/receipt age vs exchange_timestamp
      2) rate_score: inter-update dt (and live silence) vs causal session median dt
      3) frozen_score: identical L1-L5 book repeating across trades/LTP moves or long idle
      4) book_score: locked (bid >= ask) / crossed / zero-qty / non-monotonic ladder
      5) spread_score: current spread vs prior causal session median spread
    """

    def __init__(
        self,
        *,
        is_option: bool = False,
        window_size: int = 300,
    ) -> None:
        self.is_option = bool(is_option)
        self.window_size = max(30, int(window_size))
        self.stale_warn_sec = 3.0 if self.is_option else 2.0
        self.stale_zero_sec = 10.0 if self.is_option else 6.0
        self.frozen_idle_sec = 20.0 if self.is_option else 12.0
        self.min_median_dt = 0.50 if self.is_option else 0.40
        self.min_median_spread = 0.15 if self.is_option else 0.10
        self.reset()

    def reset(self) -> None:
        self._last_receipt_ts: float | None = None
        self._last_exchange_ts: float | None = None
        self._last_dt: float | None = None
        self._dt_history: deque[float] = deque(maxlen=self.window_size)
        self._spread_history: deque[float] = deque(maxlen=self.window_size)
        self._last_book_sig: tuple[tuple[tuple[float, float], ...], tuple[tuple[float, float], ...]] | None = None
        self._last_book_change_ts: float | None = None
        self._last_ltp: float | None = None
        self._last_volume: float | None = None
        self._frozen_trade_streak: int = 0
        self._last_book_score: float = 1.0
        self._last_spread_score: float = 1.0
        self._last_spread: float | None = None
        self._last_has_depth: bool = False
        self._last_clock_skew_bad: bool = False

    @staticmethod
    def _extract_ladder_signature(
        depth: Any,
    ) -> tuple[
        tuple[tuple[float, float], ...] | None,
        tuple[tuple[float, float], ...] | None,
        float,
        float,
        float,
    ]:
        if not isinstance(depth, dict):
            return None, None, 0.0, 0.0, 0.0
        buys = depth.get("buy") or depth.get("bids") or []
        sells = depth.get("sell") or depth.get("asks") or []
        if not buys or not sells:
            return None, None, 0.0, 0.0, 0.0

        b_lvls: list[tuple[float, float]] = []
        a_lvls: list[tuple[float, float]] = []
        for row in buys[:5]:
            if isinstance(row, dict):
                try:
                    p = float(row.get("price", 0.0) or 0.0)
                    q = float(row.get("quantity", 0.0) or 0.0)
                except (TypeError, ValueError, OverflowError):
                    continue
                if math.isfinite(p) and math.isfinite(q):
                    b_lvls.append((round(p, 4), round(q, 2)))
        for row in sells[:5]:
            if isinstance(row, dict):
                try:
                    p = float(row.get("price", 0.0) or 0.0)
                    q = float(row.get("quantity", 0.0) or 0.0)
                except (TypeError, ValueError, OverflowError):
                    continue
                if math.isfinite(p) and math.isfinite(q):
                    a_lvls.append((round(p, 4), round(q, 2)))

        if not b_lvls or not a_lvls:
            return None, None, 0.0, 0.0, 0.0

        b0_p, b0_q = b_lvls[0]
        a0_p, a0_q = a_lvls[0]
        if b0_p <= 0.0 or a0_p <= 0.0 or b0_q <= 0.0 or a0_q <= 0.0 or b0_p >= a0_p:
            return tuple(b_lvls), tuple(a_lvls), b0_p, a0_p, 0.0

        # Check ladder monotonicity (descending bids, ascending asks)
        mono_ok = True
        for i in range(1, len(b_lvls)):
            if b_lvls[i][0] > b_lvls[i - 1][0]:
                mono_ok = False
                break
        if mono_ok:
            for i in range(1, len(a_lvls)):
                if a_lvls[i][0] < a_lvls[i - 1][0]:
                    mono_ok = False
                    break
        return tuple(b_lvls), tuple(a_lvls), b0_p, a0_p, (1.0 if mono_ok else 0.35)

    def update(
        self,
        *,
        receipt_ts: float,
        exchange_ts: float | None,
        depth: Any,
        ltp: float | None = None,
        cumulative_volume: float | None = None,
    ) -> dict[str, Any]:
        """Consume one snapshot causally and return current health assessment."""
        rx = float(receipt_ts)
        if not math.isfinite(rx) or rx <= 0.0:
            return self.score_at(now_ts=0.0)

        if self._last_receipt_ts is not None:
            dt = rx - self._last_receipt_ts
            if math.isfinite(dt) and dt > 0.0:
                self._last_dt = dt
                # Exclude extreme outage gaps from corrupting normal cadence baseline
                if dt <= 60.0:
                    self._dt_history.append(dt)
        self._last_receipt_ts = rx

        ex = None
        if exchange_ts is not None and not isinstance(exchange_ts, bool):
            try:
                ex_f = float(exchange_ts)
                if math.isfinite(ex_f) and ex_f > 0.0:
                    ex = ex_f
            except (TypeError, ValueError, OverflowError):
                ex = None
        if ex is not None:
            self._last_exchange_ts = ex
            self._last_clock_skew_bad = (ex - rx) > 3.0
        else:
            # Missing exchange_timestamp keeps prior or forces age penalty at eval
            self._last_clock_skew_bad = False

        b_sig, a_sig, b0_p, a0_p, book_sc = self._extract_ladder_signature(depth)
        self._last_has_depth = b_sig is not None and a_sig is not None
        self._last_book_score = float(book_sc)

        spread = (a0_p - b0_p) if (b_sig is not None and a_sig is not None and a0_p > b0_p) else None
        self._last_spread = spread
        if spread is not None:
            if len(self._spread_history) >= 5:
                med_sp = max(float(statistics.median(self._spread_history)), self.min_median_spread)
                ratio = spread / med_sp
                if ratio <= 2.0:
                    self._last_spread_score = 1.0
                elif ratio >= 6.0:
                    self._last_spread_score = 0.0
                else:
                    self._last_spread_score = round(1.0 - (ratio - 2.0) / 4.0, 4)
            else:
                self._last_spread_score = 1.0
            if book_sc > 0.0:
                self._spread_history.append(spread)
        else:
            self._last_spread_score = 0.0

        # Frozen depth check: book unchanged across price/volume movement
        ltp_f = float(ltp) if (ltp is not None and math.isfinite(float(ltp)) and float(ltp) > 0.0) else None
        vol_f = float(cumulative_volume) if (
            cumulative_volume is not None and math.isfinite(float(cumulative_volume))
        ) else None

        if b_sig is not None and a_sig is not None:
            sig = (b_sig, a_sig)
            if self._last_book_sig is None or sig != self._last_book_sig:
                self._last_book_sig = sig
                self._last_book_change_ts = rx
                self._frozen_trade_streak = 0
            else:
                moved = (
                    (ltp_f is not None and self._last_ltp is not None and abs(ltp_f - self._last_ltp) > 1e-6)
                    or (vol_f is not None and self._last_volume is not None and vol_f > self._last_volume)
                )
                if moved:
                    self._frozen_trade_streak += 1
        if ltp_f is not None:
            self._last_ltp = ltp_f
        if vol_f is not None:
            self._last_volume = vol_f

        return self.score_at(now_ts=rx)

    def score_at(self, *, now_ts: float) -> dict[str, Any]:
        """Evaluate composite 0.0-1.0 health score right now without peeking ahead."""
        if self._last_receipt_ts is None or not math.isfinite(now_ts) or now_ts <= 0.0:
            return {
                "score": 0.0,
                "reason": "NO_SNAPSHOTS",
                "components": {"age": 0.0, "rate": 0.0, "frozen": 0.0, "book": 0.0, "spread": 0.0},
            }

        # 1. Tick age vs exchange_timestamp (or fail closed when exchange_timestamp absent)
        if self._last_clock_skew_bad:
            age_sc = 0.1
        elif self._last_exchange_ts is None or self._last_exchange_ts <= 0.0:
            age_sc = 0.0
        else:
            age_s = max(0.0, float(now_ts) - float(self._last_exchange_ts))
            if age_s <= self.stale_warn_sec:
                age_sc = 1.0
            elif age_s >= self.stale_zero_sec:
                age_sc = 0.0
            else:
                age_sc = 1.0 - (age_s - self.stale_warn_sec) / (self.stale_zero_sec - self.stale_warn_sec)

        # 2. Update rate vs causal session median dt (including live silence since last receipt)
        eff_dt = max(float(self._last_dt or 0.0), max(0.0, float(now_ts) - float(self._last_receipt_ts)))
        if len(self._dt_history) >= 5:
            med_dt = max(float(statistics.median(self._dt_history)), self.min_median_dt)
        else:
            med_dt = self.min_median_dt
        dt_ratio = eff_dt / med_dt
        if dt_ratio <= 3.0:
            rate_sc = 1.0
        elif dt_ratio >= 10.0:
            rate_sc = 0.0
        else:
            rate_sc = 1.0 - (dt_ratio - 3.0) / 7.0

        # 3. Frozen depth score
        if not self._last_has_depth:
            frozen_sc = 0.0
        elif self._frozen_trade_streak >= 3:
            frozen_sc = 0.0
        elif self._frozen_trade_streak == 2:
            frozen_sc = 0.35
        elif self._frozen_trade_streak == 1:
            frozen_sc = 0.70
        else:
            idle_s = max(0.0, float(now_ts) - float(self._last_book_change_ts or now_ts))
            if idle_s <= self.frozen_idle_sec:
                frozen_sc = 1.0
            elif idle_s >= 2.0 * self.frozen_idle_sec:
                frozen_sc = 0.2
            else:
                frozen_sc = 1.0 - 0.8 * (idle_s - self.frozen_idle_sec) / self.frozen_idle_sec

        # 4 & 5. Locked/crossed book & spread vs median
        book_sc = float(self._last_book_score) if self._last_has_depth else 0.0
        spread_sc = float(self._last_spread_score) if self._last_has_depth else 0.0

        if book_sc <= 0.0 or not self._last_has_depth:
            total = 0.0
            reason = "LOCKED_OR_CROSSED_BOOK" if self._last_has_depth else "MISSING_DEPTH"
        else:
            weighted = 0.28 * age_sc + 0.20 * rate_sc + 0.18 * frozen_sc + 0.20 * book_sc + 0.14 * spread_sc
            min_crit = min(age_sc, rate_sc, frozen_sc, spread_sc)
            total = max(0.0, min(1.0, min(weighted, 0.45 + 0.55 * min_crit)))
            if age_sc <= 0.1:
                reason = "STALE_EXCHANGE_TIMESTAMP"
            elif rate_sc <= 0.2:
                reason = "STALE_UPDATE_RATE"
            elif frozen_sc <= 0.35:
                reason = "FROZEN_DEPTH"
            elif spread_sc <= 0.2:
                reason = "WIDE_SPREAD_VS_MEDIAN"
            else:
                reason = "OK"

        return {
            "score": round(total, 4),
            "reason": reason,
            "components": {
                "age": round(age_sc, 4),
                "rate": round(rate_sc, 4),
                "frozen": round(frozen_sc, 4),
                "book": round(book_sc, 4),
                "spread": round(spread_sc, 4),
            },
        }

