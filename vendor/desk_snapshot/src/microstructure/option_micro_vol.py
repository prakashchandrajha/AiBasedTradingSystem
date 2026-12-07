"""Strictly causal EWMA option micro-volatility and online RMS flow normalizer."""
from __future__ import annotations

import math
from typing import Optional

from src.microstructure.v2_params import (
    GAP_MULTIPLIER_K,
    MICRO_VOL_HALFLIFE_SNAPS,
)


def realized_micro_vol(
    mid_series: list[float],
    halflife_snaps: float = MICRO_VOL_HALFLIFE_SNAPS,
) -> float:
    """Compute causal EWMA standard deviation of log-returns from a series of mid prices."""
    if not mid_series or not math.isfinite(halflife_snaps) or halflife_snaps <= 0.0:
        return 0.0

    alpha = 1.0 - math.exp(-math.log(2) / halflife_snaps)
    var: Optional[float] = None
    prev: Optional[float] = None

    for raw in mid_series:
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) or raw <= 0.0:
            prev = None
            continue
        val = float(raw)
        if prev is not None:
            lr = math.log(val / prev)
            sq = lr * lr
            var = sq if var is None else ((1.0 - alpha) * var + alpha * sq)
        prev = val

    return math.sqrt(var) if (var is not None and var > 0.0 and math.isfinite(var)) else 0.0


class OnlineFlowNormalizer:
    """Causal EWMA root-mean-square tracker producing dimensionless flow z-scores."""

    __slots__ = ("alpha", "min_samples", "_rms2", "_n_obs")

    def __init__(self, halflife_snaps: float = MICRO_VOL_HALFLIFE_SNAPS) -> None:
        if not math.isfinite(halflife_snaps) or halflife_snaps <= 0.0:
            raise ValueError("halflife_snaps must be positive and finite")
        self.alpha = 1.0 - math.exp(-math.log(2) / float(halflife_snaps))
        self.min_samples = max(2, int(round(GAP_MULTIPLIER_K)))
        self._rms2: Optional[float] = None
        self._n_obs: int = 0

    def reset(self) -> None:
        self._rms2 = None
        self._n_obs = 0

    def update(self, raw_flow: float) -> Optional[float]:
        """Standardize `raw_flow` strictly using prior RMS scale before updating state."""
        if isinstance(raw_flow, bool) or not isinstance(raw_flow, (int, float)) or not math.isfinite(raw_flow):
            return None

        val = float(raw_flow)
        prior_rms = math.sqrt(self._rms2) if (self._rms2 is not None and self._rms2 > 0.0) else None
        z_score = (val / prior_rms) if (self._n_obs >= self.min_samples and prior_rms is not None and prior_rms > 1e-12) else None

        sq = val * val
        self._rms2 = sq if self._rms2 is None else ((1.0 - self.alpha) * self._rms2 + self.alpha * sq)
        self._n_obs += 1
        return z_score
