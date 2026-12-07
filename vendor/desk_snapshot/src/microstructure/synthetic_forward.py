"""Cross-strike Put-Call Parity Synthetic Forward with zero-parameter self-audit."""
from __future__ import annotations

import math
from typing import Any, Mapping, Optional

from src.microstructure.v2_params import (
    HALF_SPREAD_FACTOR,
    MAX_QUOTE_PAIR_SKEW_SEC,
    RISK_FREE_RATE,
)


def _extract_bid_ask_ts(quote: Any) -> Optional[tuple[float, float, Optional[float]]]:
    if not isinstance(quote, Mapping):
        return None
    bid_raw = quote.get("bid")
    ask_raw = quote.get("ask")
    if (bid_raw is None or ask_raw is None) and isinstance(quote.get("depth"), Mapping):
        buys = quote["depth"].get("buy") or []
        sells = quote["depth"].get("sell") or []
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

    ts_raw = quote.get("ts")
    if ts_raw is None:
        ts_raw = quote.get("receipt_ts")
    if ts_raw is None:
        ts_raw = quote.get("exchange_timestamp")
    ts_val: Optional[float] = None
    if ts_raw is not None:
        try:
            cand = float(ts_raw)
            if math.isfinite(cand) and cand > 0.0:
                ts_val = cand
        except (TypeError, ValueError, OverflowError):
            ts_val = None
    return bid, ask, ts_val


def _weighted_median(values: list[float], weights: list[float]) -> Optional[float]:
    if not values or len(values) != len(weights):
        return None
    pairs = sorted(zip(values, weights), key=lambda x: x[0])
    total_w = sum(w for _, w in pairs)
    if total_w <= 0.0 or not math.isfinite(total_w):
        return None
    half_w = HALF_SPREAD_FACTOR * total_w
    cum_w = 0.0
    for idx, (val, w) in enumerate(pairs):
        cum_w += w
        if cum_w >= half_w:
            if cum_w == half_w and idx + 1 < len(pairs):
                return HALF_SPREAD_FACTOR * (val + pairs[idx + 1][0])
            return val
    return pairs[-1][0]


def synthetic_forward(
    strike_quotes: dict,
    r: float = RISK_FREE_RATE,
    tau_years: float = 0.0,
    *,
    max_skew_sec: float = MAX_QUOTE_PAIR_SKEW_SEC,
) -> dict[str, Any]:
    """Compute spread-weighted median Put-Call Parity forward and cross-strike self-audit.

    Args:
        strike_quotes: Mapping {strike: {"CE": quote_dict, "PE": quote_dict}}.
        r: Annualized continuous risk-free rate.
        tau_years: Time to option expiry in years.
        max_skew_sec: Max allowed timestamp difference between CE and PE quote legs.

    Returns:
        {"f_syn": float | None, "n_pairs": int, "max_pair_disagreement": float, "valid": bool}
    """
    if (
        not isinstance(strike_quotes, Mapping)
        or not math.isfinite(r)
        or r < 0.0
        or not math.isfinite(tau_years)
        or tau_years < 0.0
        or not math.isfinite(max_skew_sec)
        or max_skew_sec <= 0.0
    ):
        return {
            "f_syn": None,
            "n_pairs": 0,
            "max_pair_disagreement": float("inf"),
            "noise_bound": 0.0,
            "valid": False,
        }

    df_inv = math.exp(r * tau_years)
    f_vals: list[float] = []
    spreads: list[float] = []
    weights: list[float] = []

    for strike_key, pair in strike_quotes.items():
        if not isinstance(pair, Mapping):
            continue
        try:
            strike = float(strike_key)
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(strike) or strike <= 0.0:
            continue

        ce_parsed = _extract_bid_ask_ts(pair.get("CE"))
        pe_parsed = _extract_bid_ask_ts(pair.get("PE"))
        if ce_parsed is None or pe_parsed is None:
            continue

        cb, ca, cts = ce_parsed
        pb, pa, pts = pe_parsed
        if cts is not None and pts is not None and abs(cts - pts) > max_skew_sec:
            continue

        c_mid = HALF_SPREAD_FACTOR * (cb + ca)
        p_mid = HALF_SPREAD_FACTOR * (pb + pa)
        f_i = strike + df_inv * (c_mid - p_mid)
        if not math.isfinite(f_i) or f_i <= 0.0:
            continue

        pair_spread = (ca - cb) + (pa - pb)
        f_vals.append(f_i)
        spreads.append(pair_spread)
        weights.append(1.0 / max(pair_spread, 1e-6))

    n_pairs = len(f_vals)
    if n_pairs < 2:
        return {
            "f_syn": f_vals[0] if n_pairs == 1 else None,
            "n_pairs": n_pairs,
            "max_pair_disagreement": 0.0 if n_pairs == 1 else float("inf"),
            "noise_bound": spreads[0] * df_inv if n_pairs == 1 else 0.0,
            "valid": False,
        }

    min_idx = min(range(n_pairs), key=f_vals.__getitem__)
    max_idx = max(range(n_pairs), key=f_vals.__getitem__)
    max_disagreement = f_vals[max_idx] - f_vals[min_idx]
    noise_bound = max(1e-9, df_inv * (spreads[min_idx] + spreads[max_idx]))
    f_syn = _weighted_median(f_vals, weights)
    is_valid = f_syn is not None and max_disagreement <= noise_bound

    return {
        "f_syn": f_syn,
        "n_pairs": n_pairs,
        "max_pair_disagreement": max_disagreement,
        "noise_bound": noise_bound,
        "valid": bool(is_valid),
    }
