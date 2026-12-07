"""
Dynamic VWAP Dispersion and Stretch Invariant Guard (Q8).

Provides an O(1) zero-allocation online volume-time decayed Welford variance
estimator and dynamic standard deviation stretch bound (Z_VWAP) to prevent
entering long options at parabolic exhaustion tops or capitulation bottoms.
"""
from __future__ import annotations

import math
from typing import Tuple


class DynamicVWAPStretchGuardQ8:
    """
    O(1) Zero-Allocation Volume-Time Decayed Welford VWAP Dispersion & Stretch Invariant.
    Eliminates opening range variance collapse (9:15-9:30 AM) via structural ATR floor
    and enforces asymmetric climax stretch bounds against parabolic liquidations.
    """
    __slots__ = (
        "is_banknifty",
        "lot_size",
        "tau_vwap",
        "sigma_abs_min",
        "kappa_atr",
        "z_base_max",
        "z_hard_cap",
        "initialized",
        "t_prev",
        "v_cum_prev",
        "w_sum",
        "var_ewm",
        "sigma_vwap",
        "z_vwap_raw",
    )

    def __init__(
        self,
        is_banknifty: bool = False,
        tau_vwap: float = 1800.0,
        z_base_max: float | None = None,
        z_hard_cap: float | None = None,
    ) -> None:
        self.is_banknifty: bool = is_banknifty
        self.lot_size: float = 30.0 if is_banknifty else 65.0
        self.tau_vwap: float = tau_vwap
        self.sigma_abs_min: float = 45.0 if is_banknifty else 18.0
        self.kappa_atr: float = 0.85
        self.z_base_max: float = z_base_max if z_base_max is not None else (2.50 if is_banknifty else 2.65)
        self.z_hard_cap: float = z_hard_cap if z_hard_cap is not None else (2.65 if is_banknifty else 2.80)

        self.initialized: bool = False
        self.t_prev: float = 0.0
        self.v_cum_prev: float = 0.0
        self.w_sum: float = 0.0
        self.var_ewm: float = self.sigma_abs_min * self.sigma_abs_min
        self.sigma_vwap: float = self.sigma_abs_min
        self.z_vwap_raw: float = 0.0

    def reset(self) -> None:
        """Resets all accumulators on session rollover or contract switch."""
        self.initialized = False
        self.t_prev = 0.0
        self.v_cum_prev = 0.0
        self.w_sum = 0.0
        self.var_ewm = self.sigma_abs_min * self.sigma_abs_min
        self.sigma_vwap = self.sigma_abs_min
        self.z_vwap_raw = 0.0

    def on_futures_tick(
        self,
        t: float,
        p_fut: float,
        vwap_fut: float,
        v_cum_fut: float,
        atr_fut: float,
        delta_opt: float,
        psi_entry: float = 0.50,
    ) -> Tuple[bool, str, float, float, float]:
        """
        Updates rolling O(1) noise-immune sigma_VWAP and evaluates Z_VWAP climax stretch veto.

        Args:
            t: Current timestamp in epoch seconds.
            p_fut: Latest Index Futures LTP.
            vwap_fut: Intraday Futures Volume-Weighted Average Price.
            v_cum_fut: Cumulative traded volume of the futures contract.
            atr_fut: Current 1-minute/session ATR of the futures contract.
            delta_opt: Option delta (+ for Call, - for Put).
            psi_entry: Cross-asset lead-lag momentum score from Q4 (default 0.50).

        Returns:
            Tuple of:
            - is_veto (bool): True if candidate entry should be vetoed due to climax stretch.
            - reason (str): Human/telemetry explanation if vetoed, else empty string.
            - z_vwap_dir (float): Directional stretch score s_dir * (p_fut - vwap) / sigma.
            - sigma_vwap (float): Current effective standard deviation of VWAP dispersion.
            - z_max (float): Active dynamic stretch bound.
        """
        safe_atr: float = max(atr_fut, 1.0)
        sigma_floor: float = max(self.sigma_abs_min, self.kappa_atr * safe_atr)

        if not self.initialized:
            self.t_prev = float(t)
            self.v_cum_prev = float(v_cum_fut)
            self.w_sum = 10.0 * self.lot_size
            dev0: float = p_fut - vwap_fut
            self.var_ewm = sigma_floor * sigma_floor
            self.sigma_vwap = sigma_floor
            self.z_vwap_raw = dev0 / self.sigma_vwap
            self.initialized = True
            s_dir: float = 1.0 if delta_opt >= 0.0 else -1.0
            z_dir: float = round(s_dir * self.z_vwap_raw, 4)
            is_veto: bool = z_dir > self.z_base_max
            reason: str = (
                f"VWAP CLIMAX EXHAUSTION VETO (Z_VWAP={z_dir:+.2f} > Z_max={self.z_base_max:+.2f}, Sigma={self.sigma_vwap:.1f})"
                if is_veto else ""
            )
            return is_veto, reason, z_dir, round(self.sigma_vwap, 2), self.z_base_max

        dt: float = max(0.01, min(60.0, t - self.t_prev))
        dv: float = max(0.0, v_cum_fut - self.v_cum_prev)
        decay: float = math.exp(-dt / self.tau_vwap)

        w_tick: float = dv + 0.25 * dt * self.lot_size
        self.w_sum = decay * self.w_sum + w_tick
        alpha: float = min(1.0, w_tick / max(self.w_sum, 1e-6))

        dev: float = p_fut - vwap_fut
        self.var_ewm = (1.0 - alpha) * self.var_ewm + alpha * (dev * dev)
        self.sigma_vwap = math.sqrt(max(self.var_ewm, sigma_floor * sigma_floor))
        self.z_vwap_raw = dev / self.sigma_vwap

        self.t_prev = float(t)
        self.v_cum_prev = float(v_cum_fut)

        s_dir = 1.0 if delta_opt >= 0.0 else -1.0
        z_dir: float = round(s_dir * self.z_vwap_raw, 4)

        psi_bonus: float = 0.20 * max(0.0, psi_entry - 0.50)
        z_max: float = round(min(self.z_hard_cap, self.z_base_max + psi_bonus), 4)

        is_veto: bool = z_dir > z_max
        reason: str = (
            f"VWAP CLIMAX EXHAUSTION VETO (Z_VWAP={z_dir:+.2f} > Z_max={z_max:+.2f}, Sigma={self.sigma_vwap:.1f})"
            if is_veto else ""
        )
        return is_veto, reason, z_dir, round(self.sigma_vwap, 2), z_max

    def evaluate_current(
        self,
        *,
        p_fut: float,
        vwap_fut: float,
        atr_fut: float,
        delta_opt: float,
        psi_entry: float = 0.50,
    ) -> Tuple[bool, str, float, float, float]:
        """Evaluate directional VWAP stretch without mutating Welford running variance."""
        safe_atr: float = max(atr_fut, 1.0)
        sigma_floor: float = max(self.sigma_abs_min, self.kappa_atr * safe_atr)
        eff_sigma: float = max(self.sigma_vwap, sigma_floor)
        dev: float = p_fut - vwap_fut
        z_raw: float = dev / eff_sigma
        s_dir: float = 1.0 if delta_opt >= 0.0 else -1.0
        z_dir: float = round(s_dir * z_raw, 4)
        psi_bonus: float = 0.20 * max(0.0, psi_entry - 0.50)
        z_max: float = round(min(self.z_hard_cap, self.z_base_max + psi_bonus), 4)
        is_veto: bool = z_dir > z_max
        reason: str = (
            f"VWAP CLIMAX EXHAUSTION VETO (Z_VWAP={z_dir:+.2f} > Z_max={z_max:+.2f}, Sigma={eff_sigma:.1f})"
            if is_veto else ""
        )
        return is_veto, reason, z_dir, round(eff_sigma, 2), z_max
