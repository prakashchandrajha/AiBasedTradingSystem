"""module_sensibull.py — Rolling Multi-Strike Option Chain Surface & Dealer Positioning Engine.

Step 2 rewrite (evidence-only, no hard veto):
1. Directional Call Wall & Put Wall Detection + Headroom ATR (advisory).
2. Rolling Multi-Strike (ATM ± 3) Gaussian/Delta-Weighted Residual Engine:
   - De-confounds ΔLTP using 2nd-order Black-Scholes Greeks over rolling horizons Δt ∈ {1m, 5m, 15m}:
       residual(t, τ) = ΔLTP − δ·ΔS − ½·γ·(ΔS)² − Θ·Δt_days
   - Drops `prev_close` completely (fixes the `prev_close=0 → residual=0 → LONG_BUILDUP` bug).
   - Emits `UNKNOWN` when rolling sample count `n < 3`.
   - Applies EWMA smoothing + hysteresis deadband so 1-tick noise cannot flip positioning states.
3. Wall Defense vs Unwind Dynamics (`dOI/dt`, `dIV/dt`, L1 depth ratio, headroom ATR).
4. DTE-Weighted Max Pain & Dual-Direction Viability telemetry (evidence-only).
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, asdict
import logging
import math
import time
from typing import Any, Deque, Dict, List, Optional, Tuple

logger = logging.getLogger("ModuleSensibull")

TRADING_DAY_SECONDS = 375.0 * 60.0  # matches position_math.SESSION_MINUTES = 375.0


@dataclass
class OptionStrikeData:
    """Represents data for a single option strike."""
    strike: float
    call_oi: int = 0
    put_oi: int = 0
    call_ltp: float = 0.0
    put_ltp: float = 0.0
    call_change_oi: int = 0
    put_change_oi: int = 0
    call_volume: int = 0
    put_volume: int = 0
    call_bid: float = 0.0
    call_ask: float = 0.0
    put_bid: float = 0.0
    put_ask: float = 0.0
    call_iv: float = 0.0
    put_iv: float = 0.0
    call_delta: float = 0.50
    put_delta: float = -0.50
    call_gamma: float = 0.0
    put_gamma: float = 0.0
    call_theta_day: float = 0.0
    put_theta_day: float = 0.0
    call_bid_qty: int = 0
    call_ask_qty: int = 0
    put_bid_qty: int = 0
    put_ask_qty: int = 0
    # Deprecated: kept for caller compatibility only; rolling residual engine ignores prev_close.
    call_prev_close: float = 0.0
    put_prev_close: float = 0.0


@dataclass
class SensibullAnalysisResult:
    """Canonical output of the Sensibull derivatives analysis engine (evidence-only)."""
    symbol: str
    underlying_price: float
    atm_strike: float
    call_wall_strike: float
    put_wall_strike: float
    call_wall_oi: int
    put_wall_oi: int
    call_wall_headroom_atr: float
    put_wall_headroom_atr: float
    max_pain_strike: float
    effective_max_pain_weight: float
    pcr: float
    ce_state: str                 # LONG_BUILDUP, SHORT_BUILDUP, SHORT_COVERING, LONG_UNWINDING, AMBIGUOUS_THETA_DECAY, NEUTRAL, UNKNOWN
    pe_state: str
    net_inferred_delta_flow: float  # In underlying share equivalents
    net_inferred_lots_flow: float   # Normalized by lot size
    is_viable_ce: bool            # Evidence-only advisory flag (not a hard entry veto)
    is_viable_pe: bool
    veto_reasons: List[str] = field(default_factory=list)
    raw_observations: Dict[str, Any] = field(default_factory=dict)
    # Step 2 rolling multi-strike shadow fields (evidence-only)
    sample_count: int = 0
    ce_rolling_state: str = "UNKNOWN"
    pe_rolling_state: str = "UNKNOWN"
    ewma_delta_flow: Optional[float] = None
    rolling_windows: Dict[str, Any] = field(default_factory=dict)
    wall_dynamics: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


_CE_SIGN = {
    "SHORT_COVERING": 1.0,
    "LONG_BUILDUP": 1.0,
    "SHORT_BUILDUP": -1.0,
    "LONG_UNWINDING": -1.0,
}
_PE_SIGN = {
    "SHORT_BUILDUP": 1.0,      # Floor writing -> bullish
    "LONG_UNWINDING": 1.0,
    "LONG_BUILDUP": -1.0,      # Put buying -> bearish
    "SHORT_COVERING": -1.0,
}


class SensibullEngine:
    """
    Rolling Multi-Strike Derivatives Analytics Engine (evidence-only).
    Tracks per-symbol option chain snapshots across ATM ± 3 and computes 2nd-order
    Greek residuals with EWMA hysteresis and wall defense/unwind telemetry.
    """

    MIN_HEADROOM_ATR = 0.80      # Advisory headroom reference
    MAX_SPREAD_PCT = 2.5         # Liquidity reference
    MIN_ATM_OI_LOTS = 15         # Minimum ATM liquidity floor in lots
    SURFACE_STRIKES_EACH_SIDE = 3
    MIN_SAMPLES_FOR_STATE = 3
    ROLLING_HORIZONS_S: Tuple[Tuple[str, float], ...] = (("1m", 60.0), ("5m", 300.0), ("15m", 900.0))
    HYSTERESIS_MULT = 1.25

    def __init__(self, max_history: int = 240, ewma_alpha: float = 0.35) -> None:
        self.max_history = max(16, int(max_history))
        self.ewma_alpha = max(0.05, min(1.0, float(ewma_alpha)))
        # symbol -> deque[(ts, spot, {strike: OptionStrikeData})]
        self._history: Dict[str, Deque[Tuple[float, float, Dict[float, OptionStrikeData]]]] = {}
        self._ewma: Dict[str, Dict[str, Any]] = {}

    def reset_symbol(self, symbol: Optional[str] = None) -> None:
        """Clears rolling history and EWMA state for one symbol (or all if omitted)."""
        if symbol is None:
            self._history.clear()
            self._ewma.clear()
            return
        sym = str(symbol).upper().strip()
        self._history.pop(sym, None)
        self._ewma.pop(sym, None)

    @staticmethod
    def calculate_max_pain(chain: List[OptionStrikeData], dte: float = 2.0) -> Tuple[float, float]:
        """
        Calculates the institutional Max Pain strike (strike where option writers pay minimum).
        DTE scaling: Weight increases as expiry approaches (0.15 on 4-DTE to 0.95 on 0-DTE).
        """
        if not chain:
            return 0.0, 0.0

        strikes = sorted([s.strike for s in chain])
        min_payout = float("inf")
        max_pain = strikes[len(strikes) // 2]

        for settlement_price in strikes:
            total_payout = 0.0
            for s in chain:
                if settlement_price > s.strike:
                    total_payout += (settlement_price - s.strike) * s.call_oi
                if settlement_price < s.strike:
                    total_payout += (s.strike - settlement_price) * s.put_oi

            if total_payout < min_payout:
                min_payout = total_payout
                max_pain = settlement_price

        if dte <= 0.2:
            effective_weight = 0.95
        elif dte <= 1.0:
            effective_weight = 0.70
        elif dte <= 2.0:
            effective_weight = 0.45
        elif dte <= 3.0:
            effective_weight = 0.25
        else:
            effective_weight = 0.15

        return max_pain, effective_weight

    @staticmethod
    def _classify_single_side(
        oi_chg: float,
        residual: float,
        oi_tolerance: float,
        px_tolerance: float,
        prev_state: Optional[str] = None,
        hysteresis_mult: float = 1.0,
    ) -> str:
        """Classifies one side (CE or PE) with optional hysteresis deadband."""
        if abs(oi_chg) < oi_tolerance and abs(residual) <= px_tolerance:
            return "AMBIGUOUS_THETA_DECAY"
        if prev_state in ("LONG_BUILDUP", "SHORT_BUILDUP", "SHORT_COVERING", "LONG_UNWINDING"):
            if abs(oi_chg) < (oi_tolerance * hysteresis_mult) and abs(residual) < (px_tolerance * hysteresis_mult):
                return prev_state
        if oi_chg > 0:
            return "LONG_BUILDUP" if residual >= 0 else "SHORT_BUILDUP"
        if oi_chg < 0:
            return "SHORT_COVERING" if residual >= 0 else "LONG_UNWINDING"
        return "NEUTRAL"

    @staticmethod
    def classify_positioning_proxy(
        ce_oi_chg: int,
        pe_oi_chg: int,
        ce_px_chg: float,
        pe_px_chg: float,
        spot_px_chg: float = 0.0,
        ce_delta: float = 0.50,
        pe_delta: float = -0.50,
        lot_size: int = 1,
        theta_decay_expected: float = 0.05,
        ce_gamma: float = 0.0,
        pe_gamma: float = 0.0,
        ce_theta_day: float = 0.0,
        pe_theta_day: float = 0.0,
        dt_days: float = 0.0,
    ) -> Tuple[str, str, float, float]:
        """
        4x2 Dealer Positioning State Table with 2nd-order Greek residual de-confounding:
            residual = ΔLTP − δ·ΔS − ½·γ·(ΔS)² − Θ·Δt_days
        Returns: (ce_state, pe_state, net_delta_shares, net_delta_lots)
        """
        ds = float(spot_px_chg)
        dt = max(0.0, float(dt_days))
        ce_residual = round(ce_px_chg - (ce_delta * ds) - (0.5 * ce_gamma * ds * ds) - (ce_theta_day * dt), 4)
        pe_residual = round(pe_px_chg - (pe_delta * ds) - (0.5 * pe_gamma * ds * ds) - (pe_theta_day * dt), 4)

        oi_tolerance = max(1, lot_size // 2)
        ce_state = SensibullEngine._classify_single_side(ce_oi_chg, ce_residual, oi_tolerance, theta_decay_expected)
        pe_state = SensibullEngine._classify_single_side(pe_oi_chg, pe_residual, oi_tolerance, theta_decay_expected)

        s_ce = _CE_SIGN.get(ce_state, 0.0)
        s_pe = _PE_SIGN.get(pe_state, 0.0)
        net_delta_shares = (abs(pe_delta) * abs(pe_oi_chg) * s_pe) + (ce_delta * abs(ce_oi_chg) * s_ce)
        net_delta_lots = net_delta_shares / max(1, lot_size)
        return ce_state, pe_state, round(net_delta_shares, 1), round(net_delta_lots, 1)

    @classmethod
    def _surface_strikes(cls, chain: List[OptionStrikeData], atm_strike: float) -> Tuple[List[OptionStrikeData], float]:
        ordered = sorted(chain, key=lambda s: s.strike)
        atm_idx = min(range(len(ordered)), key=lambda i: abs(ordered[i].strike - atm_strike))
        lo = max(0, atm_idx - cls.SURFACE_STRIKES_EACH_SIDE)
        hi = min(len(ordered), atm_idx + cls.SURFACE_STRIKES_EACH_SIDE + 1)
        subset = ordered[lo:hi]
        diffs = sorted(ordered[i + 1].strike - ordered[i].strike for i in range(len(ordered) - 1) if ordered[i + 1].strike > ordered[i].strike)
        step = diffs[len(diffs) // 2] if diffs else max(1.0, atm_strike * 0.005)
        return subset, max(1e-6, step)

    def _compute_window_surface(
        self,
        cur_ts: float,
        cur_spot: float,
        cur_map: Dict[float, OptionStrikeData],
        prev_ts: float,
        prev_spot: float,
        prev_map: Dict[float, OptionStrikeData],
        atm_strike: float,
        lot_size: int,
    ) -> Dict[str, Any]:
        dt_s = max(0.0, cur_ts - prev_ts)
        if dt_s <= 0.0:
            return {"status": "ZERO_DT", "dt_s": 0.0, "strikes_used": 0}
        dt_days = dt_s / TRADING_DAY_SECONDS
        ds = cur_spot - prev_spot
        surface, step = self._surface_strikes(list(cur_map.values()), atm_strike)
        sigma_k = 1.5 * step

        ce_items: List[Tuple[float, float, float, float]] = []  # (w, res, doi, delta)
        pe_items: List[Tuple[float, float, float, float]] = []
        for cur in surface:
            prev = prev_map.get(cur.strike)
            if prev is None:
                continue
            gauss = math.exp(-0.5 * ((cur.strike - atm_strike) / sigma_k) ** 2)
            if cur.call_ltp > 0 and prev.call_ltp > 0:
                res_c = (
                    (cur.call_ltp - prev.call_ltp)
                    - (cur.call_delta * ds)
                    - (0.5 * cur.call_gamma * ds * ds)
                    - (cur.call_theta_day * dt_days)
                )
                w_c = gauss * max(0.05, abs(cur.call_delta))
                ce_items.append((w_c, res_c, float(cur.call_oi - prev.call_oi), cur.call_delta))
            if cur.put_ltp > 0 and prev.put_ltp > 0:
                res_p = (
                    (cur.put_ltp - prev.put_ltp)
                    - (cur.put_delta * ds)
                    - (0.5 * cur.put_gamma * ds * ds)
                    - (cur.put_theta_day * dt_days)
                )
                w_p = gauss * max(0.05, abs(cur.put_delta))
                pe_items.append((w_p, res_p, float(cur.put_oi - prev.put_oi), cur.put_delta))

        if not ce_items and not pe_items:
            return {"status": "NO_OVERLAP", "dt_s": round(dt_s, 1), "strikes_used": 0}

        def _agg(items: List[Tuple[float, float, float, float]]) -> Tuple[float, float, float]:
            if not items:
                return 0.0, 0.0, 0.0
            w_sum = sum(x[0] for x in items)
            if w_sum <= 0:
                return 0.0, 0.0, 0.0
            w_res = sum(x[0] * x[1] for x in items) / w_sum
            w_doi = sum(x[0] * x[2] for x in items) / w_sum
            w_dlt = sum(x[0] * abs(x[3]) for x in items) / w_sum
            return w_res, w_doi, w_dlt

        ce_res, ce_doi, ce_dlt = _agg(ce_items)
        pe_res, pe_doi, pe_dlt = _agg(pe_items)
        oi_tol = max(1, lot_size // 2)
        ce_st = self._classify_single_side(ce_doi, ce_res, oi_tol, 0.05) if ce_items else "UNKNOWN"
        pe_st = self._classify_single_side(pe_doi, pe_res, oi_tol, 0.05) if pe_items else "UNKNOWN"
        net_delta = (pe_dlt * abs(pe_doi) * _PE_SIGN.get(pe_st, 0.0)) + (ce_dlt * abs(ce_doi) * _CE_SIGN.get(ce_st, 0.0))

        return {
            "status": "OK",
            "dt_s": round(dt_s, 1),
            "d_spot": round(ds, 2),
            "strikes_used": max(len(ce_items), len(pe_items)),
            "ce_residual": round(ce_res, 4),
            "pe_residual": round(pe_res, 4),
            "ce_weighted_doi": round(ce_doi, 1),
            "pe_weighted_doi": round(pe_doi, 1),
            "ce_state": ce_st,
            "pe_state": pe_st,
            "net_delta_shares": round(net_delta, 1),
        }

    def _compute_wall_dynamics(
        self,
        *,
        wall_strike: float,
        side: str,
        cur_map: Dict[float, OptionStrikeData],
        ref_snap: Optional[Tuple[float, float, Dict[float, OptionStrikeData]]],
        cur_ts: float,
        cur_spot: float,
        headroom_atr: float,
        lot_size: int,
        sample_count: int,
    ) -> Dict[str, Any]:
        if sample_count < self.MIN_SAMPLES_FOR_STATE or wall_strike <= 0 or ref_snap is None:
            return {
                "strike": wall_strike,
                "status": "UNKNOWN",
                "headroom_atr": headroom_atr,
                "doi_per_min": None,
                "div_per_min": None,
                "depth_ratio": None,
            }
        prev_ts, prev_spot, prev_map = ref_snap
        dt_min = max(1.0 / 60.0, (cur_ts - prev_ts) / 60.0)
        cur = cur_map.get(wall_strike)
        prev = prev_map.get(wall_strike)
        if cur is None or prev is None:
            return {
                "strike": wall_strike,
                "status": "UNKNOWN",
                "headroom_atr": headroom_atr,
                "doi_per_min": None,
                "div_per_min": None,
                "depth_ratio": None,
            }

        is_call = side == "CE"
        doi = float((cur.call_oi - prev.call_oi) if is_call else (cur.put_oi - prev.put_oi))
        iv_cur = cur.call_iv if is_call else cur.put_iv
        iv_prev = prev.call_iv if is_call else prev.put_iv
        div = (iv_cur - iv_prev) if (iv_cur > 0 and iv_prev > 0) else 0.0
        bid_q = cur.call_bid_qty if is_call else cur.put_bid_qty
        ask_q = cur.call_ask_qty if is_call else cur.put_ask_qty
        depth_ratio = round(bid_q / ask_q, 2) if (bid_q > 0 and ask_q > 0) else None
        ds = cur_spot - prev_spot
        oi_tol = max(1.0, lot_size * 0.5)

        if doi > oi_tol and div <= 0.002:
            status = "DEFENDING"
        elif doi > oi_tol and div > 0.002:
            status = "CONTESTED"
        elif doi < -oi_tol and ((is_call and ds > 0) or (not is_call and ds < 0)):
            status = "UNWINDING"
        else:
            status = "NEUTRAL"

        return {
            "strike": wall_strike,
            "status": status,
            "headroom_atr": headroom_atr,
            "doi_per_min": round(doi / dt_min, 1),
            "div_per_min": round(div / dt_min, 5),
            "depth_ratio": depth_ratio,
        }

    def analyze(
        self,
        symbol: str,
        spot_price: float,
        chain: List[OptionStrikeData],
        lot_size: int = 1,
        atr_5m: float = 1.0,
        dte: float = 2.0,
        spot_px_chg: float = 0.0,
        now_ts: Optional[float] = None,
    ) -> Optional[SensibullAnalysisResult]:
        """
        Full Sensibull Interrogation (evidence-only, no hard veto):
        - Records ATM ± 3 chain snapshot into rolling ring buffer.
        - Computes rolling 2nd-order Greek residuals across 1m / 5m / 15m (ignores prev_close).
        - Emits UNKNOWN for rolling positioning until n >= 3 samples; smooths with EWMA hysteresis.
        """
        if not chain or spot_price <= 0:
            return None

        sym = symbol.upper().strip()
        ts_now = float(now_ts if now_ts is not None else time.time())
        atm_strike_obj = min(chain, key=lambda s: abs(s.strike - spot_price))
        atm_k = atm_strike_obj.strike
        cur_map: Dict[float, OptionStrikeData] = {float(s.strike): s for s in chain}

        # Update rolling ring buffer (avoid duplicate timestamps going backwards)
        hist = self._history.setdefault(sym, deque(maxlen=self.max_history))
        if hist and ts_now <= hist[-1][0]:
            ts_now = hist[-1][0] + 1e-3
        hist.append((ts_now, float(spot_price), cur_map))
        sample_count = len(hist)

        # Directional Wall Detection: Call Wall AT/ABOVE spot; Put Wall AT/BELOW spot.
        effective_atr = max(atr_5m, 0.001 * spot_price)
        calls_above = [s for s in chain if s.strike >= spot_price]
        puts_below = [s for s in chain if s.strike <= spot_price]
        call_wall_obj = max(calls_above, key=lambda s: s.call_oi) if calls_above else None
        put_wall_obj = max(puts_below, key=lambda s: s.put_oi) if puts_below else None

        call_wall_strike = call_wall_obj.strike if call_wall_obj is not None else 0.0
        put_wall_strike = put_wall_obj.strike if put_wall_obj is not None else 0.0
        call_wall_oi = call_wall_obj.call_oi if call_wall_obj is not None else 0
        put_wall_oi = put_wall_obj.put_oi if put_wall_obj is not None else 0

        call_headroom_atr = (
            round((call_wall_strike - spot_price) / effective_atr, 2) if call_wall_obj is not None else 9.99
        )
        put_headroom_atr = (
            round((spot_price - put_wall_strike) / effective_atr, 2) if put_wall_obj is not None else 9.99
        )

        max_pain_strike, mp_weight = self.calculate_max_pain(chain, dte=dte)
        total_call_oi = sum(s.call_oi for s in chain)
        total_put_oi = sum(s.put_oi for s in chain)
        pcr = round(total_put_oi / max(1, total_call_oi), 3)

        # Liquidity Audit
        ce_spread = (
            (atm_strike_obj.call_ask - atm_strike_obj.call_bid)
            if (atm_strike_obj.call_ask > 0 and atm_strike_obj.call_bid > 0)
            else 0.0
        )
        pe_spread = (
            (atm_strike_obj.put_ask - atm_strike_obj.put_bid)
            if (atm_strike_obj.put_ask > 0 and atm_strike_obj.put_bid > 0)
            else 0.0
        )
        ce_spread_pct = (
            (ce_spread / atm_strike_obj.call_ltp) * 100.0
            if (atm_strike_obj.call_ltp > 0 and atm_strike_obj.call_ask > 0)
            else 999.0
        )
        pe_spread_pct = (
            (pe_spread / atm_strike_obj.put_ltp) * 100.0
            if (atm_strike_obj.put_ltp > 0 and atm_strike_obj.put_ask > 0)
            else 999.0
        )
        ce_liquid = ce_spread_pct <= self.MAX_SPREAD_PCT and (atm_strike_obj.call_oi / max(1, lot_size)) >= self.MIN_ATM_OI_LOTS
        pe_liquid = pe_spread_pct <= self.MAX_SPREAD_PCT and (atm_strike_obj.put_oi / max(1, lot_size)) >= self.MIN_ATM_OI_LOTS

        # Rolling multi-strike windows (1m / 5m / 15m + latest pair when n >= 2)
        rolling_windows: Dict[str, Any] = {}
        ref_snap_for_walls: Optional[Tuple[float, float, Dict[float, OptionStrikeData]]] = None
        if sample_count >= 2:
            prev_list = list(hist)[:-1]
            # Always keep latest step for short-horizon EWMA warmup
            p_ts, p_sp, p_mp = prev_list[-1]
            rolling_windows["latest"] = self._compute_window_surface(
                ts_now, float(spot_price), cur_map, p_ts, p_sp, p_mp, atm_k, lot_size
            )
            for label, tau_s in self.ROLLING_HORIZONS_S:
                # Choose snapshot closest to (ts_now - tau_s) with elapsed >= 0.4 * tau_s
                cands = [snap for snap in prev_list if (ts_now - snap[0]) >= (0.4 * tau_s)]
                if cands:
                    chosen = min(cands, key=lambda snap: abs((ts_now - snap[0]) - tau_s))
                    win = self._compute_window_surface(
                        ts_now, float(spot_price), cur_map, chosen[0], chosen[1], chosen[2], atm_k, lot_size
                    )
                    rolling_windows[label] = win
                    if label == "5m" and win.get("status") == "OK":
                        ref_snap_for_walls = chosen
                    elif label == "1m" and ref_snap_for_walls is None and win.get("status") == "OK":
                        ref_snap_for_walls = chosen
                else:
                    rolling_windows[label] = {"status": "WARMING_UP", "required_s": round(0.4 * tau_s, 1)}
            if ref_snap_for_walls is None:
                ref_snap_for_walls = prev_list[-1]
        else:
            for label, _ in self.ROLLING_HORIZONS_S:
                rolling_windows[label] = {"status": "UNKNOWN", "sample_count": sample_count}

        # EWMA + hysteresis over rolling residuals (UNKNOWN strictly until n >= 3)
        ce_rolling_state = "UNKNOWN"
        pe_rolling_state = "UNKNOWN"
        ewma_delta_flow: Optional[float] = None
        if sample_count >= self.MIN_SAMPLES_FOR_STATE:
            primary_win = next(
                (rolling_windows.get(k) for k in ("1m", "5m", "latest") if (rolling_windows.get(k) or {}).get("status") == "OK"),
                None,
            )
            if primary_win is not None:
                st_prev = self._ewma.get(sym)
                a = self.ewma_alpha
                if st_prev is None:
                    ew_ce_res = float(primary_win["ce_residual"])
                    ew_pe_res = float(primary_win["pe_residual"])
                    ew_ce_doi = float(primary_win["ce_weighted_doi"])
                    ew_pe_doi = float(primary_win["pe_weighted_doi"])
                    ew_dlt = float(primary_win["net_delta_shares"])
                    prev_ce_s, prev_pe_s = None, None
                else:
                    ew_ce_res = a * float(primary_win["ce_residual"]) + (1.0 - a) * st_prev["ce_res"]
                    ew_pe_res = a * float(primary_win["pe_residual"]) + (1.0 - a) * st_prev["pe_res"]
                    ew_ce_doi = a * float(primary_win["ce_weighted_doi"]) + (1.0 - a) * st_prev["ce_doi"]
                    ew_pe_doi = a * float(primary_win["pe_weighted_doi"]) + (1.0 - a) * st_prev["pe_doi"]
                    ew_dlt = a * float(primary_win["net_delta_shares"]) + (1.0 - a) * st_prev["net_delta"]
                    prev_ce_s, prev_pe_s = st_prev.get("ce_state"), st_prev.get("pe_state")

                oi_tol = max(1.0, lot_size * 0.5)
                px_tol_ce = max(0.05, 0.05 * ce_spread)
                px_tol_pe = max(0.05, 0.05 * pe_spread)
                ce_rolling_state = self._classify_single_side(
                    ew_ce_doi, ew_ce_res, oi_tol, px_tol_ce, prev_state=prev_ce_s, hysteresis_mult=self.HYSTERESIS_MULT
                )
                pe_rolling_state = self._classify_single_side(
                    ew_pe_doi, ew_pe_res, oi_tol, px_tol_pe, prev_state=prev_pe_s, hysteresis_mult=self.HYSTERESIS_MULT
                )
                ewma_delta_flow = round(ew_dlt, 1)
                self._ewma[sym] = {
                    "ce_res": ew_ce_res,
                    "pe_res": ew_pe_res,
                    "ce_doi": ew_ce_doi,
                    "pe_doi": ew_pe_doi,
                    "net_delta": ew_dlt,
                    "ce_state": ce_rolling_state,
                    "pe_state": pe_rolling_state,
                }

        wall_dynamics = {
            "call_wall": self._compute_wall_dynamics(
                wall_strike=call_wall_strike,
                side="CE",
                cur_map=cur_map,
                ref_snap=ref_snap_for_walls,
                cur_ts=ts_now,
                cur_spot=float(spot_price),
                headroom_atr=call_headroom_atr,
                lot_size=lot_size,
                sample_count=sample_count,
            ),
            "put_wall": self._compute_wall_dynamics(
                wall_strike=put_wall_strike,
                side="PE",
                cur_map=cur_map,
                ref_snap=ref_snap_for_walls,
                cur_ts=ts_now,
                cur_spot=float(spot_price),
                headroom_atr=put_headroom_atr,
                lot_size=lot_size,
                sample_count=sample_count,
            ),
        }

        # Top-level positioning fields: rolling wins when warm (n >= 3).
        # On cold start (n < 3), NEVER fabricate LONG_BUILDUP from prev_close=0 + delta*dS cancellation!
        if sample_count >= self.MIN_SAMPLES_FOR_STATE and ewma_delta_flow is not None:
            ce_state = ce_rolling_state
            pe_state = pe_rolling_state
            delta_shares = ewma_delta_flow
            delta_lots = round(delta_shares / max(1, lot_size), 1)
            source_mode = "ROLLING_EWMA_ATM3"
        else:
            # Cold start: emit UNKNOWN unless spot_px_chg == 0 and bid/ask spread gives explicit micro-edge
            # (preserves single-shot viability smoke test without reviving the prev_close=0 bug).
            source_mode = "COLD_START_UNKNOWN"
            if spot_px_chg == 0.0 and (atm_strike_obj.call_ltp > 0 or atm_strike_obj.put_ltp > 0):
                ce_px_chg = round(atm_strike_obj.call_ltp - (atm_strike_obj.call_bid or atm_strike_obj.call_ltp), 2)
                pe_px_chg = round(atm_strike_obj.put_ltp - (atm_strike_obj.put_ask or atm_strike_obj.put_ltp), 2)
                _, _, delta_shares, delta_lots = self.classify_positioning_proxy(
                    ce_oi_chg=atm_strike_obj.call_change_oi,
                    pe_oi_chg=atm_strike_obj.put_change_oi,
                    ce_px_chg=ce_px_chg,
                    pe_px_chg=pe_px_chg,
                    spot_px_chg=0.0,
                    ce_delta=atm_strike_obj.call_delta,
                    pe_delta=atm_strike_obj.put_delta,
                    lot_size=lot_size,
                )
            else:
                delta_shares = 0.0
                delta_lots = 0.0
            ce_state = "UNKNOWN"
            pe_state = "UNKNOWN"

        veto_reasons: List[str] = []
        raw_observations: Dict[str, Any] = {
            "source_mode": source_mode,
            "call_ltp": atm_strike_obj.call_ltp,
            "put_ltp": atm_strike_obj.put_ltp,
            "call_spread_pct": round(ce_spread_pct, 2),
            "put_spread_pct": round(pe_spread_pct, 2),
            "call_oi_lots": atm_strike_obj.call_oi // max(1, lot_size),
            "put_oi_lots": atm_strike_obj.put_oi // max(1, lot_size),
            "call_wall_present": call_wall_obj is not None,
            "put_wall_present": put_wall_obj is not None,
        }

        def _evaluate_side_viability(
            *,
            opt_name: str,
            flow_ok: bool,
            flow_veto: str,
            headroom_atr: float,
            wall_key: str,
            wall_label: str,
            is_liquid: bool,
            spread_pct: float,
            oi_lots: int,
        ) -> bool:
            viable = True
            if not flow_ok:
                viable = False
                veto_reasons.append(flow_veto)
            w_dyn = wall_dynamics[wall_key]
            # An actively UNWINDING wall with confirming flow fuels a breakout rather than pinning spot.
            if headroom_atr < self.MIN_HEADROOM_ATR:
                if flow_ok and w_dyn.get("status") == "UNWINDING":
                    w_dyn["breakout_bypass"] = True
                    raw_observations[f"{wall_key}_unwinding_bypass"] = True
                else:
                    viable = False
                    veto_reasons.append(
                        f"Insufficient {wall_label} Headroom ({headroom_atr:.2f} ATR < {self.MIN_HEADROOM_ATR} ATR)"
                    )
            if not is_liquid:
                viable = False
                veto_reasons.append(
                    f"Illiquid ATM {opt_name} (Spread {spread_pct:.1f}%, OI Lots {oi_lots})"
                )
            return viable

        is_viable_ce = _evaluate_side_viability(
            opt_name="Call",
            flow_ok=(delta_shares > 0),
            flow_veto=f"Bearish/Neutral Dealer Delta Flow ({delta_shares} shares)",
            headroom_atr=call_headroom_atr,
            wall_key="call_wall",
            wall_label="Call Wall",
            is_liquid=ce_liquid,
            spread_pct=ce_spread_pct,
            oi_lots=atm_strike_obj.call_oi // max(1, lot_size),
        )
        is_viable_pe = _evaluate_side_viability(
            opt_name="Put",
            flow_ok=(delta_shares < 0),
            flow_veto=f"Bullish/Neutral Dealer Delta Flow ({delta_shares} shares)",
            headroom_atr=put_headroom_atr,
            wall_key="put_wall",
            wall_label="Put Wall",
            is_liquid=pe_liquid,
            spread_pct=pe_spread_pct,
            oi_lots=atm_strike_obj.put_oi // max(1, lot_size),
        )

        return SensibullAnalysisResult(
            symbol=sym,
            underlying_price=round(spot_price, 2),
            atm_strike=atm_k,
            call_wall_strike=call_wall_strike,
            put_wall_strike=put_wall_strike,
            call_wall_oi=call_wall_oi,
            put_wall_oi=put_wall_oi,
            call_wall_headroom_atr=call_headroom_atr,
            put_wall_headroom_atr=put_headroom_atr,
            max_pain_strike=max_pain_strike,
            effective_max_pain_weight=mp_weight,
            pcr=pcr,
            ce_state=ce_state,
            pe_state=pe_state,
            net_inferred_delta_flow=delta_shares,
            net_inferred_lots_flow=delta_lots,
            is_viable_ce=is_viable_ce,
            is_viable_pe=is_viable_pe,
            veto_reasons=veto_reasons,
            sample_count=sample_count,
            ce_rolling_state=ce_rolling_state,
            pe_rolling_state=pe_rolling_state,
            ewma_delta_flow=ewma_delta_flow,
            rolling_windows=rolling_windows,
            wall_dynamics=wall_dynamics,
            raw_observations=raw_observations,
        )
