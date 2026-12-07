"""Standalone fee- and L1-L5 depth-aware option strike cost-utility selector.

Given an explicit caller-supplied `direction` and `expected_move_pts`, ranks all
live strikes on the target side (CE for bullish, PE for bearish) by:

    utility = (abs(delta) * abs(expected_move_pts) + 0.5 * gamma * expected_move_pts^2) * qty - total_cost

where `total_cost` combines:
  1. Full L1-L5 ask sweep entry cost (`vwap_exec - mid0`) * qty
  2. Half-spread exit cost (`0.5 * (ask0 - bid0)`) * qty
  3. Exact statutory buy + sell F&O fees via `TradingCalcy.calculate_fo_leg_fees`

Never estimates direction or move size itself and is not wired into autonomous
alert generation.
"""
from __future__ import annotations

import math
from typing import Any, Mapping, Optional

from src.math.greeks import GreeksCalculator
from src.math.trading_calcy import TradingCalcy
from src.microstructure.v2_params import HALF_SPREAD_FACTOR, RISK_FREE_RATE
from src.scanner.microstructure import calculate_execution_impact


def _normalize_side(direction: str) -> str:
    d = str(direction or "").strip().upper()
    if d in {"BUY", "UP", "LONG", "CE", "CALL", "BULLISH"}:
        return "CE"
    if d in {"SELL", "DOWN", "SHORT", "PE", "PUT", "BEARISH"}:
        return "PE"
    raise ValueError(f"Unrecognized direction {direction!r}; expected BUY/CE or SELL/PE")


def _build_depth(q: Mapping[str, Any]) -> Optional[dict[str, list[dict[str, float]]]]:
    raw_depth = q.get("depth")
    if isinstance(raw_depth, Mapping):
        buys = raw_depth.get("buy") or []
        sells = raw_depth.get("sell") or []
        if buys and sells:
            return {"buy": list(buys)[:5], "sell": list(sells)[:5]}
    try:
        bid = float(q.get("bid"))
        ask = float(q.get("ask"))
        bid_qty = float(q.get("bid_qty", 0.0) or 0.0)
        ask_qty = float(q.get("ask_qty", 0.0) or 0.0)
    except (TypeError, ValueError, OverflowError):
        return None
    if not (math.isfinite(bid) and math.isfinite(ask)) or bid <= 0.0 or ask < bid:
        return None
    if not (math.isfinite(bid_qty) and math.isfinite(ask_qty)) or bid_qty <= 0.0 or ask_qty <= 0.0:
        return None
    return {
        "buy": [{"price": bid, "quantity": bid_qty}],
        "sell": [{"price": ask, "quantity": ask_qty}],
    }


def _count_levels_used(levels: list[Mapping[str, Any]], qty: int) -> int:
    rem = float(qty)
    used = 0
    for lvl in levels[:5]:
        try:
            q_lvl = float(lvl.get("quantity") or 0.0)
        except (TypeError, ValueError, OverflowError):
            continue
        if q_lvl <= 0.0:
            continue
        used += 1
        rem -= q_lvl
        if rem <= 0.0:
            break
    return max(1, used)


def _default_lot_size(q: Mapping[str, Any], key: Any) -> int:
    raw = q.get("lot_size")
    if raw is not None and not isinstance(raw, bool):
        try:
            val = int(raw)
            if val > 0:
                return val
        except (TypeError, ValueError):
            pass
    sym_text = str(q.get("tradingsymbol") or q.get("underlying") or key or "").upper()
    if "BANKNIFTY" in sym_text:
        return 30
    return 65


def rank_strikes(
    direction: str,
    chain_snapshot: dict,
    forward: float,
    tau_years: float,
    lots: int,
    expected_move_pts: float,
    *,
    r: float = RISK_FREE_RATE,
) -> list[dict[str, Any]]:
    """Rank live option strikes by L1-L5 swept & statutory fee-adjusted utility.

    Args:
        direction: Bullish ('CE'/'BUY'/'UP') or bearish ('PE'/'SELL'/'DOWN').
        chain_snapshot: Mapping {symbol_or_key: quote_dict} containing live option quotes/depth.
        forward: Validated carry-free forward (e.g. `F_syn`) anchored for this option expiry.
        tau_years: Time to option expiry in years (> 0).
        lots: Requested whole lot count (> 0).
        expected_move_pts: Caller-supplied expected index move in points.
        r: Annualized risk-free rate (default matching GreeksCalculator).

    Returns:
        List of ranked strike evaluation dicts sorted by feasibility first, then
        descending net utility (INR).
    """
    target_side = _normalize_side(direction)
    if not isinstance(chain_snapshot, Mapping):
        raise ValueError("chain_snapshot must be a mapping")
    if not math.isfinite(forward) or forward <= 0.0:
        raise ValueError("forward must be positive and finite")
    if not math.isfinite(tau_years) or tau_years <= 0.0:
        raise ValueError("tau_years must be positive and finite")
    if isinstance(lots, bool) or not isinstance(lots, int) or lots <= 0:
        raise ValueError("lots must be a positive integer")
    if not math.isfinite(expected_move_pts):
        raise ValueError("expected_move_pts must be finite")
    if not math.isfinite(r) or r < 0.0:
        raise ValueError("r must be finite and non-negative")

    spot_equiv = float(forward) * math.exp(-r * float(tau_years))
    abs_move = abs(float(expected_move_pts))
    results: list[dict[str, Any]] = []

    for key, q in chain_snapshot.items():
        if not isinstance(q, Mapping):
            continue
        opt_type = str(q.get("option_type") or "").strip().upper()
        if not opt_type:
            k_str = str(key).upper()
            if k_str.endswith("CE"):
                opt_type = "CE"
            elif k_str.endswith("PE"):
                opt_type = "PE"
        if opt_type != target_side:
            continue

        try:
            strike = float(q.get("strike"))
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(strike) or strike <= 0.0:
            continue

        lot_size = _default_lot_size(q, key)
        qty = lots * lot_size
        tick_size = TradingCalcy.get_tick_size(1.0, "OPT")
        if q.get("tick_size") is not None:
            try:
                t_val = float(q["tick_size"])
                if math.isfinite(t_val) and t_val > 0.0:
                    tick_size = t_val
            except (TypeError, ValueError, OverflowError):
                pass

        depth = _build_depth(q)
        tradingsymbol = str(q.get("tradingsymbol") or key)
        if depth is None:
            results.append(
                {
                    "tradingsymbol": tradingsymbol,
                    "strike": strike,
                    "option_type": opt_type,
                    "lots": lots,
                    "lot_size": lot_size,
                    "qty": qty,
                    "feasible": False,
                    "infeasible_reason": "INVALID_OR_MISSING_DEPTH",
                    "utility": None,
                }
            )
            continue

        bid0 = float(depth["buy"][0].get("price") or 0.0)
        ask0 = float(depth["sell"][0].get("price") or 0.0)
        if not (math.isfinite(bid0) and math.isfinite(ask0)) or bid0 <= 0.0 or ask0 < bid0:
            results.append(
                {
                    "tradingsymbol": tradingsymbol,
                    "strike": strike,
                    "option_type": opt_type,
                    "lots": lots,
                    "lot_size": lot_size,
                    "qty": qty,
                    "feasible": False,
                    "infeasible_reason": "CROSSED_OR_ZERO_L1",
                    "utility": None,
                }
            )
            continue

        mid0 = HALF_SPREAD_FACTOR * (bid0 + ask0)
        spread0 = ask0 - bid0
        l1_ask_qty = float(depth["sell"][0].get("quantity") or 0.0)
        l5_ask_qty = sum(float(lvl.get("quantity") or 0.0) for lvl in depth["sell"][:5])

        impact = calculate_execution_impact(depth, "BUY", qty)
        if impact is None or not impact.get("complete"):
            results.append(
                {
                    "tradingsymbol": tradingsymbol,
                    "strike": strike,
                    "option_type": opt_type,
                    "lots": lots,
                    "lot_size": lot_size,
                    "qty": qty,
                    "bid": bid0,
                    "ask": ask0,
                    "mid": mid0,
                    "l1_ask_qty": l1_ask_qty,
                    "l5_ask_qty": l5_ask_qty,
                    "feasible": False,
                    "infeasible_reason": "INSUFFICIENT_L5_DEPTH",
                    "utility": None,
                }
            )
            continue

        iv = GreeksCalculator.implied_volatility(
            market_price=mid0,
            spot=spot_equiv,
            strike=strike,
            time_to_expiry_years=tau_years,
            option_type=opt_type,
            risk_free_rate=r,
            forward=forward,
        )
        if iv is None or not math.isfinite(iv) or iv <= 0.0:
            results.append(
                {
                    "tradingsymbol": tradingsymbol,
                    "strike": strike,
                    "option_type": opt_type,
                    "lots": lots,
                    "lot_size": lot_size,
                    "qty": qty,
                    "bid": bid0,
                    "ask": ask0,
                    "mid": mid0,
                    "l1_ask_qty": l1_ask_qty,
                    "l5_ask_qty": l5_ask_qty,
                    "feasible": False,
                    "infeasible_reason": "UNINVERTIBLE_IV",
                    "utility": None,
                }
            )
            continue

        greeks = GreeksCalculator.calculate_greeks(
            spot=spot_equiv,
            strike=strike,
            time_to_expiry_years=tau_years,
            risk_free_rate=r,
            volatility=iv,
            option_type=opt_type,
            forward=forward,
        )

        vwap_entry = float(impact["vwap_exec"])
        exit_px_ref = max(tick_size, bid0)
        entry_sweep_cost_rs = (vwap_entry - mid0) * qty
        half_spread_exit_rs = HALF_SPREAD_FACTOR * spread0 * qty
        exec_slippage_rs = entry_sweep_cost_rs + half_spread_exit_rs

        buy_fees = TradingCalcy.calculate_fo_leg_fees(vwap_entry, qty, "BUY", "OPT")
        sell_fees = TradingCalcy.calculate_fo_leg_fees(exit_px_ref, qty, "SELL", "OPT")
        statutory_fees_rs = float(buy_fees["total_friction"]) + float(sell_fees["total_friction"])
        total_cost = statutory_fees_rs + exec_slippage_rs

        delta_val = float(greeks.delta)
        gamma_val = float(greeks.gamma)
        signed_move = abs_move if opt_type == "CE" else -abs_move
        expected_delta_rs = (delta_val * signed_move) * qty
        expected_gamma_rs = (HALF_SPREAD_FACTOR * gamma_val * (abs_move ** 2)) * qty
        expected_gross_rs = expected_delta_rs + expected_gamma_rs
        utility = expected_gross_rs - total_cost

        results.append(
            {
                "tradingsymbol": tradingsymbol,
                "strike": strike,
                "option_type": opt_type,
                "lots": lots,
                "lot_size": lot_size,
                "qty": qty,
                "bid": round(bid0, 4),
                "ask": round(ask0, 4),
                "mid": round(mid0, 4),
                "spread": round(spread0, 4),
                "l1_ask_qty": l1_ask_qty,
                "l5_ask_qty": l5_ask_qty,
                "vwap_entry": round(vwap_entry, 4),
                "levels_used": _count_levels_used(depth["sell"], qty),
                "iv": round(iv, 6),
                "delta": round(delta_val, 6),
                "gamma": round(gamma_val, 8),
                "expected_delta_rs": round(expected_delta_rs, 2),
                "expected_gamma_rs": round(expected_gamma_rs, 2),
                "expected_gross_rs": round(expected_gross_rs, 2),
                "entry_sweep_cost_rs": round(entry_sweep_cost_rs, 2),
                "half_spread_exit_rs": round(half_spread_exit_rs, 2),
                "exec_slippage_rs": round(exec_slippage_rs, 2),
                "brokerage_rs": round(float(buy_fees["brokerage"]) + float(sell_fees["brokerage"]), 2),
                "stt_rs": round(float(buy_fees["stt"]) + float(sell_fees["stt"]), 2),
                "exchange_txn_rs": round(
                    float(buy_fees["exchange_txn_charge"]) + float(sell_fees["exchange_txn_charge"]), 2
                ),
                "sebi_rs": round(float(buy_fees["sebi_charges"]) + float(sell_fees["sebi_charges"]), 2),
                "stamp_duty_rs": round(float(buy_fees["stamp_duty"]) + float(sell_fees["stamp_duty"]), 2),
                "gst_rs": round(float(buy_fees["gst"]) + float(sell_fees["gst"]), 2),
                "statutory_fees_rs": round(statutory_fees_rs, 2),
                "total_cost": round(total_cost, 2),
                "capital_outlay_rs": round(vwap_entry * qty, 2),
                "utility": round(utility, 2),
                "feasible": True,
                "infeasible_reason": None,
            }
        )

    results.sort(
        key=lambda item: (
            0 if item["feasible"] else 1,
            -(float(item["utility"]) if item["utility"] is not None else -1e18),
            abs(float(item["strike"]) - float(forward)),
        )
    )
    return results
