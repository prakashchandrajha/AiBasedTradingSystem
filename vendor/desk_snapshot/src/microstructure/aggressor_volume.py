"""RESEARCH-ONLY / NOT A SIGNAL.

Quantization-safe signed aggressor volume estimator for ~0.7s conflated snapshots.
On real Zerodha 2-decimal ATP feeds, 99.981% of intraday non-zero option intervals
exceed the rounding noise bound and fall back to the L1 quote rule (Phase 0 Section 8).
"""
from __future__ import annotations

import math
from typing import Any, Mapping, Optional

from src.math.trading_calcy import TradingCalcy
from src.microstructure.v2_params import (
    ATP_DECIMAL_HALF_ULP,
    HALF_SPREAD_FACTOR,
)


def _extract_quote_vol(snap: Any) -> Optional[dict[str, float]]:
    if not isinstance(snap, Mapping):
        return None
    bid_raw = snap.get("bid")
    ask_raw = snap.get("ask")
    if (bid_raw is None or ask_raw is None) and isinstance(snap.get("depth"), Mapping):
        buys = snap["depth"].get("buy") or []
        sells = snap["depth"].get("sell") or []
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

    vol_raw = snap.get("volume_traded")
    if vol_raw is None:
        vol_raw = snap.get("volume")
    try:
        vol = float(vol_raw) if vol_raw is not None else 0.0
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(vol) or vol < 0.0:
        return None

    atp_raw = snap.get("average_traded_price")
    if atp_raw is None:
        atp_raw = snap.get("atp")
    atp: Optional[float] = None
    if atp_raw is not None:
        try:
            a_val = float(atp_raw)
            if math.isfinite(a_val) and a_val > 0.0:
                atp = a_val
        except (TypeError, ValueError, OverflowError):
            atp = None

    ltp_raw = snap.get("last_price")
    ltp: Optional[float] = None
    if ltp_raw is not None:
        try:
            l_val = float(ltp_raw)
            if math.isfinite(l_val) and l_val > 0.0:
                ltp = l_val
        except (TypeError, ValueError, OverflowError):
            ltp = None

    tick_raw = snap.get("tick_size")
    tick_size = TradingCalcy.get_tick_size(bid, "OPT")
    if tick_raw is not None:
        try:
            t_val = float(tick_raw)
            if math.isfinite(t_val) and t_val > 0.0:
                tick_size = t_val
        except (TypeError, ValueError, OverflowError):
            pass

    return {
        "bid": bid,
        "ask": ask,
        "vol": vol,
        "atp": atp if atp is not None else -1.0,
        "ltp": ltp if ltp is not None else -1.0,
        "tick_size": tick_size,
    }


def _classify_price_in_book(price: float, prev_bid: float, prev_ask: float) -> tuple[float, str]:
    if price >= prev_ask:
        return 1.0, "ASK"
    if price <= prev_bid:
        return -1.0, "BID"
    spread = prev_ask - prev_bid
    if spread <= 0.0:
        return 0.0, "MID"
    mid = HALF_SPREAD_FACTOR * (prev_bid + prev_ask)
    frac = (price - mid) / (HALF_SPREAD_FACTOR * spread)
    frac = max(-1.0, min(1.0, frac))
    return frac, "INTERP"


def signed_aggressor_volume(prev_snap: dict, curr_snap: dict) -> dict[str, Any]:
    """RESEARCH-ONLY / NOT A SIGNAL: Signed aggressor volume reconstruction.

    Not a live trading signal; 99.981% of intraday non-zero option intervals fall
    back to the L1 quote rule due to 2-decimal ATP rounding noise on Zerodha feeds.
    """
    p0 = _extract_quote_vol(prev_snap)
    p1 = _extract_quote_vol(curr_snap)
    if p0 is None or p1 is None:
        return {
            "signed_vol": 0.0,
            "p_interval": None,
            "classification": "INVALID_INPUT",
            "confidence": 0.0,
        }

    v0 = p0["vol"]
    v1 = p1["vol"]
    dv = v1 - v0
    if not math.isfinite(dv) or dv <= 0.0:
        return {
            "signed_vol": 0.0,
            "p_interval": None,
            "classification": "ZERO_FLOW",
            "confidence": 0.0,
        }

    prev_bid = p0["bid"]
    prev_ask = p0["ask"]
    spread = prev_ask - prev_bid
    noise_budget = HALF_SPREAD_FACTOR * max(spread, p0["tick_size"])

    atp0 = p0["atp"]
    atp1 = p1["atp"]
    if atp0 > 0.0 and atp1 > 0.0:
        eps_p = ATP_DECIMAL_HALF_ULP * (v1 + v0) / dv
        p_interval = (atp1 * v1 - atp0 * v0) / dv
        lo_plausible = HALF_SPREAD_FACTOR * prev_bid
        hi_plausible = (1.0 + HALF_SPREAD_FACTOR) * prev_ask
        if (
            math.isfinite(p_interval)
            and eps_p <= noise_budget
            and lo_plausible <= p_interval <= hi_plausible
        ):
            frac, band = _classify_price_in_book(p_interval, prev_bid, prev_ask)
            conf = max(0.0, min(1.0, 1.0 - eps_p / max(noise_budget, 1e-12)))
            return {
                "signed_vol": frac * dv,
                "p_interval": p_interval,
                "classification": f"ATP_{band}",
                "confidence": conf,
            }

    ltp1 = p1["ltp"]
    if ltp1 > 0.0:
        frac, band = _classify_price_in_book(ltp1, prev_bid, prev_ask)
        return {
            "signed_vol": frac * dv,
            "p_interval": ltp1,
            "classification": f"QUOTE_RULE_{band}",
            "confidence": HALF_SPREAD_FACTOR,
        }

    return {
        "signed_vol": 0.0,
        "p_interval": None,
        "classification": "UNCLASSIFIED",
        "confidence": 0.0,
    }
