"""RESEARCH-ONLY / NOT A SIGNAL.

Cross-chain Black-76 delta-weighted signed aggressor flow across live strikes.
Closed under Phase 0 falsification (docs/research/v2_preregistration.md Section 8):
do NOT wire into live or paper directional alpha generation.
"""
from __future__ import annotations

import math
from typing import Any, Mapping, Optional

from src.math.greeks import GreeksCalculator
from src.math.shadow_observables import calculate_black76_delta_vega
from src.microstructure.aggressor_volume import signed_aggressor_volume
from src.microstructure.v2_params import HALF_SPREAD_FACTOR, RISK_FREE_RATE


def _mid_from_quote(q: Any) -> Optional[float]:
    if not isinstance(q, Mapping):
        return None
    bid_raw = q.get("bid")
    ask_raw = q.get("ask")
    if (bid_raw is None or ask_raw is None) and isinstance(q.get("depth"), Mapping):
        buys = q["depth"].get("buy") or []
        sells = q["depth"].get("sell") or []
        if buys and sells and isinstance(buys[0], Mapping) and isinstance(sells[0], Mapping):
            bid_raw = buys[0].get("price")
            ask_raw = sells[0].get("price")
    try:
        bid = float(bid_raw)
        ask = float(ask_raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if not (math.isfinite(bid) and math.isfinite(ask)) or bid <= 0.0 or ask < bid:
        return None
    return HALF_SPREAD_FACTOR * (bid + ask)


def chain_net_delta_flow(
    chain_snapshot: dict,
    prev_chain_snapshot: dict,
    forward: float,
    tau_years: float,
    *,
    r: float = RISK_FREE_RATE,
) -> dict[str, Any]:
    """RESEARCH-ONLY / NOT A SIGNAL: ChainNetDeltaFlow metric across CE and PE strikes.

    Evaluated in Phase 0 and closed as NO-GO for sub-minute directional entry
    (degenerates to L1 quote-rule sign with zero post-60s conviction scaling).
    """
    if (
        not isinstance(chain_snapshot, Mapping)
        or not isinstance(prev_chain_snapshot, Mapping)
        or not math.isfinite(forward)
        or forward <= 0.0
        or not math.isfinite(tau_years)
        or tau_years <= 0.0
        or not math.isfinite(r)
        or r < 0.0
    ):
        return {
            "net_delta_flow": 0.0,
            "gross_abs_delta_flow": 0.0,
            "ce_delta_flow": 0.0,
            "pe_delta_flow": 0.0,
            "per_strike": {},
            "leading_strike": None,
            "n_contracts": 0,
            "valid": False,
        }

    spot_equiv = forward * math.exp(-r * tau_years)
    net_delta_flow = 0.0
    gross_abs_delta_flow = 0.0
    ce_delta_flow = 0.0
    pe_delta_flow = 0.0
    per_strike: dict[Any, dict[str, Any]] = {}
    leading_strike: Any = None
    leading_abs = 0.0
    n_contracts = 0

    for key, curr_q in chain_snapshot.items():
        prev_q = prev_chain_snapshot.get(key)
        if not isinstance(curr_q, Mapping) or not isinstance(prev_q, Mapping):
            continue

        opt_type = str(curr_q.get("option_type") or "").strip().upper()
        if opt_type not in {"CE", "PE"}:
            continue
        try:
            strike = float(curr_q.get("strike"))
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(strike) or strike <= 0.0:
            continue

        mid = _mid_from_quote(curr_q)
        if mid is None:
            continue

        iv = GreeksCalculator.implied_volatility(
            market_price=mid,
            spot=spot_equiv,
            strike=strike,
            time_to_expiry_years=tau_years,
            option_type=opt_type,
            risk_free_rate=r,
            forward=forward,
        )
        if iv is None or not math.isfinite(iv) or iv <= 0.0:
            continue

        greeks = calculate_black76_delta_vega(
            forward=forward,
            strike=strike,
            time_to_expiry_years=tau_years,
            volatility=iv,
            option_type=opt_type,
            risk_free_rate=r,
        )
        if greeks is None:
            continue
        delta_k, _ = greeks

        aggr = signed_aggressor_volume(prev_q, curr_q)
        signed_vol = float(aggr["signed_vol"])
        delta_flow = delta_k * signed_vol
        abs_df = abs(delta_flow)

        n_contracts += 1
        net_delta_flow += delta_flow
        gross_abs_delta_flow += abs_df
        if opt_type == "CE":
            ce_delta_flow += delta_flow
        else:
            pe_delta_flow += delta_flow

        per_strike[key] = {
            "strike": strike,
            "option_type": opt_type,
            "delta": delta_k,
            "iv": iv,
            "signed_vol": signed_vol,
            "delta_flow": delta_flow,
            "classification": aggr["classification"],
        }
        if abs_df > leading_abs:
            leading_abs = abs_df
            leading_strike = key

    return {
        "net_delta_flow": net_delta_flow,
        "gross_abs_delta_flow": gross_abs_delta_flow,
        "ce_delta_flow": ce_delta_flow,
        "pe_delta_flow": pe_delta_flow,
        "per_strike": per_strike,
        "leading_strike": leading_strike,
        "n_contracts": n_contracts,
        "valid": n_contracts > 0,
    }
