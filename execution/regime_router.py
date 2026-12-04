"""Fail-closed regime routing for IV-dependent structures.

`execution/strategy.yaml` routes on an IV percentile (IVR: "IVR < 60%", "IVR >= 60%",
"IVR > 75%"), but no IV-percentile implementation exists in this repository yet.

That gap was dangerous in a subtle way: if routing read a missing value as `None` or `0`, every
comparison would evaluate as "IVR < 60%" and the system would quietly pick a long-premium
strategy for a market it knows nothing about. A missing measurement must never select a
strategy.

This module is the single place that decides what a missing IVR means: it is `UNKNOWN`, and any
strategy that depends on IV becomes `STAND_ASIDE_100_CASH`. IV percentile is NOT built here.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

UNKNOWN = "UNKNOWN"

# Sessions of IV history required before a percentile is meaningful. A short series would
# mislabel today's volatility, so it is treated as UNKNOWN rather than as a rough guess.
MIN_IVR_HISTORY = 60

STAND_ASIDE_STRUCTURE = "STAND_ASIDE_100_CASH"

KNOWN_REGIMES = frozenset(
    {
        "A_BULLISH_GAMMA",
        "B_BULLISH_HIGH_IV",
        "C_BEARISH_SHORT_GAMMA",
        "D_RANGEBOUND_PIN",
    }
)

# Regimes whose structure choice depends on the IV percentile (see strategy.yaml).
IV_DEPENDENT_REGIMES = frozenset({"A_BULLISH_GAMMA", "B_BULLISH_HIGH_IV", "C_BEARISH_SHORT_GAMMA"})


def resolve_ivr_percentile(
    iv_history: Optional[Sequence[float]],
    *,
    min_history: int = MIN_IVR_HISTORY,
) -> Optional[float]:
    """Percentile (0-100) of the latest IV within its own history, or None when UNKNOWN.

    Returns None (never 0) when there is no usable history, so a caller cannot mistake a
    missing measurement for "very low volatility".
    """
    if not iv_history:
        return None
    values: List[float] = []
    for raw in iv_history:
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value > 0:
            values.append(value)
    if len(values) < max(2, int(min_history)):
        return None
    current = values[-1]
    prior = values[:-1]
    below = sum(1 for value in prior if value < current)
    return round(100.0 * below / float(len(prior)), 1)


def ivr_label(ivr_percentile: Optional[float]) -> str:
    """Display form of an IV percentile: the number, or UNKNOWN when it is missing."""
    return UNKNOWN if ivr_percentile is None else f"{ivr_percentile:.1f}"


def route_regime(
    regime: str,
    *,
    ivr_percentile: Optional[float],
    proposed_structure: str = "",
) -> Dict[str, Any]:
    """Resolves the executable structure for a regime, failing closed on an UNKNOWN IVR.

    Returns a dict with `structure`, `stand_aside`, `reason_code` and the IVR label. No
    strategy is selected from a missing IV measurement.
    """
    reg = str(regime or "").strip().upper()

    if reg not in KNOWN_REGIMES:
        return {
            "regime": reg,
            "ivr": ivr_label(ivr_percentile),
            "structure": STAND_ASIDE_STRUCTURE,
            "stand_aside": True,
            "reason_code": "UNKNOWN_REGIME",
            "detail": f"Regime {reg or '<empty>'!r} is not configured; nothing is routed",
        }

    if reg in IV_DEPENDENT_REGIMES and ivr_percentile is None:
        return {
            "regime": reg,
            "ivr": UNKNOWN,
            "structure": STAND_ASIDE_STRUCTURE,
            "stand_aside": True,
            "reason_code": "IVR_UNKNOWN",
            "detail": "IV percentile is unavailable, so this IV-dependent regime cannot pick a structure",
        }

    if reg == "D_RANGEBOUND_PIN":
        return {
            "regime": reg,
            "ivr": ivr_label(ivr_percentile),
            "structure": STAND_ASIDE_STRUCTURE,
            "stand_aside": True,
            "reason_code": "RANGEBOUND_STAND_ASIDE",
            "detail": "A rangebound pin has no positive-expectancy structure",
        }

    return {
        "regime": reg,
        "ivr": ivr_label(ivr_percentile),
        "structure": str(proposed_structure or STAND_ASIDE_STRUCTURE),
        "stand_aside": False,
        "reason_code": "IVR_KNOWN",
        "detail": "",
    }
