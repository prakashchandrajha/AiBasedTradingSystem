"""test_module_coiled_ema.py — Test suite for Coiled EMA Microstructure Engine."""
from __future__ import annotations

from pathlib import Path
import pytest
import sys

# Ensure AiBasedTradingSystem and modules are discoverable
AI_SYS = Path(__file__).resolve().parents[2]
if str(AI_SYS) not in sys.path:
    sys.path.insert(0, str(AI_SYS))

from modules.module_coiled_ema import (
    CoiledEmaEngine,
    CandleBar,
    CoiledEmaEvaluation,
)


@pytest.fixture
def engine():
    return CoiledEmaEngine()


def generate_flat_bars(n: int = 50, price: float = 1000.0) -> list[CandleBar]:
    """Generates tight, equilibrium bars."""
    bars = []
    for i in range(n):
        bars.append(
            CandleBar(
                timestamp=f"2026-11-27T09:{i:02d}:00",
                open=price,
                high=price + 2.0,
                low=price - 2.0,
                close=price + (0.1 if i % 2 == 0 else -0.1),
                volume=1000,
            )
        )
    return bars


def generate_trending_bars(n: int = 50, start: float = 1000.0, step: float = 2.0) -> list[CandleBar]:
    """Generates strongly trending expansion bars."""
    bars = []
    p = start
    for i in range(n):
        bars.append(
            CandleBar(
                timestamp=f"2026-11-27T09:{i:02d}:00",
                open=p,
                high=p + 4.0,
                low=p - 1.0,
                close=p + step,
                volume=5000,
            )
        )
        p += step
    return bars


def test_calculate_ema_series(engine):
    """Test standard alpha = 2 / (N + 1) math."""
    prices = [10.0] * 20
    ema = engine.calculate_ema_series(prices, 9)
    assert len(ema) == 12  # 20 - 9 + 1
    assert pytest.approx(ema[-1], 0.001) == 10.0


def test_coiled_compression_detection(engine):
    """Flat, consolidated bars must evaluate as is_compressed=True and is_ready_for_trigger=True."""
    bars = generate_flat_bars(50, price=1000.0)
    res = engine.evaluate(symbol="TEST", bars=bars)

    assert res is not None
    assert res.is_compressed is True
    assert res.is_overextended is False
    assert res.is_ready_for_trigger is True
    assert res.ribbon_width_atr <= 0.35
    assert res.spot_ceiling == pytest.approx(max(res.ema_9, res.ema_20, res.ema_40) + 0.05, 0.01)
    assert res.spot_floor == pytest.approx(min(res.ema_9, res.ema_20, res.ema_40) - 0.05, 0.01)


def test_scattered_fan_rejection(engine):
    """Rapidly trending bars must evaluate as uncoiled (wide ribbon) or overextended."""
    bars = generate_trending_bars(50, start=1000.0, step=3.0)
    res = engine.evaluate(symbol="TEST", bars=bars)

    assert res is not None
    # The ribbon width will exceed 0.35 ATR
    assert res.ribbon_width_atr > 0.35
    assert res.is_compressed is False
    assert res.is_ready_for_trigger is False
    assert res.is_overextended is True


def test_fan_opening_breakout(engine):
    """Breakout expansion from tight compression must trigger fan opening sensors."""
    bars = generate_flat_bars(42, price=1000.0)
    # Accelerating breakout bars
    last_p = 1000.0
    for jump in [4.0, 8.0, 15.0]:
        last_p += jump
        bars.append(
            CandleBar(
                timestamp="2026-11-27T10:00:00",
                open=last_p - jump,
                high=last_p + 1.0,
                low=last_p - jump - 0.5,
                close=last_p,
                volume=15000,
            )
        )

    res = engine.evaluate(symbol="TEST", bars=bars)
    assert res is not None
    assert res.slope_9 > res.slope_20 > res.slope_40 > 0
    assert res.is_fan_opening_bullish is True


def test_insufficient_bars_failsafe(engine):
    """Evaluating with fewer than 42 bars must fail-close and return None."""
    bars = generate_flat_bars(30, price=1000.0)
    res = engine.evaluate(symbol="TEST", bars=bars)
    assert res is None
