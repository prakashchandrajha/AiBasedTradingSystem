"""
hjb_liquidation.py — O(1) Dawson-Cardano HJB Trailing Liquidation Free-Boundary Engine.

Solves the continuous-time jump-diffusion optimal liquidation HJB obstacle PIDE
via reflected drawdown reduction, Dawson-integral stationary boundary evaluation,
and finite-horizon Canadization using Vieta-Cardano cubic scale roots in pure O(1) time.
"""
from __future__ import annotations

import math

_RYBICKI_C = (
    0.8521437889662113,
    0.23692775868212176,
    0.01831563888873418,
    0.0003936690406550794,
    2.3525752000181517e-06,
    3.908938440262426e-09,
)
_INV_SQRT_PI = 0.5641895835477563


def dawson_o1(x: float) -> float:
    """Rybicki (1989) 6-term O(1) Dawson integral, max error < 5e-8 on [-20, 20]."""
    if abs(x) < 0.2:
        x2 = x * x
        return x * (1.0 - (2.0 / 3.0) * x2 * (1.0 - 0.4 * x2 * (1.0 - (2.0 / 7.0) * x2)))
    h = 0.4
    n0 = 2 * round(0.5 * x / h)
    xp = x - n0 * h
    e1 = math.exp(2.0 * xp * h)
    e2 = e1 * e1
    d1, d2, ep, s = float(n0 + 1), float(n0 - 1), e1, 0.0
    for c in _RYBICKI_C:
        s += c * (ep / d1 + 1.0 / (d2 * ep))
        d1 += 2.0
        d2 -= 2.0
        ep *= e2
    return _INV_SQRT_PI * math.exp(-xp * xp) * s


def cardano_phi_o1(mu_b: float, sig2: float, lam_j: float, eta: float, q: float) -> float:
    """Exact O(1) largest positive root Phi(q) of 0.5*sig2*z^2 + mu_b*z - lam_j*z/(eta+z) = q."""
    inv_a3 = 2.0 / max(1e-12, sig2)
    b = (mu_b + 0.5 * sig2 * eta) * inv_a3
    c = (mu_b * eta - lam_j - q) * inv_a3
    d = (-q * eta) * inv_a3
    p_dep = c - (b * b) / 3.0
    q_dep = (2.0 * b * b * b) / 27.0 - (b * c) / 3.0 + d
    m = 2.0 * math.sqrt(max(1e-18, -p_dep / 3.0))
    arg = max(-1.0, min(1.0, (3.0 * q_dep) / (p_dep * m)))
    theta = math.acos(arg) / 3.0
    shift = b / 3.0
    return max(
        m * math.cos(theta) - shift,
        m * math.cos(theta - 2.0943951023931953) - shift,
        m * math.cos(theta - 4.1887902047863905) - shift,
    )


class HJBLiquidationBoundaryO1:
    """Strictly O(1), zero-allocation HJB trailing exit boundary engine."""
    __slots__ = (
        "beta",
        "dofi_ema",
        "dspread_ema",
        "eta",
        "gamma",
        "kappa",
        "lam_j",
        "mfe",
        "ofi_prev",
        "r_rf",
        "sig2",
        "sig_eff",
        "sigma",
        "spread_prev",
        "sq_a",
        "t_prev",
        "tau_lead",
        "tick",
    )

    def __init__(
        self,
        beta: float = 0.25,
        kappa: float = 0.10,
        gamma: float = 0.12,
        sigma: float = 0.65,
        lam_j: float = 0.04,
        eta: float = 0.6667,
        tau_lead: float = 1.5,
        r_rf: float = 1.0e-8,
        tick: float = 0.05,
    ) -> None:
        self.beta = float(beta)
        self.kappa = float(kappa)
        self.gamma = float(gamma)
        self.sigma = float(sigma)
        self.sig2 = self.sigma * self.sigma
        self.lam_j = float(lam_j)
        self.eta = float(eta)
        sig_eff2 = self.sig2 + 2.0 * self.lam_j / (self.eta * self.eta)
        self.sig_eff = math.sqrt(sig_eff2)
        self.sq_a = math.sqrt(self.gamma / max(1e-12, sig_eff2))
        self.tau_lead = float(tau_lead)
        self.r_rf = float(r_rf)
        self.tick = max(0.01, float(tick))
        self.ofi_prev = 0.0
        self.dofi_ema = 0.0
        self.spread_prev = 0.0
        self.dspread_ema = 0.0
        self.mfe = 0.0
        self.t_prev = 0.0

    def reset_position(self, entry_price: float, ofi: float, spread: float, t_sec: float) -> None:
        """Initialize running state upon entry."""
        self.mfe = float(entry_price)
        self.ofi_prev = float(ofi)
        self.spread_prev = float(spread)
        self.dofi_ema = 0.0
        self.dspread_ema = 0.0
        self.t_prev = float(t_sec)

    def update(
        self,
        t_sec: float,
        price: float,
        ofi: float,
        spread: float,
        xi_hazard: float,
        lam_adv: float,
        theta_per_s: float,
        fee_per_unit: float,
        tau_close: float,
        omega_floor: float,
    ) -> tuple[float, bool]:
        """
        Updates the HJB free boundary in O(1) flops.

        Returns:
            (b_star_price, should_exit_now)
        """
        dt = max(1e-4, t_sec - self.t_prev)
        alpha_f = 1.0 - math.exp(-dt / 0.5)  # 500ms derivative filter
        self.dofi_ema += alpha_f * ((ofi - self.ofi_prev) / dt - self.dofi_ema)
        self.dspread_ema += alpha_f * ((spread - self.spread_prev) / dt - self.dspread_ema)
        self.ofi_prev = float(ofi)
        self.spread_prev = float(spread)
        self.t_prev = float(t_sec)

        self.mfe = max(self.mfe, price)

        tau = max(0.25, float(tau_close))
        kt = self.kappa * tau
        phi_k = (1.0 - math.exp(-kt)) / kt if kt > 1e-4 else 1.0 - 0.5 * kt
        excess_decay = min(0.0, self.dofi_ema + self.kappa * ofi)
        mu0 = self.beta * (phi_k * ofi + self.tau_lead * excess_decay)

        c_unit = 0.5 * spread + fee_per_unit
        c_eff = (
            lam_adv * xi_hazard
            + theta_per_s
            + self.r_rf * (price - c_unit)
            + 0.5 * max(0.0, self.dspread_ema)
        )
        mu_net = mu0 - self.lam_j / self.eta
        g0 = mu_net - c_eff
        if g0 <= 0.0:
            # Immediate liquidation if net drift turns negative
            return price, True

        y_myop = g0 / self.gamma
        y_rev = mu_net / self.gamma
        z0 = self.sq_a * y_rev
        c_hat = 2.0 * c_eff / (self.sig_eff * math.sqrt(self.gamma))
        rhs = 1.0 - c_hat * dawson_o1(z0)
        z_floor = -0.5 * c_hat + 1e-6

        # 3 unrolled Newton steps for unique stationary Dawson root z1 in (-c_hat/2, z0)
        z1 = max(z_floor, self.sq_a * (min(2.0 * y_myop, 1.95 * y_rev) - y_rev))
        for _ in range(3):
            ef = math.exp(max(-500.0, min(500.0, z1 * z1 - z0 * z0)))
            f_val = ef * (1.0 + c_hat * dawson_o1(z1)) - rhs
            fp_val = ef * (2.0 * z1 + c_hat)
            if abs(fp_val) > 1e-14:
                z1 = max(z_floor, z1 - f_val / fp_val)
        cush_inf = max(0.0, (y_rev + z1 / self.sq_a) - y_myop)

        phi_tau = cardano_phi_o1(
            self.lam_j / self.eta + c_eff,
            self.sig2,
            self.lam_j,
            self.eta,
            self.r_rf + 1.0 / tau,
        )
        cush = 0.0 if cush_inf <= 1e-9 else 1.0 / math.sqrt(1.0 / (cush_inf * cush_inf) + phi_tau * phi_tau)
        d_star = max(y_myop + cush, omega_floor)
        b_star = self.tick * math.floor((self.mfe - d_star) / self.tick)
        return b_star, (price <= b_star)
