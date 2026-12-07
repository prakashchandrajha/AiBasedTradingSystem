"""Closed-form queue/gamma stress metric for offline shadow telemetry.

This module derives a bounded *stress* operator from quantities already
available in the scalping research lane:

* queue position relative to the closed-form ``q_pos_crit`` boundary;
* directional OFI pressure;
* Hawkes intensity excitation and branching-ratio stability;
* second-order Gamma and Vanna option sensitivity.

The result is deliberately not a jump predictor, probability, intent detector,
or execution signal.  It is a descriptive risk surface for replay and shadow
telemetry.  In particular, it cannot justify a fixed 25-point forecast or a
live stop/target until the user calibrates it against timestamped fills and
replay data.

Formula 3 uses a weighted geometric union rather than an additive score.  For
each bounded pressure component ``x_i`` in ``[0, 1]``:

``R = 1 - product((1 - x_i) ** w_i)``

The construction is monotone in every adverse input, remains in ``[0, 1]``,
and prevents a missing/high-risk component from being hidden by an opposite
signed component.  The Gamma/Vanna terms are dimensionless local revaluation
energies relative to the quoted option premium:

``g = 1 - exp(-Gamma * dS**2 / (2 * premium))``
``v = 1 - exp(-abs(Vanna * dS * dIV) / premium)``

where ``dS`` is a positive stress move in underlying points and ``dIV`` is a
non-negative absolute volatility move.  These are scenario sensitivities, not
realised P&L forecasts.
"""

from __future__ import annotations

import math
from numbers import Real
from typing import Any, Final, Optional


SEMANTIC_MODE: Final[str] = "OFFLINE_SHADOW_TELEMETRY"
TRADE_AUTHORIZED: Final[bool] = False
FORMULA_VERSION: Final[str] = "queue-gamma-risk.v1"

RISK_WEIGHTS: Final[dict[str, float]] = {
    "queue": 0.25,
    "adverse_ofi": 0.20,
    "hawkes": 0.20,
    "gamma": 0.20,
    "vanna": 0.15,
}

FORMULA: Final[str] = (
    "R=1-prod((1-x_i)**w_i); "
    "x_queue=clip(tanh(max(q_pos-q_crit,0)/Q_scale),0,1); "
    "x_ofi=clip(tanh(-direction*ofi_z/O_scale),0,1); "
    "x_hawkes=1-(1-clip((lambda-mu)/max(lambda,mu),0,1))*(1-n); "
    "x_gamma=1-exp(-Gamma*dS^2/(2*premium)); "
    "x_vanna=1-exp(-abs(Vanna*dS*dIV)/premium)"
)


def _finite_real(value: object) -> Optional[float]:
    """Return a finite numeric value, rejecting booleans and numeric strings."""
    if isinstance(value, bool) or not isinstance(value, Real):
        return None
    try:
        converted = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        _err = str(exc)
        return None
    return converted if math.isfinite(converted) else None


def _empty_result(
    *,
    status: str,
    direction: str | None,
    reasons: list[str],
    unavailable: list[str],
) -> dict[str, Any]:
    """Return the stable fail-closed JSON shape for invalid/unavailable input."""
    return {
        "status": status,
        "reason": reasons[0] if reasons else status,
        "reasons": list(reasons),
        "direction": direction,
        "risk_score": 0.0,
        "queue_gamma_risk": 0.0,
        "components": {name: None for name in RISK_WEIGHTS},
        "raw_metrics": {},
        "weights": dict(RISK_WEIGHTS),
        "formula_version": FORMULA_VERSION,
        "formula": FORMULA,
        "semantic_mode": SEMANTIC_MODE,
        "calibration_status": "UN_CALIBRATED",
        "bounds_status": "NOT_AUTHORIZED",
        "is_probability": False,
        "is_jump_predictor": False,
        "trade_authorized": TRADE_AUTHORIZED,
        "unavailable_inputs": list(unavailable),
    }


def _bounded_pressure(energy: float) -> float:
    """Map a non-negative finite/infinite energy to ``[0, 1]`` safely."""
    if not math.isfinite(energy) or energy >= 700.0:
        return 1.0
    return 1.0 - math.exp(-max(0.0, energy))


def _clip_unit(value: float) -> float:
    return min(1.0, max(0.0, value))


def _weighted_union(components: dict[str, float]) -> float:
    """Compute the weighted geometric union without ``0 ** fractional`` issues."""
    log_survival = 0.0
    for name, weight in RISK_WEIGHTS.items():
        component = _clip_unit(components[name])
        if component >= 1.0:
            return 1.0
        log_survival += weight * math.log1p(-component)
    return _clip_unit(1.0 - math.exp(log_survival))


def compute_queue_gamma_risk(
    direction: object,
    ofi_z: object,
    q_pos: object,
    q_pos_crit: object,
    hawkes_lambda: object,
    hawkes_baseline: object,
    hawkes_branching_ratio: object,
    gamma: object,
    vanna: object,
    spot_move: object,
    iv_move: object,
    option_premium: object,
    *,
    queue_scale: object = 1.0,
    ofi_scale: object = 3.0,
) -> dict[str, Any]:
    """Compute Formula 3 as a bounded, shadow-only queue/gamma stress record.

    ``direction`` is ``BUY`` or ``SELL`` and only determines which OFI sign is
    adverse.  ``hawkes_lambda`` and ``hawkes_baseline`` are the current and
    baseline intensities from the exponential-kernel view; the branching ratio
    is the structural self-excitation estimate.  ``gamma`` and ``vanna`` use
    the usual local option-price sensitivities, while ``option_premium`` is a
    positive per-unit option premium used to make the scenario energies dimensionless.

    Missing inputs return ``UNAVAILABLE``.  Malformed or out-of-domain inputs
    return ``INVALID_INPUT``.  Both paths return zero risk and never authorize
    a trade or produce a stop/target recommendation.
    """
    if not isinstance(direction, str):
        return _empty_result(
            status="INVALID_INPUT",
            direction=None,
            reasons=["DIRECTION_MUST_BE_BUY_OR_SELL"],
            unavailable=[],
        )
    normalized_direction = direction.strip().upper()
    if normalized_direction not in {"BUY", "SELL"}:
        return _empty_result(
            status="INVALID_INPUT",
            direction=None,
            reasons=["DIRECTION_MUST_BE_BUY_OR_SELL"],
            unavailable=[],
        )

    raw_inputs: dict[str, object] = {
        "ofi_z": ofi_z,
        "q_pos": q_pos,
        "q_pos_crit": q_pos_crit,
        "hawkes_lambda": hawkes_lambda,
        "hawkes_baseline": hawkes_baseline,
        "hawkes_branching_ratio": hawkes_branching_ratio,
        "gamma": gamma,
        "vanna": vanna,
        "spot_move": spot_move,
        "iv_move": iv_move,
        "option_premium": option_premium,
        "queue_scale": queue_scale,
        "ofi_scale": ofi_scale,
    }
    missing = [name for name, value in raw_inputs.items() if value is None]
    if missing:
        return _empty_result(
            status="UNAVAILABLE",
            direction=normalized_direction,
            reasons=[f"{name.upper()}_UNAVAILABLE" for name in missing],
            unavailable=missing,
        )

    converted: dict[str, float] = {}
    invalid_reasons: list[str] = []
    for name, value in raw_inputs.items():
        number = _finite_real(value)
        if number is None:
            invalid_reasons.append(f"{name.upper()}_MUST_BE_FINITE_REAL")
        else:
            converted[name] = number
    if invalid_reasons:
        return _empty_result(
            status="INVALID_INPUT",
            direction=normalized_direction,
            reasons=invalid_reasons,
            unavailable=[],
        )

    if converted["q_pos"] < 0.0 or converted["q_pos_crit"] < 0.0:
        invalid_reasons.append("QUEUE_POSITIONS_MUST_BE_NON_NEGATIVE")
    if converted["hawkes_lambda"] < 0.0 or converted["hawkes_baseline"] <= 0.0:
        invalid_reasons.append("HAWKES_INTENSITIES_OUT_OF_RANGE")
    if not 0.0 <= converted["hawkes_branching_ratio"] < 1.0:
        invalid_reasons.append("HAWKES_BRANCHING_RATIO_OUT_OF_RANGE")
    if converted["gamma"] < 0.0:
        invalid_reasons.append("GAMMA_MUST_BE_NON_NEGATIVE")
    if converted["spot_move"] <= 0.0 or converted["iv_move"] < 0.0:
        invalid_reasons.append("STRESS_MOVES_OUT_OF_RANGE")
    if converted["option_premium"] <= 0.0:
        invalid_reasons.append("OPTION_PREMIUM_MUST_BE_POSITIVE")
    if converted["queue_scale"] <= 0.0 or converted["ofi_scale"] <= 0.0:
        invalid_reasons.append("NORMALIZATION_SCALES_MUST_BE_POSITIVE")
    if invalid_reasons:
        return _empty_result(
            status="INVALID_INPUT",
            direction=normalized_direction,
            reasons=invalid_reasons,
            unavailable=[],
        )

    direction_sign = 1.0 if normalized_direction == "BUY" else -1.0
    try:
        queue_excess = max(0.0, converted["q_pos"] - converted["q_pos_crit"])
        queue_component = _clip_unit(
            math.tanh(queue_excess / converted["queue_scale"])
        )

        adverse_ofi_component = _clip_unit(
            math.tanh(
                max(0.0, -direction_sign * converted["ofi_z"])
                / converted["ofi_scale"]
            )
        )

        lambda_denominator = max(converted["hawkes_lambda"], converted["hawkes_baseline"])
        lambda_excess = _clip_unit(
            max(0.0, converted["hawkes_lambda"] - converted["hawkes_baseline"])
            / lambda_denominator
        )
        branching = _clip_unit(converted["hawkes_branching_ratio"])
        hawkes_component = _clip_unit(
            1.0 - (1.0 - lambda_excess) * (1.0 - branching)
        )

        gamma_energy_raw = (
            converted["gamma"]
            * converted["spot_move"]
            * converted["spot_move"]
            / (2.0 * converted["option_premium"])
        )
        vanna_energy_raw = (
            abs(converted["vanna"])
            * converted["spot_move"]
            * converted["iv_move"]
            / converted["option_premium"]
        )
        # 700 is already indistinguishable from unit pressure after exp(-x),
        # and keeping the telemetry finite is important for JSON/CSV sinks.
        gamma_energy = (
            700.0
            if not math.isfinite(gamma_energy_raw)
            else min(700.0, max(0.0, gamma_energy_raw))
        )
        vanna_energy = (
            700.0
            if not math.isfinite(vanna_energy_raw)
            else min(700.0, max(0.0, vanna_energy_raw))
        )
        gamma_component = _bounded_pressure(gamma_energy)
        vanna_component = _bounded_pressure(vanna_energy)
        components = {
            "queue": queue_component,
            "adverse_ofi": adverse_ofi_component,
            "hawkes": hawkes_component,
            "gamma": gamma_component,
            "vanna": vanna_component,
        }
        risk_score = _weighted_union(components)
    except (ArithmeticError, OverflowError, ValueError, ZeroDivisionError):
        return _empty_result(
            status="INVALID_OUTPUT",
            direction=normalized_direction,
            reasons=["QUEUE_GAMMA_RISK_NON_FINITE_OUTPUT"],
            unavailable=[],
        )

    if not math.isfinite(risk_score) or not all(
        math.isfinite(value) and 0.0 <= value <= 1.0
        for value in components.values()
    ):
        return _empty_result(
            status="INVALID_OUTPUT",
            direction=normalized_direction,
            reasons=["QUEUE_GAMMA_RISK_NON_FINITE_OUTPUT"],
            unavailable=[],
        )

    return {
        "status": "VALID",
        "reason": "ALL_FORMULA_3_INPUTS_AVAILABLE",
        "reasons": [],
        "direction": normalized_direction,
        "risk_score": risk_score,
        "queue_gamma_risk": risk_score,
        "components": components,
        "raw_metrics": {
            "queue_excess": queue_excess,
            "hawkes_lambda_excess": lambda_excess,
            "gamma_energy": gamma_energy,
            "vanna_energy": vanna_energy,
        },
        "weights": dict(RISK_WEIGHTS),
        "normalization": {
            "queue_scale": converted["queue_scale"],
            "ofi_scale": converted["ofi_scale"],
        },
        "formula_version": FORMULA_VERSION,
        "formula": FORMULA,
        "semantic_mode": SEMANTIC_MODE,
        "calibration_status": "UN_CALIBRATED",
        "bounds_status": "NOT_AUTHORIZED",
        "is_probability": False,
        "is_jump_predictor": False,
        "trade_authorized": TRADE_AUTHORIZED,
        "unavailable_inputs": [],
    }


__all__ = [
    "FORMULA",
    "FORMULA_VERSION",
    "RISK_WEIGHTS",
    "SEMANTIC_MODE",
    "TRADE_AUTHORIZED",
    "compute_queue_gamma_risk",
]
