"""
t1_cash_lock.py
Deterministic, zero-heap O(1) Tranche 1 (T1) Guaranteed Cash-Lock Target Operator (Question 6).

Eliminates:
1. Multi-order campaign friction bleed: accounts for 3 executed orders (1 Buy Entry + 1 T1 Exit + 1 Runner Stop Exit) = Rs 70.80 fixed brokerage.
2. Under-hedged runner slippage: incorporates worst-case market-sweep fill degradation on runner stopouts.
3. Tax deficit on profit tranche: divides by (1 - alpha_sell) to cover statutory exit taxes on the T1 gain itself.
"""
from __future__ import annotations

import math
from typing import Tuple

C_FIXED_3_ORDERS: float = 70.80
ALPHA_BUY_Q6: float = 0.000450434
ALPHA_SELL_Q6: float = 0.001920434
ALPHA_SUM_Q6: float = 0.002370868


def compute_t1_cash_lock_target(
    p_entry: float,
    n_lots: int,
    spread: float = 0.05,
    n_t1_lots: int = 1,
    is_banknifty: bool = False,
    tick_size: float = 0.05
) -> Tuple[float, float, float, float]:
    """
    O(1) zero-allocation Tranche 1 Guaranteed Cash-Lock Horizon.
    Returns: (p_t1_target, delta_p_t1_pts, total_campaign_friction_rs, worst_case_net_pnl_rs)
    """
    if n_lots < 2 or n_t1_lots < 1 or n_t1_lots >= n_lots or p_entry <= 0.0:
        return p_entry, 0.0, 0.0, 0.0

    lot_size: float = 30.0 if is_banknifty else 65.0
    n_run: int = n_lots - n_t1_lots
    s_slip: float = max(spread, 0.15 if is_banknifty else 0.10)
    min_excursion: float = 4.50 if is_banknifty else 2.00

    tax_and_fixed_pts: float = (
        (C_FIXED_3_ORDERS / (n_t1_lots * lot_size))
        + (float(n_lots) / float(n_t1_lots)) * p_entry * ALPHA_SUM_Q6
    ) / (1.0 - ALPHA_SELL_Q6)

    slip_pts: float = (float(n_run) / float(n_t1_lots)) * s_slip
    dp_raw: float = tax_and_fixed_pts + slip_pts
    dp_exact: float = max(dp_raw, min_excursion)

    dp_t1: float = round(math.ceil((dp_exact - 1e-12) / tick_size) * tick_size, 2)
    p_t1: float = round(p_entry + dp_t1, 2)

    # Exact verification of worst-case net campaign PnL
    buy_turnover: float = p_entry * n_lots * lot_size
    sell_t1_turnover: float = p_t1 * n_t1_lots * lot_size
    sell_runner_turnover: float = (p_entry - s_slip) * n_run * lot_size

    gross_pnl: float = (sell_t1_turnover + sell_runner_turnover) - buy_turnover
    total_friction: float = (
        C_FIXED_3_ORDERS
        + (ALPHA_BUY_Q6 * buy_turnover)
        + (ALPHA_SELL_Q6 * (sell_t1_turnover + sell_runner_turnover))
    )
    worst_case_net_pnl: float = round(gross_pnl - total_friction, 2)

    return p_t1, dp_t1, round(total_friction, 2), worst_case_net_pnl
