"""
desk/src/scanner/friction_aware_contract_selector.py

Friction-Adjusted Expected Information Ratio (FEIR) & Net Kelly Utility Tensor.
Evaluates candidate option contracts via 2nd-order Ito-Taylor moments,
enforces the alpha_max Statutory Friction Drag Veto and Capital Ceiling,
and routes orders to the maximum Net Kelly Utility contract.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import List, Optional, Dict, Any


@dataclass
class OptionContractSpec:
    contract_id: str
    underlying: str               # "NIFTY" or "BANKNIFTY"
    lot_size: int                 # 65 for NIFTY, 30 for BANKNIFTY
    premium: float
    spread_pts: float
    delta: float                  # Signed delta
    gamma: float
    vega: float                   # Option pts per 1% (1.0) IV point
    theta_per_min: float          # Option pts decay per minute


@dataclass
class ContractEvaluationResult:
    contract_id: str
    lots: int
    quantity: int
    capital_outlay_rs: float
    f_stat_pts: float
    exec_slip_pts: float
    e_dp_gross_pts: float
    e_dp_net_pts: float
    e_net_profit_rs: float
    sigma_p_pts: float
    friction_drag_ratio: float
    feir: float
    utility_score: float
    vetoed: bool
    veto_reason: str


class FrictionAwareContractSelector:
    """
    Evaluates candidate option contracts via 2nd-order Ito-Taylor moments,
    enforces the alpha_max Statutory Friction Drag Veto and Capital Ceiling,
    and routes orders to the maximum Net Kelly Utility contract.
    """
    def __init__(
        self,
        capital_cap_rs: float = 50000.0,
        alpha_max_drag: float = 0.30,
        b_fixed_rs: float = 60.7634,
        tau_eff: float = 0.00310268,
        kappa_exec_slip: float = 1.00,
        drag_penalty_gamma: float = 0.50,
    ):
        self.capital_cap_rs = capital_cap_rs
        self.alpha_max_drag = alpha_max_drag
        self.b_fixed_rs = b_fixed_rs
        self.tau_eff = tau_eff
        self.kappa_exec_slip = kappa_exec_slip
        self.drag_penalty_gamma = drag_penalty_gamma

    def evaluate_contract(
        self,
        spec: OptionContractSpec,
        lots: int,
        e_df_pts: float,
        sigma_f_pts: float,
        e_div_pts: float,
        sigma_iv_pts: float,
        rho_f_iv: float,
        horizon_min: float,
    ) -> ContractEvaluationResult:
        qty = spec.lot_size * lots
        outlay_rs = spec.premium * qty

        # Statutory Friction & Execution Slippage
        f_stat_pts = (self.b_fixed_rs / float(qty)) + (self.tau_eff * spec.premium)
        exec_slip_pts = self.kappa_exec_slip * spec.spread_pts
        total_cost_pts = f_stat_pts + exec_slip_pts

        # 2nd-Order Ito-Taylor Excursion Moments
        abs_delta = abs(spec.delta)
        e_dp_gross = (
            abs_delta * abs(e_df_pts)
            + 0.5 * spec.gamma * ((e_df_pts ** 2) + (sigma_f_pts ** 2))
            + spec.vega * e_div_pts
            + spec.theta_per_min * horizon_min
        )

        var_p = (
            ((abs_delta * sigma_f_pts) ** 2)
            + 0.5 * ((spec.gamma * (sigma_f_pts ** 2)) ** 2)
            + ((spec.vega * sigma_iv_pts) ** 2)
            + 2.0 * abs_delta * spec.vega * rho_f_iv * sigma_f_pts * sigma_iv_pts
            + ((0.5 * spec.spread_pts) ** 2)
        )
        sigma_p = math.sqrt(max(1e-6, var_p))

        e_dp_net = e_dp_gross - total_cost_pts
        e_net_rs = e_dp_net * qty
        drag_ratio = total_cost_pts / max(1e-4, e_dp_gross)
        feir = e_dp_net / sigma_p

        # Veto Guards
        veto_reasons = []
        if outlay_rs > self.capital_cap_rs:
            veto_reasons.append("CAP_EXCEEDED")
        if drag_ratio > self.alpha_max_drag:
            veto_reasons.append("FRICTION_TRAP")
        if e_dp_net <= 0.0:
            veto_reasons.append("NEGATIVE_NET_EV")

        vetoed = len(veto_reasons) > 0
        if vetoed:
            u_score = 0.0
            reason_str = "+".join(veto_reasons)
        else:
            drag_buffer = max(0.0, 1.0 - (drag_ratio / self.alpha_max_drag))
            u_score = (
                0.5 * (feir ** 2)
                * (drag_buffer ** self.drag_penalty_gamma)
                * (e_net_rs / 100.0)
            )
            reason_str = "ACTIVE"

        return ContractEvaluationResult(
            contract_id=spec.contract_id,
            lots=lots,
            quantity=qty,
            capital_outlay_rs=outlay_rs,
            f_stat_pts=f_stat_pts,
            exec_slip_pts=exec_slip_pts,
            e_dp_gross_pts=e_dp_gross,
            e_dp_net_pts=e_dp_net,
            e_net_profit_rs=e_net_rs,
            sigma_p_pts=sigma_p,
            friction_drag_ratio=drag_ratio,
            feir=feir,
            utility_score=u_score,
            vetoed=vetoed,
            veto_reason=reason_str,
        )

    def select_optimal_contract(
        self,
        candidates: List[OptionContractSpec],
        lots: int,
        impulse_params: Dict[str, Any],
    ) -> Optional[ContractEvaluationResult]:
        evaluations = []
        for spec in candidates:
            p = impulse_params[spec.underlying]
            res = self.evaluate_contract(
                spec=spec,
                lots=lots,
                e_df_pts=p["e_df_pts"],
                sigma_f_pts=p["sigma_f_pts"],
                e_div_pts=p["e_div_pts"],
                sigma_iv_pts=p["sigma_iv_pts"],
                rho_f_iv=p.get("rho_f_iv", 0.15),
                horizon_min=p["horizon_min"],
            )
            evaluations.append(res)

        valid = [r for r in evaluations if not r.vetoed]
        if not valid:
            return None
        return max(valid, key=lambda r: r.utility_score)
