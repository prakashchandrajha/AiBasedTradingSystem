"""
lot_controller.py — O(1) Browne / Busseti-Ryu-Boyd Discrete Lot Sizing Controller.

Implements discrete stochastic optimal control with Bartlett loss-streak variance inflation
and non-asymptotic ruin probability bounding (Browne 1995 / Busseti-Ryu-Boyd 2016).
Provides closed-form, loop-free integer lot allocation k* in {0, 1, ..., k_max}
calibrated to NIFTY option lot size 65 and statutory friction hurdle.
"""
from __future__ import annotations

import math


class BrowneDiscreteLotControllerO1:
    """Strictly O(1), causal, loop-free Browne / Busseti-Ryu-Boyd discrete lot controller."""
    __slots__ = (
        "allow_min_1lot",
        "d_max",
        "ewma_a",
        "fee_rt",
        "k_max",
        "last_outcome",
        "ln_inv_alpha",
        "lot_size",
        "p_ema",
        "slip_buf",
        "streak_cov",
        "w0",
        "w_ruin",
    )

    def __init__(
        self,
        c0: float = 50000.0,
        d_max: float = 10000.0,
        alpha_ruin: float = 0.01,
        lot_size: int = 65,
        fee_rt: float = 81.50,
        k_max: int = 3,
        slip_buf: float = 50.0,
        allow_min_1lot: bool = True,
        ewma_a: float = 0.10,
    ) -> None:
        self.w0 = float(c0)
        self.d_max = float(d_max)
        self.w_ruin = self.w0 - self.d_max
        self.ln_inv_alpha = math.log(1.0 / max(1e-6, float(alpha_ruin)))
        self.lot_size = int(lot_size)
        self.fee_rt = float(fee_rt)
        self.k_max = int(k_max)
        self.slip_buf = float(slip_buf)
        self.allow_min_1lot = bool(allow_min_1lot)
        self.ewma_a = float(ewma_a)
        self.last_outcome = 1.0  # +1 win, -1 loss (strictly prior closed trade)
        self.streak_cov = 0.0    # online lag-1 outcome autocorrelation estimate
        self.p_ema = 0.45

    def record_trade_outcome(self, net_pnl: float) -> None:
        """Post-trade O(1) update of online loss-streak autocorrelation rho_hat."""
        curr = 1.0 if net_pnl > 0.0 else -1.0
        mean_s = 2.0 * self.p_ema - 1.0
        var_s = max(0.04, 4.0 * self.p_ema * (1.0 - self.p_ema))
        inst_corr = ((curr - mean_s) * (self.last_outcome - mean_s)) / var_s
        self.streak_cov += self.ewma_a * (inst_corr - self.streak_cov)
        self.p_ema += self.ewma_a * ((1.0 if net_pnl > 0.0 else 0.0) - self.p_ema)
        self.last_outcome = curr

    def compute_lots(
        self,
        w_t: float,
        mu_net: float,
        sig_net: float,
        ell_net: float,
        opt_price: float,
        rho_floor_neg_pnl: float = 0.25,
    ) -> tuple[int, float, float]:
        """
        Pre-trade O(1) discrete lot sizing.

        Args:
            w_t: Current session equity/capital (rupees).
            mu_net: Expected net rupee payoff per lot.
            sig_net: Standard deviation of net rupee payoff per lot.
            ell_net: Net maximum loss per lot (e.g. stop loss + fees).
            opt_price: Option premium price per unit.
            rho_floor_neg_pnl: Minimum streak correlation applied when in drawdown.

        Returns:
            (k_star, k_brb_continuous, lambda_penalty)
        """
        b_t = w_t - self.w_ruin
        if mu_net <= 0.0 or b_t <= (ell_net + self.slip_buf) or sig_net <= 1e-9 or opt_price <= 0.0:
            return 0, 0.0, float("inf")

        # Causal Bartlett loss-streak variance inflation under negative PnL or post-loss
        rho_est = max(0.0, min(0.75, self.streak_cov))
        if w_t < self.w0 or self.last_outcome < 0.0:
            rho_t = max(rho_est, rho_floor_neg_pnl)
        else:
            rho_t = rho_est
        sig_eff2 = (sig_net * sig_net) * ((1.0 + rho_t) / max(0.01, 1.0 - rho_t))

        # Exact Browne / Busseti-Ryu-Boyd state-dependent ruin penalty Lambda(B_t, W_t; alpha)
        lam_penalty = self.ln_inv_alpha / max(1e-6, math.log(max(1.0001, w_t / self.w_ruin)))
        k_brb = (2.0 / (lam_penalty + 1.0)) * (mu_net * w_t / max(1e-6, sig_eff2))
        k_kelly = (mu_net * w_t) / max(1e-6, sig_eff2 + mu_net * mu_net)

        k_margin = math.floor(w_t / max(1e-6, self.lot_size * opt_price))
        k_survive = math.floor((b_t - self.slip_buf) / max(1e-6, ell_net))
        k_opt = math.floor(min(k_kelly + 0.5, k_brb))

        k_star = min(self.k_max, k_margin, k_survive, k_opt)
        if k_star < 1 and self.allow_min_1lot and k_brb >= 0.5 and k_survive >= 1 and k_margin >= 1:
            k_star = 1

        return max(0, k_star), k_brb, lam_penalty
