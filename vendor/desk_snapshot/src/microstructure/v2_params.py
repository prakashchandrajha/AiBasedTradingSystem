"""Audited constant registry for v2.0 microstructure primitives.

All numeric constants across the v2.0 Phase 0 modules live here so CI
(`desk/tests/test_parameter_budget.py`) can enforce the pre-registered maximum
of 3 free parameters via static AST verification.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Final


@dataclass(frozen=True, slots=True)
class RegisteredParameter:
    name: str
    value: float
    category: str  # FREE | STATUTORY | DOMAIN_STANDARD | DERIVED_IDENTITY
    origin: str


RISK_FREE_RATE: Final[float] = 0.07
ATP_DECIMAL_HALF_ULP: Final[float] = 0.005
HALF_SPREAD_FACTOR: Final[float] = 0.5
GAP_MULTIPLIER_K: Final[float] = 15.0
MICRO_VOL_HALFLIFE_SNAPS: Final[float] = 80.0
MAX_QUOTE_PAIR_SKEW_SEC: Final[float] = 2.0


V2_PARAMETER_REGISTRY: Final[dict[str, RegisteredParameter]] = {
    "RISK_FREE_RATE": RegisteredParameter(
        name="RISK_FREE_RATE",
        value=RISK_FREE_RATE,
        category="DOMAIN_STANDARD",
        origin="Annualized INR risk-free rate matching existing repo greeks.py.",
    ),
    "ATP_DECIMAL_HALF_ULP": RegisteredParameter(
        name="ATP_DECIMAL_HALF_ULP",
        value=ATP_DECIMAL_HALF_ULP,
        category="STATUTORY",
        origin="Half-unit rounding bound (0.01 / 2) of Zerodha/NSE 2-decimal average_traded_price.",
    ),
    "HALF_SPREAD_FACTOR": RegisteredParameter(
        name="HALF_SPREAD_FACTOR",
        value=HALF_SPREAD_FACTOR,
        category="DERIVED_IDENTITY",
        origin="Exact midpoint and half-spread ambiguity geometry: mid +/- 0.5 * spread.",
    ),
    "GAP_MULTIPLIER_K": RegisteredParameter(
        name="GAP_MULTIPLIER_K",
        value=GAP_MULTIPLIER_K,
        category="FREE",
        origin="Stream blackout multiplier vs trailing median spacing (~11-13s on 0.72-0.85s feeds); pre-registered Free #1.",
    ),
    "MICRO_VOL_HALFLIFE_SNAPS": RegisteredParameter(
        name="MICRO_VOL_HALFLIFE_SNAPS",
        value=MICRO_VOL_HALFLIFE_SNAPS,
        category="FREE",
        origin="~60s causal EWMA half-life (~60s / 0.75s cadence) for micro-vol and flow RMS scaling; pre-registered Free #2.",
    ),
    "MAX_QUOTE_PAIR_SKEW_SEC": RegisteredParameter(
        name="MAX_QUOTE_PAIR_SKEW_SEC",
        value=MAX_QUOTE_PAIR_SKEW_SEC,
        category="FREE",
        origin="Max |ts_ce - ts_pe| for synchronous put-call parity strike pairing; pre-registered Free #3.",
    ),
}
