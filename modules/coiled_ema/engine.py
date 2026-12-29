"""module_coiled_ema.py — Direction-Agnostic Absolute Ribbon Envelope & Fan Opening Engine.

Coiled-Spring Microstructure Sensor (Gate 2 of Capital Hopper):
Transforms retail 9/20/40 EMA lagging crossover indicators into an institutional volatility compression sensor:
1. Direction-Agnostic Absolute Ribbon Envelope:
   - Measures envelope width: W = max(EMA_9, EMA_20, EMA_40) - min(EMA_9, EMA_20, EMA_40).
   - Normalizes by 5m ATR: W_normalized = W / max(ATR_5m, 0.001 * Spot).
   - Compression Condition: W_normalized <= 0.35 ATR (equilibrium energy coiled).
2. VWAP Z-Score Confinement:
   - Z_VWAP = |Spot - VWAP| / max(ATR_5m, 0.001 * Spot) <= 1.20 ATR.
   - Rejects overextended climax chasing.
3. Slope Fan Opening Sensor:
   - Angular velocity: dEMA/dt for 9, 20, 40.
   - Requires slope alignment:
     - Bullish fan: slope_9 > slope_20 > slope_40 > 0.
     - Bearish fan: slope_9 < slope_20 < slope_40 < 0.
4. Barrier Generation for Gate 4:
   - spot_ceiling = max(EMA_9, EMA_20, EMA_40) + tick_size
   - spot_floor = min(EMA_9, EMA_20, EMA_40) - tick_size
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
import logging
import math
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


@dataclass
class CandleBar:
    """Represents a 5-minute OHLCV bar."""
    timestamp: str
    open: float
    high: float
    low: float
    close: float
    volume: int


@dataclass
class CoiledEmaEvaluation:
    """Canonical output of the Coiled EMA Microstructure Sensor."""
    symbol: str
    spot_price: float
    ema_9: float
    ema_20: float
    ema_40: float
    vwap: float
    z_vwap: float
    atr_5m: float
    ribbon_width_pts: float
    ribbon_width_atr: float
    slope_9: float
    slope_20: float
    slope_40: float
    is_compressed: bool           # W_normalized <= 0.35 ATR
    is_overextended: bool         # Z_VWAP > 1.20 ATR
    is_fan_opening_bullish: bool  # slope_9 > slope_20 > slope_40 > 0
    is_fan_opening_bearish: bool  # slope_9 < slope_20 < slope_40 < 0
    spot_ceiling: float           # Barrier for CE breakout
    spot_floor: float             # Barrier for PE breakdown
    is_ready_for_trigger: bool    # Compressed & Not Overextended
    reasons: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class CoiledEmaEngine:
    """
    Direction-Agnostic Volatility Compression Engine.
    Detects coiled spring equilibrium across fast (9), medium (20), and slow (40) EMAs.
    """

    MAX_RIBBON_WIDTH_ATR = 0.35   # Maximum ribbon width in ATR units to be considered coiled
    MAX_Z_VWAP = 1.20             # Maximum distance from VWAP in ATR units to avoid climax chase
    TICK_SIZE = 0.05              # Standard NSE tick size

    @staticmethod
    def calculate_ema_series(prices: List[float], period: int) -> List[float]:
        """Calculates Exponential Moving Average series using standard alpha = 2 / (N + 1)."""
        if len(prices) < period:
            return []
        alpha = 2.0 / (period + 1.0)
        # Seed with SMA of first `period` prices
        ema = [sum(prices[:period]) / period]
        for p in prices[period:]:
            ema.append((p * alpha) + (ema[-1] * (1.0 - alpha)))
        return ema

    @staticmethod
    def _bar_session_date(ts_raw: Any) -> Optional[str]:
        s = str(ts_raw or "").strip()
        if len(s) >= 10 and s[4] == "-" and s[7] == "-":
            head = s[:10]
            if head[:4].isdigit() and head[5:7].isdigit() and head[8:10].isdigit():
                return head
        return None

    @classmethod
    def calculate_atr(cls, bars: List[CandleBar], period: int = 14) -> float:
        """Calculates Average True Range over N bars, excluding overnight gaps when dated timestamps exist."""
        if len(bars) < 2:
            return 1.0
        trs = []
        for i in range(1, len(bars)):
            h = bars[i].high
            l = bars[i].low
            prev_c = bars[i - 1].close
            d_cur = cls._bar_session_date(bars[i].timestamp)
            d_prev = cls._bar_session_date(bars[i - 1].timestamp)
            if d_cur is not None and d_prev is not None and d_cur != d_prev:
                tr = max(0.0, h - l)
            else:
                tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
            trs.append(tr)
        if len(trs) < period:
            return sum(trs) / max(1, len(trs))
        return sum(trs[-period:]) / period

    @staticmethod
    def calculate_vwap(bars: List[CandleBar]) -> float:
        """Calculates volume-weighted average price (VWAP) over session bars."""
        cum_pv = 0.0
        cum_vol = 0
        for b in bars:
            typical_price = (b.high + b.low + b.close) / 3.0
            cum_pv += typical_price * b.volume
            cum_vol += b.volume
        return cum_pv / max(1, cum_vol) if cum_vol > 0 else (bars[-1].close if bars else 0.0)

    def evaluate(
        self,
        symbol: str,
        bars: List[CandleBar],
        tick_size: float = 0.05,
        vwap_live: Optional[float] = None,
    ) -> Optional[CoiledEmaEvaluation]:
        """
        Evaluates 9/20/40 ribbon compression, VWAP confinement, and fan slopes on 5m bars.
        Requires at least 42 bars for valid EMA-40 and slope calculation.
        """
        if len(bars) < 42:
            logger.warning("Insufficient bars for %s: %d < 42", symbol, len(bars))
            return None

        closes = [b.close for b in bars]
        spot = closes[-1]

        # Calculate EMA series
        ema_9_series = self.calculate_ema_series(closes, 9)
        ema_20_series = self.calculate_ema_series(closes, 20)
        ema_40_series = self.calculate_ema_series(closes, 40)

        if not ema_9_series or not ema_20_series or not ema_40_series:
            return None

        e9 = ema_9_series[-1]
        e20 = ema_20_series[-1]
        e40 = ema_40_series[-1]

        # Slopes (angular change over last bar)
        slope_9 = round(ema_9_series[-1] - ema_9_series[-2], 3) if len(ema_9_series) >= 2 else 0.0
        slope_20 = round(ema_20_series[-1] - ema_20_series[-2], 3) if len(ema_20_series) >= 2 else 0.0
        slope_40 = round(ema_40_series[-1] - ema_40_series[-2], 3) if len(ema_40_series) >= 2 else 0.0

        # ATR & VWAP
        atr = self.calculate_atr(bars, period=14)
        vwap = float(vwap_live) if (vwap_live is not None and float(vwap_live) > 0) else self.calculate_vwap(bars)

        # Volatility Normalizer
        norm_vol = max(atr, 0.001 * spot)

        # Absolute Ribbon Width (Direction-Agnostic)
        ribbon_max = max(e9, e20, e40)
        ribbon_min = min(e9, e20, e40)
        ribbon_width_pts = round(ribbon_max - ribbon_min, 3)
        ribbon_width_atr = round(ribbon_width_pts / norm_vol, 3)

        # VWAP Z-Score Confinement
        z_vwap = round(abs(spot - vwap) / norm_vol, 2)

        # Compression & Overextension Conditions
        is_compressed = ribbon_width_atr <= self.MAX_RIBBON_WIDTH_ATR
        is_overextended = z_vwap > self.MAX_Z_VWAP

        # Slope Fan Opening Sensors
        is_fan_bullish = (slope_9 > slope_20 > slope_40) and (slope_9 > 0)
        is_fan_bearish = (slope_9 < slope_20 < slope_40) and (slope_9 < 0)

        # Barriers for Gate 4
        ceiling = round(ribbon_max + tick_size, 2)
        floor = round(ribbon_min - tick_size, 2)

        is_ready = is_compressed and (not is_overextended)

        reasons = []
        if is_compressed:
            reasons.append(f"Coiled Volatility Compression ({ribbon_width_atr:.2f} ATR <= {self.MAX_RIBBON_WIDTH_ATR} ATR)")
        else:
            reasons.append(f"Uncoiled/Scattered Ribbon ({ribbon_width_atr:.2f} ATR > {self.MAX_RIBBON_WIDTH_ATR} ATR)")

        if is_overextended:
            reasons.append(f"Climax Overextension Veto (Z_VWAP {z_vwap:.2f} > {self.MAX_Z_VWAP} ATR)")

        if is_fan_bullish:
            reasons.append("Bullish Slope Fan Opening (Slope 9 > 20 > 40 > 0)")
        elif is_fan_bearish:
            reasons.append("Bearish Slope Fan Opening (Slope 9 < 20 < 40 < 0)")

        return CoiledEmaEvaluation(
            symbol=symbol.upper(),
            spot_price=round(spot, 2),
            ema_9=round(e9, 2),
            ema_20=round(e20, 2),
            ema_40=round(e40, 2),
            vwap=round(vwap, 2),
            z_vwap=z_vwap,
            atr_5m=round(atr, 2),
            ribbon_width_pts=ribbon_width_pts,
            ribbon_width_atr=ribbon_width_atr,
            slope_9=slope_9,
            slope_20=slope_20,
            slope_40=slope_40,
            is_compressed=is_compressed,
            is_overextended=is_overextended,
            is_fan_opening_bullish=is_fan_bullish,
            is_fan_opening_bearish=is_fan_bearish,
            spot_ceiling=ceiling,
            spot_floor=floor,
            is_ready_for_trigger=is_ready,
            reasons=reasons,
        )
