"""
trailing_cushion.py
Deterministic, zero-heap O(1) Universal Volatility-Scaled Trailing Cushion & Monotonic Ratchet (Question 5).

Eliminates:
1. Premature breakeven strangulation in the negative-expectancy bleed zone (MFE < MFE_arm).
2. Discontinuous step-function trail jumps via continuous 4-tier monotonic compression curve c_m.
3. Over-tightening during healthy Poisson order book reloads via Q1 survival factor coupling psi_surv.
"""
from __future__ import annotations

import math
from typing import Tuple


def evaluate_trailing_stop_q5(
    p_entry: float,
    p_peak: float,
    prev_stop: float,
    atr_opt: float,
    spread: float,
    phi_re: float = 0.50,
    lambda_pin: float = 0.0,
    is_banknifty: bool = False,
    tick_size: float = 0.05,
    is_runner: bool = False,
    runner_floor: float = 0.0,
    is_sell: bool = False,
) -> Tuple[float, float, int, float]:
    """
    O(1) zero-allocation 4-Tier Volatility-Scaled Trailing Cushion & Monotonic Ratchet.
    Includes Tier 5 Dedicated Trend Runner mode for multi-lot campaign execution.
    Supports both BUY (long) and SELL (short) directions symmetrically.
    Returns: (ratcheted_stop_price, omega_cushion_pts, active_tier_int, mfe_arm_pts)
    """
    lot_size: float = 30.0 if is_banknifty else 65.0
    d_floor: float = 3.50 if is_banknifty else 1.50
    atr_floor: float = 4.0 * tick_size
    safe_atr: float = atr_opt if atr_opt > atr_floor else atr_floor
    safe_sp: float = spread if spread > tick_size else tick_size

    dp_stat: float = (47.20 / lot_size) + 0.002370868 * p_entry
    d_stop_init: float = 0.60 * safe_atr
    spread_stop: float = 2.5 * safe_sp
    if spread_stop > d_stop_init:
        d_stop_init = spread_stop
    if d_floor > d_stop_init:
        d_stop_init = d_floor

    if is_sell:
        p_sl_init: float = round(math.ceil((p_entry + d_stop_init - 1e-9) / tick_size) * tick_size, 2)
        peak_move: float = p_entry - p_peak
    else:
        p_sl_init: float = round(math.floor((p_entry - d_stop_init + 1e-9) / tick_size) * tick_size, 2)
        peak_move: float = p_peak - p_entry

    mfe: float = peak_move if peak_move > 0.0 else 0.0
    r_arm: float = 0.85 if is_banknifty else 0.80
    r_arm_distance = r_arm * d_stop_init
    friction_arm_distance = dp_stat + 2.0 * safe_sp
    # First-Principles HJB critical stopping threshold:
    # Requires MFE to exceed statutory friction drag + bid-ask crossing + Brownian noise floor.
    # Scale-free and universal across any instrument (NIFTY, BANKNIFTY, SENSEX, etc.)
    hjb_mfe_crit: float = dp_stat + max(2.5 * safe_sp, 0.45 * safe_atr)
    mfe_arm: float = max(r_arm_distance, friction_arm_distance, hjb_mfe_crit)

    # Tier 5: Dedicated Open-Ended Trend Runner (Multi-Lot Campaign Mode)
    # T1 has already harvested profit covering friction. The runner trails with a wide
    # 3x thermal noise breathing cushion anchored to the pooled cash-lock floor.
    if is_runner:
        omega_thermal: float = max(2.5 * safe_sp, 3.50 if is_banknifty else 1.20)
        omega_runner: float = max(3.0 * omega_thermal, 0.45 * mfe, 0.60 * safe_atr)
        eff_floor: float = runner_floor if runner_floor > 0.0 else p_entry
        delta_noise_runner: float = max(2.5 * safe_sp, 0.45 * safe_atr, 10.0 * tick_size)

        if not is_sell:
            raw_stop_runner: float = p_peak - omega_runner
            if mfe >= 2.5 * delta_noise_runner:
                locked_pts_r: float = max(dp_stat + safe_sp + tick_size, 0.50 * (mfe - delta_noise_runner))
                eff_floor = max(eff_floor, p_entry + locked_pts_r)
            raw_stop_runner = max(raw_stop_runner, eff_floor)
            quant_stop_r: float = round(math.floor((raw_stop_runner + 1e-9) / tick_size) * tick_size, 2)
            final_stop_r: float = max(prev_stop, quant_stop_r) if prev_stop > 0.0 else quant_stop_r
        else:
            raw_stop_runner = p_peak + omega_runner
            if mfe >= 2.5 * delta_noise_runner:
                locked_pts_r = max(dp_stat + safe_sp + tick_size, 0.50 * (mfe - delta_noise_runner))
                eff_floor = min(eff_floor, p_entry - locked_pts_r)
            raw_stop_runner = min(raw_stop_runner, eff_floor)
            quant_stop_r = round(math.ceil((raw_stop_runner - 1e-9) / tick_size) * tick_size, 2)
            final_stop_r = min(prev_stop, quant_stop_r) if prev_stop > 0.0 else quant_stop_r

        return round(final_stop_r, 2), round(omega_runner, 2), 5, round(mfe_arm, 2)

    # Tier 0: Unarmed (strictly forbidden from moving above initial stop loss)
    if mfe < mfe_arm:
        omega: float = mfe + d_stop_init
        if not is_sell:
            stop_0: float = max(prev_stop, p_sl_init) if prev_stop > 0.0 else p_sl_init
        else:
            stop_0 = min(prev_stop, p_sl_init) if prev_stop > 0.0 else p_sl_init
        return round(stop_0, 2), round(omega, 2), 0, round(mfe_arm, 2)

    m: float = mfe / safe_atr
    m_arm: float = mfe_arm / safe_atr

    # Microstructural survival factor psi_surv in [0, 1]
    phi_crit: float = -0.05
    if phi_re <= phi_crit:
        psi_surv: float = 0.0
    else:
        norm_phi: float = (phi_re - phi_crit) / (1.0 - phi_crit)
        if norm_phi > 1.0:
            norm_phi = 1.0
        psi_surv = (norm_phi ** 1.5) / (1.0 + lambda_pin * lambda_pin)

    if m < 1.25:
        tier: int = 1
        tier_span = 1.25 - m_arm
        if tier_span < 1e-6:
            tier_span = 1e-6
        u: float = (m - m_arm) / tier_span
        if u < 0.0:
            u = 0.0
        elif u > 1.0:
            u = 1.0
        c_m: float = 0.52 - 0.10 * u
        friction_safe = dp_stat + safe_sp + 2.0 * tick_size
        tier1_cushion = mfe - friction_safe
        tier1_scaled = c_m * mfe
        omega_base: float = tier1_cushion if tier1_cushion < tier1_scaled else tier1_scaled
    elif m < 2.00:
        tier = 2
        u = (m - 1.25) / 0.75
        c_m = 0.42 - 0.12 * u
        tier2_scaled = c_m * mfe
        tier2_cap = 0.75 * safe_atr
        omega_base = tier2_scaled if tier2_scaled < tier2_cap else tier2_cap
    elif m < 3.00:
        tier = 3
        u = m - 2.00
        c_m = 0.30 - 0.10 * u
        tier3_scaled = c_m * mfe
        tier3_cap = 0.65 * safe_atr
        omega_base = tier3_scaled if tier3_scaled < tier3_cap else tier3_cap
    else:
        tier = 4
        c_m = max(0.08, 0.20 * math.exp(-0.45 * (m - 3.00)))
        tier4_scaled = c_m * mfe
        tier4_cap = 0.50 * safe_atr
        omega_base = tier4_scaled if tier4_scaled < tier4_cap else tier4_cap

    sp_floor_candidate = psi_surv * safe_sp + (1.0 - psi_surv) * tick_size
    sp_floor: float = sp_floor_candidate if sp_floor_candidate > tick_size else tick_size
    omega = sp_floor + (0.35 + 0.65 * psi_surv) * max(0.0, omega_base - sp_floor)
    omega_cap = mfe - (dp_stat + tick_size)

    # Universal scale-free volatility & noise-scaled breathing cushion to avoid premature strangulation:
    # A scalping option stop must never be crushed below the physical Brownian noise floor of the contract
    # during healthy order flow (psi_surv > 0), while clamping tightly during structural exhaustion (psi_surv -> 0).
    noise_floor: float = (0.35 + 0.50 * psi_surv) * safe_atr
    spread_floor: float = 3.5 * safe_sp
    tick_floor: float = 15.0 * tick_size
    breath_target: float = max(noise_floor, spread_floor, tick_floor)
    if tier <= 2:
        target_cushion = max(omega, min(breath_target, omega_cap))
        omega = max(target_cushion, tick_size)
    else:
        omega = omega if omega < omega_cap else omega_cap
        omega = omega if omega > tick_size else tick_size

    # Scale-invariant Brownian noise floor
    delta_noise: float = max(3.5 * safe_sp, 0.85 * safe_atr, 15.0 * tick_size)

    if not is_sell:
        raw_stop: float = p_peak - omega
        quant_stop: float = round(math.floor((raw_stop + 1e-9) / tick_size) * tick_size, 2)
        if mfe >= 2.5 * delta_noise:
            locked_pts: float = max(dp_stat + safe_sp + tick_size, 0.50 * (mfe - delta_noise))
            lock_floor: float = p_entry + locked_pts
            lock_floor_quant: float = round(math.floor((lock_floor + 1e-9) / tick_size) * tick_size, 2)
            quant_stop = max(quant_stop, lock_floor_quant)
        final_stop: float = max(prev_stop, quant_stop) if prev_stop > 0.0 else quant_stop
    else:
        raw_stop = p_peak + omega
        quant_stop = round(math.ceil((raw_stop - 1e-9) / tick_size) * tick_size, 2)
        if mfe >= 2.5 * delta_noise:
            locked_pts = max(dp_stat + safe_sp + tick_size, 0.50 * (mfe - delta_noise))
            lock_floor = p_entry - locked_pts
            lock_floor_quant = round(math.ceil((lock_floor - 1e-9) / tick_size) * tick_size, 2)
            quant_stop = min(quant_stop, lock_floor_quant)
        final_stop = min(prev_stop, quant_stop) if prev_stop > 0.0 else quant_stop

    return round(final_stop, 2), round(omega, 2), tier, round(mfe_arm, 2)

