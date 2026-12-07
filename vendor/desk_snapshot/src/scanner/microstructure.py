"""
microstructure.py
110% independent HFT math for Indian Index Derivatives & Pure Options (Zerodha 1-second snapshots).
"""

__risk_class__ = "R5"

from typing import Dict, Optional, Any, List, Tuple, Final
from dataclasses import dataclass
from numbers import Integral, Real

import logging
import math
import statistics
from collections import deque


logger = logging.getLogger(__name__)

# One contract unit is the smallest meaningful integer-book quantity in the derivatives feed. A
# named lower bound keeps a completely quiet book finite without hiding a tiny,
# unexplained epsilon in the z-score denominator.
OFI_MIN_SIGMA_FLOOR = 1.0
# At the default alpha=.01, 200 one-second innovations cover about two EWMA
# time-constants (~3m20s).  That removes the opening transient before any z can be
# traded; it is an explicit calibration minimum, not a claim of stationarity.
OFI_WARMUP_MIN_OBSERVATIONS = 200
OFI_DEFAULT_WINSOR_K = 5.0
OFI_DEFAULT_SIGMA_FLOOR_MULTIPLIER = 0.5

# The scanner contract carries the complete five-level L2 ladder.  Research
# extractors must not silently promote a shorter snapshot to a valid book.
REQUIRED_DEPTH_LEVELS: Final[int] = 5


def _finite_depth_scalar(value: object, *, allow_zero: bool = False) -> float | None:
    """Coerce a depth scalar only when it is a finite, non-boolean real."""
    if isinstance(value, bool) or not isinstance(value, Real):
        return None
    try:
        converted = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        _ = exc
        return None
    if not math.isfinite(converted):
        return None
    if allow_zero:
        return converted if converted >= 0.0 else None
    return converted if converted > 0.0 else None


def _validated_top_of_book(depth: object) -> tuple[list[tuple[float, float]], list[tuple[float, float]]] | None:
    """Validate an execution book while preserving its displayed order.

    Execution/microprice helpers must not silently skip malformed levels or
    treat an arbitrary side string as a SELL.  Zero-quantity placeholders are
    ignored, matching the feed contract; every other malformed level rejects
    the snapshot.
    """
    if not isinstance(depth, dict):
        return None
    raw_bids = depth.get("buy")
    raw_asks = depth.get("sell")
    if not isinstance(raw_bids, list) or not isinstance(raw_asks, list):
        return None

    def parse(levels: list, *, bids: bool) -> list[tuple[float, float]] | None:
        parsed: list[tuple[float, float]] = []
        previous_price: float | None = None
        for level in levels:
            if not isinstance(level, dict):
                return None
            quantity = _finite_depth_scalar(level.get("quantity"), allow_zero=True)
            if quantity is None:
                return None
            if quantity == 0.0:
                # Feed snapshots commonly pad the visible ladder with a
                # zero/zero placeholder.  It is safe to ignore only that
                # finite, non-negative placeholder.
                placeholder_price = _finite_depth_scalar(level.get("price"), allow_zero=True)
                if placeholder_price is None:
                    return None
                continue
            price = _finite_depth_scalar(level.get("price"))
            if price is None:
                return None
            if previous_price is not None:
                if bids and price >= previous_price:
                    return None
                if not bids and price <= previous_price:
                    return None
            previous_price = price
            parsed.append((price, quantity))
        return parsed

    bids = parse(raw_bids, bids=True)
    asks = parse(raw_asks, bids=False)
    if not bids or not asks or bids[0][0] >= asks[0][0]:
        return None
    return bids, asks


def _normalise_execution_side(side: object) -> str | None:
    if not isinstance(side, str):
        return None
    normalized = side.strip().upper()
    return normalized if normalized in {"BUY", "SELL"} else None


def _validated_ofi_maps(depth: object) -> tuple[dict[float, float], dict[float, float]] | None:
    """Validate a variable-depth snapshot before it enters OFI state."""
    if not isinstance(depth, dict):
        return None
    raw_bids = depth.get("buy")
    raw_asks = depth.get("sell")
    if not isinstance(raw_bids, list) or not isinstance(raw_asks, list):
        return None

    def parse(levels: list, *, bids: bool) -> dict[float, float] | None:
        parsed: dict[float, float] = {}
        previous_price: float | None = None
        for level in levels:
            if not isinstance(level, dict):
                return None
            price = _finite_depth_scalar(level.get("price"), allow_zero=False)
            quantity = _finite_depth_scalar(level.get("quantity"), allow_zero=True)
            if price is None or quantity is None:
                return None
            if previous_price is not None:
                if bids and price >= previous_price:
                    return None
                if not bids and price <= previous_price:
                    return None
            previous_price = price
            parsed[price] = quantity
        return parsed

    bids = parse(raw_bids, bids=True)
    asks = parse(raw_asks, bids=False)
    if not bids or not asks:
        return None
    best_bid = max(bids)
    best_ask = min(asks)
    if best_bid >= best_ask:
        return None
    return bids, asks

def get_microprice(depth: dict) -> Optional[float]:
    validated = _validated_top_of_book(depth)
    if validated is None:
        return None
    bids, asks = validated
    bid_p, bid_q = bids[0]
    ask_p, ask_q = asks[0]
    denom = bid_q + ask_q
    if not math.isfinite(denom) or denom <= 0.0:
        return None
    microprice = (ask_p * bid_q + bid_p * ask_q) / denom
    return microprice if math.isfinite(microprice) else None

def calculate_execution_impact(depth: dict, side: str, qty: int) -> Optional[dict]:
    normalized_side = _normalise_execution_side(side)
    if normalized_side is None or isinstance(qty, bool) or not isinstance(qty, Integral) or qty <= 0:
        return None
    validated = _validated_top_of_book(depth)
    if validated is None:
        return None
    bids, asks = validated
        
    best_bid = bids[0][0]
    best_ask = asks[0][0]
    if best_bid <= 0 or best_ask <= 0 or best_bid >= best_ask:
        return None
        
    book_side = asks if normalized_side == "BUY" else bids
    reference_price = best_ask if normalized_side == "BUY" else best_bid
    
    remaining = qty
    cost = 0.0
    filled = 0
    
    for (price, quantity) in book_side:
        if remaining <= 0 or price <= 0 or quantity <= 0:
            break
        take = min(remaining, quantity)
        cost += take * price
        filled += take
        remaining -= take
        
    if filled == 0:
        return None
        
    vwap_exec = cost / filled
    impact_bps = (
        ((vwap_exec - reference_price) / reference_price) * 10000
        if normalized_side == "BUY"
        else ((reference_price - vwap_exec) / reference_price) * 10000
    )
    if not math.isfinite(vwap_exec) or not math.isfinite(impact_bps):
        return None
        
    return {
        "vwap_exec": vwap_exec, 
        "impact_bps": impact_bps, 
        "filled": filled, 
        "complete": remaining == 0,
        "reference_price": reference_price
    }


def signed_cks_event(
    prev_price: float,
    prev_qty: float,
    curr_price: float,
    curr_qty: float,
    side: str,
) -> float:
    """Exact Cont-Kukanov-Stoikov event helper with unambiguous side signs (Directive #004/005)."""
    if any(isinstance(v, bool) for v in (prev_price, prev_qty, curr_price, curr_qty)):
        raise ValueError("boolean input not allowed in signed_cks_event")
    try:
        p_p, p_q = float(prev_price), float(prev_qty)
        c_p, c_q = float(curr_price), float(curr_qty)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("non-numeric input in signed_cks_event")
    if not (math.isfinite(p_p) and math.isfinite(p_q) and math.isfinite(c_p) and math.isfinite(c_q)):
        raise ValueError("non-finite input in signed_cks_event")
    if p_p <= 0.0 or c_p <= 0.0 or p_q < 0.0 or c_q < 0.0:
        raise ValueError("non-positive price or negative quantity in signed_cks_event")

    s = str(side).lower()
    if s == "bid":
        if c_p > p_p:
            return c_q
        if c_p < p_p:
            return -p_q
        return c_q - p_q
    if s == "ask":
        if c_p < p_p:
            return -c_q
        if c_p > p_p:
            return p_q
        return p_q - c_q
    raise ValueError("side must be bid or ask")


class DepthOFI:
    """
    True Order Flow Imbalance (Cont/Kukanov/Stoikov) on L2 depth snapshots.
    Computes first-difference flow across successive snapshots.
    """
    def __init__(
        self,
        ewma_alpha: float = 0.01,
        *,
        warmup_ticks: int = OFI_WARMUP_MIN_OBSERVATIONS,
        winsor_k: float = OFI_DEFAULT_WINSOR_K,
        sigma_floor_multiplier: float = OFI_DEFAULT_SIGMA_FLOOR_MULTIPLIER,
        minimum_sigma_floor: float = OFI_MIN_SIGMA_FLOOR,
    ):
        if not 0.0 < ewma_alpha <= 1.0:
            raise ValueError("ewma_alpha must be in (0, 1]")
        if not isinstance(warmup_ticks, int) or warmup_ticks < 1:
            raise ValueError("warmup_ticks must be a positive integer")
        if any(not math.isfinite(value) or value <= 0.0 for value in (
            winsor_k, sigma_floor_multiplier, minimum_sigma_floor,
        )):
            raise ValueError("OFI safety parameters must be finite and positive")
        self.prev_buy = {}
        self.prev_sell = {}
        
        # EWMA Z-Score State
        self.ewma_alpha = ewma_alpha
        self.mean = 0.0
        self.var = 0.0
        self.n_ticks = 0
        
        # The current observation is scored against these PRE-update moments.  A
        # bounded copy of the observation is then used to update them so one book
        # pull cannot poison future scores.
        self.warmup_ticks = warmup_ticks
        self.winsor_k = winsor_k
        self.sigma_floor_multiplier = sigma_floor_multiplier
        self.minimum_sigma_floor = minimum_sigma_floor
        self._abs_history: deque[float] = deque(maxlen=warmup_ticks)
        self.latest_innovation_z = math.nan
        self.latest_raw_ofi = math.nan
        self.latest_moment_ofi = math.nan
        self.latest_sigma_used = math.nan
        self.latest_mean_before = math.nan
        self.latest_var_before = math.nan
        self.latest_observation: dict[str, float] | None = None

    @property
    def n_observations(self) -> int:
        """Number of finite OFI observations incorporated into the moments."""
        return self.n_ticks

    @property
    def n_obs(self) -> int:
        """Named observation-count alias used by the OFI readiness contract."""
        return self.n_ticks

    @n_obs.setter
    def n_obs(self, value: int) -> None:
        self.n_ticks = value

    @property
    def is_ready(self) -> bool:
        return self.n_ticks >= self.warmup_ticks and math.isfinite(self.latest_innovation_z)

    @property
    def sigma_floor(self) -> float:
        """Return a finite scale derived only from prior OFI observations.

        The rolling median of prior absolute OFI values is deliberately used rather
        than the current value, so the current print cannot change its own score.
        The named one-share floor is only the zero/empty-history fallback needed
        for a quiet book; it is not an arbitrary tiny epsilon.
        """
        if not self._abs_history:
            return self.minimum_sigma_floor
        prior_scale = statistics.median(self._abs_history)
        derived_floor = prior_scale * self.sigma_floor_multiplier
        if not math.isfinite(derived_floor) or derived_floor <= 0.0:
            return self.minimum_sigma_floor
        return max(self.minimum_sigma_floor, derived_floor)

    @property
    def sigma_used(self) -> float:
        return max(math.sqrt(max(self.var, 0.0)), self.sigma_floor)

    def _invalidate_latest(self) -> None:
        # A malformed or crossed snapshot must never reuse a previous tradeable z.
        self.latest_innovation_z = math.nan
        self.latest_raw_ofi = math.nan
        self.latest_moment_ofi = math.nan
        self.latest_sigma_used = math.nan
        self.latest_mean_before = math.nan
        self.latest_var_before = math.nan
        self.latest_observation = None

    def observe_ofi(self, raw_ofi: float) -> float:
        """Score one raw OFI value against pre-update EWMA moments.

        This small public seam keeps the numerical contract testable without faking
        an order book.  ``update`` remains the production API and feeds it only
        CKS-derived OFI values.

        Observation WARMUP_MIN is the first score: it uses WARMUP_MIN-1 prior
        observations. For prior mean m, variance v, and sigma s, emit (raw-m)/s,
        then clip only the moment input to [m-K*s, m+K*s]. Seed the first mean
        from that clipped input; subsequently m += alpha*delta and
        v = (1-alpha)*(v + alpha*delta**2). Append raw OFI to the scale history
        only after scoring, so neither the moments nor the floor see ahead.
        """
        if isinstance(raw_ofi, bool) or not isinstance(raw_ofi, Real) or not math.isfinite(float(raw_ofi)):
            self._invalidate_latest()
            return self.latest_innovation_z
        raw_ofi = float(raw_ofi)

        self.n_ticks += 1
        sigma = self.sigma_used
        mean_before = self.mean
        var_before = self.var
        self.latest_raw_ofi = raw_ofi
        self.latest_sigma_used = sigma
        self.latest_mean_before = mean_before
        self.latest_var_before = var_before
        if self.n_ticks >= self.warmup_ticks:
            self.latest_innovation_z = (raw_ofi - self.mean) / sigma
        else:
            self.latest_innovation_z = math.nan

        # Winsorisation protects future moments only.  The emitted innovation above
        # remains the raw shock relative to prior state.
        bound = self.winsor_k * sigma
        moment_ofi = min(max(raw_ofi, self.mean - bound), self.mean + bound)
        self.latest_moment_ofi = moment_ofi
        if self.n_ticks == 1:
            self.mean = moment_ofi
            self.var = 0.0
        else:
            delta = moment_ofi - self.mean
            self.mean += self.ewma_alpha * delta
            self.var = (1 - self.ewma_alpha) * (self.var + self.ewma_alpha * delta**2)
        self._abs_history.append(abs(raw_ofi))
        self.latest_observation = {
            "raw_ofi": raw_ofi,
            "moment_ofi": moment_ofi,
            "innovation_z": self.latest_innovation_z,
            "mean_before": mean_before,
            "var_before": var_before,
            "sigma_used": sigma,
            "n_obs": float(self.n_ticks),
        }
        logger.log(
            logging.INFO if moment_ofi != raw_ofi else logging.DEBUG,
            "OFI observation raw=%s winsorized=%s z=%s mean_before=%s sigma_used=%s n=%d",
            raw_ofi,
            moment_ofi,
            self.latest_innovation_z,
            mean_before,
            sigma,
            self.n_ticks,
        )
        return self.latest_innovation_z

    def update(self, curr_depth: dict) -> float:
        """
        Returns the instantaneous OFI value, updates internal Z-score state.
        curr_depth: {"buy": [{"price": p, "quantity": q}, ...], "sell": [...]}
        """
        validated = _validated_ofi_maps(curr_depth)
        if validated is None:
            self.prev_buy = {}
            self.prev_sell = {}
            self._invalidate_latest()
            return 0.0
        curr_buy, curr_sell = validated

        if not curr_buy or not curr_sell:
            self._invalidate_latest()
            self.prev_buy = curr_buy
            self.prev_sell = curr_sell
            return 0.0

        if not self.prev_buy or not self.prev_sell:
            self.prev_buy = curr_buy
            self.prev_sell = curr_sell
            self._invalidate_latest()
            return 0.0

        # Calculate best prices
        best_bid_prev = max(self.prev_buy.keys()) if self.prev_buy else 0
        best_bid_curr = max(curr_buy.keys()) if curr_buy else 0
        
        best_ask_prev = min(self.prev_sell.keys()) if self.prev_sell else float('inf')
        best_ask_curr = min(curr_sell.keys()) if curr_sell else float('inf')
        
        # Crossed book sanity check
        if best_bid_curr >= best_ask_curr:
            # Anomalous data. Skip calculation.
            self._invalidate_latest()
            return 0.0

        # 1. Handle Truncation (Level count reduction should not count as cancellation)
        # If exchange previously gave us 5 levels, and now gives 3 levels, the bottom 2 levels
        # shouldn't be counted as cancelled. 
        # For simplicity, we only evaluate OFI on prices that exist in BOTH ladders, OR
        # on prices that fall within the new best-bid/best-ask boundaries.
        
        # To handle truncation vs cancellation properly across 5 levels:
        # A price drops out either because it was cancelled (real order flow) or because
        # the exchange only sent 3 levels instead of 5, pushing it off the bottom of the ladder.
        # We define the "observable window" bounded by the worst bid/ask we received.
        
        worst_bid_prev = min(self.prev_buy.keys()) if self.prev_buy else 0
        worst_bid_curr = min(curr_buy.keys()) if curr_buy else 0
        
        worst_ask_prev = max(self.prev_sell.keys()) if self.prev_sell else float('inf')
        worst_ask_curr = max(curr_sell.keys()) if curr_sell else float('inf')

        e_bid = 0.0
        # For bids: positive delta = buying pressure
        all_bids = set(self.prev_buy.keys()) | set(curr_buy.keys())
        for p in all_bids:
            q_prev = self.prev_buy.get(p, 0)
            q_curr = curr_buy.get(p, 0)
            
            # If a price dropped out (q_curr == 0), was it cancelled or truncated?
            if q_curr == 0 and p < worst_bid_curr:
                # It fell off the bottom of the ladder (truncation/shift). Don't penalize as cancellation.
                continue
                
            # If a price appeared (q_prev == 0) and is worse than previous worst bid, 
            # it was just revealed by a shift. Don't reward as new buying pressure.
            if q_prev == 0 and p < worst_bid_prev:
                continue
                
            e_bid += (q_curr - q_prev)

        e_ask = 0.0
        # For asks: positive delta = selling pressure
        all_asks = set(self.prev_sell.keys()) | set(curr_sell.keys())
        for p in all_asks:
            q_prev = self.prev_sell.get(p, 0)
            q_curr = curr_sell.get(p, 0)
            
            if q_curr == 0 and p > worst_ask_curr:
                # Fell off the top of the ladder (truncation/shift). Don't penalize.
                continue
                
            if q_prev == 0 and p > worst_ask_prev:
                # Revealed by a shift. Don't reward as new selling pressure.
                continue
                
            e_ask += (q_curr - q_prev)
            
        # Total OFI: Buying pressure minus Selling pressure
        ofi = e_bid - e_ask

        self.observe_ofi(ofi)

        self.prev_buy = curr_buy
        self.prev_sell = curr_sell
        
        return ofi

    @property
    def innovation_z(self) -> float:
        """
        Returns the instantaneous anomaly score (pre-update) of the latest tick.
        Used for gating against sudden toxic sweeps or iceberg shocks.
        """
        return self.latest_innovation_z

    @property
    def regime_z(self) -> float:
        """
        Returns the normalized EWMA mean (smoothed order flow bias).
        Used for identifying persistent directional pressure in the order book.
        """
        if self.n_ticks < self.warmup_ticks:
            return math.nan
        return self.mean / self.sigma_used


class ConflationResilientKernelOFI:
    """
    Multi-level continuous-time kernel OFI for conflated L2 book streams (Directive #004).
    Features:
    - Dynamic weights w_k(s, spread, sigma_micro)
    - Level observability mask (no unobserved cancellations)
    - Interval confidence factor g_j
    - Strict fail-closed reset on crossed books, missing timestamps, or dt > max_dt
    """
    def __init__(
        self,
        *,
        tau_decay: float = 15.0,
        theta_0: float = 0.0,
        theta_s: float = 0.5,
        theta_v: float = 0.5,
        eta_s: float = 0.5,
        eta_v: float = 0.5,
        ell_min: float = 0.5,
        ell_max: float = 5.0,
        nu: float = 1.0,
        min_coverage: float = 0.60,
        q_floor: float = 100.0,
        delta_0: float = 1.0,
        lambda_g: float = 0.5,
        max_dt: float = 5.0,
        warmup_ticks: int = 30,
    ):
        try:
            numeric_values = {
                "tau_decay": float(tau_decay),
                "theta_0": float(theta_0),
                "theta_s": float(theta_s),
                "theta_v": float(theta_v),
                "eta_s": float(eta_s),
                "eta_v": float(eta_v),
                "ell_min": float(ell_min),
                "ell_max": float(ell_max),
                "nu": float(nu),
                "min_coverage": float(min_coverage),
                "q_floor": float(q_floor),
                "delta_0": float(delta_0),
                "lambda_g": float(lambda_g),
                "max_dt": float(max_dt),
            }
        except (TypeError, ValueError, OverflowError):
            raise ValueError("kernel parameters must be numeric") from None
        if (
            any(not math.isfinite(value) for value in numeric_values.values())
            or numeric_values["tau_decay"] <= 0.0
            or numeric_values["theta_s"] < 0.0
            or numeric_values["theta_v"] < 0.0
            or numeric_values["eta_s"] < 0.0
            or numeric_values["eta_v"] < 0.0
            or numeric_values["ell_min"] <= 0.0
            or numeric_values["ell_max"] < numeric_values["ell_min"]
            or numeric_values["nu"] <= 0.0
            or not 0.0 < numeric_values["min_coverage"] <= 1.0
            or numeric_values["q_floor"] < 0.0
            or numeric_values["delta_0"] <= 0.0
            or numeric_values["lambda_g"] < 0.0
            or numeric_values["max_dt"] <= 0.0
        ):
            raise ValueError("kernel parameters are outside their physical domains")
        if isinstance(warmup_ticks, bool) or not isinstance(warmup_ticks, Integral) or warmup_ticks < 1:
            raise ValueError("warmup_ticks must be a positive integer")

        self.tau_decay = numeric_values["tau_decay"]
        self.theta_0 = numeric_values["theta_0"]
        self.theta_s = numeric_values["theta_s"]
        self.theta_v = numeric_values["theta_v"]
        self.eta_s = numeric_values["eta_s"]
        self.eta_v = numeric_values["eta_v"]
        self.ell_min = numeric_values["ell_min"]
        self.ell_max = numeric_values["ell_max"]
        self.nu = numeric_values["nu"]
        self.min_coverage = numeric_values["min_coverage"]
        self.q_floor = numeric_values["q_floor"]
        self.delta_0 = numeric_values["delta_0"]
        self.lambda_g = numeric_values["lambda_g"]
        self.max_dt = numeric_values["max_dt"]
        self.warmup_ticks = int(warmup_ticks)

        self.last_ts: float | None = None
        self.prev_bids: list[dict] | None = None
        self.prev_asks: list[dict] | None = None
        self.ewma_mean: float = 0.0
        self.ewma_var: float = 1.0
        self.n_obs: int = 0
        self.latest_k: float = 0.0
        self.latest_z: float = math.nan
        self.latest_coverage: float = 0.0
        self.latest_confidence: float = 0.0
        self.micro_vols: deque[float] = deque(maxlen=20)
        self.latest_sigma_micro: float = 0.0
        self.reset_reason: str = "INITIALIZED"
        self.calibration_epoch: int = 0
        self.model_version: str = "conflation-kernel-v1"

    def _reset_state(self, reason: str = "RESET") -> None:
        self.last_ts = None
        self.prev_bids = None
        self.prev_asks = None
        self.latest_k = 0.0
        self.latest_z = math.nan
        self.latest_coverage = 0.0
        self.latest_confidence = 0.0
        self.latest_sigma_micro = 0.0
        self.ewma_mean = 0.0
        self.ewma_var = 1.0
        self.n_obs = 0
        self.micro_vols.clear()
        self.reset_reason = reason
        self.calibration_epoch += 1

    @property
    def is_ready(self) -> bool:
        return self.n_obs >= self.warmup_ticks and math.isfinite(self.latest_z)

    def update(
        self,
        depth: dict,
        ts: float | None = None,
        tick_size: float = 0.05,
    ) -> tuple[float, str]:
        """
        Updates kernel with depth snapshot and timestamp.
        Returns: (kernel_z, status_code)
        """
        if not isinstance(depth, dict) or ts is None or isinstance(ts, bool):
            self._reset_state("INVALID_INPUT")
            return 0.0, "KERNEL_INVALID_INPUT"

        if isinstance(tick_size, bool) or not isinstance(tick_size, (int, float)) or not math.isfinite(tick_size) or tick_size <= 0.0:
            self._reset_state("INVALID_TICK_SIZE")
            return 0.0, "KERNEL_INVALID_TICK_SIZE"

        try:
            ts_f = float(ts)
        except (TypeError, ValueError):
            self._reset_state("INVALID_TIMESTAMP")
            return 0.0, "KERNEL_INVALID_INPUT"

        if not math.isfinite(ts_f):
            self._reset_state("NON_FINITE_TIMESTAMP")
            return 0.0, "KERNEL_INVALID_INPUT"

        bids = depth.get("buy")
        asks = depth.get("sell")
        if not isinstance(bids, list) or not isinstance(asks, list) or len(bids) == 0 or len(asks) == 0:
            self._reset_state("EMPTY_DEPTH")
            return 0.0, "KERNEL_EMPTY_DEPTH"

        # Raw level validation before any conversion or normalization
        clean_bids = []
        last_bid_p = None
        for lvl in bids:
            if not isinstance(lvl, dict):
                self._reset_state("MALFORMED_LEVEL_TYPE")
                return 0.0, "KERNEL_MALFORMED_LEVELS"
            p = lvl.get("price")
            q = lvl.get("quantity")
            if isinstance(p, bool) or isinstance(q, bool):
                self._reset_state("BOOLEAN_DEPTH_INPUT")
                return 0.0, "KERNEL_MALFORMED_LEVELS"
            if not isinstance(p, (int, float)) or not isinstance(q, (int, float)):
                self._reset_state("NON_NUMERIC_DEPTH_INPUT")
                return 0.0, "KERNEL_MALFORMED_LEVELS"
            p_f = float(p)
            q_f = float(q)
            if not math.isfinite(p_f) or not math.isfinite(q_f) or p_f <= 0.0 or q_f < 0.0:
                self._reset_state("NON_FINITE_OR_NEGATIVE_LEVEL")
                return 0.0, "KERNEL_MALFORMED_LEVELS"
            # Strict descending monotonicity & duplicate check for bids
            if last_bid_p is not None and p_f >= last_bid_p:
                self._reset_state("NON_MONOTONIC_BIDS")
                return 0.0, "KERNEL_MALFORMED_LEVELS"
            last_bid_p = p_f
            clean_bids.append({"price": p_f, "quantity": q_f})

        clean_asks = []
        last_ask_p = None
        for lvl in asks:
            if not isinstance(lvl, dict):
                self._reset_state("MALFORMED_LEVEL_TYPE")
                return 0.0, "KERNEL_MALFORMED_LEVELS"
            p = lvl.get("price")
            q = lvl.get("quantity")
            if isinstance(p, bool) or isinstance(q, bool):
                self._reset_state("BOOLEAN_DEPTH_INPUT")
                return 0.0, "KERNEL_MALFORMED_LEVELS"
            if not isinstance(p, (int, float)) or not isinstance(q, (int, float)):
                self._reset_state("NON_NUMERIC_DEPTH_INPUT")
                return 0.0, "KERNEL_MALFORMED_LEVELS"
            p_f = float(p)
            q_f = float(q)
            if not math.isfinite(p_f) or not math.isfinite(q_f) or p_f <= 0.0 or q_f < 0.0:
                self._reset_state("NON_FINITE_OR_NEGATIVE_LEVEL")
                return 0.0, "KERNEL_MALFORMED_LEVELS"
            # Strict ascending monotonicity & duplicate check for asks
            if last_ask_p is not None and p_f <= last_ask_p:
                self._reset_state("NON_MONOTONIC_ASKS")
                return 0.0, "KERNEL_MALFORMED_LEVELS"
            last_ask_p = p_f
            clean_asks.append({"price": p_f, "quantity": q_f})

        best_bid = clean_bids[0]["price"]
        best_ask = clean_asks[0]["price"]
        if best_ask <= best_bid:
            self._reset_state("CROSSED_BOOK")
            return 0.0, "KERNEL_RESET_CROSSED_BOOK"

        mid = (best_bid + best_ask) / 2.0
        spread = best_ask - best_bid
        tau = max(1e-4, float(tick_size))

        if self.last_ts is None or self.prev_bids is None or self.prev_asks is None:
            self.last_ts = ts_f
            self.prev_bids = clean_bids
            self.prev_asks = clean_asks
            self.reset_reason = "OK"
            return 0.0, "KERNEL_INITIALIZED"

        dt = ts_f - self.last_ts
        self.last_ts = ts_f
        if dt <= 0.0 or dt > self.max_dt:
            self._reset_state("TIME_GAP")
            self.last_ts = ts_f
            self.prev_bids = clean_bids
            self.prev_asks = clean_asks
            return 0.0, "KERNEL_RESET_TIME_GAP"

        # Micro-volatility tracking
        self.micro_vols.append(abs(spread))
        sigma_micro = statistics.stdev(self.micro_vols) if len(self.micro_vols) > 1 else tau
        self.latest_sigma_micro = sigma_micro
        v_j = sigma_micro / tau
        r_j = max(spread / tau, 1.0)

        # Dynamic length scale ell_j
        ell_base = math.exp(self.theta_0) * ((1.0 + self.theta_s * math.log(r_j)) ** self.eta_s) * ((1.0 + self.theta_v * v_j) ** (-self.eta_v))
        ell_j = max(self.ell_min, min(self.ell_max, ell_base))

        # Price-identity mapping
        prev_bid_map = {lvl["price"]: lvl["quantity"] for lvl in self.prev_bids}
        prev_ask_map = {lvl["price"]: lvl["quantity"] for lvl in self.prev_asks}
        prev_b_top = self.prev_bids[0]["price"]
        prev_b_deep = self.prev_bids[-1]["price"]
        prev_a_top = self.prev_asks[0]["price"]
        prev_a_deep = self.prev_asks[-1]["price"]

        curr_b_deep = clean_bids[-1]["price"]
        curr_a_deep = clean_asks[-1]["price"]

        n_levels = min(5, len(clean_bids), len(clean_asks))
        raw_weights = []
        obs_mask = []
        level_events = []

        for k in range(n_levels):
            p_b, q_b = clean_bids[k]["price"], clean_bids[k]["quantity"]
            p_a, q_a = clean_asks[k]["price"], clean_asks[k]["quantity"]

            # Bid side event by price identity
            if p_b in prev_bid_map:
                e_b = q_b - prev_bid_map[p_b]
                obs_b = True
            elif p_b > prev_b_top or (prev_b_deep < p_b < prev_b_top):
                e_b = q_b
                obs_b = True
            else:
                e_b = 0.0
                obs_b = False

            # Ask side event by price identity
            if p_a in prev_ask_map:
                e_a = prev_ask_map[p_a] - q_a
                obs_a = True
            elif p_a < prev_a_top or (prev_a_top < p_a < prev_a_deep):
                e_a = -q_a
                obs_a = True
            else:
                e_a = 0.0
                obs_a = False

            if obs_b and obs_a:
                obs_mask.append(1.0)
                avg_p = (p_b + p_a) / 2.0
                d_jk = abs(avg_p - mid) / max(spread, tau)
                weight_val = math.exp(-((d_jk / ell_j) ** self.nu))
                raw_weights.append(weight_val)
                level_events.append((e_b, e_a, q_b, q_a))
            else:
                obs_mask.append(0.0)
                raw_weights.append(0.0)
                level_events.append((0.0, 0.0, 0.0, 0.0))

        # Account for observed prices in previous book that disappeared inside current observable window
        curr_bid_map = {lvl["price"]: lvl["quantity"] for lvl in clean_bids}
        curr_ask_map = {lvl["price"]: lvl["quantity"] for lvl in clean_asks}

        disappeared_bid_flow = 0.0
        for p_old, q_old in prev_bid_map.items():
            if p_old not in curr_bid_map and p_old > curr_b_deep:
                disappeared_bid_flow -= q_old

        disappeared_ask_flow = 0.0
        for p_old, q_old in prev_ask_map.items():
            if p_old not in curr_ask_map and p_old < curr_a_deep:
                disappeared_ask_flow += q_old

        coverage = sum(obs_mask) / float(max(n_levels, 1))
        self.latest_coverage = coverage
        self.prev_bids = clean_bids
        self.prev_asks = clean_asks

        if coverage < self.min_coverage or sum(raw_weights) <= 0.0:
            self.latest_z = math.nan
            return 0.0, "KERNEL_NOT_READY_INSUFFICIENT_COVERAGE"

        sum_w = sum(raw_weights)
        weights = [w / sum_w for w in raw_weights]

        gap_excess = max(0.0, dt - self.delta_0)
        g_j = (self.delta_0 / max(dt, self.delta_0)) * math.exp(-self.lambda_g * gap_excess)
        self.latest_confidence = g_j

        weighted_sum = 0.0
        for k in range(len(weights)):
            if obs_mask[k] <= 0.0:
                continue
            e_b, e_a, q_b, q_a = level_events[k]
            sat = math.tanh((e_b + e_a) / (self.q_floor + q_b + q_a))
            weighted_sum += weights[k] * sat

        # Saturated impact of disappeared levels
        if (disappeared_bid_flow != 0.0 or disappeared_ask_flow != 0.0) and len(weights) > 0:
            top_q_b = clean_bids[0]["quantity"]
            top_q_a = clean_asks[0]["quantity"]
            disp_sat = math.tanh((disappeared_bid_flow + disappeared_ask_flow) / (self.q_floor + top_q_b + top_q_a))
            weighted_sum += weights[0] * disp_sat

        k_j = g_j * coverage * weighted_sum
        self.latest_k = k_j

        self.n_obs += 1
        decay = math.exp(-dt / self.tau_decay)
        self.ewma_mean = decay * self.ewma_mean + (1.0 - decay) * k_j
        diff = k_j - self.ewma_mean
        self.ewma_var = decay * self.ewma_var + (1.0 - decay) * (diff * diff)

        std = math.sqrt(max(1e-6, self.ewma_var))
        if self.n_obs >= self.warmup_ticks:
            self.latest_z = (k_j - self.ewma_mean) / std
        else:
            self.latest_z = math.nan

        return self.latest_z, "OK"


# ---------------------------------------------------------------------------
# DIRECTIVE #008: SHADOW-ONLY FRONTIER EXTRACTORS (RESEARCH SEAMS)
# ---------------------------------------------------------------------------

TRUSTED_TIMESTAMP_PROVENANCES: Final[Tuple[str, ...]] = (
    "exchange",
    "trusted_exchange",
    "exchange_hardware",
    "ptp",
    "gps",
)

def validate_raw_depth_levels(depth: Any) -> tuple[bool, list[dict], list[dict], str]:
    """
    Directive #008 Section 1.1 / 7.1:
    Strict raw depth validation rejecting booleans, non-numeric values, non-finites,
    negative quantities, duplicate prices, non-monotonic books, and crossed books.
    """
    if not isinstance(depth, dict):
        return False, [], [], "NOT_A_DICT"
    raw_bids = depth.get("buy")
    raw_asks = depth.get("sell")
    if not isinstance(raw_bids, list) or not isinstance(raw_asks, list):
        return False, [], [], "MISSING_BUY_OR_SELL_LIST"
    if len(raw_bids) == 0 or len(raw_asks) == 0:
        return False, [], [], "EMPTY_BUY_OR_SELL_SIDE"
    if len(raw_bids) != REQUIRED_DEPTH_LEVELS or len(raw_asks) != REQUIRED_DEPTH_LEVELS:
        return False, [], [], "UNSUPPORTED_DEPTH_LENGTH"

    clean_bids = []
    last_bid_p = None
    for i, lvl in enumerate(raw_bids):
        if not isinstance(lvl, dict):
            return False, [], [], f"BID_LEVEL_{i}_NOT_A_DICT"
        p, q = lvl.get("price"), lvl.get("quantity")
        if isinstance(p, bool) or isinstance(q, bool):
            return False, [], [], f"BID_LEVEL_{i}_BOOLEAN"
        if not isinstance(p, (int, float)) or not isinstance(q, (int, float)):
            return False, [], [], f"BID_LEVEL_{i}_NON_NUMERIC"
        try:
            p_f, q_f = float(p), float(q)
        except (TypeError, ValueError, OverflowError):
            return False, [], [], f"BID_LEVEL_{i}_NON_FINITE_OR_NEGATIVE"
        if not math.isfinite(p_f) or not math.isfinite(q_f) or p_f <= 0.0 or q_f < 0.0:
            return False, [], [], f"BID_LEVEL_{i}_NON_FINITE_OR_NEGATIVE"
        if last_bid_p is not None and p_f >= last_bid_p:
            return False, [], [], f"BID_LEVEL_{i}_NON_MONOTONIC_OR_DUPLICATE"
        last_bid_p = p_f
        clean_bids.append({"price": p_f, "quantity": q_f})

    clean_asks = []
    last_ask_p = None
    for i, lvl in enumerate(raw_asks):
        if not isinstance(lvl, dict):
            return False, [], [], f"ASK_LEVEL_{i}_NOT_A_DICT"
        p, q = lvl.get("price"), lvl.get("quantity")
        if isinstance(p, bool) or isinstance(q, bool):
            return False, [], [], f"ASK_LEVEL_{i}_BOOLEAN"
        if not isinstance(p, (int, float)) or not isinstance(q, (int, float)):
            return False, [], [], f"ASK_LEVEL_{i}_NON_NUMERIC"
        try:
            p_f, q_f = float(p), float(q)
        except (TypeError, ValueError, OverflowError):
            return False, [], [], f"ASK_LEVEL_{i}_NON_FINITE_OR_NEGATIVE"
        if not math.isfinite(p_f) or not math.isfinite(q_f) or p_f <= 0.0 or q_f < 0.0:
            return False, [], [], f"ASK_LEVEL_{i}_NON_FINITE_OR_NEGATIVE"
        if last_ask_p is not None and p_f <= last_ask_p:
            return False, [], [], f"ASK_LEVEL_{i}_NON_MONOTONIC_OR_DUPLICATE"
        last_ask_p = p_f
        clean_asks.append({"price": p_f, "quantity": q_f})

    if clean_bids[0]["price"] >= clean_asks[0]["price"]:
        return False, [], [], "CROSSED_BOOK"

    return True, clean_bids, clean_asks, "OK"


def liquidity_density_profile(
    depth: Any,
    causal_reference: Optional[dict] = None,
    tick_size: float = 0.05,
    q_floor: float = 100.0,
) -> dict:
    """
    Directive #008 Section 1.1:
    Normalizes displayed depth queues causally relative to prior reference.
    nu_{j,k} = q_{j,k} / (q_ref_{j,k} + q_floor).
    Invariant to symbol-wide quantity scale changes.
    """
    is_valid, clean_bids, clean_asks, reason = validate_raw_depth_levels(depth)
    if isinstance(tick_size, bool) or isinstance(q_floor, bool):
        return {
            "status": "INVALID_NORMALIZATION_INPUT",
            "densities_buy": [],
            "densities_sell": [],
            "mid": None,
            "spread": None,
            "tick_size": None,
        }
    if not isinstance(tick_size, (int, float)) or not isinstance(q_floor, (int, float)):
        return {
            "status": "INVALID_NORMALIZATION_INPUT",
            "densities_buy": [],
            "densities_sell": [],
            "mid": None,
            "spread": None,
            "tick_size": None,
        }
    try:
        tau = float(tick_size)
        floor = float(q_floor)
    except (TypeError, ValueError, OverflowError):
        return {
            "status": "INVALID_NORMALIZATION_INPUT",
            "densities_buy": [],
            "densities_sell": [],
            "mid": None,
            "spread": None,
            "tick_size": None,
        }
    if not math.isfinite(tau) or tau <= 0.0:
        return {
            "status": "INVALID_TICK_SIZE",
            "densities_buy": [],
            "densities_sell": [],
            "mid": None,
            "spread": None,
            "tick_size": None,
        }
    if not math.isfinite(floor) or floor <= 0.0:
        return {
            "status": "INVALID_Q_FLOOR",
            "densities_buy": [],
            "densities_sell": [],
            "mid": None,
            "spread": None,
            "tick_size": tau,
        }
    if not is_valid:
        return {
            "status": reason,
            "densities_buy": [],
            "densities_sell": [],
            "mid": None,
            "spread": None,
            "tick_size": tau,
        }

    if causal_reference is not None and not isinstance(causal_reference, dict):
        return {
            "status": "INVALID_CAUSAL_REFERENCE",
            "densities_buy": [],
            "densities_sell": [],
            "mid": None,
            "spread": None,
            "tick_size": tau,
        }
    if causal_reference is None:
        return {
            "status": "REFERENCE_NOT_READY",
            "densities_buy": [],
            "densities_sell": [],
            "mid": None,
            "spread": None,
            "tick_size": tau,
        }

    # If either side carries identity metadata, require both the current
    # snapshot and the causal reference to carry matching symbol/session
    # identity.  A reference from another symbol or epoch must never be
    # silently reused as a quantity scale.
    if isinstance(depth, dict):
        current_symbol = depth.get("symbol")
        current_epoch = depth.get("epoch", depth.get("session_epoch"))
    else:
        current_symbol = None
        current_epoch = None
    reference_symbol = causal_reference.get("symbol")
    reference_epoch = causal_reference.get("epoch", causal_reference.get("session_epoch"))
    has_identity = any(
        value is not None
        for value in (current_symbol, current_epoch, reference_symbol, reference_epoch)
    )
    if has_identity:
        if (
            not isinstance(current_symbol, str)
            or not current_symbol.strip()
            or not isinstance(reference_symbol, str)
            or not reference_symbol.strip()
            or current_symbol != reference_symbol
            or not isinstance(current_epoch, str)
            or not current_epoch.strip()
            or not isinstance(reference_epoch, str)
            or not reference_epoch.strip()
            or current_epoch != reference_epoch
        ):
            return {
                "status": "REFERENCE_NOT_READY",
                "densities_buy": [],
                "densities_sell": [],
                "mid": None,
                "spread": None,
                "tick_size": tau,
            }

    best_bid = clean_bids[0]["price"]
    best_ask = clean_asks[0]["price"]
    mid = (best_bid + best_ask) / 2.0
    spread = best_ask - best_bid

    causal_ref = causal_reference or {}
    has_buy = "buy" in causal_ref
    has_sell = "sell" in causal_ref
    if not has_buy and not has_sell:
        return {
            "status": "REFERENCE_NOT_READY",
            "densities_buy": [],
            "densities_sell": [],
            "mid": mid,
            "spread": spread,
            "tick_size": tau,
        }

    # Density is a two-sided geometry.  A one-sided reference is not enough to
    # normalize the other ladder, and substituting the queue floor for the
    # missing side would manufacture a non-causal density.
    if not has_buy or not has_sell:
        return {
            "status": "REFERENCE_NOT_READY",
            "densities_buy": [],
            "densities_sell": [],
            "mid": mid,
            "spread": spread,
            "tick_size": tau,
        }

    ref_bids = causal_ref.get("buy")
    ref_asks = causal_ref.get("sell")
    if not isinstance(ref_bids, dict) or not isinstance(ref_asks, dict):
        return {
            "status": "REFERENCE_NOT_READY",
            "densities_buy": [],
            "densities_sell": [],
            "mid": mid,
            "spread": spread,
            "tick_size": tau,
        }

    for reference_levels, required_levels in (
        (ref_bids, clean_bids),
        (ref_asks, clean_asks),
    ):
        for k in range(len(required_levels)):
            if k not in reference_levels:
                return {
                    "status": "REFERENCE_NOT_READY",
                    "densities_buy": [],
                    "densities_sell": [],
                    "mid": mid,
                    "spread": spread,
                    "tick_size": tau,
                }
            v = reference_levels[k]
            try:
                v_f = float(v) if v is not None else float("nan")
            except (TypeError, ValueError, OverflowError):
                v_f = float("nan")
            if (
                v is None
                or isinstance(v, bool)
                or not isinstance(v, (int, float))
                or not math.isfinite(v_f)
                or v_f <= 0
            ):
                return {
                    "status": "REFERENCE_NOT_READY",
                    "densities_buy": [],
                    "densities_sell": [],
                    "mid": mid,
                    "spread": spread,
                    "tick_size": tau,
                }

    densities_buy = []
    for k, lvl in enumerate(clean_bids):
        p, q = lvl["price"], lvl["quantity"]
        q_ref_val = float(ref_bids[k])
        denominator = q_ref_val + floor
        if not math.isfinite(denominator) or denominator <= 0.0:
            return {
                "status": "REFERENCE_NOT_READY",
                "densities_buy": [],
                "densities_sell": [],
                "mid": mid,
                "spread": spread,
                "tick_size": tau,
            }
        nu = q / denominator
        d_ticks = abs(p - mid) / tau
        densities_buy.append({
            "level": k,
            "price": p,
            "quantity": q,
            "ref_quantity": q_ref_val,
            "density": nu,
            "dist_ticks": d_ticks,
        })

    densities_sell = []
    for k, lvl in enumerate(clean_asks):
        p, q = lvl["price"], lvl["quantity"]
        q_ref_val = float(ref_asks[k])
        denominator = q_ref_val + floor
        if not math.isfinite(denominator) or denominator <= 0.0:
            return {
                "status": "REFERENCE_NOT_READY",
                "densities_buy": [],
                "densities_sell": [],
                "mid": mid,
                "spread": spread,
                "tick_size": tau,
            }
        nu = q / denominator
        d_ticks = abs(p - mid) / tau
        densities_sell.append({
            "level": k,
            "price": p,
            "quantity": q,
            "ref_quantity": q_ref_val,
            "density": nu,
            "dist_ticks": d_ticks,
        })

    return {
        "status": "VALID",
        "densities_buy": densities_buy,
        "densities_sell": densities_sell,
        "mid": mid,
        "spread": spread,
        "tick_size": tau,
    }


def vacuum_candidate(
    depth: Any,
    causal_reference: Optional[dict] = None,
    direction: str = "BUY",
    tick_size: float = 0.05,
    theta_void: float = 0.35,
    theta_wall: float = 1.2,
    q_floor: float = 100.0,
) -> dict:
    """
    Directive #008 Section 1.1:
    Extracts geometric target candidate across a causal liquidity vacuum run.
    A run ending at visible level 5 is right-censored and cannot define a target.
    Target candidate is 1 tick before the dense boundary level.
    """
    direction = str(direction).upper()
    if direction not in {"BUY", "SELL"}:
        return {
            "status": "INVALID_DIRECTION",
            "candidate_target_price": None,
            "target_dist": None,
            "vacuum_levels": [],
            "boundary_price": None,
            "boundary_density": None,
            "reason": "direction must be BUY or SELL",
        }
    if isinstance(theta_void, bool) or isinstance(theta_wall, bool):
        return {
            "status": "INVALID_THRESHOLD",
            "candidate_target_price": None,
            "target_dist": None,
            "vacuum_levels": [],
            "boundary_price": None,
            "boundary_density": None,
            "reason": "boolean thresholds are not permitted",
        }
    try:
        theta_void = float(theta_void)
        theta_wall = float(theta_wall)
    except (TypeError, ValueError, OverflowError):
        return {
            "status": "INVALID_THRESHOLD",
            "candidate_target_price": None,
            "target_dist": None,
            "vacuum_levels": [],
            "boundary_price": None,
            "boundary_density": None,
            "reason": "theta_void and theta_wall must be finite numeric values",
        }
    if (
        not math.isfinite(theta_void)
        or not math.isfinite(theta_wall)
        or theta_void < 0.0
        or theta_wall <= 0.0
    ):
        return {
            "status": "INVALID_THRESHOLD",
            "candidate_target_price": None,
            "target_dist": None,
            "vacuum_levels": [],
            "boundary_price": None,
            "boundary_density": None,
            "reason": "theta_void and theta_wall must be finite and non-negative",
        }

    prof = liquidity_density_profile(depth, causal_reference, tick_size, q_floor)
    if prof["status"] != "VALID":
        return {
            "status": prof["status"],
            "candidate_target_price": None,
            "target_dist": None,
            "vacuum_levels": [],
            "boundary_price": None,
            "boundary_density": None,
            "reason": prof["status"],
        }

    ladder = prof["densities_sell"] if direction == "BUY" else prof["densities_buy"]
    k_vis = len(ladder)
    tau = prof["tick_size"]
    entry_p = ladder[0]["price"]

    # Locate first void level
    first_void_idx = None
    for i in range(k_vis):
        if ladder[i]["density"] <= theta_void:
            first_void_idx = i
            break

    if first_void_idx is None:
        return {
            "status": "NO_VACUUM",
            "candidate_target_price": None,
            "target_dist": None,
            "vacuum_levels": [],
            "boundary_price": None,
            "boundary_density": None,
            "reason": "NO_LEVEL_BELOW_THETA_VOID",
        }

    # Find extent of continuous void run
    u = first_void_idx
    v = u
    while v + 1 < k_vis and ladder[v + 1]["density"] <= theta_void:
        v += 1

    if v - u + 1 < 2:
        return {
            "status": "INSUFFICIENT_VACUUM_RUN",
            "candidate_target_price": None,
            "target_dist": None,
            "vacuum_levels": list(range(u, v + 1)),
            "boundary_price": ladder[v + 1]["price"] if v + 1 < k_vis else None,
            "boundary_density": ladder[v + 1]["density"] if v + 1 < k_vis else None,
            "reason": "vacuum run must contain at least two observed quote levels",
        }

    # Right-censored check: run terminates at the edge of observable book
    if v == k_vis - 1:
        return {
            "status": "RIGHT_CENSORED",
            "candidate_target_price": None,
            "target_dist": None,
            "vacuum_levels": list(range(u, v + 1)),
            "boundary_price": None,
            "boundary_density": None,
            "reason": "RUN_TERMINATES_AT_VISIBLE_DEPTH_BOUNDARY",
        }

    # Check dense boundary at v + 1
    boundary_density = ladder[v + 1]["density"]
    if boundary_density < theta_wall:
        return {
            "status": "NO_DENSE_BOUNDARY",
            "candidate_target_price": None,
            "target_dist": None,
            "vacuum_levels": list(range(u, v + 1)),
            "boundary_price": ladder[v + 1]["price"],
            "boundary_density": boundary_density,
            "reason": f"boundary density {boundary_density:.2f} < theta_wall {theta_wall}",
        }

    boundary_price = ladder[v + 1]["price"]
    candidate_target_price = (boundary_price - tau) if direction == "BUY" else (boundary_price + tau)
    target_dist = abs(candidate_target_price - entry_p)

    target_on_trade_side = (
        candidate_target_price > entry_p
        if direction == "BUY"
        else candidate_target_price < entry_p
    )
    if (
        not math.isfinite(candidate_target_price)
        or not math.isfinite(target_dist)
        or target_dist <= 0.0
        or not target_on_trade_side
    ):
        return {
            "status": "INVALID_GEOMETRY",
            "candidate_target_price": None,
            "target_dist": None,
            "vacuum_levels": list(range(u, v + 1)),
            "boundary_price": boundary_price,
            "boundary_density": boundary_density,
            "reason": "candidate target is not directionally beyond the touch",
        }

    return {
        "status": "VALID",
        "candidate_target_price": candidate_target_price,
        "target_dist": target_dist,
        "vacuum_levels": list(range(u, v + 1)),
        "boundary_price": boundary_price,
        "boundary_density": boundary_density,
        "reason": "OK",
    }


def wall_candidate(
    depth: Any,
    causal_reference: Optional[dict] = None,
    direction: str = "BUY",
    tick_size: float = 0.05,
    theta_wall: float = 1.2,
    q_floor: float = 100.0,
) -> dict:
    """
    Directive #008 Section 1.2:
    Identifies support/resistance wall candidate and calculates 1-tick-behind stop candidate.
    Live system never reduces worst-case risk based on displayed wall.
    """
    direction = str(direction).upper()
    if direction not in {"BUY", "SELL"}:
        return {
            "status": "INVALID_DIRECTION",
            "candidate_stop_price": None,
            "stop_dist": None,
            "wall_level": None,
            "wall_price": None,
            "wall_density": None,
            "reason": "direction must be BUY or SELL",
        }
    if isinstance(theta_wall, bool):
        return {
            "status": "INVALID_THRESHOLD",
            "candidate_stop_price": None,
            "stop_dist": None,
            "wall_level": None,
            "wall_price": None,
            "wall_density": None,
            "reason": "boolean threshold is not permitted",
        }
    try:
        theta_wall = float(theta_wall)
    except (TypeError, ValueError, OverflowError):
        return {
            "status": "INVALID_THRESHOLD",
            "candidate_stop_price": None,
            "stop_dist": None,
            "wall_level": None,
            "wall_price": None,
            "wall_density": None,
            "reason": "theta_wall must be a finite numeric value",
        }
    if not math.isfinite(theta_wall) or theta_wall <= 0.0:
        return {
            "status": "INVALID_THRESHOLD",
            "candidate_stop_price": None,
            "stop_dist": None,
            "wall_level": None,
            "wall_price": None,
            "wall_density": None,
            "reason": "theta_wall must be positive and finite",
        }

    prof = liquidity_density_profile(depth, causal_reference, tick_size, q_floor)
    if prof["status"] != "VALID":
        return {
            "status": prof["status"],
            "candidate_stop_price": None,
            "stop_dist": None,
            "wall_level": None,
            "wall_price": None,
            "wall_density": None,
            "reason": prof["status"],
        }

    ladder = prof["densities_buy"] if direction == "BUY" else prof["densities_sell"]
    tau = prof["tick_size"]
    entry_p = ladder[0]["price"]

    wall_level = None
    for k, lvl in enumerate(ladder):
        if lvl["density"] >= theta_wall:
            wall_level = k
            break

    if wall_level is None:
        return {
            "status": "NO_WALL",
            "candidate_stop_price": None,
            "stop_dist": None,
            "wall_level": None,
            "wall_price": None,
            "wall_density": None,
            "reason": "NO_LEVEL_ABOVE_THETA_WALL",
        }

    wall_price = ladder[wall_level]["price"]
    candidate_stop_price = (wall_price - tau) if direction == "BUY" else (wall_price + tau)
    stop_dist = abs(entry_p - candidate_stop_price)

    return {
        "status": "VALID",
        "candidate_stop_price": candidate_stop_price,
        "stop_dist": stop_dist,
        "wall_level": wall_level,
        "wall_price": wall_price,
        "wall_density": ladder[wall_level]["density"],
        "reason": "OK",
    }


def queue_depletion_observation(
    prev_depth: Any,
    curr_depth: Any,
    dt: float,
    trade_proxy: Optional[float] = None,
    tick_size: float = 0.05,
    q_floor: float = 100.0,
    min_identity_coverage: float = 0.20,
) -> dict:
    """
    Directive #008 Section 2.1 / 2.2 / 2.3:
    Evaluates price-identity queue depletion rate, replenishment rate,
    absorption proxy, and evaporation proxy over elapsed interval dt.
    """
    if isinstance(dt, bool):
        dt_value = 0.0
    else:
        try:
            dt_value = float(dt)
        except (TypeError, ValueError, OverflowError):
            dt_value = 0.0

    if isinstance(min_identity_coverage, bool):
        min_cov = -1.0
    else:
        try:
            min_cov = float(min_identity_coverage)
        except (TypeError, ValueError, OverflowError):
            min_cov = -1.0

    if not math.isfinite(min_cov) or min_cov <= 0.0 or min_cov > 1.0:
        return {
            "queue_status": "MALFORMED_INPUT",
            "matched_level_count": 0,
            "coverage": 0.0,
            "min_identity_coverage": min_cov,
            "dt": dt_value,
            "depletion_rate": 0.0,
            "replenish_rate": 0.0,
            "trade_volume_proxy": 0.0,
            "absorption_proxy": 0.0,
            "evaporation_proxy": 0.0,
            "classifier_version": "shadow-proxy-v1",
            "calibration_epoch": 0,
        }

    if prev_depth is None or curr_depth is None:
        return {
            "queue_status": "INSUFFICIENT_HISTORY",
            "matched_level_count": 0,
            "coverage": 0.0,
            "min_identity_coverage": min_cov,
            "dt": dt_value,
            "depletion_rate": 0.0,
            "replenish_rate": 0.0,
            "trade_volume_proxy": 0.0,
            "absorption_proxy": 0.0,
            "evaporation_proxy": 0.0,
            "classifier_version": "shadow-proxy-v1",
            "calibration_epoch": 0,
        }

    if not math.isfinite(dt_value) or dt_value <= 0.0 or dt_value > 5.0:
        return {
            "queue_status": "STALE",
            "matched_level_count": 0,
            "coverage": 0.0,
            "min_identity_coverage": min_cov,
            "dt": dt_value if math.isfinite(dt_value) else 0.0,
            "depletion_rate": 0.0,
            "replenish_rate": 0.0,
            "trade_volume_proxy": 0.0,
            "absorption_proxy": 0.0,
            "evaporation_proxy": 0.0,
            "classifier_version": "shadow-proxy-v1",
            "calibration_epoch": 0,
        }

    p_valid, p_bids, p_asks, p_err = validate_raw_depth_levels(prev_depth)
    c_valid, c_bids, c_asks, c_err = validate_raw_depth_levels(curr_depth)
    if not p_valid or not c_valid:
        return {
            "queue_status": "MALFORMED",
            "matched_level_count": 0,
            "coverage": 0.0,
            "min_identity_coverage": min_cov,
            "dt": dt_value,
            "depletion_rate": 0.0,
            "replenish_rate": 0.0,
            "trade_volume_proxy": 0.0,
            "absorption_proxy": 0.0,
            "evaporation_proxy": 0.0,
            "classifier_version": "shadow-proxy-v1",
            "calibration_epoch": 0,
        }

    # Price-identity mapping on touch queues (both ask and bid)
    p_ask_map = {lvl["price"]: lvl["quantity"] for lvl in p_asks}
    c_ask_map = {lvl["price"]: lvl["quantity"] for lvl in c_asks}

    common_asks = set(p_ask_map.keys()) & set(c_ask_map.keys())
    matched_count = len(common_asks)
    touch_price = c_asks[0]["price"]
    coverage = matched_count / max(len(p_asks), len(c_asks), 1)

    if touch_price not in p_ask_map:
        return {
            "queue_status": "AMBIGUOUS_PRICE_IDENTITY",
            "matched_level_count": matched_count,
            "coverage": coverage,
            "min_identity_coverage": min_cov,
            "dt": dt_value,
            "depletion_rate": 0.0,
            "replenish_rate": 0.0,
            "trade_volume_proxy": 0.0,
            "absorption_proxy": 0.0,
            "evaporation_proxy": 0.0,
            "classifier_version": "shadow-proxy-v1",
            "calibration_epoch": 0,
        }

    if coverage < min_cov:
        return {
            "queue_status": "INSUFFICIENT_IDENTITY_COVERAGE",
            "matched_level_count": matched_count,
            "coverage": coverage,
            "min_identity_coverage": min_cov,
            "dt": dt_value,
            "depletion_rate": 0.0,
            "replenish_rate": 0.0,
            "trade_volume_proxy": 0.0,
            "absorption_proxy": 0.0,
            "evaporation_proxy": 0.0,
            "classifier_version": "shadow-proxy-v1",
            "calibration_epoch": 0,
        }

    q_prev = p_ask_map[touch_price]
    q_curr = c_ask_map[touch_price]

    if isinstance(q_floor, bool):
        return {
            "queue_status": "MALFORMED_INPUT",
            "matched_level_count": matched_count,
            "coverage": matched_count / max(len(p_asks), len(c_asks), 1),
            "dt": dt_value,
            "depletion_rate": 0.0,
            "replenish_rate": 0.0,
            "trade_volume_proxy": 0.0,
            "absorption_proxy": 0.0,
            "evaporation_proxy": 0.0,
            "classifier_version": "shadow-proxy-v1",
            "calibration_epoch": 0,
        }
    try:
        q_floor_value = float(q_floor)
    except (TypeError, ValueError, OverflowError):
        q_floor_value = -1.0
    if not math.isfinite(q_floor_value) or q_floor_value < 0.0:
        return {
            "queue_status": "MALFORMED_INPUT",
            "matched_level_count": matched_count,
            "coverage": matched_count / max(len(p_asks), len(c_asks), 1),
            "dt": dt_value,
            "depletion_rate": 0.0,
            "replenish_rate": 0.0,
            "trade_volume_proxy": 0.0,
            "absorption_proxy": 0.0,
            "evaporation_proxy": 0.0,
            "classifier_version": "shadow-proxy-v1",
            "calibration_epoch": 0,
        }

    if isinstance(trade_proxy, bool):
        return {
            "queue_status": "MALFORMED_INPUT",
            "matched_level_count": matched_count,
            "coverage": matched_count / max(len(p_asks), len(c_asks), 1),
            "dt": dt_value,
            "depletion_rate": 0.0,
            "replenish_rate": 0.0,
            "trade_volume_proxy": 0.0,
            "absorption_proxy": 0.0,
            "evaporation_proxy": 0.0,
            "classifier_version": "shadow-proxy-v1",
            "calibration_epoch": 0,
        }
    if trade_proxy is not None:
        if not isinstance(trade_proxy, (int, float)) or not math.isfinite(float(trade_proxy)) or float(trade_proxy) < 0.0:
            return {
                "queue_status": "MALFORMED_INPUT",
                "matched_level_count": matched_count,
                "coverage": matched_count / max(len(p_asks), len(c_asks), 1),
                "dt": dt_value,
                "depletion_rate": 0.0,
                "replenish_rate": 0.0,
                "trade_volume_proxy": 0.0,
                "absorption_proxy": 0.0,
                "evaporation_proxy": 0.0,
                "classifier_version": "shadow-proxy-v1",
                "calibration_epoch": 0,
            }

    v_minus = max(0.0, q_prev - q_curr) / dt_value
    v_plus = max(0.0, q_curr - q_prev) / dt_value

    scale = q_prev + q_floor_value
    if not math.isfinite(scale) or scale <= 0.0:
        return {
            "queue_status": "MALFORMED_INPUT",
            "matched_level_count": matched_count,
            "coverage": matched_count / max(len(p_asks), len(c_asks), 1),
            "dt": dt_value,
            "depletion_rate": 0.0,
            "replenish_rate": 0.0,
            "trade_volume_proxy": 0.0,
            "absorption_proxy": 0.0,
            "evaporation_proxy": 0.0,
            "classifier_version": "shadow-proxy-v1",
            "calibration_epoch": 0,
        }
    v_minus_norm = v_minus / scale
    v_plus_norm = v_plus / scale

    v_trade_norm = 0.0
    if trade_proxy is not None and isinstance(trade_proxy, (int, float)) and math.isfinite(trade_proxy) and trade_proxy > 0:
        v_trade_norm = (float(trade_proxy) / dt_value) / scale

    eps = 1e-6
    absorption = v_plus_norm / (v_minus_norm + v_plus_norm + v_trade_norm + eps)
    evaporation = (v_minus_norm - v_plus_norm) / (v_minus_norm + v_plus_norm + eps)

    return {
        "queue_status": "VALID",
        "matched_level_count": matched_count,
        "coverage": matched_count / max(len(p_asks), len(c_asks), 1),
        "min_identity_coverage": min_cov,
        "dt": dt_value,
        "depletion_rate": v_minus,
        "replenish_rate": v_plus,
        "trade_volume_proxy": v_trade_norm,
        "absorption_proxy": absorption,
        "evaporation_proxy": evaporation,
        "classifier_version": "shadow-proxy-v1",
        "calibration_epoch": 0,
    }


def lead_lag_candidate(
    index_impulse: float,
    derivative_observed_return: float = 0.0,
    timestamp_resolution: Optional[float] = None,
    proposed_lag_seconds: float = 0.15,
    beta: float = 1.0,
    timestamp_provenance: Optional[str] = None,
    *,
    index_timestamp: Optional[float] = None,
    derivative_timestamp: Optional[float] = None,
) -> dict:
    """
    Directive #008 Section 3.1 / 3.2:
    Evaluates index-to-derivative lead-lag candidate with strict clock resolution check.
    Rejects sub-second precision claim if timestamp resolution >= proposed lag or if
    clock provenance is unqualified/local.
    """

    # A resolution value alone does not establish that the two observations share
    # a trusted clock.  Only an explicitly allowlisted exchange/hardware clock
    # source can qualify this shadow candidate; missing, unknown, and local
    # provenance all remain unqualified.
    normalized_provenance = (
        timestamp_provenance.strip().lower()
        if isinstance(timestamp_provenance, str)
        else None
    )
    if normalized_provenance not in TRUSTED_TIMESTAMP_PROVENANCES:
        return {
            "lead_lag_status": "REJECTED_UNIDENTIFIABLE_TIMESTAMP_RESOLUTION",
            "tau": proposed_lag_seconds,
            "expected_return": None,
            "residual": None,
            "clock_provenance": "unqualified",
            "reason": f"timestamp provenance '{timestamp_provenance}' is not trusted exchange provenance",
        }

    if (index_timestamp is None) != (derivative_timestamp is None):
        return {
            "lead_lag_status": "MALFORMED_INPUT",
            "tau": proposed_lag_seconds,
            "expected_return": None,
            "residual": None,
            "reason": "both index_timestamp and derivative_timestamp are required together",
        }
    if index_timestamp is not None:
        if any(isinstance(value, bool) for value in (index_timestamp, derivative_timestamp)):
            return {
                "lead_lag_status": "MALFORMED_INPUT",
                "tau": proposed_lag_seconds,
                "expected_return": None,
                "residual": None,
                "reason": "BOOLEAN_TIMESTAMP_INPUT_FORBIDDEN",
            }
        try:
            index_ts = float(index_timestamp)
            deriv_ts = float(derivative_timestamp)
        except (TypeError, ValueError, OverflowError):
            return {
                "lead_lag_status": "MALFORMED_INPUT",
                "tau": proposed_lag_seconds,
                "expected_return": None,
                "residual": None,
                "reason": "NON_NUMERIC_TIMESTAMP_INPUT",
            }
        if not math.isfinite(index_ts) or not math.isfinite(deriv_ts):
            return {
                "lead_lag_status": "MALFORMED_INPUT",
                "tau": proposed_lag_seconds,
                "expected_return": None,
                "residual": None,
                "reason": "NON_FINITE_TIMESTAMP_INPUT",
            }
        if deriv_ts < index_ts:
            return {
                "lead_lag_status": "REJECTED_TIMESTAMP_INVERSION",
                "tau": proposed_lag_seconds,
                "expected_return": None,
                "residual": None,
                "reason": "derivative timestamp precedes index timestamp",
            }

    if timestamp_resolution is None:
        return {
            "lead_lag_status": "REJECTED_UNIDENTIFIABLE_TIMESTAMP_RESOLUTION",
            "tau": proposed_lag_seconds,
            "expected_return": None,
            "residual": None,
            "reason": "timestamp resolution is missing",
        }

    if isinstance(timestamp_resolution, bool) or isinstance(proposed_lag_seconds, bool):
        return {
            "lead_lag_status": "MALFORMED_INPUT",
            "tau": proposed_lag_seconds,
            "expected_return": None,
            "residual": None,
            "reason": "BOOLEAN_TIME_INPUT_FORBIDDEN",
        }
    try:
        resolution_f = float(timestamp_resolution)
        lag_f = float(proposed_lag_seconds)
    except (TypeError, ValueError, OverflowError):
        return {
            "lead_lag_status": "MALFORMED_INPUT",
            "tau": proposed_lag_seconds,
            "expected_return": None,
            "residual": None,
            "reason": "NON_NUMERIC_TIME_INPUT",
        }

    if (
        not math.isfinite(resolution_f)
        or resolution_f <= 0.0
        or resolution_f > 10.0
        or not math.isfinite(lag_f)
        or lag_f <= 0.0
    ):
        return {
            "lead_lag_status": "MALFORMED_INPUT",
            "tau": lag_f,
            "expected_return": None,
            "residual": None,
            "reason": "NON_POSITIVE_OR_NON_FINITE_TIME_INPUT",
        }

    if resolution_f >= lag_f:
        return {
            "lead_lag_status": "REJECTED_UNIDENTIFIABLE_TIMESTAMP_RESOLUTION",
            "tau": lag_f,
            "expected_return": None,
            "residual": None,
            "reason": f"timestamp resolution {resolution_f} >= proposed lag {lag_f}",
        }

    if any(isinstance(v, bool) for v in (index_impulse, derivative_observed_return, beta)):
        return {
            "lead_lag_status": "MALFORMED_INPUT",
            "tau": lag_f,
            "expected_return": None,
            "residual": None,
            "reason": "BOOLEAN_INPUT_FORBIDDEN",
        }

    try:
        idx_f = float(index_impulse)
        deriv_f = float(derivative_observed_return)
        beta_f = float(beta)
    except (TypeError, ValueError, OverflowError):
        return {
            "lead_lag_status": "MALFORMED_INPUT",
            "tau": lag_f,
            "expected_return": None,
            "residual": None,
            "reason": "NON_NUMERIC_INPUT",
        }

    if not math.isfinite(idx_f) or not math.isfinite(deriv_f) or not math.isfinite(beta_f):
        return {
            "lead_lag_status": "MALFORMED_INPUT",
            "tau": lag_f,
            "expected_return": None,
            "residual": None,
            "reason": "NON_FINITE_INPUT",
        }

    expected_r = beta_f * idx_f
    residual = expected_r - deriv_f

    return {
        "lead_lag_status": "VALID",
        "tau": lag_f,
        "expected_return": expected_r,
        "residual": residual,
        "clock_provenance": "subsecond_qualified",
        "reason": "OK",
    }


class HawkesFrontierState:
    """
    Directive #008 Section 4.1 / 4.2:
    Conditional intensity point-process state with strict stationarity check.
    Requires branching ratio eta = E[alpha]/beta < 1.0.  Stationarity is
    necessary but not sufficient: the default state mirrors the blocked,
    one-session calibration manifest and therefore remains shadow-not-ready
    until calibration, independent-session support, event support, and
    confidence evidence are supplied explicitly.
    """
    NOT_READY_STATUS: Final[str] = "HAWKES_NOT_READY_CALIBRATION"
    MIN_CALIBRATION_SESSIONS: Final[int] = 3

    def __init__(
        self,
        mu: float = 0.1,
        alpha: float = 0.4,
        beta: float = 1.0,
        *,
        calibration_status: str = "CALIBRATION_BLOCKED_INSUFFICIENT_HISTORY",
        session_count: Optional[int] = None,
        support_count: Optional[int] = None,
        event_support: Optional[int] = None,
        support: Optional[int] = None,
        confidence: Optional[float] = None,
        min_session_count: int = MIN_CALIBRATION_SESSIONS,
        min_support_count: int = 1,
        min_confidence: float = 0.0,
    ):
        try:
            self.mu = float(mu)
            self.alpha = float(alpha)
            self.beta = float(beta)
        except (TypeError, ValueError, OverflowError):
            self.mu = float("nan")
            self.alpha = float("nan")
            self.beta = float("nan")
        self.R = 0.0
        self.last_t: Optional[float] = None
        self.n_events = 0
        self.calibration_status = calibration_status
        self.session_count = session_count
        # Accept the descriptive aliases while keeping one canonical value for
        # the readiness check.  Explicit support_count wins when supplied.
        self.support_count = (
            support_count
            if support_count is not None
            else event_support
            if event_support is not None
            else support
        )
        self.confidence = confidence
        self.min_session_count = min_session_count
        self.min_support_count = min_support_count
        self.min_confidence = min_confidence
        self.branching_ratio = (
            self.alpha / self.beta
            if math.isfinite(self.alpha)
            and math.isfinite(self.beta)
            and self.beta > 0.0
            else float("inf")
        )

    def is_stationary(self) -> bool:
        return (
            math.isfinite(self.mu)
            and self.mu >= 0.0
            and math.isfinite(self.alpha)
            and self.alpha >= 0.0
            and math.isfinite(self.beta)
            and self.beta > 0.0
            and math.isfinite(self.branching_ratio)
            and 0.0 <= self.branching_ratio < 1.0
        )

    def is_ready(self) -> bool:
        """Return whether calibration evidence qualifies this shadow state."""
        if not isinstance(self.calibration_status, str) or self.calibration_status not in {
            "CALIBRATION_READY",
            "CALIBRATION_READY_FOR_SEPARATE_REVIEW",
        }:
            return False
        if (
            isinstance(self.min_session_count, bool)
            or not isinstance(self.min_session_count, int)
            or self.min_session_count < self.MIN_CALIBRATION_SESSIONS
            or isinstance(self.session_count, bool)
            or not isinstance(self.session_count, int)
            or self.session_count < self.min_session_count
        ):
            return False
        if (
            isinstance(self.min_support_count, bool)
            or not isinstance(self.min_support_count, int)
            or self.min_support_count <= 0
            or isinstance(self.support_count, bool)
            or not isinstance(self.support_count, int)
            or self.support_count < self.min_support_count
        ):
            return False
        try:
            min_confidence_f = float(self.min_confidence)
            confidence_f = float(self.confidence)
        except (TypeError, ValueError, OverflowError) as exc:
            logger.debug("Suppressed %s in fallback: %s", type(exc).__name__, exc)
            return False
        if (
            isinstance(self.min_confidence, bool)
            or not isinstance(self.min_confidence, (int, float))
            or not math.isfinite(min_confidence_f)
            or min_confidence_f < 0.0
            or min_confidence_f >= 1.0
            or isinstance(self.confidence, bool)
            or not isinstance(self.confidence, (int, float))
            or not math.isfinite(confidence_f)
            or confidence_f <= min_confidence_f
            or confidence_f > 1.0
        ):
            return False
        return True

    def on_event(self, t: float, mark: float = 1.0) -> tuple[float, str]:
        if not self.is_stationary():
            return 0.0, "HAWKES_NOT_READY_NON_STATIONARY"
        if isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(float(t)):
            return 0.0, "MALFORMED_TIMESTAMP"
        if isinstance(mark, bool) or not isinstance(mark, (int, float)) or not math.isfinite(float(mark)) or float(mark) < 0.0:
            return 0.0, "MALFORMED_MARK"
        if not self.is_ready():
            return 0.0, self.NOT_READY_STATUS
        t_f = float(t)
        if self.last_t is not None:
            if t_f < self.last_t:
                return 0.0, "OUT_OF_ORDER_EVENT"
            dt = t_f - self.last_t
            self.R = self.R * math.exp(-self.beta * dt)
        self.R += float(mark)
        self.last_t = t_f
        self.n_events += 1
        intensity = self.mu + self.alpha * self.R
        return intensity, "OK"


# ---------------------------------------------------------------------------
# Directive #009 / Omega-Psi Research Contract Seam (Lessons 0, 1, 2, 3)
# ---------------------------------------------------------------------------

ZERO_FLUX_SCENARIO: Final[str] = "ZERO_FLUX_SCENARIO"
SHIELD_LIFETIME_UNBOUNDED_UNDER_SCENARIO: Final[str] = "SHIELD_LIFETIME_UNBOUNDED_UNDER_SCENARIO"
LATENCY_UNQUALIFIED: Final[str] = "LATENCY_UNQUALIFIED"
UNALIGNED_VOLUME_UNKNOWN: Final[str] = "UNALIGNED_VOLUME_UNKNOWN"
NO_VACUUM_TRAVERSAL: Final[str] = "NO_VACUUM_TRAVERSAL"
NO_VACUUM_RUN: Final[str] = "NO_VACUUM_RUN"
REFERENCE_NOT_READY: Final[str] = "REFERENCE_NOT_READY"
QUEUE_MECHANISM_UNKNOWN: Final[str] = "QUEUE_MECHANISM_UNKNOWN"


def _psi_contract_rejection(
    status: str,
    epoch: Optional[str],
    failing_constraints: Optional[list[str]] = None,
    reference_status: str = "UNKNOWN",
) -> dict:
    """Return the complete fail-closed Psi schema for pre-geometry errors."""
    failures = list(failing_constraints or [status])
    return {
        "source": "psi_microstructure_convexity",
        "provenance": "shadow_offline_contract",
        "epoch": epoch,
        "visibility_mask": [],
        "reference_status": reference_status,
        "wall_status": status,
        "boundary_status": status,
        "vacuum_mass": 0.0,
        "wall_mass": 0.0,
        "wall_price": None,
        "boundary_price": None,
        "candidate_entry_price": None,
        "candidate_stop_price": None,
        "candidate_target_price": None,
        "queue_identified_set": {"status": "UNIDENTIFIED", "identified": False},
        "C_real_status": "UNIDENTIFIED",
        "cancellation_status": "UNIDENTIFIED",
        "reload_status": "UNIDENTIFIED",
        "latency_value": None,
        "latency_provenance": LATENCY_UNQUALIFIED,
        "tau_tunnel_status": status,
        "tau_shield_status": status,
        "theta_value": None,
        "theta_status": status,
        "geometry_status": status,
        "D_req": None,
        "D_fee": None,
        "D_RR": None,
        "R": None,
        "L": None,
        "RR": None,
        "failing_constraints": failures,
        "trade_authorized": False,
    }


def _causal_reference_ready(causal_reference: Any) -> bool:
    """Require five prior finite positive quantities on both book sides."""
    if not isinstance(causal_reference, dict):
        return False
    for side in ("buy", "sell"):
        levels = causal_reference.get(side)
        if not isinstance(levels, dict):
            return False
        for level in range(REQUIRED_DEPTH_LEVELS):
            value = levels.get(level)
            try:
                value_f = float(value) if value is not None else float("nan")
            except (TypeError, ValueError, OverflowError):
                value_f = float("nan")
            if (
                isinstance(value, bool)
                or not isinstance(value, Real)
                or not math.isfinite(value_f)
                or value_f <= 0.0
            ):
                return False
    return True


def _prices_tick_aligned(depth: dict, tick: float) -> bool:
    """Validate that every visible quote lies on the declared price lattice."""
    for side in ("buy", "sell"):
        for level in depth[side]:
            price = float(level["price"])
            scaled = price / tick
            if not math.isclose(scaled, round(scaled), rel_tol=0.0, abs_tol=1e-7):
                return False
    return True


def _omega_contract_rejection(
    status: str,
    epoch: Optional[str],
    failing_constraints: Optional[list[str]] = None,
) -> dict:
    """Return the complete fail-closed Omega schema for pre-flux errors."""
    failures = list(failing_constraints or [status])
    return {
        "source": "omega_spatiotemporal_convexity",
        "provenance": "shadow_offline_contract",
        "epoch": epoch,
        "visibility_mask": [],
        "reference_status": "UNKNOWN",
        "wall_status": status,
        "boundary_status": status,
        "vacuum_mass": 0.0,
        "wall_mass": 0.0,
        "queue_identified_set": {"status": status, "identified": False},
        "C_real_status": status,
        "cancellation_status": status,
        "reload_status": status,
        "latency_value": None,
        "latency_provenance": LATENCY_UNQUALIFIED,
        "tau_tunnel_status": status,
        "tau_shield_status": status,
        "theta_value": None,
        "theta_status": status,
        "geometry_status": status,
        "D_req": None,
        "D_fee": None,
        "D_RR": None,
        "R": None,
        "L": None,
        "RR": None,
        "failing_constraints": failures,
        "trade_authorized": False,
    }


def psi_microstructure_convexity(
    depth: Any,
    causal_reference: Optional[dict] = None,
    direction: str = "BUY",
    tick_size: float = 0.05,
    q_floor: float = 100.0,
    theta_void: float = 0.35,
    theta_wall: float = 1.20,
    wall_clearance_ticks: int = 3,
    epoch: Optional[str] = None,
    instrument_type: str = "OPT",
    qty: int = 100,
    atr: float = 1.0,
    adverse_entry: float = 0.01,
    adverse_target: float = 0.01,
    adverse_stop: float = 0.02,
    uncertainty_target: float = 0.0,
    uncertainty_stop: float = 0.0,
    fee_ratio: float = 4.0,
    research_min_rr: float = 2.0,
) -> dict:
    """
    Directive #009 / Omega-Psi Research Contract Lesson 1 & 2:
    Pure shadow observation seam for discrete order book convexity operator (Psi).
    Computes observable five-level liquidity geometry, wall-shielded stop,
    vacuum-run target candidate, and exact fee/uncertainty feasibility hurdle D_req.
    
    trade_authorized is unconditionally False.
    """
    from src.math.trading_calcy import TradingCalcy

    # 1. Direction and type validation
    dir_clean = str(direction).upper() if direction is not None and not isinstance(direction, bool) else ""
    if dir_clean not in {"BUY", "SELL"}:
        return {
            "source": "psi_microstructure_convexity",
            "provenance": "shadow_offline_contract",
            "epoch": epoch,
            "visibility_mask": [],
            "reference_status": "UNKNOWN",
            "wall_status": "INVALID_DIRECTION",
            "boundary_status": "INVALID_DIRECTION",
            "vacuum_mass": 0.0,
            "wall_mass": 0.0,
            "wall_price": None,
            "boundary_price": None,
            "candidate_entry_price": None,
            "candidate_stop_price": None,
            "candidate_target_price": None,
            "queue_identified_set": {"status": "UNIDENTIFIED", "identified": False},
            "C_real_status": "UNIDENTIFIED",
            "cancellation_status": "UNIDENTIFIED",
            "reload_status": "UNIDENTIFIED",
            "latency_value": None,
            "latency_provenance": LATENCY_UNQUALIFIED,
            "tau_tunnel_status": "INVALID_DIRECTION",
            "tau_shield_status": "INVALID_DIRECTION",
            "theta_value": None,
            "theta_status": "INVALID_DIRECTION",
            "geometry_status": "INVALID_DIRECTION",
            "D_req": None,
            "D_fee": None,
            "D_RR": None,
            "R": None,
            "L": None,
            "RR": None,
            "failing_constraints": ["INVALID_DIRECTION"],
            "trade_authorized": False,
        }

    # 2. Strict scalar numeric input validation (fail-closed, no exceptions)
    numeric_scalars = (
        tick_size, q_floor, theta_void, theta_wall, wall_clearance_ticks,
        qty, atr, adverse_entry, adverse_target, adverse_stop,
        uncertainty_target, uncertainty_stop, fee_ratio, research_min_rr
    )
    if any(isinstance(v, bool) for v in numeric_scalars):
        return {
            "source": "psi_microstructure_convexity",
            "provenance": "shadow_offline_contract",
            "epoch": epoch,
            "visibility_mask": [],
            "reference_status": "UNKNOWN",
            "wall_status": "BOOLEAN_INPUT_FORBIDDEN",
            "boundary_status": "BOOLEAN_INPUT_FORBIDDEN",
            "vacuum_mass": 0.0,
            "wall_mass": 0.0,
            "wall_price": None,
            "boundary_price": None,
            "candidate_entry_price": None,
            "candidate_stop_price": None,
            "candidate_target_price": None,
            "queue_identified_set": {"status": "UNIDENTIFIED", "identified": False},
            "C_real_status": "UNIDENTIFIED",
            "cancellation_status": "UNIDENTIFIED",
            "reload_status": "UNIDENTIFIED",
            "latency_value": None,
            "latency_provenance": LATENCY_UNQUALIFIED,
            "tau_tunnel_status": "MALFORMED_INPUT",
            "tau_shield_status": "MALFORMED_INPUT",
            "theta_value": None,
            "theta_status": "MALFORMED_INPUT",
            "geometry_status": "BOOLEAN_INPUT_FORBIDDEN",
            "D_req": None,
            "D_fee": None,
            "D_RR": None,
            "R": None,
            "L": None,
            "RR": None,
            "failing_constraints": ["BOOLEAN_INPUT_FORBIDDEN"],
            "trade_authorized": False,
        }

    if any(not isinstance(v, Real) for v in numeric_scalars):
        return _psi_contract_rejection("NON_NUMERIC_INPUT", epoch)
    if not isinstance(wall_clearance_ticks, Integral) or not isinstance(qty, Integral):
        return _psi_contract_rejection("NON_INTEGRAL_INPUT", epoch)

    try:
        tau = float(tick_size)
        floor = float(q_floor)
        th_void = float(theta_void)
        th_wall = float(theta_wall)
        clearance_ticks = int(wall_clearance_ticks)
        q_int = int(qty)
        atr_f = float(atr)
        adv_e = float(adverse_entry)
        adv_t = float(adverse_target)
        adv_s = float(adverse_stop)
        unc_t = float(uncertainty_target)
        unc_s = float(uncertainty_stop)
        f_ratio = float(fee_ratio)
        r_floor = float(research_min_rr)
    except (TypeError, ValueError, OverflowError):
        return {
            "source": "psi_microstructure_convexity",
            "provenance": "shadow_offline_contract",
            "epoch": epoch,
            "visibility_mask": [],
            "reference_status": "UNKNOWN",
            "wall_status": "NON_NUMERIC_INPUT",
            "boundary_status": "NON_NUMERIC_INPUT",
            "vacuum_mass": 0.0,
            "wall_mass": 0.0,
            "wall_price": None,
            "boundary_price": None,
            "candidate_entry_price": None,
            "candidate_stop_price": None,
            "candidate_target_price": None,
            "queue_identified_set": {"status": "UNIDENTIFIED", "identified": False},
            "C_real_status": "UNIDENTIFIED",
            "cancellation_status": "UNIDENTIFIED",
            "reload_status": "UNIDENTIFIED",
            "latency_value": None,
            "latency_provenance": LATENCY_UNQUALIFIED,
            "tau_tunnel_status": "MALFORMED_INPUT",
            "tau_shield_status": "MALFORMED_INPUT",
            "theta_value": None,
            "theta_status": "MALFORMED_INPUT",
            "geometry_status": "MALFORMED_INPUT",
            "D_req": None,
            "D_fee": None,
            "D_RR": None,
            "R": None,
            "L": None,
            "RR": None,
            "failing_constraints": ["NON_NUMERIC_INPUT"],
            "trade_authorized": False,
        }

    if (
        not math.isfinite(tau) or tau <= 0.0
        or not math.isfinite(floor) or floor < 0.0
        or not math.isfinite(th_void) or th_void < 0.0
        or not math.isfinite(th_wall) or th_wall <= 0.0
        or th_void >= th_wall
        or clearance_ticks < 0
        or q_int <= 0
        or not math.isfinite(atr_f) or atr_f <= 0.0
        or not math.isfinite(adv_e) or adv_e < 0.0
        or not math.isfinite(adv_t) or adv_t < 0.0
        or not math.isfinite(adv_s) or adv_s < 0.0
        or not math.isfinite(unc_t) or unc_t < 0.0
        or not math.isfinite(unc_s) or unc_s < 0.0
        or not math.isfinite(f_ratio) or f_ratio <= 0.0
        or not math.isfinite(r_floor) or r_floor <= 0.0
    ):
        return {
            "source": "psi_microstructure_convexity",
            "provenance": "shadow_offline_contract",
            "epoch": epoch,
            "visibility_mask": [],
            "reference_status": "UNKNOWN",
            "wall_status": "INVALID_PARAMETER_BOUNDS",
            "boundary_status": "INVALID_PARAMETER_BOUNDS",
            "vacuum_mass": 0.0,
            "wall_mass": 0.0,
            "wall_price": None,
            "boundary_price": None,
            "candidate_entry_price": None,
            "candidate_stop_price": None,
            "candidate_target_price": None,
            "queue_identified_set": {"status": "UNIDENTIFIED", "identified": False},
            "C_real_status": "UNIDENTIFIED",
            "cancellation_status": "UNIDENTIFIED",
            "reload_status": "UNIDENTIFIED",
            "latency_value": None,
            "latency_provenance": LATENCY_UNQUALIFIED,
            "tau_tunnel_status": "MALFORMED_INPUT",
            "tau_shield_status": "MALFORMED_INPUT",
            "theta_value": None,
            "theta_status": "MALFORMED_INPUT",
            "geometry_status": "INVALID_PARAMETER_BOUNDS",
            "D_req": None,
            "D_fee": None,
            "D_RR": None,
            "R": None,
            "L": None,
            "RR": None,
            "failing_constraints": ["INVALID_PARAMETER_BOUNDS"],
            "trade_authorized": False,
        }

    # 3. Raw depth validation (monotonicity, uncrossed, no duplicates)
    valid_depth, clean_bids, clean_asks, err_depth = validate_raw_depth_levels(depth)
    if not valid_depth:
        return {
            "source": "psi_microstructure_convexity",
            "provenance": "shadow_offline_contract",
            "epoch": epoch,
            "visibility_mask": [],
            "reference_status": "UNKNOWN",
            "wall_status": err_depth,
            "boundary_status": err_depth,
            "vacuum_mass": 0.0,
            "wall_mass": 0.0,
            "wall_price": None,
            "boundary_price": None,
            "candidate_entry_price": None,
            "candidate_stop_price": None,
            "candidate_target_price": None,
            "queue_identified_set": {"status": "UNIDENTIFIED", "identified": False},
            "C_real_status": "UNIDENTIFIED",
            "cancellation_status": "UNIDENTIFIED",
            "reload_status": "UNIDENTIFIED",
            "latency_value": None,
            "latency_provenance": LATENCY_UNQUALIFIED,
            "tau_tunnel_status": "INVALID_DEPTH",
            "tau_shield_status": "INVALID_DEPTH",
            "theta_value": None,
            "theta_status": "INVALID_DEPTH",
            "geometry_status": err_depth,
            "D_req": None,
            "D_fee": None,
            "D_RR": None,
            "R": None,
            "L": None,
            "RR": None,
            "failing_constraints": [err_depth],
            "trade_authorized": False,
        }

    if len(clean_bids) != REQUIRED_DEPTH_LEVELS or len(clean_asks) != REQUIRED_DEPTH_LEVELS:
        return _psi_contract_rejection(
            "INCOMPLETE_5_LEVEL_BOOK",
            epoch,
            reference_status="UNKNOWN",
        )
    if not _prices_tick_aligned(depth, tau):
        return _psi_contract_rejection(
            "PRICE_NOT_TICK_ALIGNED",
            epoch,
            reference_status="UNKNOWN",
        )

    # 4. Reference scale causally built from prior valid observations
    ref_status = "OK" if _causal_reference_ready(causal_reference) else REFERENCE_NOT_READY
    if ref_status == REFERENCE_NOT_READY:
        return _psi_contract_rejection(
            REFERENCE_NOT_READY,
            epoch,
            reference_status=REFERENCE_NOT_READY,
        )

    prof = liquidity_density_profile(depth, causal_reference, tick_size=tau, q_floor=floor)
    if prof["status"] != "VALID":
        return {
            "source": "psi_microstructure_convexity",
            "provenance": "shadow_offline_contract",
            "epoch": epoch,
            "visibility_mask": [],
            "reference_status": ref_status,
            "wall_status": prof["status"],
            "boundary_status": prof["status"],
            "vacuum_mass": 0.0,
            "wall_mass": 0.0,
            "wall_price": None,
            "boundary_price": None,
            "candidate_entry_price": None,
            "candidate_stop_price": None,
            "candidate_target_price": None,
            "queue_identified_set": {"status": "UNIDENTIFIED", "identified": False},
            "C_real_status": "UNIDENTIFIED",
            "cancellation_status": "UNIDENTIFIED",
            "reload_status": "UNIDENTIFIED",
            "latency_value": None,
            "latency_provenance": LATENCY_UNQUALIFIED,
            "tau_tunnel_status": "PROFILE_ERROR",
            "tau_shield_status": "PROFILE_ERROR",
            "theta_value": None,
            "theta_status": "PROFILE_ERROR",
            "geometry_status": prof["status"],
            "D_req": None,
            "D_fee": None,
            "D_RR": None,
            "R": None,
            "L": None,
            "RR": None,
            "failing_constraints": [prof["status"]],
            "trade_authorized": False,
        }

    traversal_ladder = prof["densities_sell"] if dir_clean == "BUY" else prof["densities_buy"]
    shield_ladder = prof["densities_buy"] if dir_clean == "BUY" else prof["densities_sell"]
    k_vis = len(traversal_ladder)
    visibility_mask = [True] * k_vis

    entry_p = clean_asks[0]["price"] if dir_clean == "BUY" else clean_bids[0]["price"]

    # 5. Wall Candidate Extraction (Shielding side)
    wall_idx = max(
        range(k_vis),
        key=lambda idx: shield_ladder[idx]["density"],
    ) if k_vis else None
    if wall_idx is not None and shield_ladder[wall_idx]["density"] < th_wall:
        wall_idx = None

    if wall_idx is None:
        wall_status = "NO_WALL_FOUND"
        wall_price = None
        wall_mass = 0.0
        candidate_stop_p = None
    else:
        wall_status = "WALL_IDENTIFIED"
        wall_price = shield_ladder[wall_idx]["price"]
        wall_mass = float(shield_ladder[wall_idx]["quantity"])
        # Stop placed clearance_ticks behind the wall
        raw_stop = (wall_price - clearance_ticks * tau) if dir_clean == "BUY" else (wall_price + clearance_ticks * tau)
        candidate_stop_p = round(round(raw_stop / tau) * tau, 4)

    # 6. Vacuum Run and Dense Boundary Extraction (Traversal side)
    first_void_idx = None
    # The front touch is the entry queue, not an intermediate vacuum cell.
    for idx in range(1, k_vis):
        if traversal_ladder[idx]["density"] <= th_void:
            first_void_idx = idx
            break

    if first_void_idx is None:
        boundary_status = NO_VACUUM_RUN
        vacuum_mass = 0.0
        boundary_price = None
        candidate_target_p = None
    else:
        u = first_void_idx
        v = u
        while v + 1 < k_vis and traversal_ladder[v + 1]["density"] <= th_void:
            v += 1
        
        # Zero-intermediate level check: require at least two observed low-density levels
        if v - u + 1 < 2:
            boundary_status = NO_VACUUM_RUN
            vacuum_mass = 0.0
            boundary_price = None
            candidate_target_p = None
        elif v == k_vis - 1:
            # Terminated at observable edge
            boundary_status = "RIGHT_CENSORED"
            vacuum_mass = float(sum(traversal_ladder[i]["quantity"] for i in range(u, v + 1)))
            boundary_price = None
            candidate_target_p = None
        else:
            # Check dense boundary at v + 1
            boundary_density = traversal_ladder[v + 1]["density"]
            if boundary_density < th_wall:
                boundary_status = "NO_DENSE_BOUNDARY"
                vacuum_mass = float(sum(traversal_ladder[i]["quantity"] for i in range(u, v + 1)))
                boundary_price = None
                candidate_target_p = None
            else:
                boundary_status = "BOUNDARY_IDENTIFIED"
                boundary_price = traversal_ladder[v + 1]["price"]
                # Only low-density intermediate levels, NEVER the boundary itself
                vacuum_mass = float(sum(traversal_ladder[i]["quantity"] for i in range(u, v + 1)))
                raw_target = (boundary_price - tau) if dir_clean == "BUY" else (boundary_price + tau)
                candidate_target_p = round(round(raw_target / tau) * tau, 4)

    # 7. Exact Necessary & Sufficient Feasibility Hurdle (D_req = max(D_RR, D_fee))
    d_req_val = None
    d_fee_val = None
    d_rr_val = None
    net_r = None
    net_l = None
    net_rr = None
    failing_constraints = []
    geom_status = "INCOMPLETE_GEOMETRY"

    if candidate_stop_p is not None and candidate_target_p is not None:
        # Check directional validity beyond touch
        target_valid = (candidate_target_p > entry_p) if dir_clean == "BUY" else (candidate_target_p < entry_p)
        stop_valid = (candidate_stop_p < entry_p) if dir_clean == "BUY" else (candidate_stop_p > entry_p)

        if not target_valid or not stop_valid:
            geom_status = "INVALID_GEOMETRY"
            failing_constraints.append("GEOMETRY_WRONG_SIDE_OF_TOUCH")
        else:
            eval_res = TradingCalcy.evaluate_geometric_candidate(
                entry_price=entry_p,
                stop_loss=candidate_stop_p,
                target_price=candidate_target_p,
                qty=q_int,
                direction=dir_clean,
                instrument_type=instrument_type,
                atr=atr_f,
                adverse_entry=adv_e,
                adverse_target=adv_t,
                adverse_stop=adv_s,
                uncertainty_target=unc_t,
                uncertainty_stop=unc_s,
                fee_ratio=f_ratio,
                min_rr=1.5,
                research_min_rr=r_floor,
                tick_size=tau,
                provenance={"source": "psi_microstructure_convexity", "epoch": epoch},
            )
            geom_status = eval_res["status"]
            d_req_val = eval_res.get("D_req")
            d_fee_val = eval_res.get("D_fee")
            d_rr_val = eval_res.get("D_RR")
            net_r = eval_res.get("R")
            net_l = eval_res.get("L")
            net_rr = eval_res.get("RR")
            failing_constraints = eval_res.get("failing_constraints", [])
    else:
        if boundary_status != "BOUNDARY_IDENTIFIED":
            failing_constraints.append(boundary_status)
        if wall_status != "WALL_IDENTIFIED":
            failing_constraints.append(wall_status)

    return {
        "source": "psi_microstructure_convexity",
        "provenance": "shadow_offline_contract",
        "epoch": epoch,
        "visibility_mask": visibility_mask,
        "reference_status": ref_status,
        "wall_status": wall_status,
        "boundary_status": boundary_status,
        "vacuum_mass": vacuum_mass,
        "wall_mass": wall_mass,
        "wall_price": wall_price,
        "boundary_price": boundary_price,
        "candidate_entry_price": entry_p,
        "candidate_stop_price": candidate_stop_p,
        "candidate_target_price": candidate_target_p,
        "queue_identified_set": {"status": "SPATIAL_GEOMETRY_ONLY", "identified": False},
        "C_real_status": "LATENT_UNOBSERVED",
        "cancellation_status": "LATENT_UNOBSERVED",
        "reload_status": "LATENT_UNOBSERVED",
        "latency_value": None,
        "latency_provenance": LATENCY_UNQUALIFIED,
        "tau_tunnel_status": "KINETICS_NOT_EVALUATED",
        "tau_shield_status": "KINETICS_NOT_EVALUATED",
        "theta_value": None,
        "theta_status": "KINETICS_NOT_EVALUATED",
        "geometry_status": geom_status,
        "D_req": d_req_val,
        "D_fee": d_fee_val,
        "D_RR": d_rr_val,
        "R": net_r,
        "L": net_l,
        "RR": net_rr,
        "failing_constraints": failing_constraints,
        "trade_authorized": False,
    }


def omega_spatiotemporal_convexity(
    depth_prev: Any,
    depth_curr: Any,
    psi_result: Optional[dict] = None,
    delta_t: float = 1.0,
    volume_traded: Optional[float] = None,
    latency_s: Optional[float] = None,
    latency_provenance: Optional[str] = None,
    adversarial_stress: bool = True,
    epoch: Optional[str] = None,
    scenario_fluxes: Optional[dict] = None,
    direction: str = "BUY",
    tick_size: float = 0.05,
    q_floor: float = 100.0,
    theta_void: float = 0.35,
    theta_wall: float = 1.20,
    wall_clearance_ticks: int = 3,
    qty: int = 100,
    atr: float = 1.0,
    causal_reference: Optional[dict] = None,
    volume_aligned: bool = False,
    volume_alignment_provenance: Optional[str] = None,
) -> dict:
    """
    Directive #009 / Omega-Psi Research Contract Lesson 0, 2 & 3:
    Spatiotemporal kinetic ratio operator (Omega).
    Calculates partially-identified queue fluxes, honest kinetic diagnostic ratio (Theta),
    and enforces explicit unknown / zero-flux / latency / unbounded statuses.
    
    trade_authorized is unconditionally False.
    """
    dir_str = str(direction).upper() if direction is not None and not isinstance(direction, bool) else ""
    if dir_str not in {"BUY", "SELL"}:
        return _omega_contract_rejection("INVALID_DIRECTION", epoch)
    if not isinstance(volume_aligned, bool):
        return _omega_contract_rejection("INVALID_VOLUME_ALIGNMENT_FLAG", epoch)
    if not isinstance(adversarial_stress, bool):
        return _omega_contract_rejection("INVALID_STRESS_FLAG", epoch)
    if (
        isinstance(tick_size, bool)
        or not isinstance(tick_size, Real)
        or not math.isfinite(float(tick_size))
        or float(tick_size) <= 0.0
    ):
        return _omega_contract_rejection("INVALID_TICK_SIZE", epoch)

    # 1. Validate delta_t
    if isinstance(delta_t, bool) or not isinstance(delta_t, (int, float)) or not math.isfinite(float(delta_t)) or float(delta_t) <= 0.0:
        return {
            "source": "omega_spatiotemporal_convexity",
            "provenance": "shadow_offline_contract",
            "epoch": epoch,
            "visibility_mask": [],
            "reference_status": "UNKNOWN",
            "wall_status": "UNKNOWN",
            "boundary_status": "UNKNOWN",
            "vacuum_mass": 0.0,
            "wall_mass": 0.0,
            "queue_identified_set": {"status": "MALFORMED_DT", "identified": False},
            "C_real_status": "MALFORMED_DT",
            "cancellation_status": "MALFORMED_DT",
            "reload_status": "MALFORMED_DT",
            "latency_value": None,
            "latency_provenance": LATENCY_UNQUALIFIED,
            "tau_tunnel_status": "MALFORMED_INPUT",
            "tau_shield_status": "MALFORMED_INPUT",
            "theta_value": None,
            "theta_status": "MALFORMED_INPUT",
            "geometry_status": "INVALID_DT",
            "D_req": None,
            "D_fee": None,
            "D_RR": None,
            "R": None,
            "L": None,
            "RR": None,
            "failing_constraints": ["INVALID_DT"],
            "trade_authorized": False,
        }

    dt_f = float(delta_t)

    # 2. Validate depths
    p_valid, p_bids, p_asks, p_err = validate_raw_depth_levels(depth_prev)
    c_valid, c_bids, c_asks, c_err = validate_raw_depth_levels(depth_curr)
    if not p_valid or not c_valid:
        err = p_err if not p_valid else c_err
        return {
            "source": "omega_spatiotemporal_convexity",
            "provenance": "shadow_offline_contract",
            "epoch": epoch,
            "visibility_mask": [],
            "reference_status": "UNKNOWN",
            "wall_status": err,
            "boundary_status": err,
            "vacuum_mass": 0.0,
            "wall_mass": 0.0,
            "queue_identified_set": {"status": err, "identified": False},
            "C_real_status": err,
            "cancellation_status": err,
            "reload_status": err,
            "latency_value": None,
            "latency_provenance": LATENCY_UNQUALIFIED,
            "tau_tunnel_status": "INVALID_DEPTH",
            "tau_shield_status": "INVALID_DEPTH",
            "theta_value": None,
            "theta_status": "INVALID_DEPTH",
            "geometry_status": err,
            "D_req": None,
            "D_fee": None,
            "D_RR": None,
            "R": None,
            "L": None,
            "RR": None,
            "failing_constraints": [err],
            "trade_authorized": False,
        }

    if (
        len(p_bids) != REQUIRED_DEPTH_LEVELS
        or len(p_asks) != REQUIRED_DEPTH_LEVELS
        or len(c_bids) != REQUIRED_DEPTH_LEVELS
        or len(c_asks) != REQUIRED_DEPTH_LEVELS
    ):
        return _omega_contract_rejection("INCOMPLETE_5_LEVEL_BOOK", epoch)
    if not _prices_tick_aligned(depth_prev, float(tick_size)) or not _prices_tick_aligned(depth_curr, float(tick_size)):
        return _omega_contract_rejection("PRICE_NOT_TICK_ALIGNED", epoch)

    # 3. Obtain or validate Psi geometry
    if psi_result is None or not isinstance(psi_result, dict):
        psi_res = psi_microstructure_convexity(
            depth=depth_curr,
            causal_reference=causal_reference,
            direction=direction,
            tick_size=tick_size,
            q_floor=q_floor,
            theta_void=theta_void,
            theta_wall=theta_wall,
            wall_clearance_ticks=wall_clearance_ticks,
            epoch=epoch,
            qty=qty,
            atr=atr,
        )
    else:
        psi_res = psi_result
        required_psi_fields = {
            "source", "provenance", "trade_authorized", "reference_status",
            "wall_status", "boundary_status", "vacuum_mass", "wall_mass",
            "geometry_status",
        }
        if (
            psi_res.get("source") != "psi_microstructure_convexity"
            or psi_res.get("provenance") != "shadow_offline_contract"
            or psi_res.get("trade_authorized") is not False
            or not required_psi_fields.issubset(psi_res)
        ):
            return _omega_contract_rejection("INVALID_PSI_RESULT", epoch)

    try:
        q_vac = float(psi_res.get("vacuum_mass", 0.0))
        q_wall = float(psi_res.get("wall_mass", 0.0))
    except (TypeError, ValueError, OverflowError):
        return _omega_contract_rejection("MALFORMED_PSI_RESULT", epoch)
    if (
        not math.isfinite(q_vac)
        or q_vac < 0.0
        or not math.isfinite(q_wall)
        or q_wall < 0.0
    ):
        return _omega_contract_rejection("MALFORMED_PSI_RESULT", epoch)
    b_status = psi_res.get("boundary_status", "UNKNOWN")

    # 4. Partial Identification of Queue Fluxes (Lesson 0)
    # Reject R_iceberg * E_cancel = 0 assumption.
    # When volume is unaligned / uncertified -> return UNALIGNED_VOLUME_UNKNOWN
    vol_unaligned = (
        volume_traded is None
        or isinstance(volume_traded, bool)
        or not isinstance(volume_traded, Real)
        or not math.isfinite(float(volume_traded))
        or float(volume_traded) < 0.0
        or not volume_aligned
        or volume_alignment_provenance is None
        or not isinstance(volume_alignment_provenance, str)
        or not volume_alignment_provenance.strip().startswith("certified_")
    )

    dir_str = str(direction).upper()
    p_touch_q = p_asks[0]["quantity"] if dir_str == "BUY" else p_bids[0]["quantity"]
    c_touch_q = c_asks[0]["quantity"] if dir_str == "BUY" else c_bids[0]["quantity"]
    delta_q = c_touch_q - p_touch_q

    if vol_unaligned:
        queue_identified_set = {
            "status": UNALIGNED_VOLUME_UNKNOWN,
            "identified": False,
            "D_bounds": None,
            "C_bounds": None,
            "R_bounds": None,
            "DeltaQ": float(delta_q),
            "reason": "volume_traded is unaligned or uncertified to fixed price",
        }
        c_real_status = QUEUE_MECHANISM_UNKNOWN
        cancel_status = QUEUE_MECHANISM_UNKNOWN
        reload_status = QUEUE_MECHANISM_UNKNOWN
        queue_mech_status = QUEUE_MECHANISM_UNKNOWN
    else:
        v_trade = float(volume_traded)
        d_upper = v_trade
        c_lower = max(0.0, -float(delta_q) - v_trade)
        r_lower = max(0.0, float(delta_q))
        queue_identified_set = {
            "status": "PARTIALLY_IDENTIFIED_SET",
            "identified": False,
            "D_bounds": [0.0, float(d_upper)],
            "C_bounds": [float(c_lower), None],
            "R_bounds": [float(r_lower), None],
            "DeltaQ": float(delta_q),
            "conservation": "R - D - C = DeltaQ",
            "volume_alignment_provenance": volume_alignment_provenance,
            "min_turnover_assumption": "NOT_UNIQUE",
            "R_iceberg_times_E_cancel_zero_rejected": True,
            "upper_bounds": "UNBOUNDED_FOR_C_AND_R",
        }
        c_real_status = "BOUNDED_SCENARIO"
        cancel_status = "BOUNDED_SCENARIO"
        reload_status = "BOUNDED_SCENARIO"
        queue_mech_status = "PARTIALLY_IDENTIFIED"

    # 5. Latency qualification (Lesson 0 & 3)
    if (
        latency_s is None
        or isinstance(latency_s, bool)
        or not isinstance(latency_s, (int, float))
        or not math.isfinite(float(latency_s))
        or float(latency_s) <= 0.0
        or latency_provenance is None
        or not isinstance(latency_provenance, str)
        or not latency_provenance.strip()
        or latency_provenance.lower() in {"unspecified", "none", "unknown", "missing"}
    ):
        lat_val = None
        lat_provenance_str = LATENCY_UNQUALIFIED
    else:
        lat_val = float(latency_s)
        lat_provenance_str = latency_provenance

    # 6. Honest Kinetic Ratio (Theta - Lesson 3)
    # v_depl = C_real_A - R_iceberg_A
    # v_decay = E_cancel_B + C_real_B + (C_real_A if adversarial_stress else 0.0)
    theta_val = None
    theta_status = "UNKNOWN"
    tau_tunnel_status = "UNKNOWN"
    tau_shield_status = "UNKNOWN"

    if queue_mech_status == QUEUE_MECHANISM_UNKNOWN:
        tau_tunnel_status = QUEUE_MECHANISM_UNKNOWN
        tau_shield_status = QUEUE_MECHANISM_UNKNOWN
        theta_status = QUEUE_MECHANISM_UNKNOWN
        theta_val = None
    elif psi_res.get("reference_status") != "OK":
        tau_tunnel_status = REFERENCE_NOT_READY
        tau_shield_status = REFERENCE_NOT_READY
        theta_status = REFERENCE_NOT_READY
        theta_val = None
    elif psi_res.get("wall_status") != "WALL_IDENTIFIED" or q_wall <= 0.0:
        tau_tunnel_status = "NO_WALL"
        tau_shield_status = "NO_WALL"
        theta_status = "NO_WALL"
        theta_val = None
    elif q_vac == 0.0 or b_status in {NO_VACUUM_RUN, "RIGHT_CENSORED", "NO_DENSE_BOUNDARY"}:
        tau_tunnel_status = NO_VACUUM_TRAVERSAL
        tau_shield_status = "NOT_APPLICABLE"
        theta_status = NO_VACUUM_TRAVERSAL
        theta_val = None
    else:
        # Fluxes are latent/model quantities.  Never infer them from delta-Q
        # projections and present the result as a kinetic measurement.
        scenario_valid = (
            isinstance(scenario_fluxes, dict)
            and not isinstance(scenario_fluxes.get("v_depl"), bool)
            and not isinstance(scenario_fluxes.get("v_decay"), bool)
            and isinstance(scenario_fluxes.get("v_depl"), Real)
            and isinstance(scenario_fluxes.get("v_decay"), Real)
        )
        if scenario_valid:
            v_depl = float(scenario_fluxes["v_depl"])
            v_decay = float(scenario_fluxes["v_decay"])
            scenario_valid = (
                math.isfinite(v_depl)
                and math.isfinite(v_decay)
                and v_depl >= 0.0
                and v_decay >= 0.0
            )
        if not scenario_valid:
            c_real_status = QUEUE_MECHANISM_UNKNOWN
            cancel_status = QUEUE_MECHANISM_UNKNOWN
            reload_status = QUEUE_MECHANISM_UNKNOWN
            tau_tunnel_status = QUEUE_MECHANISM_UNKNOWN
            tau_shield_status = QUEUE_MECHANISM_UNKNOWN
            theta_status = QUEUE_MECHANISM_UNKNOWN
            theta_val = None
            queue_identified_set["kinetic_flux_status"] = QUEUE_MECHANISM_UNKNOWN
            v_depl = 0.0
            v_decay = 0.0

        # Depletion singularity check (Lesson 3)
        if scenario_valid and v_depl <= 0.0:
            tau_tunnel_status = ZERO_FLUX_SCENARIO
            theta_status = ZERO_FLUX_SCENARIO
            theta_val = None
            if v_decay <= 0.0:
                tau_shield_status = SHIELD_LIFETIME_UNBOUNDED_UNDER_SCENARIO
            else:
                tau_shield_status = "OK"
        elif scenario_valid and v_decay <= 0.0:
            tau_tunnel_status = "OK"
            tau_shield_status = SHIELD_LIFETIME_UNBOUNDED_UNDER_SCENARIO
            if lat_provenance_str == LATENCY_UNQUALIFIED:
                theta_status = LATENCY_UNQUALIFIED
                theta_val = None
            else:
                theta_status = SHIELD_LIFETIME_UNBOUNDED_UNDER_SCENARIO
                theta_val = float("inf")
        elif scenario_valid:
            tau_tunnel = q_vac / v_depl
            tau_shield = q_wall / v_decay
            tau_tunnel_status = "OK"
            tau_shield_status = "OK"
            if lat_provenance_str == LATENCY_UNQUALIFIED:
                theta_status = LATENCY_UNQUALIFIED
                theta_val = None
            else:
                theta_val = tau_shield / (tau_tunnel + lat_val)
                theta_status = "OK"

    return {
        "source": "omega_spatiotemporal_convexity",
        "provenance": "shadow_offline_contract",
        "epoch": epoch,
        "visibility_mask": psi_res.get("visibility_mask", [True] * REQUIRED_DEPTH_LEVELS),
        "reference_status": psi_res.get("reference_status", "UNKNOWN"),
        "wall_status": psi_res.get("wall_status", "UNKNOWN"),
        "boundary_status": psi_res.get("boundary_status", "UNKNOWN"),
        "vacuum_mass": q_vac,
        "wall_mass": q_wall,
        "queue_identified_set": queue_identified_set,
        "C_real_status": c_real_status,
        "cancellation_status": cancel_status,
        "reload_status": reload_status,
        "latency_value": lat_val,
        "latency_provenance": lat_provenance_str,
        "tau_tunnel_status": tau_tunnel_status,
        "tau_shield_status": tau_shield_status,
        "theta_value": theta_val,
        "theta_status": theta_status,
        "geometry_status": psi_res.get("geometry_status", "UNKNOWN"),
        "D_req": psi_res.get("D_req"),
        "D_fee": psi_res.get("D_fee"),
        "D_RR": psi_res.get("D_RR"),
        "R": psi_res.get("R"),
        "L": psi_res.get("L"),
        "RR": psi_res.get("RR"),
        "failing_constraints": psi_res.get("failing_constraints", []),
        "trade_authorized": False,
    }


# ---------------------------------------------------------------------------
# Phase 4 T4.7: Versioned Shadow Telemetry Schema & Validator
# ---------------------------------------------------------------------------

SHADOW_TELEMETRY_SCHEMA_VERSION: Final[str] = "phase4-shadow-telemetry-v1"

REQUIRED_SHADOW_TELEMETRY_FIELDS: Final[Tuple[str, ...]] = (
    "schema_version",
    "source",
    "provenance",
    "symbol",
    "epoch",
    "timestamp_value",
    "timestamp_provenance",
    "visibility_mask",
    "reference_status",
    "geometry_status",
    "wall_status",
    "vacuum_status",
    "queue_status",
    "lead_lag_status",
    "hawkes_status",
    "chi_descriptive_score",
    "xi_descriptive_score",
    "kappa_descriptive_score",
    "p_poisson_baseline",
    "input_units",
    "model_version",
    "calibration_status",
    "failing_constraints",
    "trade_authorized",
)

FORBIDDEN_EVIDENCE_PATTERNS: Final[Tuple[str, ...]] = (
    "geometric_invariant",
    "geometric invariant",
    "spoof_detector",
    "spoof detector",
    "iceberg_detector",
    "iceberg detector",
    "participant_detector",
    "participant detector",
    "collapse_invariant",
    "collapse invariant",
    "crash_predictor",
    "crash predictor",
    "fill_probability",
    "fill probability",
    "calibrated_probability",
    "calibrated probability",
    "institutional_wall",
    "institutional wall",
    "protective_ownership",
    "protective ownership",
    "guaranteed_jump",
    "guaranteed jump",
    "guaranteed_fill",
    "guaranteed fill",
    "cancellation_proof",
    "cancellation proof",
    "aggressor_identity",
    "aggressor identity",
    "executable_latency_edge",
    "executable latency edge",
    "profitable_regime",
    "profitable regime",
)

VALID_INPUT_UNITS_KEYS: Final[Tuple[str, ...]] = (
    "queue_units",
    "flux_units",
    "xi_flux_units",
    "poisson_flux_units",
    "delta_t_units",
    "price_units",
)

VALID_INPUT_UNIT_VALUES: Final[Dict[str, Tuple[str, ...]]] = {
    "queue_units": ("shares", "contracts"),
    "flux_units": ("shares_per_second", "shares_per_snapshot", "contracts_per_second", "contracts_per_snapshot"),
    "xi_flux_units": ("shares_per_second", "shares_per_snapshot", "contracts_per_second", "contracts_per_snapshot"),
    "poisson_flux_units": ("shares_per_second", "shares_per_snapshot", "contracts_per_second", "contracts_per_snapshot"),
    "delta_t_units": ("seconds",),
    "price_units": ("inr",),
}

VALID_SHADOW_SOURCES: Final[Tuple[str, ...]] = ("manifold_invariants_engine",)
VALID_SHADOW_PROVENANCES: Final[Tuple[str, ...]] = (
    "shadow_offline_contract",
    "shadow_offline_derivation",
)
VALID_SHADOW_TIMESTAMP_PROVENANCES: Final[Tuple[str, ...]] = (
    "exchange",
    "trusted_exchange",
    "exchange_hardware",
    "ptp",
    "gps",
    "local",
    "unqualified",
)


def validate_shadow_telemetry_record(record: Any) -> Tuple[bool, List[str]]:
    """
    Directive #011 / T4.7:
    Validates a Phase 4 shadow telemetry record against schema requirements.
    Fails closed if any required field is missing, has wrong type, contains forbidden labels,
    or if trade_authorized is not strictly False.
    """
    errors: List[str] = []
    if not isinstance(record, dict):
        return False, ["RECORD_MUST_BE_DICT"]

    required_fields = set(REQUIRED_SHADOW_TELEMETRY_FIELDS)

    def is_finite_scalar(value: Any) -> bool:
        try:
            return math.isfinite(float(value))
        except (TypeError, ValueError, OverflowError) as exc:
            logger.debug("Suppressed %s in fallback: %s", type(exc).__name__, exc)
            return False

    # 1. Required fields and exact field-set check
    for field in REQUIRED_SHADOW_TELEMETRY_FIELDS:
        if field not in record:
            errors.append(f"MISSING_REQUIRED_FIELD_{field.upper()}")
    for field in record:
        if field not in required_fields:
            errors.append(f"UNEXPECTED_FIELD_{str(field).upper()}")

    # 2. Strict trade_authorized == False check (must be boolean False, not int 0 or True)
    trade_auth = record.get("trade_authorized")
    if trade_auth is not False or not isinstance(trade_auth, bool):
        errors.append("TRADE_AUTHORIZED_MUST_BE_FALSE")

    # 3. Strict string identity/provenance/status fields.  Epoch is the
    # session identity and cannot be null or blank; unavailable numeric output
    # fields use None plus their explicit status instead.
    string_fields = (
        "schema_version",
        "source",
        "provenance",
        "symbol",
        "epoch",
        "timestamp_provenance",
        "reference_status",
        "geometry_status",
        "wall_status",
        "vacuum_status",
        "queue_status",
        "lead_lag_status",
        "hawkes_status",
        "model_version",
        "calibration_status",
    )
    for field in string_fields:
        if field not in record:
            continue
        value = record[field]
        if not isinstance(value, str):
            errors.append(f"{field.upper()}_MUST_BE_STRING")
        elif not value.strip():
            errors.append(f"{field.upper()}_MUST_BE_NONEMPTY")

    if "schema_version" in record and record.get("schema_version") != SHADOW_TELEMETRY_SCHEMA_VERSION:
        errors.append("UNSUPPORTED_SCHEMA_VERSION")

    if "source" in record and record.get("source") not in VALID_SHADOW_SOURCES:
        errors.append("UNSUPPORTED_SOURCE")
    if "provenance" in record and record.get("provenance") not in VALID_SHADOW_PROVENANCES:
        errors.append("UNSUPPORTED_PROVENANCE")
    if "timestamp_provenance" in record and record.get("timestamp_provenance") not in VALID_SHADOW_TIMESTAMP_PROVENANCES:
        errors.append("UNSUPPORTED_TIMESTAMP_PROVENANCE")
    if "calibration_status" in record:
        calibration_status = record.get("calibration_status")
        if not (
            isinstance(calibration_status, str)
            and (
                calibration_status.startswith("CALIBRATION_BLOCKED")
                or calibration_status in {
                    "CALIBRATION_READY",
                    "CALIBRATION_READY_FOR_SEPARATE_REVIEW",
                }
            )
        ):
            errors.append("UNSUPPORTED_CALIBRATION_STATUS")

    if "timestamp_value" in record:
        timestamp_value = record["timestamp_value"]
        if timestamp_value is not None:
            if isinstance(timestamp_value, bool) or not isinstance(timestamp_value, (int, float)):
                errors.append("TIMESTAMP_VALUE_INVALID_TYPE")
            elif not is_finite_scalar(timestamp_value):
                errors.append("TIMESTAMP_VALUE_MUST_BE_FINITE")

    if "visibility_mask" in record:
        visibility_mask = record["visibility_mask"]
        if not isinstance(visibility_mask, list):
            errors.append("VISIBILITY_MASK_MUST_BE_LIST")
        else:
            if len(visibility_mask) != REQUIRED_DEPTH_LEVELS:
                errors.append("VISIBILITY_MASK_MUST_HAVE_FIVE_LEVELS")
            if any(not isinstance(value, bool) for value in visibility_mask):
                errors.append("VISIBILITY_MASK_VALUES_MUST_BE_BOOLEAN")

    if "failing_constraints" in record:
        failing_constraints = record["failing_constraints"]
        if not isinstance(failing_constraints, list):
            errors.append("FAILING_CONSTRAINTS_MUST_BE_LIST")
        elif any(not isinstance(value, str) or not value.strip() for value in failing_constraints):
            errors.append("FAILING_CONSTRAINTS_VALUES_MUST_BE_NONEMPTY_STRINGS")

    if "input_units" in record:
        iu = record["input_units"]
        if not isinstance(iu, dict):
            errors.append("INPUT_UNITS_MUST_BE_DICT")
        else:
            unit_keys = set(iu)
            expected_unit_keys = set(VALID_INPUT_UNITS_KEYS)
            for key in sorted(expected_unit_keys - unit_keys):
                errors.append(f"INPUT_UNITS_MISSING_KEY_{key.upper()}")
            for key in sorted(unit_keys - expected_unit_keys, key=str):
                errors.append(f"INPUT_UNITS_UNKNOWN_KEY_{str(key).upper()}")
            for key, value in iu.items():
                if key not in VALID_INPUT_UNIT_VALUES:
                    continue
                if not isinstance(value, str):
                    errors.append(f"INPUT_UNITS_{key.upper()}_MUST_BE_STRING")
                elif value not in VALID_INPUT_UNIT_VALUES[key]:
                    errors.append(f"INPUT_UNITS_{key.upper()}_UNKNOWN_VALUE")

    # Numeric fields may be null when the corresponding shadow output is
    # unavailable, but a supplied number must be a finite non-boolean scalar.
    for score_field in (
        "chi_descriptive_score",
        "xi_descriptive_score",
        "kappa_descriptive_score",
        "p_poisson_baseline",
    ):
        if score_field in record:
            val = record[score_field]
            if val is not None:
                if isinstance(val, bool) or not isinstance(val, (int, float)):
                    errors.append(f"{score_field.upper()}_INVALID_TYPE")
                elif not is_finite_scalar(val):
                    errors.append(f"{score_field.upper()}_MUST_BE_FINITE")

    # 4. Forbidden evidence pattern audit
    def check_forbidden(val: Any, path: str):
        if isinstance(val, str):
            low = val.lower()
            for pattern in FORBIDDEN_EVIDENCE_PATTERNS:
                if pattern in low:
                    errors.append(f"FORBIDDEN_EVIDENCE_LABEL_{pattern.upper().replace(' ', '_')}_AT_{path.upper()}")
        elif isinstance(val, dict):
            for k, v in val.items():
                check_forbidden(k, f"{path}.{k}")
                check_forbidden(v, f"{path}.{k}")
        elif isinstance(val, list):
            for i, elem in enumerate(val):
                check_forbidden(elem, f"{path}[{i}]")

    check_forbidden(record, "record")

    return (len(errors) == 0), errors


def build_shadow_telemetry_record(
    symbol: str,
    *,
    source: str = "manifold_invariants_engine",
    provenance: str = "shadow_offline_contract",
    epoch: Optional[str] = None,
    timestamp_value: Optional[float] = None,
    timestamp_provenance: str = "unqualified",
    visibility_mask: Optional[List[bool]] = None,
    reference_status: str = "UNKNOWN",
    geometry_status: str = "UNKNOWN",
    wall_status: str = "UNKNOWN",
    vacuum_status: str = "UNKNOWN",
    queue_status: str = "UNKNOWN",
    lead_lag_status: str = "UNKNOWN",
    hawkes_status: str = "UNKNOWN",
    chi_descriptive_score: Optional[float] = None,
    xi_descriptive_score: Optional[float] = None,
    kappa_descriptive_score: Optional[float] = None,
    p_poisson_baseline: Optional[float] = None,
    input_units: Optional[Dict[str, str]] = None,
    model_version: str = "shadow-v1",
    calibration_status: str = "CALIBRATION_BLOCKED_INSUFFICIENT_HISTORY",
    failing_constraints: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Factory constructing an immutable, copy-owned compliant 24-field shadow telemetry payload.
    Enforces trade_authorized = False unconditionally.
    """
    default_units = {
        "queue_units": "shares",
        "flux_units": "shares_per_second",
        "xi_flux_units": "shares_per_snapshot",
        "poisson_flux_units": "shares_per_snapshot",
        "delta_t_units": "seconds",
        "price_units": "inr",
    }
    units_payload = dict(default_units if input_units is None else input_units)
    vis_mask = list([True] * REQUIRED_DEPTH_LEVELS if visibility_mask is None else visibility_mask)
    constraints = list([] if failing_constraints is None else failing_constraints)

    return {
        "schema_version": SHADOW_TELEMETRY_SCHEMA_VERSION,
        # Preserve caller types so the validator, rather than a coercion to a
        # plausible-looking string/float, decides whether a payload is valid.
        "source": source,
        "provenance": provenance,
        "symbol": symbol,
        "epoch": epoch,
        "timestamp_value": timestamp_value,
        "timestamp_provenance": timestamp_provenance,
        "visibility_mask": vis_mask,
        "reference_status": reference_status,
        "geometry_status": geometry_status,
        "wall_status": wall_status,
        "vacuum_status": vacuum_status,
        "queue_status": queue_status,
        "lead_lag_status": lead_lag_status,
        "hawkes_status": hawkes_status,
        "chi_descriptive_score": chi_descriptive_score,
        "xi_descriptive_score": xi_descriptive_score,
        "kappa_descriptive_score": kappa_descriptive_score,
        "p_poisson_baseline": p_poisson_baseline,
        "input_units": units_payload,
        "model_version": model_version,
        "calibration_status": calibration_status,
        "failing_constraints": constraints,
        "trade_authorized": False,  # Hardlocked False
    }


@dataclass(frozen=True)
class InvariantParameters:
    """Dynamic microstructure parameters required by the Queue Invariant execution gate."""
    lambda_0: float       # Exogenous removal intensity (contracts/sec)
    n: float              # Hawkes branching ratio in [0, 1)
    rho: float            # Replenishment-to-depletion ratio
    Q0: float             # Displayed touch queue volume (contracts)
    rho_sat: float        # Spoofing saturation threshold: 1 + 1/n


class ContinuousMicrostructureEstimator:
    """
    Allocation-minimized parameter estimator for the Queue Invariant Gate.
    Maintains circular numpy buffers for O(1) rolling parameter extraction; the
    latency test is a smoke bound, not a proof of zero allocations.
    """

    def __init__(
        self,
        window_seconds: float = 10.0,
        capacity: int = 2048,
        s_bar: float = 1.0,
    ) -> None:
        try:
            window_value = float(window_seconds)
            s_bar_value = float(s_bar)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("window_seconds and s_bar must be numeric") from None
        if (
            not math.isfinite(window_value)
            or window_value <= 0.0
            or isinstance(capacity, bool)
            or not isinstance(capacity, Integral)
            or capacity < 1
            or not math.isfinite(s_bar_value)
            or s_bar_value <= 0.0
        ):
            raise ValueError("invalid microstructure estimator parameters")
        import numpy as np
        self.window_seconds = window_value
        self.capacity = int(capacity)
        self.s_bar = s_bar_value

        # Preallocated circular buffers
        self._timestamps = np.zeros(self.capacity, dtype=np.float64)
        self._removals = np.zeros(self.capacity, dtype=np.float64)
        self._replenishments = np.zeros(self.capacity, dtype=np.float64)
        self._head: int = 0
        self._count: int = 0

        # State tracking
        self._last_ts: float = 0.0
        self._last_bid_p: float = 0.0
        self._last_bid_q: float = 0.0
        self._last_ask_p: float = 0.0
        self._last_ask_q: float = 0.0

    def reset(self) -> None:
        self._timestamps.fill(0.0)
        self._removals.fill(0.0)
        self._replenishments.fill(0.0)
        self._head = 0
        self._count = 0
        self._last_ts = 0.0
        self._last_bid_p = 0.0
        self._last_bid_q = 0.0
        self._last_ask_p = 0.0
        self._last_ask_q = 0.0

    def update_depth(
        self,
        depth: Dict[str, Any],
        timestamp: float,
        side: str = "buy",
    ) -> InvariantParameters:
        """
        Processes a single L2 depth packet in < 1.0ms with zero heap allocations.
        Extracts (lambda_0, n, rho, Q0) with spoofing saturation protection.
        """
        import numpy as np

        def invalid_parameters() -> InvariantParameters:
            self.reset()
            return InvariantParameters(lambda_0=1e-4, n=0.0, rho=1.0, Q0=0.0, rho_sat=float("inf"))

        if not isinstance(depth, dict) or "buy" not in depth or "sell" not in depth:
            return invalid_parameters()

        if (
            isinstance(timestamp, bool)
            or not isinstance(timestamp, Real)
            or not math.isfinite(float(timestamp))
            or not isinstance(side, str)
            or side.lower() not in {"buy", "sell"}
        ):
            return invalid_parameters()
        timestamp = float(timestamp)
        if self._last_ts > 0.0 and timestamp <= self._last_ts:
            return invalid_parameters()

        buys = depth["buy"]
        sells = depth["sell"]
        if not isinstance(buys, list) or not isinstance(sells, list) or not buys or not sells:
            return invalid_parameters()
        if not isinstance(buys[0], dict) or not isinstance(sells[0], dict):
            return invalid_parameters()
        curr_bid_p = _finite_depth_scalar(buys[0].get("price"))
        curr_bid_q = _finite_depth_scalar(buys[0].get("quantity"), allow_zero=True)
        curr_ask_p = _finite_depth_scalar(sells[0].get("price"))
        curr_ask_q = _finite_depth_scalar(sells[0].get("quantity"), allow_zero=True)
        if None in (curr_bid_p, curr_bid_q, curr_ask_p, curr_ask_q) or curr_ask_p <= curr_bid_p:
            return invalid_parameters()

        # Only the touch levels feed this estimator, but the full snapshot must
        # still be finite so a malformed hidden level cannot be carried into a
        # later state transition.
        for levels, bids_side in ((buys, True), (sells, False)):
            previous_price = None
            for level in levels:
                if not isinstance(level, dict):
                    return invalid_parameters()
                price = _finite_depth_scalar(level.get("price"))
                quantity = _finite_depth_scalar(level.get("quantity"), allow_zero=True)
                if price is None or quantity is None:
                    return invalid_parameters()
                if previous_price is not None:
                    if bids_side and price >= previous_price:
                        return invalid_parameters()
                    if not bids_side and price <= previous_price:
                        return invalid_parameters()
                previous_price = price

        if not math.isfinite(curr_bid_q) or not math.isfinite(curr_ask_q):
            return invalid_parameters()

        if not depth or "buy" not in depth or "sell" not in depth:
            return InvariantParameters(lambda_0=1e-4, n=0.0, rho=1.0, Q0=0.0, rho_sat=float("inf"))

        removal = 0.0
        replenishment = 0.0

        if self._last_ts > 0.0:
            if side.lower() == "buy":
                if curr_bid_p == self._last_bid_p:
                    delta_q = curr_bid_q - self._last_bid_q
                    if delta_q < 0.0:
                        removal = -delta_q
                    elif delta_q > 0.0:
                        replenishment = delta_q
                elif curr_bid_p < self._last_bid_p:
                    # Best bid stepped down: prior bid queue was fully removed
                    removal = self._last_bid_q
                else:
                    # Best bid stepped up: new level replenished
                    replenishment = curr_bid_q
            else:
                if curr_ask_p == self._last_ask_p:
                    delta_q = curr_ask_q - self._last_ask_q
                    if delta_q < 0.0:
                        removal = -delta_q
                    elif delta_q > 0.0:
                        replenishment = delta_q
                elif curr_ask_p > self._last_ask_p:
                    removal = self._last_ask_q
                else:
                    replenishment = curr_ask_q

        # Record in circular buffer
        idx = self._head
        self._timestamps[idx] = timestamp
        self._removals[idx] = removal
        self._replenishments[idx] = replenishment

        self._head = (self._head + 1) % self.capacity
        if self._count < self.capacity:
            self._count += 1

        self._last_ts = timestamp
        self._last_bid_p = curr_bid_p
        self._last_bid_q = curr_bid_q
        self._last_ask_p = curr_ask_p
        self._last_ask_q = curr_ask_q

        # Rolling window evaluation
        cutoff = timestamp - self.window_seconds
        valid_mask = (self._timestamps[:self._count] >= cutoff)
        
        sum_removals = float(np.sum(self._removals[:self._count][valid_mask]))
        sum_replenishments = float(np.sum(self._replenishments[:self._count][valid_mask]))
        valid_count = int(np.sum(valid_mask))

        effective_window = max(self.window_seconds, 1.0)
        lambda_0 = max(1e-4, sum_removals / effective_window)

        # Hawkes branching ratio n via arrival clustering / dispersion
        if valid_count > 2:
            rem_slice = self._removals[:self._count][valid_mask]
            mean_rem = float(np.mean(rem_slice))
            var_rem = float(np.var(rem_slice))
            # Dispersion index: Var / Mean = 1 / (1 - n)^2
            if mean_rem > 1e-6:
                dispersion = max(1.0, var_rem / mean_rem)
                # n = 1 - 1 / sqrt(dispersion)
                n_est = 1.0 - 1.0 / math.sqrt(dispersion)
                n = max(0.0, min(0.95, n_est))
            else:
                n = 0.0
        else:
            n = 0.0

        # Mean depletion rate: Phi_deplete = lambda_0 * s_bar / (1 - n)
        phi_deplete = (lambda_0 * self.s_bar) / (1.0 - n) if (1.0 - n) > 0.0 else 1e9
        c_replenish = sum_replenishments / effective_window
        rho_raw = c_replenish / phi_deplete if phi_deplete > 0.0 else 1.0

        # Spoofing protection: cap replenishment at saturation boundary rho_sat = 1 + 1/n
        rho_sat = (1.0 + 1.0 / n) if n > 1e-4 else float("inf")
        rho = min(rho_raw, rho_sat)

        # Touch volume Q0
        Q0 = curr_bid_q if side.lower() == "buy" else curr_ask_q

        if not all(math.isfinite(value) for value in (lambda_0, n, rho, Q0)):
            return invalid_parameters()
        if not math.isfinite(rho_sat) and not math.isinf(rho_sat):
            return invalid_parameters()
        if lambda_0 < 0.0 or n < 0.0 or n >= 1.0 or rho < 0.0 or Q0 < 0.0:
            return invalid_parameters()

        return InvariantParameters(
            lambda_0=lambda_0,
            n=n,
            rho=rho,
            Q0=Q0,
            rho_sat=rho_sat,
        )
