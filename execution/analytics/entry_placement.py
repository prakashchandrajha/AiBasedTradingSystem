#!/usr/bin/env python3
"""
execution/entry_placement.py — "where in the leg am I buying?" (LOG-ONLY, no veto).

WHY THIS EXISTS
---------------
The cockpit classifies a setup (COILED_READY / FLOW_BREAKOUT / OVEREXTENDED). It never
says *where in the leg* the entry sits. A perfect-direction call bought 10 ranges into
the move still loses, because the whole move has already been paid for.

Measured evidence, desk trade 682 (2026-12-14, NIFTY26D1525900PE, 2 lots):
    day high spot 25,907.8 @11:09:40 -> premium 89.95
    premium low    86.00 @11:45:40 (spot 25,906.6)
    entry         120.50 @12:00:45 (spot 25,851.8) = 56.1 pts = 9.9 ranges = +40% premium
The direction was right, the timing was 56 points late, and 80% of the move was gone.

WHY NOT VWAP
------------
The desk's Q8 guard vetoes on z = s_dir*(spot - VWAP)/sigma. For a PUT that veto fires
only when spot is far BELOW VWAP, i.e. at the END of a down leg. A put bottom is a spot
HIGH, which is the *negative* side of that z. So the sign of that guard is opposite to
the goal: it is a blow-off-top guard, not an entry-timing guard. Tuning its constants
cannot change the sign. This module measures from the LEG EXTREME instead.

MARKET SHAPE
------------
A single distance cap is wrong for every day. On a trend day price rarely returns to the
extremes, so a tight cap blocks every entry; on a rotating day a wide cap lets you chase.
So the cap scales with the Kaufman efficiency ratio of the same window:

    ROTATING  ER < 0.25   cap 0.5 range   (mean reversion: the edge is the trade)
    BALANCED  0.25-0.50   cap 0.8 range
    TRENDING  ER >= 0.50  cap 1.2 range   (the extreme will not repeat; the stall test
                                           carries the weight instead)

DESIGN RULES
------------
  * No fitted weights, no trained coefficients. Three structural constants below.
  * Pure functions, no I/O, no clock, no order path. Fail-soft: missing bars -> UNKNOWN.
  * LOG ONLY. Nothing here may reject an entry until a replay over stored sessions shows
    it improves the entry distribution. `ai-docs/02_trade_selection.md` records the status
    as NOT IMPLEMENTED (QUEUED).

OUTPUT
------
    verdict                     AT_EXTREME | LATE | UNKNOWN
    d_atr                       distance from the leg extreme, in ATR units (>= 0)
    max_distance_atr            the cap used for this shape
    bars_since_extreme          bars since the extreme was set (0 = this bar)
    premium_at_extreme          premium if spot had been at the extreme (delta-linear)
    overpay_pct                 premium paid above premium_at_extreme, in %
    shape, efficiency_ratio     the market-shape label and the number behind it
    reasons                     human-readable reasons for the verdict
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

# --- Structural constants (documented, not fitted) ---------------------------------- #
EXTREME_WINDOW_BARS = 6          # 6 x 5-min bars = 30 min, the swing window already used
SHAPE_TRENDING_MIN_ER = 0.50     # Kaufman: >= 0.50 is a directional tape
SHAPE_BALANCED_MIN_ER = 0.25     # < 0.25 is rotation (also the cockpit's chop threshold)
MAX_DISTANCE_ATR = {             # cap per shape, in ATR(5m) units
    "ROTATING": 0.5,
    "BALANCED": 0.8,
    "TRENDING": 1.2,
}
MAX_OVERPAY_PCT = 8.0            # pay at most 8% more premium than the extreme price
STALL_MIN_BARS = 1               # the extreme must not be the newest bar: prove the push stopped
LATE_SCORE_PENALTY = 15.0        # rank a LATE setup lower; it is not a rejection
VETO_ENABLED = False             # a late entry is never blocked until a replay proves the cut pays

AT_EXTREME = "AT_EXTREME"
LATE = "LATE"
UNKNOWN = "UNKNOWN"

PLACEMENT_POLICY: Dict[str, Any] = {
    "extreme_window_bars": EXTREME_WINDOW_BARS,
    "shape_trending_min_er": SHAPE_TRENDING_MIN_ER,
    "shape_balanced_min_er": SHAPE_BALANCED_MIN_ER,
    "max_distance_atr": MAX_DISTANCE_ATR,
    "max_overpay_pct": MAX_OVERPAY_PCT,
    "stall_min_bars": STALL_MIN_BARS,
    "late_score_penalty": LATE_SCORE_PENALTY,
    "veto_enabled": VETO_ENABLED,
    "fitted_parameters": 0,
    "control": "RANK_PENALTY_ONLY",
}


def placement_score_penalty(placement: Optional[EntryPlacement]) -> float:
    """Ranking penalty for a late entry. 0 for AT_EXTREME and for UNKNOWN.

    UNKNOWN is zero on purpose: a cold window is not evidence of a late entry, and a
    missing number must never tax a setup.
    """
    if placement is None or placement.verdict != LATE:
        return 0.0
    return LATE_SCORE_PENALTY


def placement_veto_reason(placement: Optional[EntryPlacement]) -> Optional[str]:
    """Blocks a late entry ONLY when VETO_ENABLED is true. Default-off, documented."""
    if not VETO_ENABLED or placement is None or placement.verdict != LATE:
        return None
    reason = f"ENTRY_PLACEMENT_LATE:{','.join(placement.reasons or ['LATE'])}"
    return reason



def market_shape(efficiency_ratio: Optional[float]) -> str:
    """TRENDING / BALANCED / ROTATING from the Kaufman efficiency ratio of the window."""
    if efficiency_ratio is None:
        return "BALANCED"  # neutral default: the middle cap, never the widest
    er = float(efficiency_ratio)
    if er >= SHAPE_TRENDING_MIN_ER:
        return "TRENDING"
    if er >= SHAPE_BALANCED_MIN_ER:
        return "BALANCED"
    return "ROTATING"


def _window(values: Optional[Sequence[float]], n: int) -> List[float]:
    if not values:
        return []
    vals = [float(v) for v in values if v is not None]
    return vals[-n:] if n > 0 else vals


@dataclass(frozen=True)
class EntryPlacement:
    """Where the entry sits relative to the leg extreme. Pure data, safe to journal."""

    verdict: str = UNKNOWN
    side: str = ""
    shape: str = "BALANCED"
    efficiency_ratio: Optional[float] = None
    spot: float = 0.0
    extreme: float = 0.0
    atr: float = 0.0
    d_atr: Optional[float] = None
    max_distance_atr: float = MAX_DISTANCE_ATR["BALANCED"]
    bars_since_extreme: Optional[int] = None
    premium: Optional[float] = None
    premium_at_extreme: Optional[float] = None
    overpay_pct: Optional[float] = None
    overpay_pts: Optional[float] = None
    overpay_inr_per_lot: Optional[float] = None
    overpay_risk_frac: Optional[float] = None
    reasons: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "verdict": self.verdict,
            "side": self.side,
            "shape": self.shape,
            "efficiency_ratio": self.efficiency_ratio,
            "spot": self.spot,
            "extreme": self.extreme,
            "atr": self.atr,
            "d_atr": self.d_atr,
            "max_distance_atr": self.max_distance_atr,
            "bars_since_extreme": self.bars_since_extreme,
            "premium": self.premium,
            "premium_at_extreme": self.premium_at_extreme,
            "overpay_pct": self.overpay_pct,
            "overpay_pts": self.overpay_pts,
            "overpay_inr_per_lot": self.overpay_inr_per_lot,
            "overpay_risk_frac": self.overpay_risk_frac,
            "reasons": list(self.reasons),
            "control": PLACEMENT_POLICY["control"],
        }

    def format_line(self) -> str:
        """One journal line. Kept short so it fits the briefing text."""
        d = "n/a" if self.d_atr is None else f"{self.d_atr:.2f}"
        o = "n/a" if self.overpay_pct is None else f"{self.overpay_pct:+.1f}%"
        r_inr = "n/a" if self.overpay_inr_per_lot is None else f"₹{self.overpay_inr_per_lot:.0f}/lot"
        s = "n/a" if self.bars_since_extreme is None else str(self.bars_since_extreme)
        return (
            f"PLACEMENT {self.verdict} side={self.side} shape={self.shape} "
            f"d_atr={d}/{self.max_distance_atr:.2f} premium_overpay={o} ({r_inr}) "
            f"bars_since_extreme={s}"
        )


def assess_entry_placement(
    side: str,
    spot: float,
    price_history: Optional[Sequence[float]] = None,
    high_history: Optional[Sequence[float]] = None,
    low_history: Optional[Sequence[float]] = None,
    atr: Optional[float] = None,
    efficiency_ratio: Optional[float] = None,
    premium: Optional[float] = None,
    delta: Optional[float] = None,
    window_bars: int = EXTREME_WINDOW_BARS,
    lot_size: Optional[int] = None,
    max_risk_inr: Optional[float] = None,
) -> EntryPlacement:
    """
    Measures the entry distance from the leg extreme in the direction that would have been
    the correct entry, and the premium overpayment it implies.

    For a PUT (side="PE") the good entry is a spot HIGH of the window.
    For a CALL (side="CE") the good entry is a spot LOW of the window.
    Symmetric by construction: CE is the PE case on `-price`.
    """
    side_u = str(side or "").upper().strip()
    if side_u not in ("CE", "PE"):
        return EntryPlacement(side=side_u, reasons=["BAD_SIDE"])
    if not spot or float(spot) <= 0 or not atr or float(atr) <= 0:
        return EntryPlacement(side=side_u, reasons=["NO_PRICE_OR_ATR"], spot=float(spot or 0.0))

    spot = float(spot)
    atr = float(atr)
    closes = _window(price_history, window_bars)
    if len(closes) < 2:
        return EntryPlacement(
            side=side_u, spot=spot, atr=atr, reasons=["NO_HISTORY"], premium=premium
        )

    highs = _window(high_history, window_bars) or closes
    lows = _window(low_history, window_bars) or closes
    n = min(len(closes), len(highs), len(lows))
    highs, lows = highs[-n:], lows[-n:]

    shape = market_shape(efficiency_ratio)
    cap = MAX_DISTANCE_ATR[shape]
    reasons: List[str] = []

    if side_u == "PE":
        extreme = max(highs)
        idx = n - 1 - highs[::-1].index(extreme)  # most recent bar that set the extreme
        d_points = max(0.0, extreme - spot)
    else:
        extreme = min(lows)
        idx = n - 1 - lows[::-1].index(extreme)
        d_points = max(0.0, spot - extreme)

    d_atr = round(d_points / atr, 3)
    bars_since = int(n - 1 - idx)

    prem_at_extreme: Optional[float] = None
    overpay: Optional[float] = None
    overpay_pts: Optional[float] = None
    overpay_inr_per_lot: Optional[float] = None
    overpay_risk_frac: Optional[float] = None
    if premium and float(premium) > 0 and delta:
        delta_v = float(delta)
        # Signed linear repricing: PE delta is negative, so a higher extreme gives a
        # cheaper put premium. CE delta is positive and the extreme is a low.
        prem_at_extreme = round(float(premium) + delta_v * (extreme - spot), 4)
        if prem_at_extreme > 0:
            overpay = round((float(premium) - prem_at_extreme) / prem_at_extreme * 100.0, 2)
            overpay_pts = round(max(0.0, float(premium) - prem_at_extreme), 2)
            if lot_size and int(lot_size) > 0:
                overpay_inr_per_lot = round(overpay_pts * int(lot_size), 2)
                if max_risk_inr and float(max_risk_inr) > 0:
                    overpay_risk_frac = round(overpay_inr_per_lot / float(max_risk_inr), 4)

    if d_atr > cap:
        reasons.append(f"DISTANCE_{d_atr:.2f}ATR_GT_{cap:.2f}")
    if overpay is not None and overpay > MAX_OVERPAY_PCT:
        reasons.append(f"OVERPAY_{overpay:.1f}PCT_GT_{MAX_OVERPAY_PCT:.1f}")
    if bars_since < STALL_MIN_BARS:
        reasons.append("EXTREME_IS_CURRENT_BAR")  # stall tag: the push has not stopped

    verdict = LATE if reasons else AT_EXTREME
    return EntryPlacement(
        verdict=verdict,
        side=side_u,
        shape=shape,
        efficiency_ratio=None if efficiency_ratio is None else round(float(efficiency_ratio), 3),
        spot=round(spot, 2),
        extreme=round(float(extreme), 2),
        atr=round(atr, 2),
        d_atr=d_atr,
        max_distance_atr=cap,
        bars_since_extreme=bars_since,
        premium=None if premium is None else round(float(premium), 2),
        premium_at_extreme=prem_at_extreme,
        overpay_pct=overpay,
        overpay_pts=overpay_pts,
        overpay_inr_per_lot=overpay_inr_per_lot,
        overpay_risk_frac=overpay_risk_frac,
        reasons=reasons,
    )
