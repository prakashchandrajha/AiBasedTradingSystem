"""Shadow-only microstructure observables for offline A/B evaluation.

Contains Acc_OFI, L2-L5 cancellation integrity (S_spoof), Black-76 T_cross,
and separate E_IV elasticity. None of these classes mutate scanner state or
gate live/paper order execution.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
from typing import Any, Optional

from src.math.greeks import GreeksCalculator, norm_cdf, norm_pdf
from src.scanner.microstructure import get_microprice


def validate_l2_depth(
    depth: Any,
    *,
    levels: int = 5,
) -> tuple[bool, Optional[float], list[tuple[float, float]], list[tuple[float, float]], str]:
    """Validate L1-L5 book depth and compute Stoikov microprice.

    Rejects missing, non-finite, zero-price, zero-depth L1, crossed, or
    non-monotonic books.
    """
    if not isinstance(depth, dict):
        return False, None, [], [], "MISSING_DEPTH"

    raw_buys = depth.get("buy")
    raw_sells = depth.get("sell")
    if not isinstance(raw_buys, list) or not isinstance(raw_sells, list) or not raw_buys or not raw_sells:
        return False, None, [], [], "EMPTY_DEPTH"

    microprice = get_microprice(depth)
    if microprice is None or not math.isfinite(microprice):
        return False, None, [], [], "INVALID_OR_CROSSED_L1"

    def _parse_side(raw_side: list[Any], *, is_bid: bool) -> Optional[list[tuple[float, float]]]:
        parsed: list[tuple[float, float]] = []
        prev_price: Optional[float] = None
        for idx, lvl in enumerate(raw_side[:levels]):
            if not isinstance(lvl, dict):
                return None
            try:
                p = float(lvl.get("price", 0.0))
                q = float(lvl.get("quantity", 0.0))
            except (TypeError, ValueError, OverflowError):
                return None
            if not math.isfinite(p) or not math.isfinite(q):
                return None
            if idx == 0:
                if p <= 0.0 or q <= 0.0:
                    return None
            else:
                if p <= 0.0 or q < 0.0:
                    if p == 0.0 and q == 0.0:
                        continue
                    return None
            if prev_price is not None:
                if is_bid and p >= prev_price:
                    return None
                if not is_bid and p <= prev_price:
                    return None
            prev_price = p
            parsed.append((p, q))
        return parsed

    buys = _parse_side(raw_buys, is_bid=True)
    sells = _parse_side(raw_sells, is_bid=False)
    if not buys or not sells or buys[0][0] >= sells[0][0]:
        return False, None, [], [], "INVALID_BOOK_LEVELS"

    return True, microprice, buys, sells, "OK"


def calculate_black76_delta_vega(
    *,
    forward: float,
    strike: float,
    time_to_expiry_years: float,
    volatility: float,
    option_type: str,
    risk_free_rate: float = 0.07,
) -> Optional[tuple[float, float]]:
    """Return contemporaneous Black-76 (delta, vega_per_pct) or None if invalid."""
    opt = str(option_type or "").strip().upper()
    if opt not in {"CE", "PE"}:
        return None
    if any(
        not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v) or v <= 0.0
        for v in (forward, strike, time_to_expiry_years, volatility)
    ):
        return None
    if not math.isfinite(risk_free_rate) or risk_free_rate < 0.0:
        return None

    sqrt_t = math.sqrt(time_to_expiry_years)
    sigma_sqrt_t = volatility * sqrt_t
    if sigma_sqrt_t <= 1e-12:
        return None

    d1 = (math.log(forward / strike) + 0.5 * volatility * volatility * time_to_expiry_years) / sigma_sqrt_t
    df = math.exp(-risk_free_rate * time_to_expiry_years)
    if opt == "CE":
        delta = df * norm_cdf(d1)
    else:
        delta = df * (norm_cdf(d1) - 1.0)
    vega_per_pct = 0.01 * df * forward * norm_pdf(d1) * sqrt_t
    if not math.isfinite(delta) or not math.isfinite(vega_per_pct):
        return None
    return delta, vega_per_pct


@dataclass
class AccOFITracker:
    """Dimensionless order-flow acceleration on consecutive valid OFI observations."""

    max_gap_sec: float = 60.0
    eps: float = 1e-9
    prev_raw_ofi: Optional[float] = None
    last_token: Optional[int] = None
    last_ts: Optional[float] = None

    def reset(self, reason: str = "RESET") -> dict[str, Any]:
        self.prev_raw_ofi = None
        self.last_ts = None
        return {
            "acc_ofi": None,
            "ofi_t": None,
            "ofi_prev": None,
            "valid": False,
            "reset_reason": reason,
        }

    def update(
        self,
        raw_ofi: float,
        *,
        token: Optional[int] = None,
        ts: Optional[float] = None,
        book_valid: bool = True,
    ) -> dict[str, Any]:
        reset_reason: Optional[str] = None
        if token is not None and self.last_token is not None and token != self.last_token:
            self.prev_raw_ofi = None
            reset_reason = "TOKEN_CHANGE"
        if ts is not None and self.last_ts is not None and (ts - self.last_ts) > self.max_gap_sec:
            self.prev_raw_ofi = None
            reset_reason = "SESSION_GAP"

        if not book_valid or not isinstance(raw_ofi, (int, float)) or isinstance(raw_ofi, bool) or not math.isfinite(raw_ofi):
            self.prev_raw_ofi = None
            if token is not None:
                self.last_token = token
            if ts is not None and math.isfinite(ts):
                self.last_ts = ts
            return {
                "acc_ofi": None,
                "ofi_t": None,
                "ofi_prev": None,
                "valid": False,
                "reset_reason": reset_reason or "INVALID_BOOK_OR_OFI",
            }

        ofi_t = float(raw_ofi)
        if token is not None:
            self.last_token = token
        if ts is not None and math.isfinite(ts):
            self.last_ts = ts

        if self.prev_raw_ofi is None:
            self.prev_raw_ofi = ofi_t
            return {
                "acc_ofi": None,
                "ofi_t": ofi_t,
                "ofi_prev": None,
                "valid": False,
                "reset_reason": reset_reason or "FIRST_OBS",
            }

        ofi_prev = self.prev_raw_ofi
        denom = abs(ofi_t) + abs(ofi_prev) + self.eps
        acc_ofi = 0.0 if (ofi_t == 0.0 and ofi_prev == 0.0) else (ofi_t - ofi_prev) / denom
        self.prev_raw_ofi = ofi_t
        return {
            "acc_ofi": acc_ofi,
            "ofi_t": ofi_t,
            "ofi_prev": ofi_prev,
            "valid": True,
            "reset_reason": reset_reason,
        }


class SpoofIntegrityTracker:
    """Rolling L2-L5 cancellation integrity S_spoof in [0, 1]."""

    def __init__(self, *, window_ticks: int = 20, max_gap_sec: float = 60.0) -> None:
        self.window_ticks = max(1, int(window_ticks))
        self.max_gap_sec = float(max_gap_sec)
        self._window: deque[tuple[float, float, float, float]] = deque(maxlen=self.window_ticks)
        self._prev_buy_l25: Optional[dict[float, float]] = None
        self._prev_sell_l25: Optional[dict[float, float]] = None
        self._last_token: Optional[int] = None
        self._last_ts: Optional[float] = None

    def reset(self) -> None:
        self._window.clear()
        self._prev_buy_l25 = None
        self._prev_sell_l25 = None
        self._last_ts = None

    def update(
        self,
        depth: Any,
        *,
        ltp: Optional[float] = None,
        token: Optional[int] = None,
        ts: Optional[float] = None,
    ) -> dict[str, Any]:
        if token is not None and self._last_token is not None and token != self._last_token:
            self.reset()
        if ts is not None and self._last_ts is not None and (ts - self._last_ts) > self.max_gap_sec:
            self.reset()

        ok, _micro, buys, sells, flag = validate_l2_depth(depth, levels=5)
        if not ok:
            self.reset()
            if token is not None:
                self._last_token = token
            if ts is not None and math.isfinite(ts):
                self._last_ts = ts
            return {
                "s_spoof": None,
                "s_spoof_bid": None,
                "s_spoof_ask": None,
                "valid": False,
                "flag": flag,
            }

        if token is not None:
            self._last_token = token
        if ts is not None and math.isfinite(ts):
            self._last_ts = ts

        best_bid = buys[0][0]
        best_ask = sells[0][0]
        curr_buy_l25 = {p: q for p, q in buys[1:5]}
        curr_sell_l25 = {p: q for p, q in sells[1:5]}

        if self._prev_buy_l25 is None or self._prev_sell_l25 is None:
            self._prev_buy_l25 = curr_buy_l25
            self._prev_sell_l25 = curr_sell_l25
            return {
                "s_spoof": None,
                "s_spoof_bid": None,
                "s_spoof_ask": None,
                "valid": False,
                "flag": "FIRST_OBS",
            }

        bid_posted = 0.0
        bid_cancelled = 0.0
        for p, q in curr_buy_l25.items():
            prev_q = self._prev_buy_l25.get(p, 0.0)
            if q > prev_q:
                bid_posted += q - prev_q
        for p, prev_q in self._prev_buy_l25.items():
            if p >= best_bid:
                continue  # Promoted to or above L1, not cancelled
            if ltp is not None and math.isfinite(ltp) and ltp <= p:
                continue  # Potentially executed at/through this bid level
            curr_q = curr_buy_l25.get(p, 0.0)
            if curr_q < prev_q:
                bid_cancelled += prev_q - curr_q

        ask_posted = 0.0
        ask_cancelled = 0.0
        for p, q in curr_sell_l25.items():
            prev_q = self._prev_sell_l25.get(p, 0.0)
            if q > prev_q:
                ask_posted += q - prev_q
        for p, prev_q in self._prev_sell_l25.items():
            if p <= best_ask:
                continue  # Promoted to or below L1, not cancelled
            if ltp is not None and math.isfinite(ltp) and ltp >= p:
                continue  # Potentially executed at/through this ask level
            curr_q = curr_sell_l25.get(p, 0.0)
            if curr_q < prev_q:
                ask_cancelled += prev_q - curr_q

        self._prev_buy_l25 = curr_buy_l25
        self._prev_sell_l25 = curr_sell_l25
        self._window.append((bid_posted, bid_cancelled, ask_posted, ask_cancelled))

        tot_bp = sum(x[0] for x in self._window)
        tot_bc = sum(x[1] for x in self._window)
        tot_ap = sum(x[2] for x in self._window)
        tot_ac = sum(x[3] for x in self._window)

        s_bid = max(0.0, min(1.0, 1.0 - (tot_bc / tot_bp))) if tot_bp > 0.0 else None
        s_ask = max(0.0, min(1.0, 1.0 - (tot_ac / tot_ap))) if tot_ap > 0.0 else None
        candidates = [v for v in (s_bid, s_ask) if v is not None]
        s_spoof = min(candidates) if candidates else None
        return {
            "s_spoof": s_spoof,
            "s_spoof_bid": s_bid,
            "s_spoof_ask": s_ask,
            "valid": s_spoof is not None,
            "flag": "OK" if s_spoof is not None else "NO_L25_POSTING",
        }


class CrossBookTransmissionTracker:
    """Computes Black-76 T_cross and separate E_IV without epsilon-division."""

    def __init__(
        self,
        *,
        max_staleness_sec: float = 2.0,
        max_window_sec: float = 10.0,
        risk_free_rate: float = 0.07,
    ) -> None:
        self.max_staleness_sec = float(max_staleness_sec)
        self.max_window_sec = float(max_window_sec)
        self.risk_free_rate = float(risk_free_rate)
        self._anchors: dict[tuple[str, str], dict[str, Any]] = {}

    def reset(self) -> None:
        self._anchors.clear()

    def evaluate(
        self,
        *,
        future_symbol: str,
        option_symbol: str,
        future_depth: Any,
        option_depth: Any,
        future_exchange_ts: Optional[float],
        future_receipt_ts: float,
        option_exchange_ts: Optional[float],
        option_receipt_ts: float,
        strike: float,
        time_to_expiry_years: float,
        option_type: str,
        fut_tick_size: float = 0.05,
        future_token: Optional[int] = None,
        option_token: Optional[int] = None,
    ) -> dict[str, Any]:
        pair_key = (future_symbol, option_symbol)
        flags: list[str] = []

        f_ok, mf, _, _, f_flag = validate_l2_depth(future_depth, levels=5)
        o_ok, mo, _, _, o_flag = validate_l2_depth(option_depth, levels=5)
        if not f_ok:
            flags.append(f"FUT_{f_flag}")
        if not o_ok:
            flags.append(f"OPT_{o_flag}")
        if not f_ok or not o_ok or mf is None or mo is None:
            self._anchors.pop(pair_key, None)
            return self._empty_result(flags=flags)

        f_has_ex = future_exchange_ts is not None and math.isfinite(future_exchange_ts) and future_exchange_ts > 0.0
        o_has_ex = option_exchange_ts is not None and math.isfinite(option_exchange_ts) and option_exchange_ts > 0.0
        if f_has_ex and o_has_ex:
            ts_f = float(future_exchange_ts)
            ts_o = float(option_exchange_ts)
            clock_source = "exchange"
        else:
            ts_f = float(future_receipt_ts)
            ts_o = float(option_receipt_ts)
            clock_source = "receipt_fallback"
            flags.append("CLOCK_FALLBACK_RECEIPT")

        alignment_lag = abs(ts_f - ts_o)
        if alignment_lag > self.max_staleness_sec:
            flags.append("STALE_CROSS_BOOK")
            return self._empty_result(
                flags=flags,
                alignment_lag_sec=alignment_lag,
                clock_source=clock_source,
            )

        ts_now = max(ts_f, ts_o)
        tick_unit = float(fut_tick_size) if (fut_tick_size and fut_tick_size > 0.0) else 0.05

        iv_now = GreeksCalculator.implied_volatility(
            market_price=mo,
            spot=mf,
            strike=strike,
            time_to_expiry_years=time_to_expiry_years,
            option_type=option_type,
            risk_free_rate=self.risk_free_rate,
            forward=mf,
        )

        anchor = self._anchors.get(pair_key)
        reset_anchor = (
            anchor is None
            or (future_token is not None and anchor.get("fut_token") != future_token)
            or (option_token is not None and anchor.get("opt_token") != option_token)
            or (ts_now - anchor["ts"] > self.max_window_sec)
            or (ts_now < anchor["ts"])
        )
        if reset_anchor:
            self._anchors[pair_key] = {
                "ts": ts_now,
                "mf": mf,
                "mo": mo,
                "iv": iv_now,
                "fut_token": future_token,
                "opt_token": option_token,
            }
            flags.append("ANCHOR_INIT")
            return self._empty_result(
                flags=flags,
                iv=iv_now,
                alignment_lag_sec=alignment_lag,
                clock_source=clock_source,
                window_sec=0.0,
            )

        dm_f = mf - anchor["mf"]
        dm_o = mo - anchor["mo"]
        window_sec = ts_now - anchor["ts"]

        if abs(dm_f) < tick_unit:
            flags.append("SUB_TICK_FUT_MOVE")
            return self._empty_result(
                flags=flags,
                numerator=dm_o,
                iv=iv_now,
                alignment_lag_sec=alignment_lag,
                clock_source=clock_source,
                window_sec=window_sec,
            )

        if iv_now is None or not math.isfinite(iv_now) or iv_now <= 0.0:
            flags.append("INVALID_IV")
            self._anchors[pair_key] = {
                "ts": ts_now,
                "mf": mf,
                "mo": mo,
                "iv": None,
                "fut_token": future_token,
                "opt_token": option_token,
            }
            return self._empty_result(
                flags=flags,
                numerator=dm_o,
                alignment_lag_sec=alignment_lag,
                clock_source=clock_source,
                window_sec=window_sec,
            )

        greeks = calculate_black76_delta_vega(
            forward=mf,
            strike=strike,
            time_to_expiry_years=time_to_expiry_years,
            volatility=iv_now,
            option_type=option_type,
            risk_free_rate=self.risk_free_rate,
        )
        if greeks is None:
            flags.append("INVALID_DELTA")
            return self._empty_result(
                flags=flags,
                numerator=dm_o,
                iv=iv_now,
                alignment_lag_sec=alignment_lag,
                clock_source=clock_source,
                window_sec=window_sec,
            )

        delta_b76, vega_pct = greeks
        denom = delta_b76 * dm_f
        if not math.isfinite(denom) or abs(delta_b76) < 1e-4 or abs(denom) < 1e-12:
            flags.append("INVALID_DENOM")
            return self._empty_result(
                flags=flags,
                numerator=dm_o,
                delta=delta_b76,
                iv=iv_now,
                alignment_lag_sec=alignment_lag,
                clock_source=clock_source,
                window_sec=window_sec,
            )

        t_cross = dm_o / denom
        e_iv: Optional[float] = None
        if anchor["iv"] is not None and math.isfinite(anchor["iv"]) and vega_pct > 1e-6:
            e_iv = (iv_now - anchor["iv"]) / vega_pct
        else:
            flags.append("E_IV_UNAVAILABLE")

        # Roll anchor forward after a completed valid measurement
        self._anchors[pair_key] = {
            "ts": ts_now,
            "mf": mf,
            "mo": mo,
            "iv": iv_now,
            "fut_token": future_token,
            "opt_token": option_token,
        }
        flags.append("OK")
        return {
            "t_cross": t_cross if math.isfinite(t_cross) else None,
            "numerator": dm_o,
            "denominator": denom,
            "delta": delta_b76,
            "iv": iv_now,
            "e_iv": e_iv if (e_iv is not None and math.isfinite(e_iv)) else None,
            "vega_pct": vega_pct,
            "window_sec": window_sec,
            "alignment_lag_sec": alignment_lag,
            "clock_source": clock_source,
            "valid": math.isfinite(t_cross),
            "flags": flags,
        }

    @staticmethod
    def _empty_result(
        *,
        flags: list[str],
        numerator: Optional[float] = None,
        denominator: Optional[float] = None,
        delta: Optional[float] = None,
        iv: Optional[float] = None,
        e_iv: Optional[float] = None,
        vega_pct: Optional[float] = None,
        window_sec: Optional[float] = None,
        alignment_lag_sec: Optional[float] = None,
        clock_source: Optional[str] = None,
    ) -> dict[str, Any]:
        return {
            "t_cross": None,
            "numerator": numerator,
            "denominator": denominator,
            "delta": delta,
            "iv": iv,
            "e_iv": e_iv,
            "vega_pct": vega_pct,
            "window_sec": window_sec,
            "alignment_lag_sec": alignment_lag_sec,
            "clock_source": clock_source,
            "valid": False,
            "flags": flags,
        }
