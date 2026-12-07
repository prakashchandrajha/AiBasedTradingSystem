"""Analytical Phase-Shift Boundary and Dynamic Impulse Ignition Engine for NSE Index Options.

Mathematical Formulation:
  dC_net = Delta * (lambda * I * dt - q * gamma * sigma^2 * dt) + 0.5 * Gamma * sigma^2 * dt

Phase Boundary (Ignition vs Absorption):
  Ignition Ratio R = V_aggressive / D_resting
  Ignition Condition: R >= 1.0 AND Expected Delta_C_net >= statutory_friction_hurdle
  Absorption Veto: R < 1.0 (Resting liquidity absorbs flow; aggressor trapped)
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, Optional, Tuple


@dataclass(frozen=True)
class ImpulsePhaseVerdict:
    phase: str  # "IGNITION", "ABSORPTION", "EXHAUSTION", "NEUTRAL"
    is_ignited: bool
    ignition_ratio: float
    expected_option_move: float
    net_option_edge: float  # Expected move minus friction hurdle
    kyles_lambda: float
    recommended_direction: Optional[str]  # "CE", "PE", or None
    rejection_reason: Optional[str]


class ImpulseIgnitionEngine:
    """Evaluates whether an order book state represents an explosive impulse ignition or a trapped absorption."""

    def __init__(
        self,
        min_ignition_ratio: float = 1.0,
        min_net_option_hurdle_pts: float = 3.5,
        fee_friction_pts: float = 1.0,
        risk_aversion_gamma: float = 0.1,
    ):
        self.min_ignition_ratio = float(min_ignition_ratio)
        self.min_net_option_hurdle_pts = float(min_net_option_hurdle_pts)
        self.fee_friction_pts = float(fee_friction_pts)
        self.risk_aversion_gamma = float(risk_aversion_gamma)

    def evaluate_ignition(
        self,
        direction: str,  # "CE" or "PE"
        underlying_ltp: float,
        best_bid: float,
        best_ask: float,
        bid_qty_top: float,
        ask_qty_top: float,
        recent_trade_volume: float,
        ofi_z: float,
        kobp: float,
        delta: float = 0.55,
        gamma: float = 0.008,
        sigma_per_sec: float = 0.0003,
        dt_horizon_seconds: float = 45.0,
        distance_to_vwap: float = 0.0,
        mm_inventory_skew_q: float = 0.0,
    ) -> ImpulsePhaseVerdict:
        """Evaluate the instantaneous Phase Boundary equation for an option candidate."""
        spread = max(0.05, best_ask - best_bid)

        # 1. Determine resting depth and aggressive volume
        # For a Call (CE), aggressive buyers hit the Ask queue (D_ask)
        # For a Put (PE), aggressive sellers hit the Bid queue (D_bid)
        if direction.upper() in ("CE", "BUY"):
            resting_depth = max(1.0, ask_qty_top)
            # Volume moving in call direction
            aggressive_vol = recent_trade_volume * max(0.0, (1.0 + kobp) / 2.0)
            target_sign = 1.0
        elif direction.upper() in ("PE", "SELL"):
            resting_depth = max(1.0, bid_qty_top)
            # Volume moving in put direction
            aggressive_vol = recent_trade_volume * max(0.0, (1.0 - kobp) / 2.0)
            target_sign = -1.0
        else:
            return ImpulsePhaseVerdict(
                phase="NEUTRAL",
                is_ignited=False,
                ignition_ratio=0.0,
                expected_option_move=0.0,
                net_option_edge=0.0,
                kyles_lambda=0.0,
                recommended_direction=None,
                rejection_reason=f"Invalid direction: {direction}",
            )

        # 2. Compute Kyle's Lambda price impact coefficient (points per unit of volume)
        kyles_lambda = spread / resting_depth

        # 3. Compute Phase-Shift Ignition Ratio: R = V_aggressive / D_resting
        ignition_ratio = aggressive_vol / resting_depth if resting_depth > 0 else 0.0

        # 4. Signed net flow I
        net_flow_I = aggressive_vol * (1.0 if target_sign > 0 else -1.0)

        # 5. Market Maker Inventory Drift (Avellaneda-Stoikov offset)
        # mm_inventory_skew_q in [-1, 1]
        mm_drift = -1.0 * mm_inventory_skew_q * self.risk_aversion_gamma * (sigma_per_sec ** 2) * dt_horizon_seconds

        # 6. Expected underlying index move over dt horizon: dS = lambda * I * dt + mm_drift
        expected_underlying_move = (kyles_lambda * abs(net_flow_I)) + mm_drift

        # 7. Expected option move via Itô lemma: dC = Delta * dS + 0.5 * Gamma * sigma^2 * dt
        gamma_bonus = 0.5 * gamma * ((sigma_per_sec * underlying_ltp) ** 2) * dt_horizon_seconds
        expected_option_move = (abs(delta) * expected_underlying_move) + gamma_bonus

        # 8. Net edge after statutory fees
        net_option_edge = expected_option_move - self.fee_friction_pts

        # 9. Evaluate Phase Boundary Conditions:
        # A) Structural VWAP Runway Guard for Puts
        if direction.upper() in ("PE", "SELL") and distance_to_vwap > 0:
            # If price is above VWAP, ensure distance to VWAP exceeds friction runway (>= 15 pts)
            if distance_to_vwap < 15.0:
                return ImpulsePhaseVerdict(
                    phase="ABSORPTION",
                    is_ignited=False,
                    ignition_ratio=ignition_ratio,
                    expected_option_move=expected_option_move,
                    net_option_edge=net_option_edge,
                    kyles_lambda=kyles_lambda,
                    recommended_direction=direction,
                    rejection_reason=f"Insufficient runway to VWAP: {distance_to_vwap:.1f} pts < 15.0 pts (trampoline danger)",
                )

        # B) Absorption Veto: Aggressive volume fails to overwhelm resting liquidity
        if ignition_ratio < self.min_ignition_ratio:
            return ImpulsePhaseVerdict(
                phase="ABSORPTION",
                is_ignited=False,
                ignition_ratio=ignition_ratio,
                expected_option_move=expected_option_move,
                net_option_edge=net_option_edge,
                kyles_lambda=kyles_lambda,
                recommended_direction=direction,
                rejection_reason=f"Absorption trap: R={ignition_ratio:.2f} < {self.min_ignition_ratio:.2f} (queue absorbs flow)",
            )

        # C) Friction Viability Veto: Expected option move cannot clear friction hurdle
        if expected_option_move < self.min_net_option_hurdle_pts:
            return ImpulsePhaseVerdict(
                phase="EXHAUSTION",
                is_ignited=False,
                ignition_ratio=ignition_ratio,
                expected_option_move=expected_option_move,
                net_option_edge=net_option_edge,
                kyles_lambda=kyles_lambda,
                recommended_direction=direction,
                rejection_reason=f"Exhaustion hurdle: Expected move {expected_option_move:.2f} pts < {self.min_net_option_hurdle_pts:.2f} pts",
            )

        # D) Phase-Shift IGNITION Certified!
        return ImpulsePhaseVerdict(
            phase="IGNITION",
            is_ignited=True,
            ignition_ratio=ignition_ratio,
            expected_option_move=expected_option_move,
            net_option_edge=net_option_edge,
            kyles_lambda=kyles_lambda,
            recommended_direction=direction,
            rejection_reason=None,
        )
