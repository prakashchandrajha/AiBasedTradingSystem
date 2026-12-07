"""
kinetic_order_invariant.py -- Closed-Form Kinetic Order Flow & Option Chain Invariant Functional.

Mathematical Formulation:
Quantifies genuine institutional directional impulse versus passive iceberg absorption in O(1) closed form:
1. Panic Buyer / Panic Seller: Aggressive market orders sweeping liquidity with high price displacement.
2. Calm Buyer / Calm Seller: Passive limit order replenishment (iceberg reloading) absorbing aggressive volume with zero displacement.
3. Natural Expiry Propagator: Option kinetic leverage scales naturally as Delta / sqrt(T_years + epsilon) without empirical curve fitting.

Mathematical Invariant:
    K_flow = sign(OFI_z) * sqrt(|OFI_z|) * ((1 + KOBP_aligned) / (1 + rho_hostile)) * (Delta / sqrt(T_years + epsilon))

Where:
- OFI_z: Normalized Order Flow Innovation Z-score.
- KOBP: Kinetic Order Book Pressure (Bid - Ask) / (Bid + Ask) in [-1, +1].
- rho_hostile: Passive replenishment ratio of the opposing book (rho_ask for LONG, rho_bid for SHORT).
- Delta: Analytical option directional sensitivity dPrice/dSpot in [0, 1].
- T_years: Time to expiry in annualized years.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Final

EPSILON_T: Final[float] = 1e-5  # Regularizer preventing zero division on 0-DTE final second


@dataclass(frozen=True, slots=True)
class KineticOrderSignal:
    """Instantaneous closed-form kinetic order flow evaluation output."""
    valid: bool
    score: float
    direction: int  # +1 for BUY/CALL, -1 for SELL/PUT, 0 for NEUTRAL
    regime: str     # "CALM_SELLER_ABSORPTION", "CALM_BUYER_ACCUMULATION", "GENUINE_IGNITION", "NEUTRAL"
    authorized: bool
    rejection_reason: str | None = None


class KineticOrderInvariantEngine:
    """O(1) closed-form kinetic order chain evaluator."""

    @staticmethod
    def evaluate(
        *,
        ofi_z: float,
        kobp: float,
        rho_ask: float,
        rho_bid: float,
        direction: str,
        delta: float,
        time_to_expiry_years: float,
        min_activation_score: float = 2.0,
    ) -> KineticOrderSignal:
        """
        Evaluate Kinetic Order Invariant in O(1) nanosecond arithmetic.
        
        Zero allocations, zero iterative loops.
        """
        try:
            z = float(ofi_z)
            k = max(-1.0, min(1.0, float(kobp)))
            r_ask = max(0.0, float(rho_ask))
            r_bid = max(0.0, float(rho_bid))
            d = abs(float(delta))
            t = max(0.0, float(time_to_expiry_years))
        except (TypeError, ValueError, OverflowError):
            return KineticOrderSignal(
                valid=False,
                score=0.0,
                direction=0,
                regime="INVALID_INPUTS",
                authorized=False,
                rejection_reason="Invalid non-numeric inputs to kinetic order engine",
            )

        if not math.isfinite(z) or not math.isfinite(d):
            return KineticOrderSignal(
                valid=False,
                score=0.0,
                direction=0,
                regime="NON_FINITE_INPUTS",
                authorized=False,
                rejection_reason="Non-finite OFI Z or Delta",
            )

        dir_norm = str(direction).strip().upper()
        if dir_norm not in {"BUY", "SELL", "LONG", "SHORT"}:
            return KineticOrderSignal(
                valid=False,
                score=0.0,
                direction=0,
                regime="INVALID_DIRECTION",
                authorized=False,
                rejection_reason=f"Unrecognized direction: {direction}",
            )

        is_long = dir_norm in {"BUY", "LONG"}
        rho_hostile = r_ask if is_long else r_bid
        signed_dir = 1 if is_long else -1

        # Microstructure Absorption Check:
        # If opposing limit maker replenishes >= 150% of aggressive volume (Calm Seller / Calm Buyer absorption wall)
        if rho_hostile >= 1.50:
            regime = "CALM_SELLER_ABSORPTION" if is_long else "CALM_BUYER_ACCUMULATION"
            return KineticOrderSignal(
                valid=True,
                score=0.0,
                direction=signed_dir,
                regime=regime,
                authorized=False,
                rejection_reason=f"Opposing institutional maker absorption ({regime}, rho={rho_hostile:.2f} >= 1.50)",
            )

        # Scale-Free Closed-Form Invariant Functional
        # Momentum energy: sign(z) * sqrt(|z|)
        # Kinetic book efficiency: (1 + kobp_aligned) / (1 + rho_hostile)
        kobp_aligned = k if is_long else -k
        eff_book = (1.0 + kobp_aligned) / (1.0 + rho_hostile)
        
        # Option kinetic leverage propagator: delta / sqrt(T + eps)
        # Natural expiry scaling: as T -> 0, propagator naturally expands without curve fitting
        time_propagator = d / math.sqrt(t + EPSILON_T)
        
        # Instantaneous closed-form kinetic flow score
        raw_score = math.copysign(math.sqrt(abs(z)), z) * eff_book * min(50.0, time_propagator)
        abs_score = abs(raw_score)

        if abs_score >= min_activation_score and (raw_score * signed_dir) > 0:
            return KineticOrderSignal(
                valid=True,
                score=round(raw_score, 4),
                direction=signed_dir,
                regime="GENUINE_IGNITION",
                authorized=True,
                rejection_reason=None,
            )

        return KineticOrderSignal(
            valid=True,
            score=round(raw_score, 4),
            direction=signed_dir,
            regime="SUB_THRESHOLD_IGNITION",
            authorized=False,
            rejection_reason=f"Kinetic flow impulse {abs_score:.2f} < activation hurdle {min_activation_score:.2f}",
        )
