"""Identifiable, fail-closed microstructure observables for option scalping.

This module deliberately separates what an aggregated L2 snapshot can identify
from what would require an L3 event feed.  In particular, ``net_passive`` is a
net queue-conservation residual; it is not labelled as gross iceberg refill.
Order counts provide a size-skew *anomaly* and confidence signal, not an exact
deconvolution of hidden orders.

The engine is observational until a replay study supplies a separately frozen
calibration.  Thresholds are constructor parameters and every result carries a
validity/confidence flag so a missing or stale packet cannot become a trade.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from typing import Any, Iterable, Sequence


_LEVELS = 5
_EPS = 1e-12


def _finite(value: Any, *, minimum: float | None = None) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        result = None
    if result is None:
        return None
    if not math.isfinite(result) or (minimum is not None and result < minimum):
        return None
    return result


def stable_sigmoid(value: float) -> float:
    """Evaluate a bounded logistic sigmoid without overflow."""
    x = _finite(value)
    if x is None:
        return 0.5
    if x >= 40.0:
        return 1.0
    if x <= -40.0:
        return 0.0
    if x >= 0.0:
        e = math.exp(-x)
        return 1.0 / (1.0 + e)
    e = math.exp(x)
    return e / (1.0 + e)


@dataclass(frozen=True, slots=True)
class DepthSnapshot:
    """Validated five-level price/quantity/order-count snapshot."""

    bid_prices: tuple[float, ...]
    bid_qty: tuple[float, ...]
    bid_orders: tuple[int | None, ...]
    ask_prices: tuple[float, ...]
    ask_qty: tuple[float, ...]
    ask_orders: tuple[int | None, ...]

    @classmethod
    def from_depth(cls, depth: Any) -> "DepthSnapshot | None":
        if not isinstance(depth, dict):
            return None
        raw_bid = depth.get("buy")
        raw_ask = depth.get("sell")
        if not isinstance(raw_bid, list) or not isinstance(raw_ask, list):
            return None
        if len(raw_bid) < _LEVELS or len(raw_ask) < _LEVELS:
            return None

        def side(raw: list[Any], bid: bool) -> tuple[tuple[float, ...], tuple[float, ...], tuple[int | None, ...]] | None:
            prices: list[float] = []
            qty: list[float] = []
            orders: list[int | None] = []
            previous: float | None = None
            for level in raw[:_LEVELS]:
                if not isinstance(level, dict):
                    return None
                price = _finite(level.get("price"), minimum=_EPS)
                quantity = _finite(level.get("quantity"), minimum=0.0)
                if price is None or quantity is None:
                    return None
                if previous is not None and ((bid and price >= previous) or (not bid and price <= previous)):
                    return None
                previous = price
                raw_orders = level.get("orders")
                if raw_orders is None:
                    order_count: int | None = None
                elif isinstance(raw_orders, bool):
                    return None
                else:
                    try:
                        order_count = int(raw_orders)
                    except (TypeError, ValueError, OverflowError):
                        order_count = None
                    if order_count is None:
                        return None
                    if order_count < 0:
                        return None
                prices.append(price)
                qty.append(quantity)
                orders.append(order_count)
            return tuple(prices), tuple(qty), tuple(orders)

        bid = side(raw_bid, True)
        ask = side(raw_ask, False)
        if bid is None or ask is None or bid[0][0] >= ask[0][0]:
            return None
        return cls(bid[0], bid[1], bid[2], ask[0], ask[1], ask[2])

    @property
    def mid(self) -> float:
        return 0.5 * (self.bid_prices[0] + self.ask_prices[0])


@dataclass(frozen=True, slots=True)
class MicrostructureMetrics:
    valid: bool
    reason: str
    confidence: float
    direction: int
    displacement_ratio: float
    net_refill_ratio: float
    deep_retention: float
    absorption_score: float
    effective_depth: float
    depth_capacity: float
    cooldown_seconds: float = 0.0


def dirichlet_effective_depth(
    quantities: Sequence[float],
    *,
    prior: float = 1.0,
    capacity_scale: float = 5.0,
) -> tuple[float, float]:
    """Return (concentration ratio, capacity confidence).

    ``n_eff / N`` measures concentration only.  ``capacity`` separately
    measures whether the displayed queue is large enough to interpret that
    concentration as a wall.  This avoids the invalid claim that a one-lot
    sparse book and a large one-level wall have the same risk.
    """
    if not quantities or not math.isfinite(prior) or prior <= 0.0:
        return 0.0, 0.0
    values = []
    for quantity in quantities:
        q = _finite(quantity, minimum=0.0)
        if q is None:
            return 0.0, 0.0
        values.append(q + prior)
    total = sum(values)
    squares = sum(value * value for value in values)
    if total <= 0.0 or squares <= 0.0:
        return 0.0, 0.0
    concentration = max(0.0, min(1.0, (total * total / squares) / len(values)))
    capacity = max(0.0, min(1.0, sum(values) / max(capacity_scale * prior, _EPS)))
    return concentration, capacity


def required_velocity_multiplier(
    *,
    delta: float,
    gamma: float,
    theta_per_min: float,
    horizon_seconds: float,
    friction_points: float,
    tick_size: float = 0.05,
) -> float:
    """Solve the positive quadratic option-move hurdle.

    For a long option, the local model is ``delta*x + .5*gamma*x² +
    theta*h >= friction``.  The returned ratio compares the required
    underlying displacement with the first-order displacement.  It is a
    mathematical hurdle, not a profitability claim; IV drift and execution
    uncertainty still need separate rejection gates.
    """
    values = (_finite(delta), _finite(gamma), _finite(theta_per_min), _finite(horizon_seconds), _finite(friction_points), _finite(tick_size))
    if any(value is None for value in values) or horizon_seconds <= 0.0 or friction_points < 0.0 or tick_size <= 0.0:
        return math.inf
    abs_delta = abs(delta)
    if abs_delta <= _EPS:
        return math.inf
    theta_burn = max(0.0, -theta_per_min) * horizon_seconds / 60.0
    required_value = friction_points + theta_burn
    # Compare against the friction-only first-order hurdle.  Theta is the
    # reason expiry requires more underlying displacement; gamma by itself is
    # convexity that helps a long option and must not be mislabelled as a
    # penalty.
    first_order_move = max(tick_size, friction_points / abs_delta)
    curvature = max(0.0, gamma)
    if curvature <= _EPS:
        return 1.0
    discriminant = abs_delta * abs_delta + 2.0 * curvature * required_value
    root = (-abs_delta + math.sqrt(discriminant)) / curvature
    return max(1.0, root / first_order_move)


def gaussian_log_likelihood_ratio(
    observation: float,
    duration_seconds: float,
    *,
    null_drift: float,
    toxic_drift: float,
    sigma_per_sqrt_second: float,
) -> float:
    """Exact log p(toxic) / p(null) for one Gaussian increment."""
    x = _finite(observation)
    dt = _finite(duration_seconds)
    sigma = _finite(sigma_per_sqrt_second)
    mu0 = _finite(null_drift)
    mu1 = _finite(toxic_drift)
    if any(value is None for value in (x, dt, sigma, mu0, mu1)) or dt <= 0.0 or sigma <= 0.0:
        return 0.0
    variance = sigma * sigma * dt
    return ((x - mu0 * dt) ** 2 - (x - mu1 * dt) ** 2) / (2.0 * variance)


class DiamondMicrostructureEngine:
    """Stateful L2.5 observables with conservative, configurable gates."""

    __slots__ = (
        "lot_size", "tick_size", "window_size", "min_absorption_score",
        "min_wall_capacity", "_previous", "_events", "_last_ts", "_mu",
        "_var", "_observation_count", "_volume", "wald_lambda", "wald_halted_until",
        "wald_half_life", "tau_base", "tau_max", "last_metrics",
    )

    def __init__(
        self,
        *,
        lot_size: float = 65.0,
        tick_size: float = 0.05,
        window_size: int = 32,
        min_absorption_score: float = 0.80,
        min_wall_capacity: float = 0.50,
        tau_base: float = 8.0,
        tau_max: float = 200.0,
        wald_half_life: float = 900.0,
    ) -> None:
        if not all(math.isfinite(float(value)) and float(value) > 0.0 for value in (lot_size, tick_size, tau_base, tau_max, wald_half_life)):
            raise ValueError("engine scales must be finite and positive")
        if window_size < 2 or window_size & (window_size - 1):
            raise ValueError("window_size must be a power of two >= 2")
        if not 0.0 < min_absorption_score < 1.0 or not 0.0 <= min_wall_capacity <= 1.0:
            raise ValueError("gate thresholds are outside [0, 1]")
        self.lot_size = float(lot_size)
        self.tick_size = float(tick_size)
        self.window_size = int(window_size)
        self.min_absorption_score = float(min_absorption_score)
        self.min_wall_capacity = float(min_wall_capacity)
        self._previous: DepthSnapshot | None = None
        self._events: deque[tuple[float, float, float, float, float]] = deque(maxlen=window_size)
        self._last_ts: float | None = None
        self._mu = [0.0, 0.45, 0.5]
        self._var = [1.0, 0.10, 0.10]
        self._observation_count = 0
        self._volume: float | None = None
        self.wald_lambda = 0.0
        self.wald_halted_until = 0.0
        self.wald_half_life = float(wald_half_life)
        self.tau_base = float(tau_base)
        self.tau_max = float(tau_max)
        self.last_metrics = MicrostructureMetrics(False, "NOT_READY", 0.0, 0, 0.0, 0.0, 0.5, 0.5, 1.0, 0.0)

    def _invalid(self, reason: str, snapshot: DepthSnapshot | None = None) -> MicrostructureMetrics:
        if snapshot is not None:
            self._previous = snapshot
        self.last_metrics = MicrostructureMetrics(False, reason, 0.0, 0, 0.0, 0.0, 0.5, 0.5, 1.0, 0.0)
        return self.last_metrics

    @staticmethod
    def _side_values(previous: DepthSnapshot, current: DepthSnapshot, direction: int) -> tuple[float, float, float, float]:
        """Return net passive, order anomaly, aggressive volume, coverage."""
        if direction > 0:
            old_price, old_qty, old_orders = previous.ask_prices, previous.ask_qty, previous.ask_orders
            new_price, new_qty, new_orders = current.ask_prices, current.ask_qty, current.ask_orders
        else:
            old_price, old_qty, old_orders = previous.bid_prices, previous.bid_qty, previous.bid_orders
            new_price, new_qty, new_orders = current.bid_prices, current.bid_qty, current.bid_orders
        aggressive = 0.0
        if new_price[0] == old_price[0]:
            # Trade volume is supplied by the caller and added in on_futures_tick.
            dq = new_qty[0] - old_qty[0]
            dn = None if old_orders[0] is None or new_orders[0] is None else new_orders[0] - old_orders[0]
            mean_order = old_qty[0] / max(old_orders[0] or 1, 1)
            anomaly = max(0.0, dq - mean_order * dn) if dn is not None and dn < 0 else 0.0
            return dq, anomaly, aggressive, 1.0
        # A quote replacement cannot be assigned to the old queue identity.
        return 0.0, 0.0, aggressive, 0.0

    @staticmethod
    def _deep_retention(previous: DepthSnapshot, current: DepthSnapshot, direction: int) -> tuple[float, float]:
        old_prices = previous.ask_prices if direction > 0 else previous.bid_prices
        old_qty = previous.ask_qty if direction > 0 else previous.bid_qty
        current_prices = current.ask_prices if direction > 0 else current.bid_prices
        current_qty = current.ask_qty if direction > 0 else current.bid_qty
        current_by_price = dict(zip(current_prices, current_qty))
        weights = [1.0 / (level * level) for level in range(2, _LEVELS + 1)]
        denominator = sum(weight * old_qty[level - 1] for level, weight in zip(range(2, _LEVELS + 1), weights))
        if denominator <= _EPS:
            return 0.5, 0.0
        numerator = 0.0
        covered = 0.0
        for level, weight in zip(range(2, _LEVELS + 1), weights):
            price = old_prices[level - 1]
            if price in current_by_price:
                numerator += weight * min(old_qty[level - 1], current_by_price[price])
                covered += weight
        return max(0.0, min(1.0, numerator / denominator)), max(0.0, min(1.0, covered / sum(weights)))

    def on_futures_tick(
        self,
        depth: Any,
        timestamp: float,
        *,
        ofi_z: float = 0.0,
        cumulative_volume: float | None = None,
        ltp: float | None = None,
        sigma_atr: float | None = None,
    ) -> MicrostructureMetrics:
        current = DepthSnapshot.from_depth(depth)
        ts = _finite(timestamp)
        z = _finite(ofi_z)
        if current is None or ts is None or z is None:
            return self._invalid("MALFORMED_PACKET")
        if self._last_ts is not None and ts <= self._last_ts:
            # Do not replace the last accepted book with an out-of-order
            # observation. The next valid transition must remain anchored to
            # the last accepted state, not to a rejected packet.
            return self._invalid("NON_MONOTONIC_TIMESTAMP")
        self._last_ts = ts
        if self._previous is None:
            self._previous = current
            return self._invalid("INSUFFICIENT_HISTORY", current)
        direction = 1 if z > 0.0 else -1 if z < 0.0 else 0
        if direction == 0:
            self._previous = current
            return self._invalid("NO_DIRECTIONAL_FLOW", current)
        # Use the packet's cumulative volume only as an observable execution
        # proxy; a reset or decrease is treated as no volume, never as volume.
        volume_delta = 0.0
        if cumulative_volume is not None:
            cv = _finite(cumulative_volume, minimum=0.0)
            if cv is not None:
                prior_cv = self._volume
                volume_delta = max(0.0, cv - prior_cv) if prior_cv is not None else 0.0
                self._volume = cv
        prev_mid = self._previous.mid
        move = direction * (current.mid - prev_mid)
        sigma = _finite(sigma_atr, minimum=self.tick_size) or self.tick_size
        side_net, anomaly, _, coverage = self._side_values(self._previous, current, direction)
        refill = max(0.0, side_net + anomaly) / max(volume_delta + self.lot_size, self.lot_size)
        retention, deep_coverage = self._deep_retention(self._previous, current, direction)
        displacement = max(0.0, move) / max(sigma * max(abs(z), 1.0), self.tick_size)
        self._events.append((displacement, min(1.0, refill), retention, volume_delta, min(1.0, coverage * deep_coverage)))
        window = list(self._events)
        displacement = sum(item[0] for item in window) / len(window)
        refill = min(1.0, sum(item[1] for item in window) / len(window))
        retention = sum(item[2] for item in window) / len(window)
        confidence = sum(item[4] for item in window) / len(window)
        features = [-displacement, refill, retention]
        score_terms: list[float] = []
        for index, feature in enumerate(features):
            variance = max(self._var[index], 1e-6)
            score_terms.append((feature - self._mu[index]) / math.sqrt(variance))
        score = stable_sigmoid((score_terms[0] + score_terms[1] + score_terms[2]) / math.sqrt(3.0))
        self._observation_count += 1
        alpha = 0.02
        for index, feature in enumerate(features):
            delta = feature - self._mu[index]
            self._mu[index] += alpha * delta
            self._var[index] = (1.0 - alpha) * (self._var[index] + alpha * delta * delta)
        effective, capacity = dirichlet_effective_depth(
            (current.bid_qty + current.ask_qty), prior=self.lot_size, capacity_scale=10.0 * self.lot_size
        )
        self._previous = current
        reason = "ABSORPTION_RISK" if score >= self.min_absorption_score and capacity >= self.min_wall_capacity else "OBSERVATION"
        self.last_metrics = MicrostructureMetrics(True, reason, confidence, direction, displacement, refill, retention, score, effective, capacity)
        return self.last_metrics

    def register_trade_exit(self, net_pnl_points: float, duration_seconds: float, now: float) -> tuple[float, bool]:
        """Update bounded strike cooldown and exact Gaussian Wald evidence."""
        pnl = _finite(net_pnl_points)
        duration = _finite(duration_seconds, minimum=1e-3)
        timestamp = _finite(now)
        if pnl is None or duration is None or timestamp is None:
            return self.tau_base, False
        if timestamp >= self.wald_halted_until and self.wald_halted_until > 0.0:
            self.wald_halted_until = 0.0
            self.wald_lambda = 0.0
        decay = math.exp(-math.log(2.0) * duration / self.wald_half_life)
        self.wald_lambda *= decay
        self.wald_lambda += gaussian_log_likelihood_ratio(
            -pnl, duration, null_drift=0.02, toxic_drift=0.10, sigma_per_sqrt_second=0.35
        )
        if pnl >= 0.0:
            self.wald_lambda = min(0.0, self.wald_lambda)
        if self.wald_lambda >= math.log(19.0 / 0.02):
            self.wald_halted_until = timestamp + 20.0 * 60.0
            self.wald_lambda = 0.0
            return self.tau_max, True
        trauma = min(24.0, abs(pnl) / max(self.lot_size / 100.0, self.tick_size))
        tau = self.tau_base * (1.0 + 24.0 * math.tanh(trauma / 24.0))
        return min(self.tau_max, max(self.tau_base, tau)), False

    def is_vetoed(self, now: float) -> tuple[bool, str]:
        timestamp = _finite(now)
        if timestamp is None:
            return True, "INVALID_CLOCK"
        if timestamp < self.wald_halted_until:
            return True, "WALD_HALT"
        if not self.last_metrics.valid:
            return True, self.last_metrics.reason
        if self.last_metrics.reason == "ABSORPTION_RISK":
            return True, self.last_metrics.reason
        return False, "PASS"


__all__ = [
    "DepthSnapshot",
    "DiamondMicrostructureEngine",
    "MicrostructureMetrics",
    "dirichlet_effective_depth",
    "gaussian_log_likelihood_ratio",
    "required_velocity_multiplier",
    "stable_sigmoid",
]
