"""
src/math/manifold_invariants.py
Redrawn discrete order book manifold operators for offline research.
Implements the redrawn, offline subset of Astra's Q1-Q10 Red-Teaming Verdicts
(Directive #009 / newtodo.md). These functions are not a proof of the claims
rejected by that review.

TRADE_AUTHORIZED IS UNCONDITIONALLY FALSE.
THIS MODULE CONTAINS DESCRIPTIVE RESEARCH OPERATORS ONLY.
IT DOES NOT PROVE INSTITUTIONAL INTENT, WALL SURVIVAL, OR SPOOF COLLAPSE.
"""

from __future__ import annotations

import math
import threading
from numbers import Real, Integral
from typing import Final, Optional, Dict, Any, List, Union, Sequence

import numpy as np

from src.math.trading_calcy import TradingCalcy

__risk_class__ = "RESEARCH_ONLY"
TRADE_AUTHORIZED: Final[bool] = False
LEVEL_COUNT: Final[int] = 5
ENGINE_VERSION: Final[str] = "phase2-descriptive-v1"
SEMANTIC_MODE: Final[str] = "OFFLINE_DESCRIPTIVE_ONLY"


def _validate_level_vector(
    values: object,
    *,
    name: str,
    nonnegative: bool = False,
) -> Optional[str]:
    """Validate a five-level numeric vector before any arithmetic."""
    if not isinstance(values, (list, tuple)):
        return f"{name.upper()}_MUST_BE_SEQUENCE"
    if len(values) != LEVEL_COUNT:
        return f"{name.upper()}_REQUIRES_EXACT_FIVE_LEVELS"
    for value in values:
        if isinstance(value, bool) or not isinstance(value, Real):
            return f"{name.upper()}_CONTAINS_NON_NUMERIC"
        value_f = float(value)
        if not math.isfinite(value_f):
            return f"{name.upper()}_CONTAINS_NON_FINITE"
        if nonnegative and value_f < 0.0:
            return f"{name.upper()}_CONTAINS_NEGATIVE"
    return None


# ---------------------------------------------------------------------------
# Q1: Exact Feasibility Hurdle vs. Simplified Triple-Tax Multiplier
# ---------------------------------------------------------------------------

def evaluate_exact_hurdle_vs_triple_tax_proxy(
    entry_price: float,
    stop_loss: float,
    target_price: float,
    qty: int,
    direction: str = "BUY",
    instrument_type: str = "OPT",
    adverse_entry: float = 0.0,
    adverse_target: float = 0.0,
    adverse_stop: float = 0.0,
    uncertainty_target: float = 0.0,
    uncertainty_stop: float = 0.0,
    fee_ratio: float = 4.0,
    research_min_rr: float = 2.0,
    tick_size: Optional[float] = None,
    atr: float = 1.0,
) -> dict:
    """
    Q1 Red-Teaming Resolution:
    Contrasts exact direction-specific statutory fee hurdle:
      D_req = max(D_RR, D_fee)
    with Argon's simplified formula:
      D_triple_tax = 2 * D_SL + 3 * F_unit
    
    Demonstrates that 3*F_unit is valid ONLY when r=2.0 and F_T == F_S.
    In Indian exchange microstructure:
      - STT is levied only on the sell leg (0.025%)
      - Stamp duty is levied only on the buy leg (0.003%)
      - Brokerage is capped at Rs 20/order above Rs 66,667 turnover
    Therefore, F_T != F_S in general, and a flat 3*F_unit is an ungrounded approximation.
    """
    # 1. Scalar validation.  Do not coerce a fractional/string quantity before
    # validating it: silent truncation would change the fee denominator.
    scalars = (
        entry_price, stop_loss, target_price, qty, adverse_entry,
        adverse_target, adverse_stop, uncertainty_target, uncertainty_stop,
        fee_ratio, research_min_rr, tick_size, atr
    )
    if any(isinstance(v, bool) for v in scalars):
        return {
            "status": "BOOLEAN_INPUT_FORBIDDEN",
            "D_req": None,
            "D_triple_tax": None,
            "approximation_residual": None,
            "is_exact_match": False,
            "reason": "Boolean inputs are forbidden",
            "trade_authorized": False,
        }

    for value in scalars:
        if value is not None and (not isinstance(value, Real) or not math.isfinite(float(value))):
            return {
                "status": "NON_NUMERIC_INPUT",
                "D_req": None,
                "D_triple_tax": None,
                "approximation_residual": None,
                "is_exact_match": False,
                "reason": "All numeric inputs must be finite real values",
                "trade_authorized": False,
            }

    try:
        e_p = float(entry_price)
        s_p = float(stop_loss)
        t_p = float(target_price)
        qty_f = float(qty)
        q_int = int(qty_f)
        atr_f = float(atr)
    except (TypeError, ValueError, OverflowError):
        return {
            "status": "NON_NUMERIC_INPUT",
            "D_req": None,
            "D_triple_tax": None,
            "approximation_residual": None,
            "is_exact_match": False,
            "reason": "Non-numeric input",
            "trade_authorized": False,
        }

    if (
        not math.isfinite(e_p) or e_p <= 0.0
        or not math.isfinite(s_p) or s_p <= 0.0
        or not math.isfinite(t_p) or t_p <= 0.0
        or not math.isfinite(qty_f) or qty_f <= 0.0 or not qty_f.is_integer()
        or not math.isfinite(atr_f) or atr_f <= 0.0
    ):
        return {
            "status": "INVALID_PARAMETER_BOUNDS",
            "D_req": None,
            "D_triple_tax": None,
            "approximation_residual": None,
            "is_exact_match": False,
            "reason": "Values must be strictly positive and finite",
            "trade_authorized": False,
        }

    q_int = int(qty_f)
    tau = TradingCalcy.get_tick_size(e_p) if tick_size is None else float(tick_size)
    if not math.isfinite(tau) or tau <= 0.0:
        return {
            "status": "INVALID_TICK_SIZE",
            "D_req": None,
            "D_triple_tax": None,
            "approximation_residual": None,
            "is_exact_match": False,
            "reason": "Tick size must be finite and positive",
            "trade_authorized": False,
        }
    canonical_tau = TradingCalcy.get_tick_size(e_p)
    if not math.isclose(tau, canonical_tau, rel_tol=1e-12, abs_tol=1e-9):
        return {
            "status": "TICK_SIZE_MISMATCH",
            "D_req": None,
            "D_triple_tax": None,
            "approximation_residual": None,
            "is_exact_match": False,
            "reason": f"Expected canonical tick size {canonical_tau} at entry price {e_p}",
            "trade_authorized": False,
        }

    if any(float(value) < 0.0 for value in (
        adverse_entry, adverse_target, adverse_stop,
        uncertainty_target, uncertainty_stop,
    )) or float(fee_ratio) <= 0.0 or float(research_min_rr) <= 0.0:
        return {
            "status": "INVALID_PARAMETER_BOUNDS",
            "D_req": None,
            "D_triple_tax": None,
            "approximation_residual": None,
            "is_exact_match": False,
            "reason": "Buffers and research thresholds must be non-negative/positive",
            "trade_authorized": False,
        }

    # Evaluate exact candidate via TradingCalcy
    exact_eval = TradingCalcy.evaluate_geometric_candidate(
        entry_price=e_p,
        stop_loss=s_p,
        target_price=t_p,
        qty=q_int,
        direction=direction,
        instrument_type=instrument_type,
        atr=atr_f,
        adverse_entry=adverse_entry,
        adverse_target=adverse_target,
        adverse_stop=adverse_stop,
        uncertainty_target=uncertainty_target,
        uncertainty_stop=uncertainty_stop,
        fee_ratio=fee_ratio,
        research_min_rr=research_min_rr,
        tick_size=tau,
    )

    if not exact_eval.get("geometry_valid", False):
        return {
            "status": exact_eval.get("status", "REJECTED_INVALID_GEOMETRY"),
            "D_req": None,
            "D_triple_tax": None,
            "approximation_residual": None,
            "is_exact_match": False,
            "reason": exact_eval.get("reason", "Exact evaluation failed"),
            "trade_authorized": False,
        }

    d_req = exact_eval["D_req"]
    f_t = exact_eval["F_T"]
    f_s = exact_eval["F_S"]
    if any(not math.isfinite(float(value)) for value in (d_req, f_t, f_s)):
        return {
            "status": "EVAL_NON_FINITE_OUTPUT",
            "D_req": None,
            "D_triple_tax": None,
            "approximation_residual": None,
            "is_exact_match": False,
            "reason": "Exact evaluator returned a non-finite output",
            "trade_authorized": False,
        }
    f_unit = f_t / q_int
    d_sl = abs(e_p - s_p)

    # Simplified Argon formula (unredrawn)
    d_triple_tax = 2.0 * d_sl + 3.0 * f_unit
    residual = round(d_req - d_triple_tax, 6)
    is_exact = math.isclose(d_req, d_triple_tax, abs_tol=1e-5)

    return {
        "status": "EVALUATED",
        "direction": str(direction).upper(),
        "D_req": d_req,
        "D_RR": exact_eval.get("D_RR"),
        "D_fee": exact_eval.get("D_fee"),
        "D_triple_tax": round(d_triple_tax, 6),
        "approximation_residual": residual,
        "is_exact_match": is_exact,
        "target_fees": f_t,
        "stop_fees": f_s,
        "fees_equal": math.isclose(f_t, f_s, abs_tol=1e-3),
        "trade_authorized": False,
    }


# ---------------------------------------------------------------------------
# Q2 & Q3: Scale-Aware Imbalance & Linear Dead-Zone Score
# ---------------------------------------------------------------------------

def compute_scale_aware_imbalance(
    q_bids: list[float],
    q_asks: list[float],
    causal_scale: Optional[float] = None,
    floor_multiplier: float = 0.5,
) -> dict:
    """
    Q2 Red-Teaming Resolution:
    Replaces Argon's static '+1.0 unit' regularizer with a scale-dependent floor:
      q_floor = floor_multiplier * causal_scale
    
    Proof:
      I_gamma = gamma*(Q_b - Q_a) / (gamma*(Q_b + Q_a) + 1.0) != I_1
    Adding a static 1.0 unit introduces heavy distortion on thin contracts (20 units)
    while being negligible on deep contracts (50,000 units). Scale invariance requires
    the floor to scale proportionally with queue magnitude.
    """
    if not isinstance(q_bids, (list, tuple)) or not isinstance(q_asks, (list, tuple)):
        return {"status": "INVALID_LADDER_TYPE", "imbalance": [], "scale_invariant": False, "trade_authorized": False}
    if len(q_bids) != len(q_asks) or len(q_bids) != LEVEL_COUNT:
        return {"status": "REQUIRES_EXACT_FIVE_LEVELS", "imbalance": [], "scale_invariant": False, "trade_authorized": False}

    for v in (*q_bids, *q_asks):
        if isinstance(v, bool) or not isinstance(v, Real) or not math.isfinite(float(v)) or float(v) < 0.0:
            return {"status": "MALFORMED_QUEUE_QUANTITY", "imbalance": [], "scale_invariant": False, "trade_authorized": False}

    if causal_scale is None:
        return {"status": "UNKNOWN_CAUSAL_SCALE", "imbalance": [], "scale_invariant": False, "trade_authorized": False}
    if isinstance(causal_scale, bool) or not isinstance(causal_scale, Real) or not math.isfinite(float(causal_scale)) or float(causal_scale) <= 0.0:
        return {"status": "INVALID_CAUSAL_SCALE", "imbalance": [], "scale_invariant": False, "trade_authorized": False}
    if (
        isinstance(floor_multiplier, bool)
        or not isinstance(floor_multiplier, Real)
        or not math.isfinite(float(floor_multiplier))
        or float(floor_multiplier) <= 0.0
    ):
        return {"status": "INVALID_FLOOR_MULTIPLIER", "imbalance": [], "scale_invariant": False, "trade_authorized": False}
    floor = float(causal_scale) * float(floor_multiplier)
    if not math.isfinite(floor) or floor <= 0.0:
        return {"status": "INVALID_SCALE_FLOOR", "imbalance": [], "scale_invariant": False, "trade_authorized": False}
    scale_invariant = True

    imbalance_vec = []
    for q_b, q_a in zip(q_bids, q_asks):
        num = float(q_b) - float(q_a)
        den = float(q_b) + float(q_a) + floor
        if not math.isfinite(num) or not math.isfinite(den) or den <= 0.0:
            return {"status": "NON_FINITE_OUTPUT", "imbalance": [], "scale_invariant": False, "trade_authorized": False}
        imbalance_vec.append(num / den)

    return {
        "status": "VALID",
        "imbalance": imbalance_vec,
        "scale_used": floor,
        "scale_invariant": scale_invariant,
        "trade_authorized": False,
    }


def compute_linear_dead_zone_score(
    imbalance_vec: list[float],
    d_req: float,
    tick_size: float = 0.05,
) -> dict:
    """
    Q3 Red-Teaming Resolution:
    Computes:
      w_k = max(0.0, 1.0 - (k * tau) / D_req)
      chi = dot(w, I_A)
    
    Explicitly labeled as a DESCRIPTIVE LINEAR SCORE, NOT a survival probability
    and NOT an invariant. True first-passage hitting probabilities on birth-death
    Markov chains are non-linear (geometric/harmonic).
    """
    if isinstance(d_req, bool) or isinstance(tick_size, bool):
        return {"status": "BOOLEAN_INPUT_FORBIDDEN", "chi_score": None, "weights": [], "trade_authorized": False}
    if not isinstance(d_req, Real) or not math.isfinite(float(d_req)) or float(d_req) <= 0.0:
        return {"status": "INVALID_D_REQ", "chi_score": None, "weights": [], "trade_authorized": False}
    if not isinstance(tick_size, Real) or not math.isfinite(float(tick_size)) or float(tick_size) <= 0.0:
        return {"status": "INVALID_TICK_SIZE", "chi_score": None, "weights": [], "trade_authorized": False}

    imbalance_error = _validate_level_vector(imbalance_vec, name="imbalance")
    if imbalance_error is not None:
        return {"status": imbalance_error, "chi_score": None, "weights": [], "trade_authorized": False}

    tau = float(tick_size)
    d_req_f = float(d_req)
    weights = []
    chi_val = 0.0

    for idx, imb in enumerate(imbalance_vec):
        if abs(float(imb)) > 1.0:
            return {"status": "IMBALANCE_OUT_OF_RANGE", "chi_score": None, "weights": [], "trade_authorized": False}
        k = idx + 1
        w_k = max(0.0, 1.0 - (k * tau) / d_req_f)
        weights.append(w_k)
        chi_val += w_k * float(imb)

    return {
        "status": "VALID",
        "score_type": "LINEAR_DESCRIPTIVE_SCORE",
        "chi_score": chi_val,
        "weights": weights,
        "is_probability": False,
        "is_invariant": False,
        "trade_authorized": False,
    }


# ---------------------------------------------------------------------------
# Q4, Q5 & Q6: Partial Queue Identification & Descriptive Trap Score
# ---------------------------------------------------------------------------

def evaluate_identified_queue_fluxes(
    q_prev: float,
    q_curr: float,
    volume_traded: Optional[float],
    volume_aligned: bool = False,
    volume_alignment_provenance: Optional[str] = None,
) -> dict:
    """
    Q6 Red-Teaming Resolution:
    Enforces exact queue conservation:
      DeltaQ = R - D - C
      0 <= D <= volume_traded
      C, R >= 0
    
    Proof against Argon's C <= Q_prev claim:
      Gross intra-snapshot cancellations CAN exceed Q_prev if fleeting orders
      arrive and cancel repeatedly within the snapshot window.
      Therefore, upper bounds for C and R are strictly UNBOUNDED ([lower, None]).
      Identified is strictly False because the system has 2 unknowns (R, C) with 1 equation.
    """
    if isinstance(q_prev, bool) or isinstance(q_curr, bool):
        return {"status": "BOOLEAN_INPUT_FORBIDDEN", "identified": False, "trade_authorized": False}
    if not isinstance(q_prev, Real) or not isinstance(q_curr, Real) or not math.isfinite(float(q_prev)) or not math.isfinite(float(q_curr)):
        return {"status": "NON_FINITE_INPUT", "identified": False, "trade_authorized": False}
    if float(q_prev) < 0.0 or float(q_curr) < 0.0:
        return {"status": "NEGATIVE_QUANTITY", "identified": False, "trade_authorized": False}

    delta_q = float(q_curr) - float(q_prev)

    if not isinstance(volume_aligned, bool):
        return {
            "status": "INVALID_ALIGNMENT_ATTESTATION",
            "identified": False,
            "DeltaQ": delta_q,
            "D_bounds": None,
            "C_bounds": None,
            "R_bounds": None,
            "trade_authorized": False,
        }

    provenance = volume_alignment_provenance.strip() if isinstance(volume_alignment_provenance, str) else ""
    if (
        volume_traded is None
        or isinstance(volume_traded, bool)
        or not isinstance(volume_traded, Real)
        or not math.isfinite(float(volume_traded))
        or float(volume_traded) < 0.0
        or not volume_aligned
        or not provenance.startswith("certified_")
    ):
        return {
            "status": "UNVERIFIED_VOLUME_ALIGNMENT",
            "identified": False,
            "DeltaQ": delta_q,
            "D_bounds": None,
            "C_bounds": None,
            "R_bounds": None,
            "trade_authorized": False,
        }

    v_trade = float(volume_traded)
    d_upper = v_trade
    c_lower = max(0.0, -delta_q - v_trade)
    r_lower = max(0.0, delta_q)

    return {
        "status": "PARTIALLY_IDENTIFIED_SET",
        "identified": False,
        "DeltaQ": delta_q,
        "D_bounds": [0.0, d_upper],
        "C_bounds": [c_lower, None],
        "R_bounds": [r_lower, None],
        "upper_bounds": "UNBOUNDED_FOR_C_AND_R",
        "conservation": "R - D - C = DeltaQ",
        "volume_alignment_provenance": provenance,
        "R_iceberg_times_E_cancel_zero_rejected": True,
        "trade_authorized": False,
    }


def compute_descriptive_trap_score(
    trade_volume: float,
    net_passive_flux: float,
    spread: float,
    tick_size: float = 0.05,
    alpha: float = 2.0,
    quantity_scale: Optional[float] = None,
    flux_units: str = "shares_per_snapshot",
) -> dict:
    """
    Q4 & Q5 Red-Teaming Resolution:
    Computes:
      Xi_score = (alpha * (D/S) + (Phi/S))
                 / (alpha * (D/S) + |Phi/S| + spread_ticks)
    
    Proof:
      - alpha = 2.0 is an empirical scoring weight, NOT an exact conservation boundary.
      - spread/tau expands the denominator, meaning wide spreads mechanically suppress Xi_score
        toward 0.0, creating false-negative trap classifications.
      - Therefore, Xi_score is labeled as a DESCRIPTIVE RATIO ONLY, NOT a regime proof.
      - Spoof/evaporation labels are strictly DISALLOWED.
    """
    if quantity_scale is None:
        return {"status": "MISSING_CAUSAL_QUANTITY_SCALE", "xi_score": None, "trade_authorized": False}

    scalars = (trade_volume, net_passive_flux, spread, tick_size, alpha, quantity_scale)
    if any(isinstance(v, bool) for v in scalars):
        return {"status": "BOOLEAN_INPUT_FORBIDDEN", "xi_score": None, "trade_authorized": False}
    for v in scalars:
        if not isinstance(v, Real) or not math.isfinite(float(v)):
            return {"status": "NON_FINITE_INPUT", "xi_score": None, "trade_authorized": False}

    d = float(trade_volume)
    phi = float(net_passive_flux)
    sp = float(spread)
    tau = float(tick_size)
    a = float(alpha)
    scale = float(quantity_scale)

    if d < 0.0 or sp <= 0.0 or tau <= 0.0 or a <= 0.0 or scale <= 0.0:
        return {"status": "INVALID_PARAMETER_BOUNDS", "xi_score": None, "trade_authorized": False}
    if flux_units not in ("shares_per_snapshot", "contracts_per_snapshot"):
        return {"status": "UNSUPPORTED_FLUX_UNITS", "xi_score": None, "trade_authorized": False}

    spread_ticks = sp / tau
    if (
        not math.isfinite(spread_ticks)
        or spread_ticks < 1.0
        or not math.isclose(spread_ticks, round(spread_ticks), rel_tol=1e-12, abs_tol=1e-9)
    ):
        return {"status": "SPREAD_NOT_TICK_ALIGNED", "xi_score": None, "trade_authorized": False}
    d_scaled = d / scale
    phi_scaled = phi / scale
    num = a * d_scaled + phi_scaled
    den = a * d_scaled + abs(phi_scaled) + spread_ticks

    if not all(math.isfinite(value) for value in (d_scaled, phi_scaled, num, den)):
        return {"status": "NON_FINITE_OUTPUT", "xi_score": None, "trade_authorized": False}
    if den <= 0.0:
        return {"status": "DENOMINATOR_NON_POSITIVE", "xi_score": None, "trade_authorized": False}

    xi_score = num / den
    if not math.isfinite(xi_score):
        return {"status": "NON_FINITE_OUTPUT", "xi_score": None, "trade_authorized": False}

    return {
        "status": "VALID",
        "score_type": "DESCRIPTIVE_RATIO",
        "xi_score": round(xi_score, 6),
        "alpha_weight": a,
        "quantity_scale": scale,
        "flux_units": flux_units,
        "spread_ticks": round(spread_ticks, 4),
        "spread_penalty_active": spread_ticks > 1.0,
        "is_regime_proof": False,
        "spoof_label_authorized": False,
        "trade_authorized": False,
    }


# ---------------------------------------------------------------------------
# Q8 & Q9: Cubic Flux Metric & Cadence Sensitivity
# ---------------------------------------------------------------------------

def compute_cubic_flux_metric(
    q_bids: list[float],
    q_asks: list[float],
    phi_bids: list[float],
    phi_asks: list[float],
    d_req: float,
    tick_size: float = 0.05,
    q_norm: float = 1.0,
    d_norm: float = 1.0,
    delta_t: float = 1.0,
    depletion_bids: Optional[list[float]] = None,
    depletion_asks: Optional[list[float]] = None,
    flux_units: str = "shares_per_second",
) -> dict:
    """
    Q8 & Q9 Red-Teaming Resolution:
    Computes cubic flux interaction:
      Kappa = sum((Q_b - Q_a) * (Phi_b - Phi_a)^2 * (w_k + 1.0))
              / ((sum(Q) + q_norm) * (sum(D) + d_norm))
    
    Proof:
      - Units: [Shares] * [Flux]^2 / [Shares]^2. If Phi is shares/sec, Kappa has dimension [Shares / sec^2].
        If Phi is supplied per snapshot, it is converted using the explicit delta_t.
      - False Alarms: Cancellation bursts and squared flux differences also occur during normal
        market-maker quote repositioning without any impending book collapse.
      - Labeled strictly as LIQUIDITY_RECONFIGURATION_COMPATIBLE, NEVER a spoof-collapse guarantee.
    """
    vector_specs = (
        (q_bids, "q_bids", True),
        (q_asks, "q_asks", True),
        (phi_bids, "phi_bids", False),
        (phi_asks, "phi_asks", False),
    )
    for values, name, nonnegative in vector_specs:
        error = _validate_level_vector(values, name=name, nonnegative=nonnegative)
        if error is not None:
            return {"status": error, "kappa": None, "trade_authorized": False}

    if depletion_bids is None or depletion_asks is None:
        return {"status": "MISSING_DEPLETION_REFERENCE", "kappa": None, "trade_authorized": False}
    for values, name in ((depletion_bids, "depletion_bids"), (depletion_asks, "depletion_asks")):
        error = _validate_level_vector(values, name=name, nonnegative=True)
        if error is not None:
            return {"status": error, "kappa": None, "trade_authorized": False}

    scalars = (d_req, tick_size, q_norm, d_norm, delta_t)
    if any(isinstance(v, bool) for v in scalars):
        return {"status": "BOOLEAN_INPUT_FORBIDDEN", "kappa": None, "trade_authorized": False}
    for v in scalars:
        if not isinstance(v, Real) or not math.isfinite(float(v)) or float(v) <= 0.0:
            return {"status": "INVALID_SCALAR_BOUNDS", "kappa": None, "trade_authorized": False}
    if not isinstance(flux_units, str) or flux_units not in (
        "shares_per_second", "shares_per_snapshot", "contracts_per_second", "contracts_per_snapshot"
    ):
        return {"status": "INVALID_FLUX_UNITS", "kappa": None, "trade_authorized": False}

    d_req_f = float(d_req)
    tau = float(tick_size)
    dt = float(delta_t)

    flux_scale = 1.0 / dt if flux_units in ("shares_per_snapshot", "contracts_per_snapshot") else 1.0
    numerator = 0.0
    sum_q = sum(float(x) for x in (*q_bids, *q_asks))
    sum_d = sum(float(x) for x in (*depletion_bids, *depletion_asks))

    for k_idx in range(LEVEL_COUNT):
        k = k_idx + 1
        q_diff = float(q_bids[k_idx]) - float(q_asks[k_idx])
        phi_diff = (float(phi_bids[k_idx]) - float(phi_asks[k_idx])) * flux_scale
        w_k = max(0.0, 1.0 - (k * tau) / d_req_f)
        try:
            term = q_diff * (phi_diff * phi_diff) * (w_k + 1.0)
        except (OverflowError, ValueError):
            return {"status": "NON_FINITE_OUTPUT", "kappa": None, "trade_authorized": False}
        if not math.isfinite(term):
            return {"status": "NON_FINITE_OUTPUT", "kappa": None, "trade_authorized": False}
        numerator += term
        if not math.isfinite(numerator):
            return {"status": "NON_FINITE_OUTPUT", "kappa": None, "trade_authorized": False}

    denominator = (sum_q + float(q_norm)) * (sum_d + float(d_norm))
    if not math.isfinite(denominator) or not math.isfinite(numerator):
        return {"status": "NON_FINITE_OUTPUT", "kappa": None, "trade_authorized": False}
    if denominator <= 0.0:
        return {"status": "ZERO_DENOMINATOR", "kappa": None, "trade_authorized": False}

    kappa_raw = numerator / denominator
    if not math.isfinite(kappa_raw):
        return {"status": "NON_FINITE_OUTPUT", "kappa": None, "trade_authorized": False}

    return {
        "status": "VALID",
        "metric_type": "DESCRIPTIVE_FLUX_CONTRACTION",
        "kappa": kappa_raw,
        "delta_t_used": dt,
        "flux_units": flux_units,
        "kappa_units": "shares_per_second_squared",
        "cadence_normalization_applied": flux_units == "shares_per_snapshot",
        "cadence_scaled_warning": dt != 1.0 or flux_units == "shares_per_snapshot",
        "interpretation": "LIQUIDITY_RECONFIGURATION_COMPATIBLE",
        "is_spoof_detector": False,
        "trade_authorized": False,
    }


# ---------------------------------------------------------------------------
# Q7: Poisson Baseline Diagnostic vs. Clustered Microstructure
# ---------------------------------------------------------------------------

def compute_poisson_baseline_diagnostic(
    touch_queue: float,
    trade_depletion: float,
    net_passive_flux: float,
    dt_latency: float = 0.080,
    dt_interval: float = 0.100,
    q_floor: Optional[float] = None,
) -> dict:
    """
    Q7 Red-Teaming Resolution:
    Computes:
      lambda_touch = (D_touch + max(0, -Phi_touch)) / (Q_touch + q_floor)
      P_poisson = exp(-lambda_touch * (dt_latency / dt_interval))
    
    Proof:
      Poisson processes are memoryless and cannot capture Hawkes self-excitation
      or clustered toxic order flow sweeps. Labeled strictly as a TOY BASELINE DIAGNOSTIC,
      NOT a calibrated empirical survival probability.
    """
    if q_floor is None:
        return {"status": "MISSING_CAUSAL_QUEUE_SCALE", "p_surv": None, "trade_authorized": False}

    scalars = (touch_queue, trade_depletion, net_passive_flux, dt_latency, dt_interval, q_floor)
    if any(isinstance(v, bool) for v in scalars):
        return {"status": "BOOLEAN_INPUT_FORBIDDEN", "p_surv": None, "trade_authorized": False}
    for v in scalars:
        if not isinstance(v, Real) or not math.isfinite(float(v)):
            return {"status": "NON_FINITE_INPUT", "p_surv": None, "trade_authorized": False}

    q = float(touch_queue)
    d = float(trade_depletion)
    phi = float(net_passive_flux)
    lat = float(dt_latency)
    interval = float(dt_interval)
    floor = float(q_floor)

    if q < 0.0 or d < 0.0 or lat <= 0.0 or interval <= 0.0 or floor <= 0.0:
        return {"status": "INVALID_PARAMETER_BOUNDS", "p_surv": None, "trade_authorized": False}

    denominator = q + floor
    if not math.isfinite(denominator) or denominator <= 0.0:
        return {"status": "NON_FINITE_OUTPUT", "p_surv": None, "trade_authorized": False}
    hazard = (d + max(0.0, -phi)) / denominator
    exponent = -hazard * (lat / interval)
    if not math.isfinite(hazard) or not math.isfinite(exponent):
        return {"status": "NON_FINITE_OUTPUT", "p_surv": None, "trade_authorized": False}
    p_surv = math.exp(exponent)

    return {
        "status": "VALID",
        "model_type": "TOY_POISSON_BASELINE",
        "p_surv": round(p_surv, 6),
        "hazard_rate": round(hazard, 6),
        "is_calibrated_probability": False,
        "hawkes_clustering_accounted": False,
        "trade_authorized": False,
    }


# ---------------------------------------------------------------------------
# Phase 2: Reference Seam and Offline ManifoldEngine
# ---------------------------------------------------------------------------

def _create_manifold_error_output(status: str) -> Dict[str, Any]:
    """Helper creating a standard error dictionary for reference/safe manifold results."""
    return {
        "status": status,
        "engine_version": ENGINE_VERSION,
        "semantic_mode": SEMANTIC_MODE,
        "chi_score": None,
        "xi_score": None,
        "kappa": None,
        "kappa_units": None,
        "p_surv": None,
        "p_surv_model_type": "TOY_POISSON_BASELINE",
        "queue_identification_status": "NOT_EVALUATED",
        "D_bounds": None,
        "C_bounds": None,
        "R_bounds": None,
        "input_units": None,
        "cadence_normalization_applied": False,
        "is_probability": False,
        "is_invariant": False,
        "is_spoof_detector": False,
        "trade_authorized": False,
    }


def _validate_manifold_optional_inputs(
    *,
    touch_queue: Optional[float],
    trade_depletion: Optional[float],
    q_floor: Optional[float],
    q_prev: Optional[float],
    volume_aligned: bool,
    volume_alignment_provenance: Optional[str],
) -> Optional[str]:
    """Validate optional inputs shared by the reference and hot-path seams.

    The legacy primitive operators intentionally expose a permissive, composable
    contract.  The Phase 2 façade is stricter: optional values must not bypass
    the primitive validators through an early ``float(...)`` conversion, and a
    queue decomposition cannot be evaluated without certified alignment.
    """
    for value in (touch_queue, trade_depletion, q_floor, q_prev):
        if value is None:
            continue
        if isinstance(value, bool):
            return "BOOLEAN_INPUT_FORBIDDEN"
        if not isinstance(value, Real) or not math.isfinite(float(value)):
            return "NON_FINITE_SCALAR"

    if touch_queue is not None and float(touch_queue) < 0.0:
        return "NEGATIVE_QUANTITY"
    if trade_depletion is not None and float(trade_depletion) < 0.0:
        return "NEGATIVE_QUANTITY"
    if q_floor is not None and float(q_floor) <= 0.0:
        return "INVALID_SCALAR_BOUNDS"
    if q_prev is not None and float(q_prev) < 0.0:
        return "NEGATIVE_QUANTITY"

    if not isinstance(volume_aligned, bool):
        return "INVALID_ALIGNMENT_ATTESTATION"
    if volume_alignment_provenance is not None and not isinstance(volume_alignment_provenance, str):
        return "INVALID_ALIGNMENT_PROVENANCE"

    if q_prev is not None:
        provenance = volume_alignment_provenance or ""
        if not volume_aligned or not provenance.startswith("certified_"):
            return "UNVERIFIED_VOLUME_ALIGNMENT"

    return None


def evaluate_reference_manifold(
    q_bids: Sequence[float],
    q_asks: Sequence[float],
    phi_bids: Sequence[float],
    phi_asks: Sequence[float],
    depletion_bids: Sequence[float],
    depletion_asks: Sequence[float],
    causal_scale: float,
    d_req: float,
    trade_volume: float,
    net_passive_flux: float,
    spread: float,
    quantity_scale: float,
    floor_multiplier: float,
    tick_size: float,
    alpha: float,
    dt_latency: float,
    dt_interval: float,
    delta_t: float,
    flux_units: str,
    q_norm: float,
    d_norm: float,
    touch_queue: Optional[float] = None,
    trade_depletion: Optional[float] = None,
    q_floor: Optional[float] = None,
    q_prev: Optional[float] = None,
    volume_aligned: bool = False,
    volume_alignment_provenance: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Reference Correctness Seam for Phase 2 ManifoldEngine (Gate P2.1).
    Delegates directly to the approved Stage A operators with zero shortcuts.
    The reference seam is the correctness oracle; it is allowed to allocate and is not the hot path.
    """
    # 1. Vector Validations
    for vec, name, nonneg in (
        (q_bids, "q_bids", True),
        (q_asks, "q_asks", True),
        (phi_bids, "phi_bids", False),
        (phi_asks, "phi_asks", False),
        (depletion_bids, "depletion_bids", True),
        (depletion_asks, "depletion_asks", True),
    ):
        err = _validate_level_vector(vec, name=name, nonnegative=nonneg)
        if err is not None:
            return _create_manifold_error_output(err)

    # 2. Scalar Validations
    scalars = {
        "causal_scale": causal_scale,
        "floor_multiplier": floor_multiplier,
        "d_req": d_req,
        "tick_size": tick_size,
        "trade_volume": trade_volume,
        "net_passive_flux": net_passive_flux,
        "spread": spread,
        "quantity_scale": quantity_scale,
        "alpha": alpha,
        "dt_latency": dt_latency,
        "dt_interval": dt_interval,
        "delta_t": delta_t,
        "q_norm": q_norm,
        "d_norm": d_norm,
    }
    for k, v in scalars.items():
        if isinstance(v, bool):
            return _create_manifold_error_output("BOOLEAN_INPUT_FORBIDDEN")
        if not isinstance(v, Real) or not math.isfinite(float(v)):
            return _create_manifold_error_output("NON_FINITE_SCALAR")

    if float(causal_scale) <= 0.0 or float(d_req) <= 0.0 or float(tick_size) <= 0.0:
        return _create_manifold_error_output("INVALID_SCALAR_BOUNDS")
    if float(floor_multiplier) <= 0.0 or float(quantity_scale) <= 0.0 or float(alpha) <= 0.0:
        return _create_manifold_error_output("INVALID_SCALAR_BOUNDS")
    if float(delta_t) <= 0.0 or float(q_norm) <= 0.0 or float(d_norm) <= 0.0:
        return _create_manifold_error_output("INVALID_SCALAR_BOUNDS")
    if float(dt_latency) <= 0.0 or float(dt_interval) <= 0.0:
        return _create_manifold_error_output("INVALID_SCALAR_BOUNDS")
    if float(trade_volume) < 0.0:
        return _create_manifold_error_output("NEGATIVE_QUANTITY")
    if float(spread) < float(tick_size):
        return _create_manifold_error_output("INVALID_SPREAD_ALIGNMENT")
    spread_ticks = float(spread) / float(tick_size)
    if (
        not math.isfinite(spread_ticks)
        or not math.isclose(spread_ticks, round(spread_ticks), rel_tol=1e-12, abs_tol=1e-9)
    ):
        return _create_manifold_error_output("SPREAD_NOT_TICK_ALIGNED")
    if not isinstance(flux_units, str) or flux_units not in (
        "shares_per_second", "shares_per_snapshot", "contracts_per_second", "contracts_per_snapshot"
    ):
        return _create_manifold_error_output("INVALID_FLUX_UNITS")

    optional_error = _validate_manifold_optional_inputs(
        touch_queue=touch_queue,
        trade_depletion=trade_depletion,
        q_floor=q_floor,
        q_prev=q_prev,
        volume_aligned=volume_aligned,
        volume_alignment_provenance=volume_alignment_provenance,
    )
    if optional_error is not None:
        return _create_manifold_error_output(optional_error)

    # 3. Scale-Aware Imbalance & Chi Score
    imb_res = compute_scale_aware_imbalance(
        list(q_bids), list(q_asks), causal_scale=causal_scale, floor_multiplier=floor_multiplier
    )
    if imb_res["status"] != "VALID":
        return _create_manifold_error_output(imb_res["status"])

    chi_res = compute_linear_dead_zone_score(
        imb_res["imbalance"], d_req=d_req, tick_size=tick_size
    )
    if chi_res["status"] != "VALID":
        return _create_manifold_error_output(chi_res["status"])

    # 4. Descriptive Trap Ratio (Xi).  The primitive consumes flux per
    # dissemination interval, so rate-valued input must be converted first.
    xi_flux_snapshot = (
        float(net_passive_flux) * float(dt_interval)
        if flux_units in ("shares_per_second", "contracts_per_second")
        else float(net_passive_flux)
    )
    xi_res = compute_descriptive_trap_score(
        trade_volume=trade_volume,
        net_passive_flux=xi_flux_snapshot,
        spread=spread,
        tick_size=tick_size,
        alpha=alpha,
        quantity_scale=quantity_scale,
        flux_units="contracts_per_snapshot" if "contracts" in flux_units else "shares_per_snapshot",
    )
    if xi_res["status"] != "VALID":
        return _create_manifold_error_output(xi_res["status"])

    # 5. Cubic Flux Contraction (Kappa)
    kappa_res = compute_cubic_flux_metric(
        q_bids=list(q_bids),
        q_asks=list(q_asks),
        phi_bids=list(phi_bids),
        phi_asks=list(phi_asks),
        d_req=d_req,
        tick_size=tick_size,
        q_norm=q_norm,
        d_norm=d_norm,
        delta_t=delta_t,
        depletion_bids=list(depletion_bids),
        depletion_asks=list(depletion_asks),
        flux_units=flux_units,
    )
    if kappa_res["status"] != "VALID":
        return _create_manifold_error_output(kappa_res["status"])

    # 6. Toy Poisson Baseline Diagnostic
    eff_touch_q = float(touch_queue) if touch_queue is not None else float(q_bids[0])
    eff_trade_dep = float(trade_depletion) if trade_depletion is not None else float(depletion_bids[0])
    eff_q_floor = float(q_floor) if q_floor is not None else float(causal_scale) * float(floor_multiplier)

    poisson_res = compute_poisson_baseline_diagnostic(
        touch_queue=eff_touch_q,
        trade_depletion=eff_trade_dep,
        # The toy Poisson diagnostic consumes passive flux per dissemination
        # interval. Convert a rate-valued Kappa input to contracts/interval before
        # combining it with contract-valued depletion and queue quantities.
        net_passive_flux=(
            float(phi_bids[0]) * float(dt_interval)
            if flux_units in ("shares_per_second", "contracts_per_second")
            else float(phi_bids[0])
        ),
        dt_latency=dt_latency,
        dt_interval=dt_interval,
        q_floor=eff_q_floor,
    )
    if poisson_res["status"] != "VALID":
        return _create_manifold_error_output(poisson_res["status"])

    # 7. Queue Flux Identification (if q_prev supplied)
    queue_id_status = "NOT_EVALUATED"
    d_bounds = None
    c_bounds = None
    r_bounds = None
    if q_prev is not None:
        q_flux_res = evaluate_identified_queue_fluxes(
            q_prev=q_prev,
            q_curr=q_bids[0],
            volume_traded=trade_volume,
            volume_aligned=volume_aligned,
            volume_alignment_provenance=volume_alignment_provenance,
        )
        queue_id_status = q_flux_res["status"]
        d_bounds = q_flux_res.get("D_bounds")
        c_bounds = q_flux_res.get("C_bounds")
        r_bounds = q_flux_res.get("R_bounds")

    return {
        "status": "VALID",
        "engine_version": ENGINE_VERSION,
        "semantic_mode": SEMANTIC_MODE,
        "chi_score": chi_res["chi_score"],
        "xi_score": xi_res["xi_score"],
        "kappa": kappa_res["kappa"],
        "kappa_units": kappa_res["kappa_units"],
        "p_surv": poisson_res["p_surv"],
        "p_surv_model_type": poisson_res["model_type"],
        "queue_identification_status": queue_id_status,
        "D_bounds": d_bounds,
        "C_bounds": c_bounds,
        "R_bounds": r_bounds,
        "input_units": {
            "queue_units": "shares",
            "flux_units": flux_units,
            "xi_flux_units": "shares_per_snapshot",
            "poisson_flux_units": "shares_per_snapshot",
            "poisson_flux_conversion_applied": flux_units == "shares_per_second",
            "delta_t_units": "seconds",
            "price_units": "inr",
        },
        "cadence_normalization_applied": kappa_res["cadence_normalization_applied"],
        "is_probability": False,
        "is_invariant": False,
        "is_spoof_detector": False,
        "trade_authorized": False,
    }


class ManifoldEngine:
    """
    Phase 2 Offline Manifold Engine (Gates P2.0 - P2.5).
    Implements optimized descriptive microstructure operators with preallocated fixed buffers.
    
    Buffer Ownership Model:
      - One engine instance belongs to one symbol or worker. Class-level shared mutable buffers are forbidden.
      - Fixed 5-level work buffers are allocated once in __init__.
      - Hot path `evaluate(..., out=out)` accepts a caller-owned, fixed-shape numpy.ndarray (shape (8,), dtype float64).
        It writes outputs directly to `out` and NEVER returns internal mutable buffers.
      - Public `evaluate` rejects cross-thread reuse with an explicit status before
        scratch buffers are touched; separate symbol/worker instances remain the
        required ownership model.
      - The implementation is allocation-minimized, not certified zero-allocation;
        the benchmark must determine the declared allocation scope.
      - Safe convenience method `evaluate_safe(...)` returns a fresh, copy-owned audit dictionary.
    """
    OUTPUT_CHI_IDX: Final[int] = 0
    OUTPUT_XI_IDX: Final[int] = 1
    OUTPUT_KAPPA_IDX: Final[int] = 2
    OUTPUT_P_SURV_IDX: Final[int] = 3
    OUTPUT_D_UPPER_IDX: Final[int] = 4
    OUTPUT_C_LOWER_IDX: Final[int] = 5
    OUTPUT_R_LOWER_IDX: Final[int] = 6
    OUTPUT_TRADE_AUTH_IDX: Final[int] = 7
    NUMERIC_OUTPUT_LEN: Final[int] = 8

    def __init__(self, symbol: Optional[str] = None):
        self.symbol = symbol or "DEFAULT"
        self.engine_version = ENGINE_VERSION
        self.semantic_mode = SEMANTIC_MODE
        # A public engine instance is owned by the thread that constructs it.
        # Cross-thread reuse is rejected before scratch buffers are touched.
        self._owner_thread_id = threading.get_ident()

        # Instance-local preallocated 5-level work buffers (never class-level or shared across threads)
        self._q_bids = np.zeros(LEVEL_COUNT, dtype=np.float64)
        self._q_asks = np.zeros(LEVEL_COUNT, dtype=np.float64)
        self._phi_bids = np.zeros(LEVEL_COUNT, dtype=np.float64)
        self._phi_asks = np.zeros(LEVEL_COUNT, dtype=np.float64)
        self._dep_bids = np.zeros(LEVEL_COUNT, dtype=np.float64)
        self._dep_asks = np.zeros(LEVEL_COUNT, dtype=np.float64)
        self._imbalances = np.zeros(LEVEL_COUNT, dtype=np.float64)

    def evaluate_safe(
        self,
        q_bids: Sequence[float],
        q_asks: Sequence[float],
        phi_bids: Sequence[float],
        phi_asks: Sequence[float],
        depletion_bids: Sequence[float],
        depletion_asks: Sequence[float],
        causal_scale: float,
        d_req: float,
        trade_volume: float,
        net_passive_flux: float,
        spread: float,
        quantity_scale: float,
        floor_multiplier: float,
        tick_size: float,
        alpha: float,
        dt_latency: float,
        dt_interval: float,
        delta_t: float,
        flux_units: str,
        q_norm: float,
        d_norm: float,
        touch_queue: Optional[float] = None,
        trade_depletion: Optional[float] = None,
        q_floor: Optional[float] = None,
        q_prev: Optional[float] = None,
        volume_aligned: bool = False,
        volume_alignment_provenance: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Safe convenience method returning a copy-owned audit dictionary.
        Guarantees zero output aliasing across successive calls.
        Outside the zero-allocation hot-path claim.
        """
        return evaluate_reference_manifold(
            q_bids=q_bids,
            q_asks=q_asks,
            phi_bids=phi_bids,
            phi_asks=phi_asks,
            depletion_bids=depletion_bids,
            depletion_asks=depletion_asks,
            causal_scale=causal_scale,
            d_req=d_req,
            trade_volume=trade_volume,
            net_passive_flux=net_passive_flux,
            spread=spread,
            quantity_scale=quantity_scale,
            floor_multiplier=floor_multiplier,
            tick_size=tick_size,
            alpha=alpha,
            touch_queue=touch_queue,
            trade_depletion=trade_depletion,
            q_floor=q_floor,
            dt_latency=dt_latency,
            dt_interval=dt_interval,
            delta_t=delta_t,
            flux_units=flux_units,
            q_norm=q_norm,
            d_norm=d_norm,
            q_prev=q_prev,
            volume_aligned=volume_aligned,
            volume_alignment_provenance=volume_alignment_provenance,
        )

    def evaluate(
        self,
        q_bids: Sequence[float],
        q_asks: Sequence[float],
        phi_bids: Sequence[float],
        phi_asks: Sequence[float],
        depletion_bids: Sequence[float],
        depletion_asks: Sequence[float],
        causal_scale: float,
        d_req: float,
        trade_volume: float,
        net_passive_flux: float,
        spread: float,
        quantity_scale: float,
        out: np.ndarray,
        floor_multiplier: float,
        tick_size: float,
        alpha: float,
        dt_latency: float,
        dt_interval: float,
        delta_t: float,
        flux_units: str,
        q_norm: float,
        d_norm: float,
        touch_queue: Optional[float] = None,
        trade_depletion: Optional[float] = None,
        q_floor: Optional[float] = None,
        q_prev: Optional[float] = None,
        volume_aligned: bool = False,
        volume_alignment_provenance: Optional[str] = None,
    ) -> str:
        """
        Optimized hot path writing results directly into caller-owned `out` array.
        Allocation-minimized when caller reuses `out`; no zero-allocation claim is
        made until the declared benchmark scope proves it.
        Returns status string. Output ownership is strictly with the caller.
        """
        if (
            not isinstance(out, np.ndarray)
            or out.shape != (self.NUMERIC_OUTPUT_LEN,)
            or out.dtype != np.float64
            or not out.flags.writeable
        ):
            raise TypeError(
                f"out must be a writable numpy.ndarray of shape ({self.NUMERIC_OUTPUT_LEN},) "
                "and dtype float64"
            )

        if threading.get_ident() != self._owner_thread_id:
            out.fill(np.nan)
            out[self.OUTPUT_TRADE_AUTH_IDX] = 0.0
            return "ENGINE_THREAD_OWNERSHIP_VIOLATION"

        # 1. Vector checks
        for vec, name, nonneg in (
            (q_bids, "q_bids", True),
            (q_asks, "q_asks", True),
            (phi_bids, "phi_bids", False),
            (phi_asks, "phi_asks", False),
            (depletion_bids, "depletion_bids", True),
            (depletion_asks, "depletion_asks", True),
        ):
            err = _validate_level_vector(vec, name=name, nonnegative=nonneg)
            if err is not None:
                out.fill(np.nan)
                out[self.OUTPUT_TRADE_AUTH_IDX] = 0.0
                return err

        # 2. Scalar checks
        scalars = (
            causal_scale, floor_multiplier, d_req, tick_size, trade_volume,
            net_passive_flux, spread, quantity_scale, alpha, dt_latency,
            dt_interval, delta_t, q_norm, d_norm
        )
        if any(isinstance(v, bool) for v in scalars):
            out.fill(np.nan)
            out[self.OUTPUT_TRADE_AUTH_IDX] = 0.0
            return "BOOLEAN_INPUT_FORBIDDEN"
        for v in scalars:
            if not isinstance(v, Real) or not math.isfinite(float(v)):
                out.fill(np.nan)
                out[self.OUTPUT_TRADE_AUTH_IDX] = 0.0
                return "NON_FINITE_SCALAR"

        cs_f = float(causal_scale)
        fm_f = float(floor_multiplier)
        d_req_f = float(d_req)
        tau_f = float(tick_size)
        tv_f = float(trade_volume)
        npf_f = float(net_passive_flux)
        sp_f = float(spread)
        qs_f = float(quantity_scale)
        alpha_f = float(alpha)
        dt_lat_f = float(dt_latency)
        dt_int_f = float(dt_interval)
        dt_f = float(delta_t)
        qn_f = float(q_norm)
        dn_f = float(d_norm)

        if cs_f <= 0.0 or d_req_f <= 0.0 or tau_f <= 0.0 or fm_f <= 0.0 or qs_f <= 0.0 or alpha_f <= 0.0:
            out.fill(np.nan)
            out[self.OUTPUT_TRADE_AUTH_IDX] = 0.0
            return "INVALID_SCALAR_BOUNDS"
        if dt_f <= 0.0 or qn_f <= 0.0 or dn_f <= 0.0:
            out.fill(np.nan)
            out[self.OUTPUT_TRADE_AUTH_IDX] = 0.0
            return "INVALID_SCALAR_BOUNDS"
        if dt_lat_f <= 0.0 or dt_int_f <= 0.0:
            out.fill(np.nan)
            out[self.OUTPUT_TRADE_AUTH_IDX] = 0.0
            return "INVALID_SCALAR_BOUNDS"
        if tv_f < 0.0:
            out.fill(np.nan)
            out[self.OUTPUT_TRADE_AUTH_IDX] = 0.0
            return "NEGATIVE_QUANTITY"
        if sp_f < tau_f:
            out.fill(np.nan)
            out[self.OUTPUT_TRADE_AUTH_IDX] = 0.0
            return "INVALID_SPREAD_ALIGNMENT"
        spread_ticks = sp_f / tau_f
        if (
            not math.isfinite(spread_ticks)
            or not math.isclose(spread_ticks, round(spread_ticks), rel_tol=1e-12, abs_tol=1e-9)
        ):
            out.fill(np.nan)
            out[self.OUTPUT_TRADE_AUTH_IDX] = 0.0
            return "SPREAD_NOT_TICK_ALIGNED"
        if not isinstance(flux_units, str) or flux_units not in (
            "shares_per_second", "shares_per_snapshot", "contracts_per_second", "contracts_per_snapshot"
        ):
            out.fill(np.nan)
            out[self.OUTPUT_TRADE_AUTH_IDX] = 0.0
            return "INVALID_FLUX_UNITS"

        optional_error = _validate_manifold_optional_inputs(
            touch_queue=touch_queue,
            trade_depletion=trade_depletion,
            q_floor=q_floor,
            q_prev=q_prev,
            volume_aligned=volume_aligned,
            volume_alignment_provenance=volume_alignment_provenance,
        )
        if optional_error is not None:
            out.fill(np.nan)
            out[self.OUTPUT_TRADE_AUTH_IDX] = 0.0
            return optional_error

        # 3. Optimized Fused Calculation Loop
        q_floor_calc = fm_f * cs_f
        flux_scale = 1.0 / dt_f if flux_units in ("shares_per_snapshot", "contracts_per_snapshot") else 1.0
        if not math.isfinite(q_floor_calc) or not math.isfinite(flux_scale) or q_floor_calc <= 0.0:
            out.fill(np.nan)
            out[self.OUTPUT_TRADE_AUTH_IDX] = 0.0
            return "NON_FINITE_OUTPUT"

        chi = 0.0
        kappa_num = 0.0
        sum_q = 0.0
        sum_d = 0.0

        for k in range(LEVEL_COUNT):
            # Copy validated caller-owned values into instance-local buffers.
            # The buffers are used for the remainder of this evaluation so a
            # later call on another engine instance cannot overwrite this state.
            self._q_bids[k] = float(q_bids[k])
            self._q_asks[k] = float(q_asks[k])
            self._phi_bids[k] = float(phi_bids[k])
            self._phi_asks[k] = float(phi_asks[k])
            self._dep_bids[k] = float(depletion_bids[k])
            self._dep_asks[k] = float(depletion_asks[k])

            qb = self._q_bids[k]
            qa = self._q_asks[k]
            pb = self._phi_bids[k]
            pa = self._phi_asks[k]
            db = self._dep_bids[k]
            da = self._dep_asks[k]

            sum_q += qb + qa
            sum_d += db + da

            # Scale-aware imbalance
            denom_imb = qb + qa + q_floor_calc
            if not math.isfinite(denom_imb) or denom_imb <= 0.0:
                out.fill(np.nan)
                out[self.OUTPUT_TRADE_AUTH_IDX] = 0.0
                return "NON_FINITE_OUTPUT"
            ik = (qb - qa) / denom_imb
            if not math.isfinite(ik):
                out.fill(np.nan)
                out[self.OUTPUT_TRADE_AUTH_IDX] = 0.0
                return "NON_FINITE_OUTPUT"
            self._imbalances[k] = ik
            wk = max(0.0, 1.0 - ((k + 1) * tau_f) / d_req_f)
            chi += wk * ik

            # Cubic flux contraction
            q_diff = qb - qa
            phi_diff = (pb - pa) * flux_scale
            term = q_diff * (phi_diff * phi_diff) * (wk + 1.0)
            if not math.isfinite(term):
                out.fill(np.nan)
                out[self.OUTPUT_TRADE_AUTH_IDX] = 0.0
                return "NON_FINITE_OUTPUT"
            kappa_num += term
            if not math.isfinite(kappa_num):
                out.fill(np.nan)
                out[self.OUTPUT_TRADE_AUTH_IDX] = 0.0
                return "NON_FINITE_OUTPUT"

        if not math.isfinite(chi) or not math.isfinite(sum_q) or not math.isfinite(sum_d):
            out.fill(np.nan)
            out[self.OUTPUT_TRADE_AUTH_IDX] = 0.0
            return "NON_FINITE_OUTPUT"

        # Kappa final
        kappa_left = float(sum_q) + qn_f
        kappa_right = float(sum_d) + dn_f
        if not math.isfinite(kappa_left) or not math.isfinite(kappa_right):
            out.fill(np.nan)
            out[self.OUTPUT_TRADE_AUTH_IDX] = 0.0
            return "NON_FINITE_OUTPUT"
        kappa_den = kappa_left * kappa_right
        if not math.isfinite(kappa_den):
            out.fill(np.nan)
            out[self.OUTPUT_TRADE_AUTH_IDX] = 0.0
            return "NON_FINITE_OUTPUT"
        kappa = kappa_num / kappa_den if kappa_den > 0.0 else 0.0
        if not math.isfinite(kappa):
            out.fill(np.nan)
            out[self.OUTPUT_TRADE_AUTH_IDX] = 0.0
            return "NON_FINITE_OUTPUT"

        # Descriptive Trap Ratio (Xi)
        d_scaled = tv_f / qs_f
        xi_flux_snapshot = npf_f * dt_int_f if flux_units in ("shares_per_second", "contracts_per_second") else npf_f
        if not math.isfinite(xi_flux_snapshot):
            out.fill(np.nan)
            out[self.OUTPUT_TRADE_AUTH_IDX] = 0.0
            return "NON_FINITE_OUTPUT"
        phi_scaled = xi_flux_snapshot / qs_f
        xi_num = alpha_f * d_scaled + phi_scaled
        xi_den = alpha_f * d_scaled + abs(phi_scaled) + spread_ticks
        if not all(math.isfinite(value) for value in (d_scaled, phi_scaled, xi_num, xi_den)):
            out.fill(np.nan)
            out[self.OUTPUT_TRADE_AUTH_IDX] = 0.0
            return "NON_FINITE_OUTPUT"
        xi = round(xi_num / xi_den, 6) if xi_den > 0.0 else 0.0

        # Toy Poisson Baseline Diagnostic
        eff_touch_q = float(touch_queue) if touch_queue is not None else self._q_bids[0]
        eff_trade_dep = float(trade_depletion) if trade_depletion is not None else self._dep_bids[0]
        eff_q_fl = float(q_floor) if q_floor is not None else q_floor_calc

        poisson_net_flux = (
            self._phi_bids[0] * dt_int_f
            if flux_units in ("shares_per_second", "contracts_per_second")
            else self._phi_bids[0]
        )
        hazard_num = eff_trade_dep + max(0.0, -poisson_net_flux)
        hazard_den = eff_touch_q + eff_q_fl
        if not all(math.isfinite(value) for value in (eff_touch_q, eff_trade_dep, eff_q_fl, hazard_num, hazard_den)):
            out.fill(np.nan)
            out[self.OUTPUT_TRADE_AUTH_IDX] = 0.0
            return "NON_FINITE_OUTPUT"
        hazard = hazard_num / hazard_den if hazard_den > 0.0 else 0.0
        exponent = -hazard * (dt_lat_f / dt_int_f)
        if not math.isfinite(hazard) or not math.isfinite(exponent):
            out.fill(np.nan)
            out[self.OUTPUT_TRADE_AUTH_IDX] = 0.0
            return "NON_FINITE_OUTPUT"
        p_surv = round(math.exp(exponent), 6)

        # Queue Bounds
        d_upper = math.nan
        c_lower = math.nan
        r_lower = math.nan
        if q_prev is not None:
            d_upper = tv_f
            delta_q = self._q_bids[0] - float(q_prev)
            c_lower = max(0.0, -delta_q - tv_f)
            r_lower = max(0.0, delta_q)

        # Write directly into caller-owned out array
        out[self.OUTPUT_CHI_IDX] = chi
        out[self.OUTPUT_XI_IDX] = xi
        out[self.OUTPUT_KAPPA_IDX] = kappa
        out[self.OUTPUT_P_SURV_IDX] = p_surv
        out[self.OUTPUT_D_UPPER_IDX] = d_upper
        out[self.OUTPUT_C_LOWER_IDX] = c_lower
        out[self.OUTPUT_R_LOWER_IDX] = r_lower
        out[self.OUTPUT_TRADE_AUTH_IDX] = 0.0  # Always strictly 0.0

        return "VALID"
