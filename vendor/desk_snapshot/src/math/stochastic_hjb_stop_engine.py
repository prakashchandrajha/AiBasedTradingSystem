"""
desk/src/math/stochastic_hjb_stop_engine.py

Continuous-time Two-Timescale HJB Optimal Trailing Stop Engine.
Enforces Theorem 1.1 (Statutory Friction Dead-Zone) and computes closed-form
Delta*(t) and MFE*_crit(t) from live L1/L2 order book telemetry.
"""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass
class HJBStopState:
    f_stat_pts: float
    xi_slip_pts: float
    delta_ou_pts: float
    delta_hjb_pts: float
    delta_star_pts: float
    mfe_crit_pts: float
    dead_zone_upper_pts: float
    active_stop_price: float
    ratchet_armed: bool


class StochasticHJBStopEngine:
    """
    Continuous-time Two-Timescale HJB Optimal Trailing Stop Engine.
    Enforces Theorem 1.1 (Statutory Friction Dead-Zone) and computes closed-form
    Delta*(t) and MFE*_crit(t) from live L1/L2 order book telemetry.
    """
    def __init__(
        self,
        b_fixed_rs: float = 60.7634,
        tau_eff: float = 0.00310268,
        tick_size: float = 0.05,
        tau_window_sec: float = 45.0,
        noise_tol_alpha: float = 0.05,
        min_net_lock_pts: float = 0.10,
    ):
        self.b_fixed_rs = b_fixed_rs
        self.tau_eff = tau_eff
        self.tick_size = tick_size
        self.tau_window_sec = tau_window_sec
        self.noise_tol_alpha = noise_tol_alpha
        self.min_net_lock_pts = min_net_lock_pts

    def compute_statutory_friction_pts(self, entry_price: float, quantity: int) -> float:
        return (self.b_fixed_rs / float(quantity)) + (self.tau_eff * entry_price)

    def compute_optimal_boundary(
        self,
        entry_price: float,
        quantity: int,
        initial_hard_stop_pts: float,
        running_mfe_pts: float,
        current_spread_pts: float,
        ou_std_pts: float,
        ou_kappa_sec: float,
        bid_depletion_ratio: float,
        drift_mu_pts_sec: float,
        vol_sigma_pts_sec: float,
        impulse_hazard_lambda: float,
        prev_stop_price: float,
    ) -> HJBStopState:
        # 1. Exact Statutory Friction & Queue-Depletion Slippage Invariant
        f_stat = self.compute_statutory_friction_pts(entry_price, quantity)
        queue_penalty = self.tick_size * max(0.0, bid_depletion_ratio - 1.0)
        xi_slip = 0.5 * current_spread_pts + queue_penalty
        dead_zone_upper = f_stat + xi_slip

        # 2. Fast Timescale: Ornstein-Uhlenbeck Extreme-Value Bounce Envelope
        log_arg = max(1.0001, (ou_kappa_sec * self.tau_window_sec) / (math.pi * self.noise_tol_alpha))
        delta_ou = ou_std_pts * math.sqrt(2.0 * math.log(log_arg))

        # 3. Slow Timescale: Closed-Form Lehoczky-HJB Excursion Trail
        mu_eff = max(1e-4, drift_mu_pts_sec)
        var_eff = max(1e-6, vol_sigma_pts_sec ** 2)
        lam_eff = max(1e-4, impulse_hazard_lambda)

        disc = math.sqrt((mu_eff ** 2) + 2.0 * lam_eff * var_eff)
        alpha_1 = (disc + mu_eff) / var_eff
        alpha_2 = max(1e-8, (disc - mu_eff) / var_eff)
        delta_hjb = (var_eff / disc) * math.log(alpha_1 / alpha_2)

        # 4. Two-Timescale Quadrature Synthesis for Dynamic Trailing Distance Delta*(t)
        delta_star = (
            current_spread_pts
            + math.sqrt((delta_ou ** 2) + (delta_hjb ** 2))
            + queue_penalty
        )

        # 5. Critical Excursion Threshold MFE*_crit(t) to Clear the Statutory Dead-Zone
        mfe_crit = dead_zone_upper + self.min_net_lock_pts + delta_star

        # 6. Monotonic Ratchet Control Law (Strict Forbidden Zone Enforcement)
        initial_stop_price = entry_price - initial_hard_stop_pts
        if running_mfe_pts < mfe_crit:
            # Position is below MFE*_crit: NEVER enter the Statutory Dead-Zone
            candidate_stop = max(initial_stop_price, prev_stop_price)
            ratchet_armed = False
        else:
            # Position has cleared MFE*_crit: Jump over Dead-Zone to at least Net Breakeven + Lock
            min_safe_floor = entry_price + dead_zone_upper + self.min_net_lock_pts
            hjb_trail_price = entry_price + running_mfe_pts - delta_star
            candidate_stop = max(prev_stop_price, min_safe_floor, hjb_trail_price)
            ratchet_armed = True

        # Round down to valid NSE tick increment (0.05)
        aligned_stop = math.floor(candidate_stop / self.tick_size) * self.tick_size

        return HJBStopState(
            f_stat_pts=f_stat,
            xi_slip_pts=xi_slip,
            delta_ou_pts=delta_ou,
            delta_hjb_pts=delta_hjb,
            delta_star_pts=delta_star,
            mfe_crit_pts=mfe_crit,
            dead_zone_upper_pts=dead_zone_upper,
            active_stop_price=aligned_stop,
            ratchet_armed=ratchet_armed,
        )
