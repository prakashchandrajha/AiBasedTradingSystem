"""Bounded composite score for offline/shadow microstructure telemetry.

This module is deliberately a pure descriptive operator.  It combines five
already-computed diagnostics without reading market state, mutating caller
state, placing orders, or making a claim about probabilities, participant
intent, or spoofing.

The raw input units and deterministic normalisation are:

``z_ofi``
    Directional OFI innovation z-score, dimensionless.  It is normalised as
    ``u_ofi = tanh(z_ofi / S_OFI)`` where ``S_OFI`` is in z-score units.

``chi``
    Linear book-imbalance score, dimensionless.  It is normalised as
    ``u_chi = tanh(chi / S_CHI)`` where ``S_CHI`` is in chi-score units.

``xi``
    Descriptive trap ratio, dimensionless and required to be in ``[-1, 1]``.
    Its bounded value is used directly: ``u_xi = xi``.

``kappa``
    Flux-reconfiguration metric in contracts per second squared
    (``contracts s^-2``).  It is normalised as
    ``u_kappa = tanh(kappa / S_KAPPA)`` where ``S_KAPPA`` has the same
    ``contracts s^-2`` units.

``p_surv``
    The toy Poisson baseline diagnostic value in ``[0, 1]``.  The value is
    *not* treated as a calibrated probability.  It is used only as a
    direction-neutral quality attenuator.  A low baseline survival value must
    reduce both BUY and SELL evidence; it must never become directional alpha.

For a requested direction, ``d = +1`` for ``BUY`` and ``d = -1`` for
``SELL``.  Positive raw components use the convention "support for upward /
BUY direction"; every component is aligned with the requested direction:

``a_i = d * u_i`` for the four directional components.  The toy baseline is
used separately as ``q = p_surv``.

The directional weights are ``w = (0.35, 0.25, 0.20, 0.20)`` for
``(OFI, chi, xi, kappa)`` and sum to one.  When all five inputs are valid, the
composite is:

``directional = 0.35*a_ofi + 0.25*a_chi + 0.20*a_xi + 0.20*a_kappa``

``score = clip(q * directional, -1, 1)``.

The transforms and convex weighting make the returned score dimensionless and
bounded in ``[-1, 1]``.  Missing or invalid inputs fail closed: the score is
``0.0`` and the result reports a stable ``status``, ``reason``, and ``reasons``
list.  ``coverage`` (also exposed as ``confidence`` and
``descriptive_confidence`` for telemetry schema compatibility) is the
weighted fraction of valid signal inputs in ``[0, 1]``.  It measures input
availability only; it is not a probability, forecast confidence, or model
calibration statistic.

The function is for ``OFFLINE_SHADOW_TELEMETRY`` only.  ``trade_authorized``
is always ``False`` and the output makes no claim about spoofing or intent.
"""

from __future__ import annotations

import math
from numbers import Real
from typing import Any, Final, Optional


__risk_class__: Final[str] = "RESEARCH_ONLY"
SEMANTIC_MODE: Final[str] = "OFFLINE_SHADOW_TELEMETRY"
TRADE_AUTHORIZED: Final[bool] = False

SIGNAL_NAMES: Final[tuple[str, ...]] = (
    "ofi_z",
    "chi",
    "xi",
    "kappa",
    "p_surv",
)

WEIGHTS: Final[dict[str, float]] = {
    "ofi_z": 0.35,
    "chi": 0.25,
    "xi": 0.20,
    "kappa": 0.20,
}

# Availability is reported separately from score influence.  Keeping these
# weights explicit prevents a missing quality diagnostic from being silently
# re-normalised into a stronger directional score.
COVERAGE_WEIGHTS: Final[dict[str, float]] = {
    "ofi_z": 0.30,
    "chi": 0.25,
    "xi": 0.20,
    "kappa": 0.15,
    "p_surv": 0.10,
}

QUALITY_WEIGHT: Final[float] = 1.0

# The scales are explicit, deterministic defaults.  Callers can provide a
# different unit-consistent scale for their offline dataset without changing
# the weighting contract.
DEFAULT_OFI_SCALE: Final[float] = 3.0  # z-score units
DEFAULT_CHI_SCALE: Final[float] = 1.0  # dimensionless chi-score units
DEFAULT_KAPPA_SCALE: Final[float] = 1.0  # contracts s^-2

FORMULA: Final[str] = (
    "directional=0.35*d*tanh(ofi_z/3)+0.25*d*tanh(chi/1)+0.20*d*xi+"
    "0.20*d*tanh(kappa/S_KAPPA); score=clip(p_surv*directional,-1,1)"
)


def _finite_real(value: object) -> Optional[float]:
    """Return a finite float for a non-boolean real, otherwise ``None``."""

    if isinstance(value, bool) or not isinstance(value, Real):
        return None
    try:
        converted = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        _ = exc
        return None
    return converted if math.isfinite(converted) else None


def _validate_scale(value: object) -> Optional[str]:
    """Validate a strictly positive finite normalisation scale."""

    converted = _finite_real(value)
    if converted is None:
        return "SCALE_MUST_BE_FINITE_REAL"
    if converted <= 0.0:
        return "SCALE_MUST_BE_POSITIVE"
    return None


def _safe_tanh_ratio(value: float, scale: float) -> float:
    """Compute ``tanh(value / scale)`` while preserving finite bounds."""

    try:
        ratio = value / scale
    except (OverflowError, ZeroDivisionError, ValueError):
        # Scale has already been validated as positive.  An overflow here
        # means the ratio is outside any representable useful range, so the
        # corresponding bounded transform has the sign of the numerator.
        return 1.0 if value > 0.0 else -1.0 if value < 0.0 else 0.0
    if math.isnan(ratio):
        return 0.0
    return math.tanh(ratio)


def _empty_result(
    *,
    status: str,
    direction: Optional[str],
    reasons: list[str],
    coverage: float,
    available_signals: int,
    unavailable_signals: list[str],
) -> dict[str, Any]:
    """Return the stable fail-closed result shape."""

    bounded_coverage = min(1.0, max(0.0, float(coverage)))
    primary_reason = reasons[0] if reasons else status
    return {
        "status": status,
        "reason": primary_reason,
        "reasons": list(reasons),
        "direction": direction,
        "score": 0.0,
        "composite_score": 0.0,
        "directional_score": 0.0,
        "quality_multiplier": 0.0,
        "coverage": bounded_coverage,
        "confidence": bounded_coverage,
        "descriptive_confidence": bounded_coverage,
        "available_signals": available_signals,
        "total_signals": len(SIGNAL_NAMES),
        "unavailable_signals": list(unavailable_signals),
        "normalized_components": {name: None for name in SIGNAL_NAMES},
        "aligned_components": {name: None for name in SIGNAL_NAMES},
        "weights": dict(WEIGHTS),
        "coverage_weights": dict(COVERAGE_WEIGHTS),
        "quality_weight": QUALITY_WEIGHT,
        "score_units": "dimensionless",
        "input_units": {
            "ofi_z": "dimensionless_z_score",
            "chi": "dimensionless",
            "xi": "dimensionless_ratio",
            "kappa": "shares_per_second_squared",
            "p_surv": "dimensionless_toy_baseline_value",
        },
        "formula": FORMULA,
        "semantic_mode": SEMANTIC_MODE,
        "is_probability": False,
        "is_calibrated_probability": False,
        "is_spoof_detector": False,
        "is_intent_claim": False,
        "trade_authorized": TRADE_AUTHORIZED,
    }


def compute_composite_shadow_score(
    direction: object,
    ofi_z: object = None,
    chi_score: object = None,
    xi_score: object = None,
    kappa: object = None,
    p_surv: object = None,
    *,
    poisson_baseline: object = None,
    ofi_scale: object = DEFAULT_OFI_SCALE,
    chi_scale: object = DEFAULT_CHI_SCALE,
    kappa_scale: object = DEFAULT_KAPPA_SCALE,
) -> dict[str, Any]:
    """Combine descriptive signals into a bounded shadow-only score.

    Parameters
    ----------
    direction:
        ``"BUY"`` or ``"SELL"``.  The value is case-insensitive after
        whitespace trimming.  It only selects the sign convention for the
        descriptive alignment; it does not authorize a trade.
    ofi_z:
        Directional OFI z-score, dimensionless.
    chi_score:
        Existing chi book-imbalance score, dimensionless.  It may exceed one
        before normalisation because it can aggregate several book levels.
    xi_score:
        Existing xi descriptive ratio, dimensionless and required in
        ``[-1, 1]``.
    kappa:
        Existing kappa flux-reconfiguration metric, in shares per second
        squared.  Its sign follows the same upward/BUY-positive convention as
        the other signed diagnostics.
    p_surv:
        Existing toy Poisson baseline diagnostic value in ``[0, 1]``.  This
        input is not interpreted as a calibrated probability.
    poisson_baseline:
        Keyword alias for ``p_surv``.  Supplying both aliases is invalid.
    ofi_scale, chi_scale, kappa_scale:
        Strictly positive finite scales in the corresponding units.  The
        defaults are deterministic and are part of the documented formula.

    Returns
    -------
    dict
        A JSON-friendly descriptive telemetry record.  Valid input gives
        ``status == "VALID"`` and a score in ``[-1, 1]``.  Missing input gives
        ``status == "UNAVAILABLE"`` and score ``0.0``.  Malformed or
        out-of-domain input gives ``status == "INVALID_INPUT"`` and score
        ``0.0``.  Both paths retain bounded weighted availability in
        ``coverage`` and explain the outcome in ``reasons``.
    """

    # Direction is intentionally validated before any signal arithmetic.
    if not isinstance(direction, str):
        return _empty_result(
            status="INVALID_INPUT",
            direction=None,
            reasons=["DIRECTION_MUST_BE_BUY_OR_SELL"],
            coverage=0.0,
            available_signals=0,
            unavailable_signals=list(SIGNAL_NAMES),
        )
    normalized_direction = direction.strip().upper()
    if normalized_direction not in ("BUY", "SELL"):
        return _empty_result(
            status="INVALID_INPUT",
            direction=None,
            reasons=["DIRECTION_MUST_BE_BUY_OR_SELL"],
            coverage=0.0,
            available_signals=0,
            unavailable_signals=list(SIGNAL_NAMES),
        )
    direction_sign = 1.0 if normalized_direction == "BUY" else -1.0

    # ``p_surv`` is the canonical positional name because it matches the
    # existing diagnostic.  The descriptive alias is useful to callers that
    # name signals by model rather than by the primitive's output key.
    if p_surv is not None and poisson_baseline is not None:
        return _empty_result(
            status="INVALID_INPUT",
            direction=normalized_direction,
            reasons=["POISSON_BASELINE_ALIASES_CONFLICT"],
            coverage=0.0,
            available_signals=0,
            unavailable_signals=list(SIGNAL_NAMES),
        )
    baseline_value = p_surv if p_surv is not None else poisson_baseline

    scale_values = {
        "ofi_z": ofi_scale,
        "chi": chi_scale,
        "kappa": kappa_scale,
    }
    scale_errors: list[str] = []
    converted_scales: dict[str, float] = {}
    for name, value in scale_values.items():
        error = _validate_scale(value)
        if error is not None:
            scale_errors.append(f"{name.upper()}_{error}")
            continue
        converted = _finite_real(value)
        # The second check is defensive; _validate_scale already guarantees it.
        if converted is None:
            scale_errors.append(f"{name.upper()}_SCALE_MUST_BE_FINITE_REAL")
        else:
            converted_scales[name] = converted

    if scale_errors:
        return _empty_result(
            status="INVALID_INPUT",
            direction=normalized_direction,
            reasons=scale_errors,
            coverage=0.0,
            available_signals=0,
            unavailable_signals=list(SIGNAL_NAMES),
        )

    raw_values: dict[str, object] = {
        "ofi_z": ofi_z,
        "chi": chi_score,
        "xi": xi_score,
        "kappa": kappa,
        "p_surv": baseline_value,
    }
    converted_values: dict[str, float] = {}
    reasons: list[str] = []
    unavailable: list[str] = []
    invalid = False

    for name, value in raw_values.items():
        if value is None:
            unavailable.append(name)
            reasons.append(f"{name.upper()}_UNAVAILABLE")
            continue

        converted = _finite_real(value)
        if converted is None:
            invalid = True
            reasons.append(f"{name.upper()}_MUST_BE_FINITE_REAL")
            continue

        if name == "xi" and not -1.0 <= converted <= 1.0:
            invalid = True
            reasons.append("XI_OUT_OF_RANGE")
            continue
        if name == "p_surv" and not 0.0 <= converted <= 1.0:
            invalid = True
            reasons.append("P_SURV_OUT_OF_RANGE")
            continue
        converted_values[name] = converted

    available_signals = len(converted_values)
    coverage = sum(COVERAGE_WEIGHTS[name] for name in converted_values)

    # Missing and malformed values never get imputed or renormalised into a
    # directional decision.  The coverage metric still records what arrived.
    if invalid:
        return _empty_result(
            status="INVALID_INPUT",
            direction=normalized_direction,
            reasons=reasons,
            coverage=coverage,
            available_signals=available_signals,
            unavailable_signals=unavailable,
        )
    if unavailable:
        return _empty_result(
            status="UNAVAILABLE",
            direction=normalized_direction,
            reasons=reasons,
            coverage=coverage,
            available_signals=available_signals,
            unavailable_signals=unavailable,
        )

    # All five inputs are finite and domain-valid at this point.  Each
    # normalised component is bounded before the convex weighted sum.
    normalized_components = {
        "ofi_z": _safe_tanh_ratio(converted_values["ofi_z"], converted_scales["ofi_z"]),
        "chi": _safe_tanh_ratio(converted_values["chi"], converted_scales["chi"]),
        "xi": converted_values["xi"],
        "kappa": _safe_tanh_ratio(converted_values["kappa"], converted_scales["kappa"]),
        "p_surv": converted_values["p_surv"],
    }
    if not all(
        math.isfinite(value) and -1.0 <= value <= 1.0
        for value in normalized_components.values()
    ):
        return _empty_result(
            status="INVALID_OUTPUT",
            direction=normalized_direction,
            reasons=["NORMALIZATION_NON_FINITE_OUTPUT"],
            coverage=0.0,
            available_signals=0,
            unavailable_signals=list(SIGNAL_NAMES),
        )

    aligned_components = {
        name: direction_sign * normalized_components[name]
        for name in ("ofi_z", "chi", "xi", "kappa")
    }
    # ``p_surv`` is deliberately not direction-aligned: it is a shared
    # quality attenuator, not evidence for either side of the market.
    aligned_components["p_surv"] = normalized_components["p_surv"]
    directional_score = sum(
        WEIGHTS[name] * aligned_components[name]
        for name in ("ofi_z", "chi", "xi", "kappa")
    )
    quality_multiplier = normalized_components["p_surv"]
    score = directional_score * quality_multiplier
    if not math.isfinite(score):
        return _empty_result(
            status="INVALID_OUTPUT",
            direction=normalized_direction,
            reasons=["COMPOSITE_NON_FINITE_OUTPUT"],
            coverage=0.0,
            available_signals=0,
            unavailable_signals=list(SIGNAL_NAMES),
        )
    score = min(1.0, max(-1.0, score))

    return {
        "status": "VALID",
        "reason": "ALL_SIGNALS_AVAILABLE",
        "reasons": [],
        "direction": normalized_direction,
        "score": score,
        "composite_score": score,
        "directional_score": directional_score,
        "quality_multiplier": quality_multiplier,
        "coverage": 1.0,
        "confidence": 1.0,
        "descriptive_confidence": 1.0,
        "available_signals": len(SIGNAL_NAMES),
        "total_signals": len(SIGNAL_NAMES),
        "unavailable_signals": [],
        "normalized_components": normalized_components,
        "aligned_components": aligned_components,
        "weights": dict(WEIGHTS),
        "coverage_weights": dict(COVERAGE_WEIGHTS),
        "quality_weight": QUALITY_WEIGHT,
        "normalization_scales": {
            "ofi_z": converted_scales["ofi_z"],
            "chi": converted_scales["chi"],
            "kappa": converted_scales["kappa"],
        },
        "score_units": "dimensionless",
        "input_units": {
            "ofi_z": "dimensionless_z_score",
            "chi": "dimensionless",
            "xi": "dimensionless_ratio",
            "kappa": "shares_per_second_squared",
            "p_surv": "dimensionless_toy_baseline_value",
        },
        "formula": FORMULA,
        "semantic_mode": SEMANTIC_MODE,
        "is_probability": False,
        "is_calibrated_probability": False,
        "is_spoof_detector": False,
        "is_intent_claim": False,
        "trade_authorized": TRADE_AUTHORIZED,
    }


# Small descriptive aliases keep the module convenient for offline notebooks
# while retaining one implementation and one validation contract.
compute_shadow_score = compute_composite_shadow_score
composite_shadow_score = compute_composite_shadow_score


__all__ = [
    "COVERAGE_WEIGHTS",
    "DEFAULT_CHI_SCALE",
    "DEFAULT_KAPPA_SCALE",
    "DEFAULT_OFI_SCALE",
    "FORMULA",
    "QUALITY_WEIGHT",
    "SEMANTIC_MODE",
    "SIGNAL_NAMES",
    "TRADE_AUTHORIZED",
    "WEIGHTS",
    "composite_shadow_score",
    "compute_composite_shadow_score",
    "compute_shadow_score",
]
