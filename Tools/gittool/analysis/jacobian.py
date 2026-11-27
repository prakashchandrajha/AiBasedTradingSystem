"""Numerical and analytical Jacobian matrix assembly for quantitative certificate sensitivities."""

from __future__ import annotations

import math
import sys
from typing import Callable, Dict, List, Tuple

# Machine epsilon for IEEE-754 binary64
EPS_MACH = sys.float_info.epsilon
CBRT_EPS_MACH = EPS_MACH ** (1.0 / 3.0)  # approx 6.055454e-6


def compute_optimal_step(x: float) -> float:
    """Computes the optimal finite-difference step size balancing Taylor truncation and rounding error."""
    return CBRT_EPS_MACH * max(abs(x), 1.0)


def compute_numerical_jacobian(
    func: Callable[[List[float]], List[float]],
    x0: List[float],
) -> List[List[float]]:
    """Assembles numerical Jacobian [J_{Z,X}]_{k,j} = (Z_k(X0 + delta*e_j) - Z_k(X0 - delta*e_j)) / (2*delta)."""
    p = len(x0)
    base_val = func(x0)
    m = len(base_val)

    jacobian: List[List[float]] = [[0.0] * p for _ in range(m)]

    for j in range(p):
        delta = compute_optimal_step(x0[j])
        x_plus = list(x0)
        x_minus = list(x0)
        x_plus[j] += delta
        x_minus[j] -= delta

        z_plus = func(x_plus)
        z_minus = func(x_minus)

        two_delta = 2.0 * delta
        for k in range(m):
            jacobian[k][j] = (z_plus[k] - z_minus[k]) / two_delta

    return jacobian


def compute_analytical_certificate_jacobian(
    mu_X: float = 83.93,
    sigma_X2: float = 936.66,
    psi_star: float = 0.853351,
    s_bar: float = 25.0,
    k: float = 10.0,
    J_bar: float = 2.0,
    kappa: float = 1.0,
    psi_bi: float = 0.05,
) -> Dict[str, float]:
    """Computes analytical partial derivatives of Table 3 equilibrium certificates.

    Equilibrium baseline: mu_X = 83.93, sigma_X^2 = 936.66, psi^* = 0.853351, q_crit = 10.103.
    """
    sigma_X = math.sqrt(sigma_X2)
    g = math.sqrt(psi_star / (1.0 - psi_star))  # 2.4123 at Table 3
    q_crit = mu_X - g * sigma_X

    # dq_crit / d(mu_X) = 1.0
    dq_dmu = 1.0

    # dq_crit / d(sigma_X2) = -g / (2 * sigma_X) = -0.03941
    dq_dvar = -g / (2.0 * sigma_X)

    # dq_crit / d(psi_star) = -sigma_X / (2 * g * (1 - psi_star)^2) = -294.75
    dq_dpsi = -sigma_X / (2.0 * g * ((1.0 - psi_star) ** 2))

    # dq_crit / d(s_bar) = q_crit / s_bar
    dq_dsbar = q_crit / s_bar

    # dOmega / d(psi_bi)
    log_denom = math.log((k + J_bar) / (k - kappa))
    domega_dpsi_bi = -1.0 / (psi_bi * log_denom)

    # Logarithmic elasticities
    elasticity_mu = mu_X / q_crit  # +8.3074
    elasticity_zeta = -(g * sigma_X) / (2.0 * q_crit)  # -3.6537

    return {
        "q_crit": q_crit,
        "g": g,
        "dq_dmu": dq_dmu,
        "dq_dvar": dq_dvar,
        "dq_dpsi": dq_dpsi,
        "dq_dsbar": dq_dsbar,
        "domega_dpsi_bi": domega_dpsi_bi,
        "elasticity_mu_X": elasticity_mu,
        "elasticity_zeta": elasticity_zeta,
    }


def multiply_jacobians(
    J_YZ: List[List[float]],
    J_ZX: List[List[float]],
) -> List[List[float]]:
    """Multiplies certificate Jacobian J_{Y,Z} (m x k) with state Jacobian J_{Z,X} (k x p)."""
    m = len(J_YZ)
    k = len(J_ZX)
    p = len(J_ZX[0]) if k > 0 else 0

    result = [[0.0] * p for _ in range(m)]
    for i in range(m):
        for j in range(p):
            s = 0.0
            for r in range(k):
                s += J_YZ[i][r] * J_ZX[r][j]
            result[i][j] = s
    return result
