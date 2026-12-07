"""
desk/src/microstructure/microstructure_toxicity_engine.py

Causal 3-Pole Kinematic OFI Filter & Continuous Toxicity Discriminator S_toxic(t).
Separates healthy liquidity replenishment pullbacks from toxic informed sweeps.
"""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass
class ToxicityTelemetry:
    s_toxic: float
    l_toxic: float
    a_ofi_z: float
    c_l2_z: float
    f_cross_z: float
    xi_exh: float
    eta_hawkes: float
    synergy_term: float
    zone: str
    trigger_immediate_cut: bool


class MicrostructureToxicityEngine:
    """
    Causal 3-Pole Kinematic OFI Filter & Continuous Toxicity Discriminator S_toxic(t).
    Separates healthy liquidity replenishment pullbacks from toxic informed sweeps.
    """
    def __init__(self, omega_0: float = 2.5):
        self.omega_0 = omega_0
        # Kinematic state [x_ofi, v_ofi, a_ofi]
        self.x_hat = 0.0
        self.v_hat = 0.0
        self.a_hat = 0.0
        self.initialized = False
        self.consecutive_toxic_ticks = 0

        # Calibrated Log-Likelihood Weights
        self.b0 = -1.65
        self.w_a = 0.22
        self.w_c = 0.25
        self.w_f = 0.28
        self.w_xi = 0.15
        self.w_eta = 0.10
        self.w_sync = 0.35

    def update_kinematic_ofi(self, raw_ofi: float, dt_sec: float) -> tuple[float, float, float]:
        dt = max(1e-4, min(dt_sec, 1.0))
        if not self.initialized:
            self.x_hat = raw_ofi
            self.initialized = True
            return self.x_hat, 0.0, 0.0

        # State prediction
        x_pred = self.x_hat + self.v_hat * dt + 0.5 * self.a_hat * (dt ** 2)
        v_pred = self.v_hat + self.a_hat * dt
        a_pred = self.a_hat

        # Residual & exact critically-damped continuous-time gains
        residual = raw_ofi - x_pred
        w_dt = self.omega_0 * dt
        exp_w = math.exp(-w_dt)
        g1 = 1.0 - math.exp(-3.0 * w_dt)
        g2 = 1.5 * (self.omega_0 ** 2) * dt * exp_w
        g3 = (self.omega_0 ** 3) * dt * exp_w

        self.x_hat = x_pred + g1 * residual
        self.v_hat = v_pred + g2 * residual
        self.a_hat = a_pred + g3 * residual
        return self.x_hat, self.v_hat, self.a_hat

    def evaluate_toxicity(
        self,
        direction_sign: int,          # +1 for Long Call, -1 for Long Put
        raw_opt_ofi: float,
        dt_sec: float,
        sigma_a_ofi: float = 1.0,
        l2_bid_cancel_rate: float = 0.0,
        l2_bid_add_rate: float = 100.0,
        l2_bid_depth_5: float = 500.0,
        sigma_cancel_ratio: float = 1.0,
        fut_ofi_z: float = 0.0,
        fut_ofi_vel_z: float = 0.0,
        aggr_sell_vol_window: float = 0.0,
        hawkes_branching_eta: float = 0.40,
    ) -> ToxicityTelemetry:
        _, _, a_ofi = self.update_kinematic_ofi(raw_opt_ofi, dt_sec)

        # 1. Option OFI Concave Collapse Acceleration (adverse = negative d^2(OFI)/dt^2 on option book)
        a_ofi_z = -a_ofi / max(1e-4, sigma_a_ofi)

        # 2. Level-2 Support-Side (Bid) Net Quote Evacuation Velocity
        net_cancel_ratio = (l2_bid_cancel_rate - l2_bid_add_rate) / max(1.0, l2_bid_depth_5)
        c_l2_z = net_cancel_ratio / max(1e-4, sigma_cancel_ratio)

        # 3. Underlying Index Future Lead-Lag Cross-Impact (tau_lead = 0.25s)
        tau_lead = 0.25
        f_cross_z = -float(direction_sign) * (fut_ofi_z + tau_lead * fut_ofi_vel_z)

        # 4. Order Book Volume Exhaustion Ratio xi(t)
        xi_exh = aggr_sell_vol_window / max(1.0, l2_bid_depth_5)

        # 5. Opposing Hawkes Self-Excitation Criticality Odds
        eta_clamped = min(max(0.0, hawkes_branching_eta), 0.95)
        eta_odds = eta_clamped / (1.0 - eta_clamped + 0.05)

        # 6. Non-Linear Sniper Synergy Term
        synergy = max(0.0, f_cross_z) * max(0.0, c_l2_z)

        # Log-likelihood & Logistic Projection
        l_tox = (
            self.b0
            + self.w_a * a_ofi_z
            + self.w_c * c_l2_z
            + self.w_f * f_cross_z
            + self.w_xi * (xi_exh - 0.50)
            + self.w_eta * eta_odds
            + self.w_sync * synergy
        )
        l_clamped = max(-20.0, min(20.0, l_tox))
        s_tox = 1.0 / (1.0 + math.exp(-l_clamped))

        if s_tox >= 0.72:
            self.consecutive_toxic_ticks += 1
            zone = "ZONE_III_TOXIC_LIQUIDATE"
        elif s_tox >= 0.30:
            self.consecutive_toxic_ticks = 0
            zone = "ZONE_II_CAUTION_TIGHTEN"
        else:
            self.consecutive_toxic_ticks = 0
            zone = "ZONE_I_HEALTHY_HOLD"

        trigger_cut = (self.consecutive_toxic_ticks >= 3) or (s_tox >= 0.88)

        return ToxicityTelemetry(
            s_toxic=s_tox,
            l_toxic=l_tox,
            a_ofi_z=a_ofi_z,
            c_l2_z=c_l2_z,
            f_cross_z=f_cross_z,
            xi_exh=xi_exh,
            eta_hawkes=eta_clamped,
            synergy_term=synergy,
            zone=zone,
            trigger_immediate_cut=trigger_cut,
        )
