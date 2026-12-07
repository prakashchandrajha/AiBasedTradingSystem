"""
regime_wasserstein.py — Non-Parametric Online L2 Wasserstein e-CUSUM Regime Detector.

Applies optimal transport theory on the 5-level depth simplex to detect liquidity-depleted
chop and trending flow regimes without relying on wall-clock time windows.
Computes Vallender (1974) exact 1-Wasserstein distance and Fan-Grama-Liu / Howard-Ramdas
Empirical-Bernstein supermartingale e-CUSUM statistics in O(1) time per tick.
"""
from __future__ import annotations

import math
from collections.abc import Sequence


class WassersteinRegimeGateO1:
    """Zero-allocation O(1) Empirical-Bernstein Wasserstein e-CUSUM regime gate."""
    __slots__ = (
        "b_cap",
        "cdf_prev",
        "ewma_a",
        "g_chop",
        "g_rec",
        "h_chop",
        "h_rec",
        "in_chop",
        "initialized",
        "lam_c",
        "lam_r",
        "last_w1",
        "mu0_chop",
        "mu_hat",
        "nu0_rec",
        "nu_hat",
        "psi_c",
        "psi_r",
    )

    def __init__(
        self,
        b_cap: float = 1.0,
        mu0_chop: float = 0.1422,
        lam_c: float = 0.8101,
        nu0_rec: float = 0.6200,
        lam_r: float = 0.9000,
        arl0_min: float = 1000.0,
        ewma_a: float = 0.05,
    ) -> None:
        self.b_cap: float = max(1e-4, float(b_cap))
        self.mu0_chop: float = float(mu0_chop)
        self.lam_c: float = min(0.9999, max(1e-4, float(lam_c)))
        self.psi_c: float = -math.log(1.0 - self.lam_c) - self.lam_c
        self.nu0_rec: float = float(nu0_rec)
        self.lam_r: float = min(0.9999, max(1e-4, float(lam_r)))
        self.psi_r: float = -math.log(1.0 - self.lam_r) - self.lam_r
        self.h_chop: float = math.log(max(1.0, float(arl0_min)) + 1.0)
        self.h_rec: float = math.log(max(1.0, float(arl0_min)) + 1.0)
        self.ewma_a: float = float(ewma_a)
        self.cdf_prev: list[float] = [0.0, 0.0, 0.0, 0.0]  # F(1)..F(4); F(5) == 1 identically
        self.mu_hat: float = float(mu0_chop)
        self.nu_hat: float = float(nu0_rec)
        self.g_chop: float = 0.0
        self.g_rec: float = 0.0
        self.in_chop: bool = False
        self.initialized: bool = False
        self.last_w1: float = 0.0

    def reset(self) -> None:
        """Reset state."""
        self.cdf_prev = [0.0, 0.0, 0.0, 0.0]
        self.mu_hat = self.mu0_chop
        self.nu_hat = self.nu0_rec
        self.g_chop = 0.0
        self.g_rec = 0.0
        self.in_chop = False
        self.initialized = False
        self.last_w1 = 0.0

    def update(
        self,
        q_bid: Sequence[float],
        q_ask: Sequence[float],
    ) -> tuple[bool, float, float]:
        """
        Processes 5-level L2 book quantities and updates the regime decision state.

        Args:
            q_bid: Length-5 sequence of bid quantities.
            q_ask: Length-5 sequence of ask quantities.

        Returns:
            (in_chop, g_active, w1_raw)
        """
        if len(q_bid) < 5 or len(q_ask) < 5:
            return self.in_chop, self.g_chop, 0.0

        tot: float = (
            q_bid[0] + q_ask[0] + q_bid[1] + q_ask[1] + q_bid[2] + q_ask[2]
            + q_bid[3] + q_ask[3] + q_bid[4] + q_ask[4]
        )
        if tot <= 1e-12:
            self.last_w1 = 4.0
            return True, self.h_chop, 4.0  # Empty book -> immediate lockout

        inv_tot: float = 1.0 / tot
        f0: float = (q_bid[0] + q_ask[0]) * inv_tot
        f1: float = f0 + (q_bid[1] + q_ask[1]) * inv_tot
        f2: float = f1 + (q_bid[2] + q_ask[2]) * inv_tot
        f3: float = f2 + (q_bid[3] + q_ask[3]) * inv_tot

        if not self.initialized:
            self.cdf_prev[0], self.cdf_prev[1], self.cdf_prev[2], self.cdf_prev[3] = f0, f1, f2, f3
            self.initialized = True
            self.last_w1 = 0.0
            return False, 0.0, 0.0

        # Vallender exact O(1) 1-Wasserstein distance on 5-level simplex
        w1: float = (
            abs(f0 - self.cdf_prev[0]) + abs(f1 - self.cdf_prev[1])
            + abs(f2 - self.cdf_prev[2]) + abs(f3 - self.cdf_prev[3])
        )
        self.cdf_prev[0], self.cdf_prev[1], self.cdf_prev[2], self.cdf_prev[3] = f0, f1, f2, f3
        self.last_w1 = w1

        x: float = min(1.0, w1 / self.b_cap)

        if not self.in_chop:
            dx = x - self.mu_hat
            s_c = self.lam_c * (x - self.mu0_chop) - self.psi_c * dx * dx
            self.g_chop = max(0.0, self.g_chop + s_c)
            self.mu_hat += self.ewma_a * dx  # strictly F_{t-1}-predictable for next tick
            if self.g_chop >= self.h_chop:
                self.in_chop = True
                self.g_chop = 0.0
                self.g_rec = 0.0
                self.nu_hat = self.nu0_rec
            return self.in_chop, self.g_chop, w1
        else:
            y = 1.0 - x
            dy = y - self.nu_hat
            s_r = self.lam_r * (y - self.nu0_rec) - self.psi_r * dy * dy
            self.g_rec = max(0.0, self.g_rec + s_r)
            self.nu_hat += self.ewma_a * dy
            if self.g_rec >= self.h_rec:
                self.in_chop = False
                self.g_rec = 0.0
                self.g_chop = 0.0
                self.mu_hat = self.mu0_chop
            return self.in_chop, self.g_rec, w1
