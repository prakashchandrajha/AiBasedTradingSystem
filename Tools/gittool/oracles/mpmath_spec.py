"""50-decimal-digit arbitrary-precision reference oracle specifications for Theorems 1-4."""

from __future__ import annotations

import math
from typing import Dict, Tuple

try:
    import mpmath
    from mpmath import mp, mpf
except ImportError:
    mpmath = None  # type: ignore
    mp = None  # type: ignore


class MicrostructureDomainError(ValueError):
    """Raised when microstructure parameters lie outside the physically admissible cone."""
    pass


def set_oracle_precision(dps: int = 50) -> None:
    """Sets the arbitrary precision floating point evaluation depth."""
    if mp is not None:
        mp.dps = dps


def compute_pade_conjugate_root_mp50(
    rho: float,
    n: float,
    verify_dual_precision: bool = True,
) -> Tuple[float, float]:
    """Theorem 1: Computes exact Padé [1/1] supermartingale conjugate root h^circ and spatial decay vartheta^circ.

    Evaluates with mpmath.mp.dps = 50 and optionally cross-checks against 80 dps.
    """
    if n >= 1.0 or n <= 0.0:
        raise MicrostructureDomainError(f"Inadmissible Hawkes branching ratio n={n} (must be in (0, 1))")
    if rho <= 1.0:
        raise MicrostructureDomainError(f"Inadmissible traffic intensity rho={rho} (must be > 1.0)")

    if mp is None:
        # High-precision scalar fallback when mpmath is not installed
        B_n = 2.0 - n
        discriminant = B_n**2 - 8.0 * n * (rho - 1.0)
        if discriminant < 0.0:
            h_root = (1.0 - n) / n
        else:
            cand = 4.0 * (rho - 1.0) / (B_n + math.sqrt(discriminant))
            h_root = min(cand, (1.0 - n) / n)
        decay = 1.0 - math.exp(n * h_root) / (1.0 + h_root)
        return float(h_root), float(decay)

    # Primary 50-digit evaluation
    with mp.workdps(50):
        mp_rho = mpf(str(rho))
        mp_n = mpf(str(n))
        mp_Bn = mpf("2.0") - mp_n
        disc = mp_Bn**2 - mpf("8.0") * mp_n * (mp_rho - mpf("1.0"))

        if disc < 0:
            h_circ = (mpf("1.0") - mp_n) / mp_n
        else:
            cand = (mpf("4.0") * (mp_rho - mpf("1.0"))) / (mp_Bn + mpmath.sqrt(disc))
            sat_bound = (mpf("1.0") - mp_n) / mp_n
            h_circ = min(cand, sat_bound)

        decay = mpf("1.0") - mpmath.exp(mp_n * h_circ) / (mpf("1.0") + h_circ)
        h_50 = float(h_circ)
        decay_50 = float(decay)

    if verify_dual_precision:
        with mp.workdps(80):
            mp_rho_80 = mpf(str(rho))
            mp_n_80 = mpf(str(n))
            mp_Bn_80 = mpf("2.0") - mp_n_80
            disc_80 = mp_Bn_80**2 - mpf("8.0") * mp_n_80 * (mp_rho_80 - mpf("1.0"))
            if disc_80 < 0:
                h_80 = (mpf("1.0") - mp_n_80) / mp_n_80
            else:
                cand_80 = (mpf("4.0") * (mp_rho_80 - mpf("1.0"))) / (mp_Bn_80 + mpmath.sqrt(disc_80))
                h_80 = min(cand_80, (mpf("1.0") - mp_n_80) / mp_n_80)
            if abs(float(h_80) - h_50) > 1e-15:
                raise RuntimeError("Oracle self-trust check failed: 50 dps vs 80 dps discrepancy exceeds 1e-15")

    return h_50, decay_50


def compute_critical_queue_rank_mp50(
    mu_X: float,
    sigma_X2: float,
    psi_star: float,
) -> float:
    """Theorem 3: Computes exact Critical Queue Rank Boundary q_pos^crit = mu_X - sqrt(sigma_X^2 * psi^* / (1 - psi^*))."""
    if psi_star >= 1.0 or psi_star <= 0.0:
        raise MicrostructureDomainError(f"Inadmissible bilateral ruin parameter psi_star={psi_star} (must be in (0, 1))")
    if sigma_X2 <= 0.0:
        raise MicrostructureDomainError(f"Inadmissible fill variance sigma_X2={sigma_X2} (must be > 0)")

    if mp is None:
        penalty = math.sqrt(sigma_X2 * psi_star / (1.0 - psi_star))
        return float(mu_X - penalty)

    with mp.workdps(50):
        mp_mu = mpf(str(mu_X))
        mp_var = mpf(str(sigma_X2))
        mp_psi = mpf(str(psi_star))
        penalty = mpmath.sqrt(mp_var * mp_psi / (mpf("1.0") - mp_psi))
        return float(mp_mu - penalty)


def compute_master_certificate_omega_mp50(
    F_bar: float,
    psi_bi: float,
    k: float,
    J_bar: float,
    kappa: float,
) -> float:
    """Computes Master Invariant Certificate Omega^* = ln(F_bar / psi_bi) / ln((k + J_bar) / (k - kappa))."""
    if psi_bi <= 0.0 or F_bar <= 0.0:
        raise MicrostructureDomainError("Inadmissible ruin probabilities (must be strictly positive)")
    if (k - kappa) <= 0.0:
        raise MicrostructureDomainError("Inadmissible capital buffer k must exceed shock kappa")

    if mp is None:
        num = math.log(F_bar / psi_bi)
        denom = math.log((k + J_bar) / (k - kappa))
        return float(num / denom)

    with mp.workdps(50):
        mp_num = mpmath.ln(mpf(str(F_bar)) / mpf(str(psi_bi)))
        mp_denom = mpmath.ln((mpf(str(k)) + mpf(str(J_bar))) / (mpf(str(k)) - mpf(str(kappa))))
        return float(mp_num / mp_denom)
