"""
src/math/queue_invariant_gate.py
Unified Microstructure Invariant & Ultra-Fast Execution Gate.

Implements the formal quantitative foundation from docs/MICROSTRUCTURE_INVARIANT_SPEC.md:
1. Padé [1/1] supermartingale conjugate root solver (Theorem 1).
2. Clustered finite-window Hawkes moment ODE solver (affine folded coefficients).
3. Bilateral two-barrier touch ruin bound with clamped excess intensity.
4. Fail-closed execution gate with an exact exponential boundary evaluation.
5. Exact closed-form critical queue rank boundary (q_pos_crit).
6. Palm-conditioned SL gate: post-fill break probability master formula (Argon).

Strict Anti-Regression:
- Guard 1: (d > 0) strictly enforced (fixes negative queue clearance false-execute bug).
- Guard 2: (A >= E_T) strictly enforced (validates physical probability domain).
- Fail-Closed: any non-finite / NaN input returns 0 (ABSTAIN).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext
from numbers import Real
from typing import Final, Tuple, Optional


@dataclass(frozen=True)
class HawkesMoments:
    """Finite-window Hawkes removal moments over latency horizon T_blind."""
    mu_X: float          # Expected contract removals: s_bar * E[N(T)]
    sigma_X2: float      # Removal variance: s_bar^2 * (E[N(T)] + Var[N(T)])
    E_N: float           # Expected arrival events
    Var_N: float         # Arrival event variance
    M0: float            # Affine baseline mean coefficient
    M1: float            # Affine slope mean coefficient
    C0: float            # Affine baseline variance coefficient
    C1: float            # Affine slope variance coefficient


@dataclass(frozen=True)
class GateDecision:
    """Full quantitative audit record of the execution gate decision."""
    execute: bool        # True = EXECUTE (1), False = ABSTAIN (0)
    omega_star: float    # Dimensionless Master Invariant
    F_bar: float         # One-sided Cantelli fill lower bound
    psi_bi: float        # Bilateral touch ruin upper bound
    d: float             # Queue clearance surplus: mu_X - q_pos
    q_pos_crit: float    # Maximum permissible queue rank for positive edge
    A: float             # Ruin discount factor
    E_T: float           # Upper barrier discount factor
    lhs: float           # Left-hand side: (k + J_bar) * (A - E_T) * (sigma_X2 + d^2)
    rhs: float           # Right-hand side: (k - kappa) * d^2 * G
    reason: str          # Descriptive reason for gate decision


def _finite_real(value: object) -> Optional[float]:
    """Return a finite float for a real scalar, otherwise ``None``.

    The queue gate is an execution safety boundary.  Letting ``math.isfinite``
    raise on a string/``None`` input, or treating ``bool`` as a quantity, is a
    fail-open API defect rather than a useful type error.
    """
    if isinstance(value, bool) or not isinstance(value, Real):
        return None
    try:
        converted = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        _ = exc
        return None
    return converted if math.isfinite(converted) else None


def _abstain(reason: str, *, d: float = 0.0) -> GateDecision:
    """Construct the stable fail-closed decision shape used by all guards."""
    return GateDecision(
        False,
        0.0,
        0.0,
        1.0,
        d,
        0.0,
        1.0,
        0.0,
        0.0,
        0.0,
        reason,
    )


def solve_pade_conjugate_root(n: float, rho: float) -> Tuple[float, float, float]:
    """
    Computes the Padé [1/1] supermartingale conjugate roots (h_circ, vartheta_circ)
    and the exact cluster saturation threshold rho_sat.

    Generator condition:
      n*h^2 - B_n*h + 2*(rho - 1) = 0,  where B_n = 2 - n + (n*rho)/(1 - n)

    Returns:
      (h_circ, vartheta_circ, rho_sat)
    """
    n_value = _finite_real(n)
    rho_value = _finite_real(rho)
    if n_value is None or rho_value is None:
        return 0.0, 0.0, 1.0

    n = n_value
    rho = rho_value

    if rho <= 1.0 or n < 0.0 or n >= 1.0:
        return 0.0, 0.0, 1.0

    if n == 0.0:
        h_circ = rho - 1.0
        vartheta_circ = max(0.0, 1.0 - 1.0 / (1.0 + h_circ))
        return h_circ, vartheta_circ, float("inf")

    try:
        # Exact saturation threshold: rho_sat = 1 + 1/n
        rho_sat = 1.0 + 1.0 / n
        h_sat = (1.0 - n) / n

        B_n = (2.0 - n) + (n * rho) / (1.0 - n)
        disc = B_n * B_n - 8.0 * n * (rho - 1.0)

        if not math.isfinite(B_n) or not math.isfinite(disc):
            return 0.0, 0.0, 1.0
        if disc <= 0.0:
            h_circ = h_sat
        else:
            # Citardauq quadratic formula for numerical stability:
            # 4*(rho - 1) / (B_n + sqrt(disc)).
            denominator = B_n + math.sqrt(disc)
            if denominator <= 0.0 or not math.isfinite(denominator):
                return 0.0, 0.0, 1.0
            h_cand = 4.0 * (rho - 1.0) / denominator
            h_circ = min(h_cand, h_sat)

        # Lundberg spatial exponent
        # vartheta_circ = 1 - e^{n * h_circ} / (1 + h_circ)
        exp_nh = math.exp(n * h_circ)
        vartheta_circ = max(0.0, 1.0 - exp_nh / (1.0 + h_circ))
    except (OverflowError, ZeroDivisionError, ValueError):
        return 0.0, 0.0, 1.0

    if not all(math.isfinite(value) for value in (h_circ, vartheta_circ, rho_sat)):
        return 0.0, 0.0, 1.0
    return h_circ, vartheta_circ, rho_sat


def compute_finite_window_hawkes_moments(
    mu: float,
    beta: float,
    n: float,
    lambda_0: float,
    T_blind: float,
    s_bar: float = 1.0,
) -> HawkesMoments:
    """
    Evaluates exact finite-window expected arrivals and clustered variance
    for a self-exciting Hawkes process with exponential kernel and marks.

    ODEs integrated analytically over [0, T_blind]:
      gamma_H = beta * (1 - n)
      E1 = e^{-gamma_H * T_blind},  E2 = e^{-2 * gamma_H * T_blind}
      E[N] = M0 + M1 * lambda_0
      Var[N] = C0 + C1 * lambda_0
      mu_X = s_bar * E[N]
      sigma_X2 = s_bar^2 * (E[N] + Var[N])  (via Eve's Law)
    """
    values = tuple(_finite_real(v) for v in (mu, beta, n, lambda_0, T_blind, s_bar))
    if any(value is None for value in values):
        return HawkesMoments(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

    mu, beta, n, lambda_0, T_blind, s_bar = values  # type: ignore[assignment]

    if (
        mu <= 0.0
        or beta <= 0.0
        or n < 0.0
        or n >= 1.0
        or lambda_0 < 0.0
        or T_blind <= 0.0
        or s_bar <= 0.0
    ):
        return HawkesMoments(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

    try:
        one_minus_n = 1.0 - n
        # Near criticality, C0 = lam_inf * (K_tot - C1) subtracts two
        # large, nearly equal terms.  Use a high-precision branch there rather
        # than clamping the resulting negative variance to zero.  The branch is
        # rare in ordinary operation and keeps the normal path allocation-free.
        if one_minus_n < 1e-4:
            with localcontext() as decimal_context:
                decimal_context.prec = 60
                d = Decimal(str(n))
                one = Decimal(1)
                mu_d = Decimal(str(mu))
                beta_d = Decimal(str(beta))
                lambda_d = Decimal(str(lambda_0))
                horizon_d = Decimal(str(T_blind))
                size_d = Decimal(str(s_bar))
                delta_d = one - d
                gamma_d = beta_d * delta_d
                inv_denom_d = one / (delta_d * delta_d)
                lambda_inf_d = mu_d / delta_d
                e1_d = (-gamma_d * horizon_d).exp()
                e2_d = (-2 * gamma_d * horizon_d).exp()

                m1_d = (one - e1_d) / gamma_d
                m0_d = lambda_inf_d * (horizon_d - m1_d)
                e_n_d = m0_d + m1_d * lambda_d
                c1_d = inv_denom_d * (
                    (one - e1_d) / gamma_d
                    - 2 * d * horizon_d * e1_d
                    + d * d * (e1_d - e2_d) / gamma_d
                )
                k_tot_d = inv_denom_d * (
                    horizon_d
                    - 2 * d * (one - e1_d) / gamma_d
                    + d * d * (one - e2_d) / (2 * gamma_d)
                )
                c0_d = lambda_inf_d * (k_tot_d - c1_d)
                var_n_d = c0_d + c1_d * lambda_d
                values_d = (e_n_d, var_n_d, m0_d, m1_d, c0_d, c1_d)
                if any(value < 0 for value in (e_n_d, var_n_d, c0_d, c1_d)):
                    return HawkesMoments(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
                e_n, var_n, m0, m1, c0, c1 = (float(value) for value in values_d)
                mu_X = float(size_d * e_n_d)
                sigma_X2 = float(size_d * size_d * (e_n_d + var_n_d))
                if not all(math.isfinite(value) for value in (mu_X, sigma_X2, e_n, var_n, m0, m1, c0, c1)):
                    return HawkesMoments(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
                return HawkesMoments(
                    mu_X=mu_X,
                    sigma_X2=sigma_X2,
                    E_N=e_n,
                    Var_N=var_n,
                    M0=m0,
                    M1=m1,
                    C0=c0,
                    C1=c1,
                )

        gamma_H = max(1e-9, beta * one_minus_n)
        inv_denom = 1.0 / (one_minus_n * one_minus_n)
        lam_inf = mu / one_minus_n

        x = gamma_H * T_blind
        E1 = math.exp(-x)
        E2 = math.exp(-2.0 * x)
        one_minus_E1 = -math.expm1(-x)
        one_minus_E2 = -math.expm1(-2.0 * x)
        E1_minus_E2 = E1 * one_minus_E1

        # Affine mean coefficients
        M1 = one_minus_E1 / gamma_H
        M0 = lam_inf * (T_blind - M1)
        E_N = M0 + M1 * lambda_0

        # Affine variance coefficients.  expm1 avoids cancellation when the
        # finite window is short relative to the Hawkes decay time.
        C1 = inv_denom * (
            one_minus_E1 / gamma_H
            - 2.0 * n * T_blind * E1
            + (n * n) * E1_minus_E2 / gamma_H
        )
        K_tot = inv_denom * (
            T_blind
            - 2.0 * n * one_minus_E1 / gamma_H
            + (n * n) * one_minus_E2 / (2.0 * gamma_H)
        )
        C0 = lam_inf * (K_tot - C1)
        Var_N = C0 + C1 * lambda_0

        if min(E_N, Var_N, C0, C1) < 0.0:
            return HawkesMoments(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

        mu_X = s_bar * E_N
        sigma_X2 = (s_bar * s_bar) * (E_N + Var_N)
    except (InvalidOperation, OverflowError, ZeroDivisionError, ValueError):
        return HawkesMoments(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

    if not all(math.isfinite(value) for value in (mu_X, sigma_X2, E_N, Var_N, M0, M1, C0, C1)):
        return HawkesMoments(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

    return HawkesMoments(
        mu_X=mu_X,
        sigma_X2=sigma_X2,
        E_N=E_N,
        Var_N=Var_N,
        M0=M0,
        M1=M1,
        C0=C0,
        C1=C1,
    )


def evaluate_bilateral_ruin_bound(
    Q0_shares: float = 0.0,
    N_target_lots: float = 0.0,
    s_bar: float = 0.0,
    lambda_0: float = 0.0,
    mu: float = 0.0,
    beta: float = 0.0,
    n: float = 0.0,
    rho: float = 0.0,
    *,
    Q0_contracts: Optional[float] = None,
) -> Tuple[float, float, float, float]:
    """
    Computes the bilateral two-barrier touch ruin bound:
      psi_bi = (A - E_T) / G
    where:
      N0 = Q0 / s_bar
      eps0+ = max((lambda_0 - mu) / beta, 0.0)
      A = exp(h_circ * eps0+ - vartheta_circ * N0)
      E_T = exp(-vartheta_circ * N_target)
      G = (1 + h_circ) - E_T

    Returns:
      (psi_bi, A, E_T, G)
    """
    if Q0_contracts is not None:
        Q0_shares = Q0_contracts
    values = tuple(
        _finite_real(v)
        for v in (Q0_shares, N_target_lots, s_bar, lambda_0, mu, beta, n, rho)
    )
    if any(value is None for value in values):
        return 1.0, math.nan, math.nan, math.nan

    Q0_shares, N_target_lots, s_bar, lambda_0, mu, beta, n, rho = values  # type: ignore[assignment]

    if (
        Q0_shares <= 0.0
        or s_bar <= 0.0
        or N_target_lots <= 0.0
        or lambda_0 < 0.0
        or mu <= 0.0
        or beta <= 0.0
        or n < 0.0
        or n >= 1.0
        or rho <= 1.0
    ):
        return 1.0, math.nan, math.nan, math.nan

    h_circ, varthet_circ, _ = solve_pade_conjugate_root(n, rho)
    if varthet_circ <= 0.0:
        return 1.0, math.nan, math.nan, math.nan

    try:
        N0 = Q0_shares / s_bar
        excess = max(0.0, lambda_0 - mu)
        # Keep this operation in the same order as the C kernels.  This is
        # important at the strict comparator boundary.
        exponent = (h_circ / beta) * excess - (varthet_circ / s_bar) * Q0_shares
        A = math.exp(exponent)
        E_T = math.exp(-varthet_circ * N_target_lots)
        G = (1.0 + h_circ) - E_T
    except (OverflowError, ZeroDivisionError, ValueError):
        return 1.0, math.nan, math.nan, math.nan

    if not all(math.isfinite(value) for value in (A, E_T, G)):
        return 1.0, math.nan, math.nan, math.nan

    if G <= 0.0:
        return 1.0, A, E_T, max(1e-9, G)

    psi_bi = max(0.0, min(1.0, (A - E_T) / G))
    return psi_bi, A, E_T, G


def compute_critical_queue_rank(
    moments: HawkesMoments,
    s_bar: float,
    psi_bi: float,
    k_ticks: float,
    kappa_ticks: float,
    J_bar_ticks: float,
) -> float:
    """
    Computes the exact explicit phase-transition boundary for maximum queue rank:
      q_pos_crit = mu_X - sqrt( sigma_X2 * Psi* / (1 - Psi*) )
    where:
      Psi* = ((k + J_bar) / (k - kappa)) * psi_bi
    """
    scalars = tuple(_finite_real(v) for v in (s_bar, psi_bi, k_ticks, kappa_ticks, J_bar_ticks))
    if any(value is None for value in scalars):
        return 0.0
    s_bar, psi_bi, k_ticks, kappa_ticks, J_bar_ticks = scalars  # type: ignore[assignment]
    if (
        s_bar <= 0.0
        or psi_bi < 0.0
        or psi_bi > 1.0
        or k_ticks <= kappa_ticks
        or kappa_ticks < 0.0
        or J_bar_ticks < 0.0
        or not all(math.isfinite(value) for value in (moments.mu_X, moments.sigma_X2))
        or moments.mu_X < 0.0
        or moments.sigma_X2 <= 0.0
    ):
        return 0.0

    if psi_bi <= 0.0:
        return max(0.0, moments.mu_X)

    H_loss_ratio = (k_ticks + J_bar_ticks) / (k_ticks - kappa_ticks)
    psi_star = H_loss_ratio * psi_bi

    if psi_star >= 1.0:
        # Even queue rank 0 cannot produce positive edge
        return 0.0

    try:
        slack = math.sqrt((moments.sigma_X2 * psi_star) / (1.0 - psi_star))
        q_pos_crit = moments.mu_X - slack
    except (OverflowError, ValueError, ZeroDivisionError) as exc:
        _ = exc
        return 0.0
    if not math.isfinite(q_pos_crit):
        return 0.0
    return max(0.0, q_pos_crit)


def evaluate_queue_invariant_gate(
    lambda_0: float,
    Q0_shares: float = 0.0,
    q_pos_shares: float = 0.0,
    N_target_lots: float = 0.0,
    s_bar: float = 0.0,
    mu: float = 0.0,
    beta: float = 0.0,
    alpha: float = 0.0,
    c_replenish: float = 0.0,
    T_blind: float = 0.0,
    k_ticks: float = 0.0,
    kappa_ticks: float = 0.0,
    J_bar_ticks: float = 0.0,
    *,
    Q0_contracts: Optional[float] = None,
    q_pos_contracts: Optional[float] = None,
) -> GateDecision:
    """
    Evaluates the complete fail-closed Queue Invariant execution gate.  The
    comparator is cross-multiplied, while the boundary exponent is evaluated
    exactly so the C and Python paths share one numerical contract.

    Fail-Closed Conjunction:
      (d > 0.0) AND (A >= E_T) AND (lhs < rhs)
    where:
      lhs = (k + J_bar) * (A - E_T) * (sigma_X2 + d^2)
      rhs = (k - kappa) * d^2 * G
    """
    if Q0_contracts is not None:
        Q0_shares = Q0_contracts
    if q_pos_contracts is not None:
        q_pos_shares = q_pos_contracts

    # 0. IEEE-754 Finite / Sanity Preflight.  Keep all physical quantities in
    # their domains before deriving ratios; otherwise a negative/NaN input can
    # turn an invalid state into an apparently profitable comparison.
    raw_inputs = (
        lambda_0, Q0_shares, q_pos_shares, N_target_lots, s_bar, mu, beta,
        alpha, c_replenish, T_blind, k_ticks, kappa_ticks, J_bar_ticks,
    )
    converted = tuple(_finite_real(value) for value in raw_inputs)
    if any(value is None for value in converted):
        return _abstain("FAIL_CLOSED_NON_FINITE_INPUT")

    (
        lambda_0, Q0_shares, q_pos_shares, N_target_lots, s_bar, mu, beta,
        alpha, c_replenish, T_blind, k_ticks, kappa_ticks, J_bar_ticks,
    ) = converted  # type: ignore[assignment]

    if (
        lambda_0 < 0.0
        or Q0_shares <= 0.0
        or q_pos_shares < 0.0
        or N_target_lots <= 0.0
        or s_bar <= 0.0
        or mu <= 0.0
        or beta <= 0.0
        or alpha < 0.0
        or c_replenish < 0.0
        or T_blind <= 0.0
        or k_ticks <= 0.0
        or kappa_ticks < 0.0
        or J_bar_ticks < 0.0
    ):
        return _abstain("FAIL_CLOSED_INVALID_INPUT_BOUNDS")

    # Statutory friction check: reward must exceed friction
    if k_ticks <= kappa_ticks:
        return _abstain("REJECT_FRICTION_EXCEEDS_REWARD")

    # Branching ratio and replenishment ratio
    n = alpha / beta
    if not math.isfinite(n):
        return _abstain("FAIL_CLOSED_NON_FINITE_DERIVED_INPUT")
    if n >= 1.0:
        return _abstain("REJECT_SUPERCRITICAL_BRANCHING")

    # Depletion rate: Phi_deplete = mu * s_bar / (1 - n)
    try:
        phi_deplete = (mu * s_bar) / (1.0 - n)
        rho = c_replenish / phi_deplete if phi_deplete > 0.0 else 0.0
    except (OverflowError, ZeroDivisionError):
        return _abstain("FAIL_CLOSED_NON_FINITE_DERIVED_INPUT")
    if not math.isfinite(phi_deplete) or not math.isfinite(rho):
        return _abstain("FAIL_CLOSED_NON_FINITE_DERIVED_INPUT")

    # Zero-drift thermodynamic bifurcation check: rho <= 1.0 cannot survive
    if rho <= 1.0:
        return _abstain("ABSTAIN_THERMODYNAMIC_ZERO_DRIFT")

    # 1. Hawkes moments ODE integration
    moments = compute_finite_window_hawkes_moments(mu, beta, n, lambda_0, T_blind, s_bar)
    mu_X = moments.mu_X
    sigma_X2 = moments.sigma_X2
    if (
        not math.isfinite(mu_X)
        or not math.isfinite(sigma_X2)
        or mu_X < 0.0
        or sigma_X2 <= 0.0
    ):
        return _abstain("FAIL_CLOSED_NON_FINITE_MOMENTS")

    # 2. Guard 1: Queue clearance surplus d = mu_X - q_pos must be strictly positive
    d = mu_X - q_pos_shares
    if d <= 0.0:
        return _abstain("ABSTAIN_NEGATIVE_QUEUE_CLEARANCE", d=d)

    d2 = d * d

    # 3. Bilateral touch ruin bound
    psi_bi, A, E_T, G = evaluate_bilateral_ruin_bound(
        Q0_shares=Q0_shares,
        N_target_lots=N_target_lots,
        s_bar=s_bar,
        lambda_0=lambda_0,
        mu=mu,
        beta=beta,
        n=n,
        rho=rho,
    )
    if not all(math.isfinite(value) for value in (psi_bi, A, E_T, G)) or G <= 0.0:
        return _abstain("FAIL_CLOSED_INVALID_RUIN_BOUND", d=d)

    # 4. Guard 2: Boundary validation A >= E_T
    if A < E_T:
        return GateDecision(False, 0.0, 0.0, 1.0, d, 0.0, A, E_T, 0.0, 0.0, "ABSTAIN_INITIAL_TOUCH_RUIN_STATE")

    # 5. Cross-multiplied comparison (division-free, log-free)
    t2 = A - E_T
    lhs = (k_ticks + J_bar_ticks) * t2 * (sigma_X2 + d2)
    rhs = (k_ticks - kappa_ticks) * d2 * G

    if not all(math.isfinite(value) for value in (A, E_T, G, psi_bi, d2, lhs, rhs)):
        return _abstain("FAIL_CLOSED_NON_FINITE_DERIVED_OUTPUT", d=d)

    execute = bool(lhs < rhs)

    # 6. Informational metrics
    F_bar = d2 / (sigma_X2 + d2)
    try:
        H_friction = math.log((k_ticks + J_bar_ticks) / (k_ticks - kappa_ticks))
    except (ValueError, ZeroDivisionError, OverflowError):
        return _abstain("FAIL_CLOSED_INVALID_FRICTION_HURDLE", d=d)
    if not math.isfinite(H_friction) or H_friction <= 0.0:
        return _abstain("FAIL_CLOSED_INVALID_FRICTION_HURDLE", d=d)
    if F_bar <= 0.0:
        omega_star = 0.0
    elif psi_bi <= 0.0:
        omega_star = 999.0
    else:
        omega_star = math.log(F_bar / psi_bi) / H_friction
    q_pos_crit = compute_critical_queue_rank(moments, s_bar, psi_bi, k_ticks, kappa_ticks, J_bar_ticks)
    if not all(math.isfinite(value) for value in (F_bar, omega_star, q_pos_crit)):
        return _abstain("FAIL_CLOSED_NON_FINITE_DERIVED_OUTPUT", d=d)

    reason = "EXECUTE_CERTIFIED_EDGE" if execute else "ABSTAIN_HURDLE_UNMET"

    return GateDecision(
        execute=execute,
        omega_star=omega_star,
        F_bar=F_bar,
        psi_bi=psi_bi,
        d=d,
        q_pos_crit=q_pos_crit,
        A=A,
        E_T=E_T,
        lhs=lhs,
        rhs=rhs,
        reason=reason,
    )


@dataclass(frozen=True)
class SLGateDecision:
    """Quantitative audit record for the Palm-conditioned SL (break probability) gate.

    Implements Argon's master formula:
        P_break ≤ P* = exp(-Σ) / F
    where:
        Σ  = ϑ°·N₀ + ln(1+h°) − h°·ε₀       (ruin exponent)
        F  = 1 − exp(−(√Λ − √m)²)             (Skellam–Chernoff fill bound)
        𝔎  = (Σ + ln F) / κ                    (dimensionless invariant)
        κ  = ln(1 + J̄/k)                       (hurdle exponent)

    Execute iff  𝔎 > 1.
    """
    execute: bool           # True = EXECUTE (K > 1), False = ABSTAIN
    K_invariant: float      # Dimensionless invariant 𝔎
    p_break_upper: float    # Upper bound on P(break | fill)
    Sigma: float            # Ruin exponent Σ = ϑ°N₀ + ln(1+h°) − h°ε₀
    F_fill: float           # Fill probability lower bound F
    kappa: float            # Hurdle exponent κ = ln(1 + J̄/k)
    h_circ: float           # Padé tilt root h°
    vartheta_circ: float    # Lundberg spatial exponent ϑ°
    expected_edge: float    # Guaranteed edge: k − (k+J̄)·P*
    reason: str             # Descriptive reason for gate decision


def _sl_abstain(reason: str) -> SLGateDecision:
    """Construct the stable fail-closed SL gate decision."""
    return SLGateDecision(
        execute=False,
        K_invariant=0.0,
        p_break_upper=1.0,
        Sigma=0.0,
        F_fill=0.0,
        kappa=0.0,
        h_circ=0.0,
        vartheta_circ=0.0,
        expected_edge=0.0,
        reason=reason,
    )


def evaluate_sl_gate(
    Q0_shares: float = 0.0,
    q_pos_shares: float = 0.0,
    s_bar: float = 0.0,
    lambda_0: float = 0.0,
    mu: float = 0.0,
    beta: float = 0.0,
    alpha: float = 0.0,
    c_replenish: float = 0.0,
    T_blind: float = 0.0,
    k_ticks: float = 0.0,
    J_bar_ticks: float = 0.0,
    *,
    Q0_contracts: Optional[float] = None,
    q_pos_contracts: Optional[float] = None,
) -> SLGateDecision:
    """Evaluate the Palm-conditioned post-fill break probability gate.

    Argon master formula (Hawkes Cramér–Lundberg with Palm conditioning):

        p_break ≤ P* = exp[−ϑ°N₀ − ln(1+h°) + h°ε₀] / F

    where F ≥ 1 − exp(−(√Λ − √m)²) is the Skellam–Chernoff fill lower bound.

    The dimensionless invariant is:
        𝔎 = [ϑ°N₀ + ln(1+h°) − h°ε₀ + ln F] / ln(1 + J̄/k)

    Execute iff 𝔎 > 1.  Cost: O(1) — one sqrt, a few exp/ln, ~25 multiply-adds.

    Parameters
    ----------
    Q0_shares / Q0_contracts : float
        Total queue depth at the touch (contracts).
    q_pos_shares / q_pos_contracts : float
        Queue position of the resting order (contracts from front).
    s_bar : float
        Mean lot size (contracts).
    lambda_0 : float
        Current (worst-case) Hawkes intensity.
    mu : float
        Baseline Hawkes intensity.
    beta : float
        Exponential decay rate.
    alpha : float
        Self-excitation jump size.
    c_replenish : float
        Replenishment rate (contracts/sec).
    T_blind : float
        Blind forecast horizon (seconds).
    k_ticks : float
        Gain target (ticks).
    J_bar_ticks : float
        Expected break loss (ticks).

    Returns
    -------
    SLGateDecision
        Full audit record including execute flag, 𝔎, P*, and edge.
    """
    if Q0_contracts is not None:
        Q0_shares = Q0_contracts
    if q_pos_contracts is not None:
        q_pos_shares = q_pos_contracts

    # ── 0. IEEE-754 finite preflight ──
    raw = (Q0_shares, q_pos_shares, s_bar, lambda_0, mu, beta,
           alpha, c_replenish, T_blind, k_ticks, J_bar_ticks)
    converted = tuple(_finite_real(v) for v in raw)
    if any(v is None for v in converted):
        return _sl_abstain("FAIL_CLOSED_NON_FINITE_INPUT")

    (Q0_shares, q_pos_shares, s_bar, lambda_0, mu, beta,
     alpha, c_replenish, T_blind, k_ticks, J_bar_ticks) = converted  # type: ignore[assignment]

    if (
        Q0_shares <= 0.0
        or q_pos_shares < 0.0
        or s_bar <= 0.0
        or lambda_0 < 0.0
        or mu <= 0.0
        or beta <= 0.0
        or alpha < 0.0
        or c_replenish < 0.0
        or T_blind <= 0.0
        or k_ticks <= 0.0
        or J_bar_ticks <= 0.0
    ):
        return _sl_abstain("FAIL_CLOSED_INVALID_INPUT_BOUNDS")

    # ── 1. Derived dimensionless parameters ──
    n = alpha / beta
    if not math.isfinite(n) or n >= 1.0:
        return _sl_abstain("REJECT_SUPERCRITICAL_BRANCHING")

    try:
        one_minus_n = 1.0 - n
        phi_deplete = (mu * s_bar) / one_minus_n
        rho = c_replenish / phi_deplete if phi_deplete > 0.0 else 0.0
    except (OverflowError, ZeroDivisionError):
        return _sl_abstain("FAIL_CLOSED_NON_FINITE_DERIVED")
    if not math.isfinite(rho):
        return _sl_abstain("FAIL_CLOSED_NON_FINITE_DERIVED")

    # ρ ≤ 1 → no admissible tilt, ψ ≡ 1, gate stays closed
    if rho <= 1.0:
        return _sl_abstain("ABSTAIN_THERMODYNAMIC_ZERO_DRIFT")

    # ── 2. Padé conjugate root (h°, ϑ°) ──
    h_circ, vartheta_circ, _ = solve_pade_conjugate_root(n, rho)
    if vartheta_circ <= 0.0 or h_circ <= 0.0:
        return _sl_abstain("ABSTAIN_NO_ADMISSIBLE_TILT")

    # ── 3. Ruin exponent Σ ──
    try:
        N0 = Q0_shares / s_bar          # depth in lots
        m = q_pos_shares / s_bar         # queue position in lots
        eps0 = max(0.0, (lambda_0 - mu) / beta)  # normalized excess intensity

        Sigma = vartheta_circ * N0 + math.log(1.0 + h_circ) - h_circ * eps0
    except (OverflowError, ValueError, ZeroDivisionError):
        return _sl_abstain("FAIL_CLOSED_RUIN_EXPONENT_OVERFLOW")
    if not math.isfinite(Sigma):
        return _sl_abstain("FAIL_CLOSED_NON_FINITE_SIGMA")

    # ── 4. Integrated immigrant hazard Λ(T; λ₀) ──
    try:
        decay_factor = math.exp(-beta * T_blind)
        Lambda = mu * T_blind + (lambda_0 - mu) * (1.0 - decay_factor) / beta
    except (OverflowError, ZeroDivisionError, ValueError):
        return _sl_abstain("FAIL_CLOSED_LAMBDA_OVERFLOW")
    if not math.isfinite(Lambda) or Lambda <= 0.0:
        return _sl_abstain("FAIL_CLOSED_INVALID_LAMBDA")

    # ── 5. Skellam–Chernoff fill probability lower bound F ──
    # F ≥ 1 − exp(−(√Λ − √m)²) when Λ > m, else F → 0 (can't fill)
    if Lambda <= m:
        return _sl_abstain("ABSTAIN_INSUFFICIENT_HAZARD_FOR_FILL")

    try:
        sqrt_diff = math.sqrt(Lambda) - math.sqrt(m)
        F_fill = -math.expm1(-(sqrt_diff * sqrt_diff))  # = 1 - exp(-x²)
    except (ValueError, OverflowError):
        return _sl_abstain("FAIL_CLOSED_FILL_BOUND_OVERFLOW")
    if not math.isfinite(F_fill) or F_fill <= 0.0:
        return _sl_abstain("ABSTAIN_ZERO_FILL_PROBABILITY")

    # ── 6. Master formula: P* = exp(−Σ) / F ──
    try:
        exp_neg_Sigma = math.exp(-Sigma)
        P_star = exp_neg_Sigma / F_fill
    except (OverflowError, ZeroDivisionError):
        return _sl_abstain("FAIL_CLOSED_PSTAR_OVERFLOW")
    if not math.isfinite(P_star):
        return _sl_abstain("FAIL_CLOSED_NON_FINITE_PSTAR")
    # P* > 1 is a valid (vacuous) bound — clamp for interpretation
    P_star = min(P_star, 1.0)

    # ── 7. Hurdle exponent κ = ln(1 + J̄/k) ──
    try:
        kappa = math.log(1.0 + J_bar_ticks / k_ticks)
    except (ValueError, ZeroDivisionError, OverflowError):
        return _sl_abstain("FAIL_CLOSED_INVALID_HURDLE")
    if not math.isfinite(kappa) or kappa <= 0.0:
        return _sl_abstain("FAIL_CLOSED_INVALID_HURDLE")

    # ── 8. Dimensionless invariant 𝔎 ──
    try:
        ln_F = math.log(F_fill)
        K_invariant = (Sigma + ln_F) / kappa
    except (ValueError, ZeroDivisionError, OverflowError):
        return _sl_abstain("FAIL_CLOSED_INVARIANT_OVERFLOW")
    if not math.isfinite(K_invariant):
        return _sl_abstain("FAIL_CLOSED_NON_FINITE_K")

    # ── 9. Guaranteed expected edge per filled contract ──
    # E[π | fill] ≥ k − (k + J̄) · P*
    expected_edge = k_ticks - (k_ticks + J_bar_ticks) * P_star

    execute = K_invariant > 1.0
    reason = "EXECUTE_SL_CERTIFIED" if execute else "ABSTAIN_SL_HURDLE_UNMET"

    return SLGateDecision(
        execute=execute,
        K_invariant=K_invariant,
        p_break_upper=P_star,
        Sigma=Sigma,
        F_fill=F_fill,
        kappa=kappa,
        h_circ=h_circ,
        vartheta_circ=vartheta_circ,
        expected_edge=expected_edge,
        reason=reason,
    )


# Backwards compatibility alias
evaluate_argon_gate = evaluate_queue_invariant_gate
