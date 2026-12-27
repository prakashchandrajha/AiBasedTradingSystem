#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gpu_apex_mc.py  --  EnhancedAPEXOptionMonteCarlo
=================================================
Next-generation institutional CUDA-accelerated option-path simulator for NSE F&O
(long CE / PE buyer), engineered for NVIDIA Blackwell RTX 5050 (8GB GDDR7, sm_120)
under CUDA 13.x / PyTorch 2.x.

Key Upgrades over gpu_enhanced_mc.py:
  1. BROWNIAN BRIDGE CONTINUOUS INTRABAR EXTREMES + METWALLY-ATIYA JUMP SPLIT
        * Exact log-space Brownian Bridge inverse-CDF sampling of intrabar High/Low
          on every 5-minute step using conditional Student-t scale-mixture variance.
        * Exact branchless Metwally-Atiya (2002) two-segment split-bridge whenever a
          jump occurs inside the bar, reducing jump-bar barrier understatement.
        * Tracks `p_intrabar_wick_stop` and `p_wick_hard_stop` explicitly.
  2. HAWKES SELF-EXCITING JUMP CLUSTERING + 3-STATE HMM REGIMES
        * Stationary sub-critical Hawkes intensity: lam_k = min(mu_0*w_k + H_k, cap),
          H_{k+1} = gamma*H_k + alpha*N_k, branchless exact truncated Poisson N_k in {0,1,2}.
        * Exact truncated asymmetric Student-t Merton compensator evaluated on GPU via
          128-point Gauss-Legendre quadrature (zero SciPy dependency, zero drift leak).
        * 3-state HMM [Range, TrendUp, TrendDn] with per-bar Markov transition table.
  3. ASYMMETRIC SENSIBULL OI WALLS & DYNAMIC BID-ASK SPREAD BLOWOUT
        * Approach side pins price and damps volatility; post-breakout cleanly flips into
          dealer short-gamma squeeze drift and volatility expansion (zero loop GEMM).
        * Dynamic half-spread expands with volatility spikes, Hawkes burst intensity,
          OI wall proximity/breakout, sqrt(lot) depth impact, and Rs 0.05 tick floor.
        * Models NSE SL-M ban / LPP Error 17070 gap-through-stop SL-L chase penalty.
  4. SVI WING-BOUNDED SMILE & EXACT HIGHER-ORDER GREEKS
        * Replaces unbounded quadratic wings with a Gatheral SVI-inspired hyperbolic smile.
        * Fixes legacy Black-76 futures-vs-spot-forward Theta bug and missing `ivfac`
          in Shadow Delta; adds exact Vanna & Volga with live-quantity P&L attribution.
  5. DISCRETE INTEGER-LOT LIFECYCLE STATE MACHINE
        * lots == 1 : skips partial exit (Rs 40 brokerage), trails SL directly to +15%
                      upon touching +25% intrabar gain.
        * lots >= 2 : books floor(lots / 2) lots at +25% (Rs 60 brokerage) and trails
                      remaining lots at +15%, with conservative stop-priority tie-breaking.
  6. STATUTORY COST PRECISION (NSE APRIL 2026 MANDATE, FLOAT64 EXACT)
        * Sell-side STT 0.15% (w.e.f. 1-Apr-2026), NSE txn+IPFT 0.03553% both sides
          (w.e.f. 1-Mar-2026), SEBI Rs 10/cr, Stamp 0.003% buy-side, Brokerage Rs 20/order,
          GST 18% on (brokerage + txn + SEBI), evaluated in float64 on GPU.

VRAM & Latency Invariants:
  * All 10,000 paths x 75 bars remain strictly inside GPU VRAM (~289 MB w/ graph pool).
  * Single .cpu() host synchronization at final statistical reduction.
  * Full torch.cuda.CUDAGraph capture per (entry_bar, K) with graceful eager fallback.

Calibration Notice:
  Structural microstructure parameters (Hawkes branching ratio, HMM transitions, dynamic
  spread elasticities, OI wall gammas) are institutional priors. Calibrate on your own
  5-minute NSE history before deploying live capital.
"""
from __future__ import annotations

import json
import math
import time
import warnings
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import numpy as np
import torch

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #
BARS_PER_DAY = 75
BAR_MINUTES = 5
TRADING_DAYS = 252.0
CAL_YEAR_MINUTES = 365.0 * 24.0 * 60.0
_SQRT_2PI = math.sqrt(2.0 * math.pi)


def settle_tau_years_scalar(tau_yr: float, settle_window_minutes: float = 30.0) -> float:
    """Effective NSE final-30m VWAP settlement time (calendar years) on expiry day."""
    rem_min = max(0.0, float(tau_yr) * CAL_YEAR_MINUTES)
    win = max(1.0, float(settle_window_minutes))
    if rem_min >= win:
        eff_min = rem_min - (2.0 / 3.0) * win
    else:
        ratio = rem_min / win
        eff_min = ratio * ratio * (rem_min / 3.0)
    return max(1e-7, eff_min / CAL_YEAR_MINUTES)


def settle_tau_years_tensor(tau: torch.Tensor, settle_window_minutes: float = 30.0) -> torch.Tensor:
    """Vectorized effective final-30m VWAP settlement time (calendar years)."""
    w_yr = max(1.0, float(settle_window_minutes)) / CAL_YEAR_MINUTES
    t = tau.clamp_min(0.0)
    ratio = (t / w_yr).clamp_max(1.0)
    settled = torch.where(
        t >= w_yr,
        t - (2.0 / 3.0) * w_yr,
        ratio * ratio * (t / 3.0),
    )
    return settled.clamp_min(1e-7)


def build_session_tau_grid(
    tau0: torch.Tensor,
    w_slice: torch.Tensor,
    dtau: float,
    K: int,
    *,
    sync_variance_clock: bool = True,
    use_expiry_settle_tau: bool = True,
    settle_window_minutes: float = 30.0,
) -> Tuple[torch.Tensor, torch.Tensor]:
    """Build synced node [K+1, 1] and interval-midpoint [K, 1] tau tensors (CUDA-Graph safe)."""
    dev, f32 = tau0.device, torch.float32
    kvec = torch.arange(K + 1, device=dev, dtype=f32).unsqueeze(1)
    cum_cal = dtau * kvec
    if sync_variance_clock:
        dte_cal = tau0 * 365.0
        alpha_cal = ((dte_cal - 0.26041667) / 1.0).clamp(0.0, 1.0)
        cum_w = torch.cat(
            [torch.zeros(1, device=dev, dtype=f32), torch.cumsum(w_slice, dim=0)]
        ).unsqueeze(1) / 365.0
        tau_raw = (tau0 - ((1.0 - alpha_cal) * cum_cal + alpha_cal * cum_w)).clamp_min(1e-7)
    else:
        tau_raw = (tau0 - cum_cal).clamp_min(1e-7)

    if use_expiry_settle_tau:
        is_0dte = (tau0 * 365.0) <= 0.35
        tau_cl = torch.where(
            is_0dte,
            settle_tau_years_tensor(tau_raw, settle_window_minutes),
            tau_raw,
        )
    else:
        tau_cl = tau_raw
    tau_mid = (0.5 * (tau_cl[:-1] + tau_cl[1:])).clamp_min(1e-7)
    return tau_cl, tau_mid

# Exit-reason codes
HARD_STOP, BE_RATCHET, TRAIL_STOP, TARGET, WALL_EXIT, TIME_STOP, EOD_EXIT = range(7)
REASON_NAMES = (
    "hard_stop",
    "be_ratchet",
    "trail_stop",
    "target",
    "wall_exit",
    "time_stop",
    "eod_exit",
)

# Static device-parameter vector layout (call-to-call market inputs)
(
    _P_S0,
    _P_K,
    _P_PHI,
    _P_TAU0,
    _P_IV,
    _P_DVOL,
    _P_VWAP,
    _P_CW,
    _P_PW,
    _P_COI,
    _P_POI,
    _P_TGT,
    _P_SL,
    _P_QTY,
    _P_QPART,
    _P_LOTS,
    _P_ALPHA,
    _P_WEXIT,
) = range(18)
_N_PARAMS = 18


# --------------------------------------------------------------------------- #
# Configuration (frozen -> CUDA Graphs remain structurally valid)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class APEXConfig:
    n_paths: int = 10_000
    session_bars: int = BARS_PER_DAY         # 75 (375m pre-CAS/expiry) or 78 (390m post-CAS normal day)
    eod_bar: int = 72                        # 15:15 IST hard liquidation (avoids 0.15% exercise STT)
    antithetic: bool = True                  # antithetic Student-t diffusion shocks
    use_cuda_graph: bool = True              # capture entire GPU pipeline

    # ---- spot diffusion & path vol uncertainty ----------------------------
    diffusion_df: float = 6.5                # Student-t dof (> 2)
    vol_uncertainty: float = 0.20            # lognormal dispersion of path vol
    rv_iv_ratio: float = 0.85                # default daily_vol = ratio * IV / sqrt(252)
    realized_volvol: float = 0.0             # AR(1) intraday log-vol shock std nu (loaded via calib.json)
    realized_vol_persistence: float = 0.90   # AR(1) intraday log-vol persistence phi in [0, 1)
    spot_realized_vol_corr: float = 0.0      # spot / next-bar realized-vol leverage corr (Wang-Mykland)

    # ---- Hawkes self-exciting jump process --------------------------------
    jump_intensity_per_day: float = 1.6      # stationary expected sweeps / trading day
    hawkes_branching: float = 0.55           # branching ratio n = alpha/(1-gamma) < 1
    hawkes_half_life_bars: float = 2.5       # excitation half-life (12.5 minutes)
    hawkes_lam_cap: float = 2.0              # stability cap on per-bar conditional intensity
    jump_df: float = 3.2                     # Student-t dof of jump magnitude (> 2)
    jump_scale_up: float = 0.22              # up-jump scale (daily-sigma units)
    jump_scale_dn: float = 0.30              # down-jump scale (crash skew)
    jump_p_up: float = 0.44                  # P(jump is upward)
    jump_cap_sigma: float = 3.0              # truncate |jump| at +/-3.0 daily sigma

    # ---- mean-reversion (OU to VWAP) & 3-state HMM regime switching -------
    ou_half_life_bars: float = 30.0          # OU half-life toward VWAP in Range regime
    dynamic_vwap: bool = True                # path-dependent VWAP (False saves ~15% loop kernels)
    breakout_z: float = 1.0                  # |ln(S/VWAP)| in daily-sigma units => breakout
    breakout_sharpness: float = 4.0
    hmm_p_range_stay: float = 0.970          # P(Range -> Range); splits remainder equally to Up/Dn
    hmm_p_trend_stay: float = 0.910          # P(Trend -> same Trend)
    hmm_p_trend_flip: float = 0.005          # P(Trend -> opposite Trend)
    hmm_trend_drift_sigma: float = 0.06      # directional drift per bar in TrendUp/Dn (step-sigma)
    hmm_range_vol_mult: float = 0.96         # relative vol multiplier in Range state
    hmm_trend_vol_mult: float = 1.15         # relative vol multiplier in Trend states

    # ---- asymmetric Sensibull OI walls (pinning -> short-gamma squeeze) ---
    wall_width_pct: float = 0.0025           # Gaussian kernel width (0.25% of spot)
    wall_drift_gamma: float = 0.35           # approach pinning drift penalty (step-sigma/bar)
    wall_vol_damp: float = 0.25              # approach vol damping at full OI wall
    wall_squeeze_gain: float = 1.50          # smooth flip into short-gamma squeeze past +0.5w
    wall_vol_expand: float = 0.35            # post-breakout short-gamma vol expansion

    # ---- intrabar continuous monitoring (Brownian Bridge) -----------------
    use_brownian_bridge: bool = True         # continuous intrabar High/Low sampling
    use_jump_split_bridge: bool = True       # Metwally-Atiya split-bridge on jump bars

    # ---- SVI-inspired vol surface & correlated IV dynamics ----------------
    skew_beta: float = -0.50                 # ATM backbone d(IV)/d(ln S)
    svi_b: float = 0.45                      # SVI wing slope parameter
    svi_rho: float = -0.55                   # SVI asymmetry (- => equity put skew)
    svi_width: float = 0.04                  # SVI ATM curvature smoothing width
    iv_noise_per_bar: float = 0.0035         # log-IV shock std per 5-min bar
    spot_vol_corr: float = -0.60             # spot diffusion / log-IV innovation correlation
    jump_vol_beta: float = 0.025             # downside jump-in-vol shock per daily-sigma drop
    iv_min: float = 0.02
    iv_max: float = 3.00
    risk_free: float = 0.06
    dividend_yield: float = 0.0

    # ---- dynamic bid-ask spread, depth impact & LPP/SL-L friction ---------
    base_slippage_pct: float = 0.0015        # calm ATM half-spread (15 bps)
    vol_slippage_beta: float = 1.20          # spread expansion per unit excess vol ratio
    hawkes_slippage_beta: float = 2.50       # spread blowout per unit Hawkes intensity H_k
    wall_prox_slippage_beta: float = 0.80    # spread widening at OI wall battleground
    wall_brk_slippage_beta: float = 1.80     # liquidity vacuum on OI wall breakout
    depth_impact_per_sqrt_lot: float = 0.0002  # concave book-walking impact per sqrt(lots-1)
    max_slippage_pct: float = 0.05           # 5% hard cap on dynamic half-spread
    lpp_gap_threshold: float = 0.08          # >8% gap past SL trigger breaches typical SL-L limit
    lpp_chase_penalty_pct: float = 0.015     # extra 1.5% liquidation drag on SL-L chase
    tick_size: float = 0.05                  # NSE index option tick (0.01 for <Rs 250 stock opt)
    min_premium: float = 0.05                # minimum tradable option tick

    # ---- discrete integer-lot lifecycle ("Gate 5") ------------------------
    ratchet_be_trigger: float = 0.15         # +15% intrabar high -> SL to breakeven
    ratchet_partial_trigger: float = 0.25    # +25% intrabar high -> partial (N>=2) & trail +15%
    trail_sl_after_partial: float = 0.15     # runner SL trailed to +15%
    stagnation_bars: int = 9                 # 45-minute stagnation stop
    stagnation_lo: float = -0.05
    stagnation_hi: float = 0.10
    time_stop_rolling: bool = True           # check every bar >= stagnation_bars while mprev < +25%
    stop_gap_fill_weight: float = 0.50       # 0: fill at stop trigger, 1: fill at intrabar low
    executor_poll_seconds: float = 300.0     # Real executor poll interval. 300 = bar length -> fill at the
                                             # bar's intrabar extreme (adversarial, legacy). Set to
                                             # guardian.py --poll (4.0) to price a polled executor:
                                             # stop overshoot then scales with sqrt(poll/bar).
    sync_variance_clock: bool = True         # multi-DTE tau_cl burns w_k / 365 per bar (stops phantom drift)
    use_expiry_settle_tau: bool = True       # 0-DTE final-30m VWAP Asian variance compression (settle_tau)
    expiry_ou_cutoff_bar: int = 64           # 0-DTE OU detachment bar (64 = 14:35 IST; kmr=0 afterward)
    vwap_min_weight: float = 0.0             # opt-in late-session VWAP floor (e.g. 1/18 = 0.0556)
    bridge_mode: str = "legacy"              # "legacy" | "joint_o1" (rho_sv + adv-only BGK + OTM sub5) | "substeps5"

    # ---- statutory friction (NSE Options, Rates Effective 1-Apr-2026) -----
    stt_sell_pct: float = 0.0015             # 0.15% on sell-side premium turnover
    nse_txn_pct: float = 0.0003553           # 0.03553% both sides (incl. 0.0005% IPFT)
    sebi_pct: float = 0.000001               # Rs 10 per crore (0.0001%) both sides
    stamp_buy_pct: float = 0.00003           # 0.003% buy-side only
    gst_pct: float = 0.18                    # 18% on (brokerage + NSE txn + SEBI)
    brokerage_per_order: float = 20.0        # Rs 20/order (Rs 40 round-trip, Rs 60 w/ partial)

    def __post_init__(self) -> None:
        if self.ou_half_life_bars <= 0.0:
            raise ValueError("ou_half_life_bars must be positive")
        if self.diffusion_df <= 2.0 or self.jump_df <= 2.0:
            raise ValueError("Student-t degrees of freedom must be > 2 (finite variance)")
        if not (0.0 <= self.hawkes_branching < 0.95):
            raise ValueError("hawkes_branching must be in [0.0, 0.95) for stationarity")
        if self.hawkes_half_life_bars <= 0.0:
            raise ValueError("hawkes_half_life_bars must be positive")
        if not (0.0 < self.ratchet_be_trigger < self.ratchet_partial_trigger):
            raise ValueError("require 0 < ratchet_be_trigger < ratchet_partial_trigger")
        if not (2 <= self.session_bars <= 120):
            raise ValueError(f"session_bars must be within 2..120; got {self.session_bars}")
        if not (2 <= self.eod_bar <= self.session_bars):
            raise ValueError(f"eod_bar must be within 2..{self.session_bars}; got {self.eod_bar}")
        if self.wall_vol_damp > 0.45:
            raise ValueError("wall_vol_damp must be <= 0.45")
        if not (-0.99 <= self.spot_vol_corr <= 0.99):
            raise ValueError("spot_vol_corr must be in [-0.99, 0.99]")
        if self.realized_volvol < 0.0:
            raise ValueError("realized_volvol must be non-negative")
        if not (0.0 <= self.realized_vol_persistence < 1.0):
            raise ValueError("realized_vol_persistence must be in [0.0, 1.0)")
        if not (-0.99 <= self.spot_realized_vol_corr <= 0.99):
            raise ValueError("spot_realized_vol_corr must be in [-0.99, 0.99]")
        if not (0.50 <= self.hmm_p_range_stay < 1.0):
            raise ValueError("hmm_p_range_stay must be in [0.50, 1.0)")
        if self.hmm_p_trend_stay + self.hmm_p_trend_flip >= 1.0:
            raise ValueError("hmm_p_trend_stay + hmm_p_trend_flip must be < 1.0")
        if not (0.0 < self.jump_p_up < 1.0):
            raise ValueError("jump_p_up must be in (0,1)")
        if not (self.iv_min > 0.0 and self.iv_max > self.iv_min):
            raise ValueError("need 0 < iv_min < iv_max")
        if min(self.base_slippage_pct, self.depth_impact_per_sqrt_lot, self.lpp_chase_penalty_pct) < 0.0:
            raise ValueError("slippage parameters must be non-negative")
        if self.svi_width <= 0.0:
            raise ValueError("svi_width must be positive")
        if not (0.5 <= self.executor_poll_seconds <= BAR_MINUTES * 60.0):
            raise ValueError(
                f"executor_poll_seconds must be within 0.5..{BAR_MINUTES * 60} (one bar); "
                f"got {self.executor_poll_seconds}"
            )
        if not (0.0 <= self.vwap_min_weight <= 1.0):
            raise ValueError("vwap_min_weight must be in [0.0, 1.0]")
        if self.expiry_ou_cutoff_bar < 0:
            raise ValueError("expiry_ou_cutoff_bar must be non-negative")
        if self.bridge_mode not in ("legacy", "joint_o1", "substeps5"):
            raise ValueError(
                f"bridge_mode must be legacy, joint_o1, or substeps5; got {self.bridge_mode!r}"
            )

    @staticmethod
    def _merge_calibration_mapping(raw: Any) -> Tuple[Dict[str, Any], bool]:
        if not isinstance(raw, dict):
            return {}, False
        cfg_block = raw.get("config") if isinstance(raw.get("config"), dict) else {}
        prm_block = raw.get("params") if isinstance(raw.get("params"), dict) else {}
        merged: Dict[str, Any] = {**cfg_block, **prm_block}
        # DeskConfig uses `jump_vol_beta` (~0.8) for Cox jump intensity and `iv_jump_beta` (~0.0)
        # for jump-in-IV, whereas APEXConfig uses `jump_vol_beta` strictly for jump-in-IV.
        is_desk_schema = any(
            k in merged for k in ("iv_jump_beta", "monitoring", "half_spread_floor_pct")
        )
        return merged, is_desk_schema

    @classmethod
    def calibration_schema_summary(cls, path: Union[str, Path]) -> Dict[str, Any]:
        """Inspect key mapping vs DeskConfig-only / unmapped parameters in a calibration JSON."""
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        merged, is_desk_schema = cls._merge_calibration_mapping(raw)
        valid_fields = {f.name for f in fields(cls)}
        aliased = {"iv_jump_beta", "volvol", "vol_persistence"}
        ignored_collisions = {"jump_vol_beta"} if is_desk_schema else set()
        unmapped = sorted(
            k for k in merged
            if k not in valid_fields and k not in aliased
        )
        return {
            "is_desk_schema": is_desk_schema,
            "ignored_collisions": sorted(ignored_collisions & set(merged)),
            "mapped_iv_jump_beta": merged.get("iv_jump_beta") if is_desk_schema else None,
            "unmapped_keys": unmapped,
        }

    @classmethod
    def from_calibration_file(
        cls, path: Union[str, Path], **overrides: Any
    ) -> "APEXConfig":
        """Build an APEXConfig from a desk_calibrate.py calib.json file with optional overrides."""
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        valid_fields = {f.name: f for f in fields(cls)}
        kwargs: Dict[str, Any] = {}
        merged, is_desk_schema = cls._merge_calibration_mapping(raw)
        for k, v in merged.items():
            if v is None or k not in valid_fields:
                continue
            if is_desk_schema and k == "jump_vol_beta":
                continue  # DeskConfig Cox intensity coeff; map `iv_jump_beta` instead
            default_val = getattr(cls, k, None)
            if isinstance(default_val, bool):
                kwargs[k] = bool(v)
            elif isinstance(default_val, int):
                kwargs[k] = int(round(float(v)))
            elif isinstance(default_val, float) or isinstance(v, (int, float)):
                kwargs[k] = float(v)
            else:
                kwargs[k] = v
        if is_desk_schema and merged.get("iv_jump_beta") is not None:
            kwargs["jump_vol_beta"] = float(merged["iv_jump_beta"])
        elif is_desk_schema and "jump_vol_beta" not in kwargs:
            kwargs["jump_vol_beta"] = 0.0

        vol_state = raw.get("vol_state") if isinstance(raw, dict) else None
        if isinstance(vol_state, dict):
            if vol_state.get("nu") is not None:
                kwargs["realized_volvol"] = max(0.0, float(vol_state["nu"]))
            if vol_state.get("phi") is not None:
                kwargs["realized_vol_persistence"] = min(0.999, max(0.0, float(vol_state["phi"])))
        if "realized_volvol" not in kwargs and merged.get("volvol") is not None:
            kwargs["realized_volvol"] = max(0.0, float(merged["volvol"]))
        if "realized_vol_persistence" not in kwargs and merged.get("vol_persistence") is not None:
            kwargs["realized_vol_persistence"] = min(0.999, max(0.0, float(merged["vol_persistence"])))
        if isinstance(raw, dict) and raw.get("spot_vol_rho") is not None:
            rho = float(raw["spot_vol_rho"])
            kwargs["spot_realized_vol_corr"] = max(-0.99, min(0.99, rho))
        for k, v in overrides.items():
            if k in valid_fields and v is not None:
                kwargs[k] = v
        return cls(**kwargs)


# --------------------------------------------------------------------------- #
# Empirical NSE Intraday U-Shaped Variance Profile
# --------------------------------------------------------------------------- #
_PROFILE_MIN = (0, 15, 45, 75, 135, 195, 255, 285, 315, 345, 360, 375, 390)
_PROFILE_VOL = (2.3, 1.6, 1.2, 1.0, 0.8, 0.72, 0.8, 0.95, 1.1, 1.3, 1.45, 1.7, 1.85)


def _resample_positive_profile(w: np.ndarray, n_bars: int) -> np.ndarray:
    """Resample a positive per-bar variance profile onto `n_bars` normalized to sum 1."""
    src = np.asarray(w, dtype=np.float64)
    if src.ndim != 1 or src.size < 2 or not np.all(np.isfinite(src)) or (src <= 0).any():
        raise ValueError("variance profile must be a 1D array of >=2 finite positive values")
    if src.size != n_bars:
        x_old = np.linspace(0.0, 1.0, src.size)
        x_new = np.linspace(0.0, 1.0, n_bars)
        src = np.exp(np.interp(x_new, x_old, np.log(src)))
    return src / src.sum()


def default_intraday_variance_profile(n_bars: int = BARS_PER_DAY) -> np.ndarray:
    """Share of daily spot variance in each 5-minute bar (`75` pre-CAS/expiry, `78` post-CAS)."""
    t_mid = (np.arange(n_bars) + 0.5) * BAR_MINUTES
    vol = np.exp(np.interp(t_mid, _PROFILE_MIN, np.log(_PROFILE_VOL)))
    w = vol ** 2
    return w / w.sum()


def calibrate_intraday_variance_profile(
    returns_5m: np.ndarray, n_bars: Optional[int] = None
) -> np.ndarray:
    """Calibrate the intraday U-curve from historical [n_days, m_bars] 5-minute log returns."""
    r = np.asarray(returns_5m, dtype=np.float64)
    if r.ndim != 2 or r.shape[1] < 2:
        raise ValueError("returns_5m must have shape [n_days, n_bars]")
    w = (r ** 2).mean(axis=0)
    w = np.convolve(np.pad(w, (1, 1), mode="edge"), [0.25, 0.5, 0.25], mode="valid")
    target = r.shape[1] if n_bars is None else int(n_bars)
    return _resample_positive_profile(w, target)


def variance_profile_from_calibration_file(
    path: Union[str, Path], n_bars: int = BARS_PER_DAY
) -> Optional[np.ndarray]:
    """Load and adapt `variance_profile` from a calib.json file onto `n_bars`."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    prof = raw.get("variance_profile") if isinstance(raw, dict) else None
    if prof is None:
        return None
    return _resample_positive_profile(np.asarray(prof, dtype=np.float64), int(n_bars))


# --------------------------------------------------------------------------- #
# Host-Side Black-76 Scalar Helpers & Statutory Fee Reference
# --------------------------------------------------------------------------- #
def _ncdf(x: float) -> float:
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


def black76_price_py(
    F: float, K: float, tau: float, sigma: float, phi: int, r: float
) -> float:
    vs = sigma * math.sqrt(tau)
    d1 = (math.log(F / K) + 0.5 * vs * vs) / vs
    d2 = d1 - vs
    return math.exp(-r * tau) * phi * (F * _ncdf(phi * d1) - K * _ncdf(phi * d2))


def implied_vol_black76(
    premium: float,
    F: float,
    K: float,
    tau: float,
    phi: int,
    r: float,
    lo: float = 1e-3,
    hi: float = 6.0,
) -> float:
    intrinsic = math.exp(-r * tau) * max(phi * (F - K), 0.0)
    if premium < intrinsic - 1e-9:
        raise ValueError(f"entry_premium {premium} is below intrinsic {intrinsic:.2f}")
    if premium <= black76_price_py(F, K, tau, lo, phi, r):
        return lo
    if premium >= black76_price_py(F, K, tau, hi, phi, r):
        return hi
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        if black76_price_py(F, K, tau, mid, phi, r) < premium:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def compute_exact_nse_statutory_fees(
    buy_val: float,
    sell_val: float,
    has_partial: bool,
    cfg: Optional[APEXConfig] = None,
) -> Dict[str, float]:
    """Exact scalar reference calculation of April 2026 NSE equity option fees."""
    c = cfg or APEXConfig()
    brk = c.brokerage_per_order * (3.0 if has_partial else 2.0)
    turnover = buy_val + sell_val
    stt = c.stt_sell_pct * sell_val
    txn = c.nse_txn_pct * turnover
    sebi = c.sebi_pct * turnover
    stamp = c.stamp_buy_pct * buy_val
    gst = c.gst_pct * (brk + txn + sebi)
    total = brk + stt + txn + sebi + stamp + gst
    return {
        "brk": brk,
        "stt": stt,
        "txn": txn,
        "sebi": sebi,
        "stamp": stamp,
        "gst": gst,
        "total": total,
    }


# --------------------------------------------------------------------------- #
# Device Primitives (CUDA-Graph-Safe)
# --------------------------------------------------------------------------- #
def _t_mixer(shape: Tuple[int, ...], df: float, device: torch.device) -> torch.Tensor:
    """sqrt(df / chi2_df) -- multiplies N(0,1) to produce Student-t(df)."""
    g = torch._standard_gamma(
        torch.full(shape, 0.5 * df, device=device, dtype=torch.float32)
    )
    return torch.rsqrt((2.0 * g / df).clamp_min(1e-12))


@torch.no_grad()
def sample_brownian_bridge_extremes(
    x0: torch.Tensor,
    x1: torch.Tensor,
    var: torch.Tensor,
    u_lo: Optional[torch.Tensor] = None,
    u_hi: Optional[torch.Tensor] = None,
) -> Tuple[torch.Tensor, torch.Tensor]:
    """
    Exact inverse-CDF sampling of Brownian Bridge minimum and maximum over [t, t+dt]:
        P(min X <= b | X_t=x0, X_{t+dt}=x1) = exp(-2*(x0 - b)*(x1 - b) / var)
        P(max X >= B | X_t=x0, X_{t+dt}=x1) = exp(-2*(B - x0)*(B - x1) / var)
    Works identically in log-spot space (exact GBM) or arithmetic price space.
    """
    dx = x1 - x0
    v = var.clamp_min(1e-18)
    s = x0 + x1
    ul = (torch.rand_like(x0) if u_lo is None else u_lo).clamp(1e-12, 1.0)
    uh = (torch.rand_like(x0) if u_hi is None else u_hi).clamp(1e-12, 1.0)
    rad_lo = torch.sqrt((dx * dx - 2.0 * v * torch.log(ul)).clamp_min(0.0))
    rad_hi = torch.sqrt((dx * dx - 2.0 * v * torch.log(uh)).clamp_min(0.0))
    return 0.5 * (s - rad_lo), 0.5 * (s + rad_hi)


# --------------------------------------------------------------------------- #
# The APEX Engine
# --------------------------------------------------------------------------- #
class EnhancedAPEXOptionMonteCarlo:
    """Institutional CUDA-graph intraday option-path simulator for NSE F&O."""

    def __init__(
        self,
        config: Optional[APEXConfig] = None,
        device: Optional[str] = None,
        variance_profile: Optional[np.ndarray] = None,
        max_cached_graphs: int = 4,
    ) -> None:
        self.cfg = config or APEXConfig()
        self.device = torch.device(
            device or ("cuda" if torch.cuda.is_available() else "cpu")
        )
        self.is_cuda = self.device.type == "cuda"
        P = self.cfg.n_paths
        if self.cfg.antithetic and (P % 2):
            P += 1
        self.P = P
        self._use_graph = bool(self.cfg.use_cuda_graph and self.is_cuda)
        self._max_graphs = max_cached_graphs
        self._graphs: Dict[Tuple[int, int], dict] = {}
        self._stat_names: List[str] = []
        self._host_prm = torch.zeros(
            _N_PARAMS, dtype=torch.float32, pin_memory=self.is_cuda
        )
        self._dtau = BAR_MINUTES / CAL_YEAR_MINUTES
        self._derive_constants()
        self.set_variance_profile(variance_profile)

    # ----------------------------------------------------------------- setup
    def _derive_constants(self) -> None:
        c, dev, f32 = self.cfg, self.device, torch.float32

        # 1. Exact truncated asymmetric Student-t quadrature nodes on GPU (no SciPy)
        nu = c.jump_df
        x_gl, wt_gl = np.polynomial.legendre.leggauss(128)
        u_gl = 0.25 * math.pi * (x_gl + 1.0)
        du_gl = 0.25 * math.pi * wt_gl
        y_gl = np.tan(u_gl)
        jac_gl = 1.0 / (np.cos(u_gl) ** 2)
        c_t = math.exp(math.lgamma(0.5 * (nu + 1.0)) - math.lgamma(0.5 * nu)) / math.sqrt(
            nu * math.pi
        )
        pdf_y = 2.0 * c_t * np.power(1.0 + (y_gl * y_gl) / nu, -0.5 * (nu + 1.0)) * jac_gl * du_gl
        j_up = np.minimum(c.jump_scale_up * y_gl, c.jump_cap_sigma)
        j_dn = -np.minimum(c.jump_scale_dn * y_gl, c.jump_cap_sigma)

        self._EJ = float(
            c.jump_p_up * np.sum(j_up * pdf_y) + (1.0 - c.jump_p_up) * np.sum(j_dn * pdf_y)
        )
        self._EJ2 = float(
            c.jump_p_up * np.sum((j_up ** 2) * pdf_y)
            + (1.0 - c.jump_p_up) * np.sum((j_dn ** 2) * pdf_y)
        )
        jvs = c.jump_intensity_per_day * self._EJ2
        if jvs >= 0.80:
            raise ValueError(
                f"truncated jump variance share {jvs:.2f} >= 0.80; reduce intensity/scales"
            )
        self._jump_var_share = jvs
        self._sqrt_1mj = math.sqrt(1.0 - jvs)
        self._eps_norm = math.sqrt((c.diffusion_df - 2.0) / c.diffusion_df)
        self._kappa_ou = 1.0 - math.exp(-math.log(2.0) / c.ou_half_life_bars)

        self._gl_jup = torch.tensor(j_up, dtype=f32, device=dev)
        self._gl_jdn = torch.tensor(j_dn, dtype=f32, device=dev)
        self._gl_w = torch.tensor(pdf_y, dtype=f32, device=dev)
        beta_iv = float(c.jump_vol_beta)
        if beta_iv != 0.0:
            half_bins = 400
            l_grid = 2 * half_bins + 1
            cap = max(float(c.jump_cap_sigma), 1e-6)
            dz = cap / float(half_bins)
            p_hist = np.zeros(l_grid, dtype=np.float64)
            for vals, wt_scale in ((j_up, c.jump_p_up), (j_dn, 1.0 - c.jump_p_up)):
                pos = (vals + cap) / dz
                idx = np.clip(np.floor(pos).astype(np.int64), 0, l_grid - 2)
                frac = np.clip(pos - idx, 0.0, 1.0)
                np.add.at(p_hist, idx, (1.0 - frac) * pdf_y * wt_scale)
                np.add.at(p_hist, idx + 1, frac * pdf_y * wt_scale)
            p_hist /= max(1e-18, float(np.sum(p_hist)))
            nfft = 4096  # >= 4 * (l_grid - 1) + 1 = 3201: zero circular aliasing
            fk = np.fft.rfft(p_hist, n=nfft)
            fk_pow = np.ones_like(fk)
            iv_m = []
            for m_order in range(1, 5):
                fk_pow = fk_pow * fk
                conv = np.fft.irfft(fk_pow, n=nfft)[: m_order * (l_grid - 1) + 1]
                z_k = np.linspace(-m_order * cap, m_order * cap, len(conv))
                iv_m.append(float(np.sum(np.expm1(beta_iv * np.maximum(0.0, -z_k)) * conv)))
            self._iv_moments = tuple(iv_m)
        else:
            self._iv_moments = (0.0, 0.0, 0.0, 0.0)

        # 2. Hawkes discrete-time decay & self-excitation parameters
        self._gamma_h = math.exp(-math.log(2.0) / c.hawkes_half_life_bars)
        self._alpha_h = c.hawkes_branching * (1.0 - self._gamma_h)
        self._mu_base = c.jump_intensity_per_day * (1.0 - c.hawkes_branching)

        # 3. 3-State HMM transition + emission table: [3, 5] -> (cdf0, cdf1, kmr, drift, vol_mult)
        p00 = c.hmm_p_range_stay
        p01 = 0.5 * (1.0 - p00)
        p11 = c.hmm_p_trend_stay
        p12 = c.hmm_p_trend_flip
        p10 = 1.0 - p11 - p12
        # Exact stationary distribution: pi_0 = p10 / (1 - p00 + p10), pi_1 = pi_2 = (1 - pi_0)/2
        pi0 = p10 / ((1.0 - p00) + p10)
        pi1 = 0.5 * (1.0 - pi0)
        self._hmm_pi0 = pi0
        self._hmm_pi01 = pi0 + pi1
        # Variance-normalize regime vol multipliers so stationary variance == dvol^2
        rms_v = math.sqrt(
            pi0 * (c.hmm_range_vol_mult ** 2) + (1.0 - pi0) * (c.hmm_trend_vol_mult ** 2)
        )
        v_rng = c.hmm_range_vol_mult / rms_v
        v_trd = c.hmm_trend_vol_mult / rms_v
        hmm_np = np.array(
            [
                [p00, p00 + p01, self._kappa_ou, 0.0, v_rng],                       # 0: Range
                [p10, p10 + p11, 0.0, +c.hmm_trend_drift_sigma, v_trd],             # 1: TrendUp
                [p10, p10 + p12, 0.0, -c.hmm_trend_drift_sigma, v_trd],             # 2: TrendDn
            ],
            dtype=np.float32,
        )
        self._hmm_tbl = torch.tensor(hmm_np, dtype=f32, device=dev)

        # 4. Compact [1, 2] asymmetric OI-wall directional sign constants
        self._sign_brk = torch.tensor([[1.0, -1.0]], dtype=f32, device=dev)
        self._sign_pin = torch.tensor([[-1.0, 1.0]], dtype=f32, device=dev)
        self._iv_corr_orth = math.sqrt(max(1.0 - c.spot_vol_corr ** 2, 0.0))
        self._rv_corr_orth = math.sqrt(max(1.0 - c.spot_realized_vol_corr ** 2, 0.0))
        self._rv_sigma_stat = (
            c.realized_volvol / math.sqrt(max(1.0 - c.realized_vol_persistence ** 2, 1e-6))
            if c.realized_volvol > 0.0
            else 0.0
        )
        if self._rv_sigma_stat > 0.0:
            x_gh, w_gh = np.polynomial.hermite.hermgauss(64)
            z_gh = x_gh * math.sqrt(2.0)
            w_prob = w_gh / math.sqrt(math.pi)
            lo_c, hi_c = -4.0, 4.0
            sig_rv = self._rv_sigma_stat
            for _ in range(52):
                mid_c = 0.5 * (lo_c + hi_c)
                ex2 = float(np.sum(w_prob * np.exp(2.0 * np.clip(sig_rv * z_gh - mid_c, -2.0, 2.0))))
                if ex2 > 1.0:
                    lo_c = mid_c
                else:
                    hi_c = mid_c
            self._rv_ell_shift = 0.5 * (lo_c + hi_c)
        else:
            self._rv_ell_shift = 0.0

    def set_variance_profile(self, w: Optional[np.ndarray] = None) -> None:
        """Install an intraday variance-share profile matching cfg.session_bars (75 or 78)."""
        n_bars = int(self.cfg.session_bars)
        if w is None:
            w = default_intraday_variance_profile(n_bars)
        else:
            w = np.asarray(w, dtype=np.float64)
            if w.shape != (n_bars,):
                w = _resample_positive_profile(w, n_bars)
        if w.shape != (n_bars,) or (w <= 0).any():
            raise ValueError(f"variance profile must be {n_bars} positive numbers")
        w = w / w.sum()
        self._w_np = w
        vol_w = np.sqrt(w)
        self._vol_w_np = vol_w / vol_w.mean()
        dev, f32 = self.device, torch.float32
        self._sqrt_w = torch.tensor(np.sqrt(w), dtype=f32, device=dev)
        self._mu_k = torch.tensor(self._mu_base * w, dtype=f32, device=dev)
        self._clear_graphs()

    def _clear_graphs(self) -> None:
        if self._graphs and self.is_cuda:
            torch.cuda.synchronize()
        self._graphs.clear()

    def release(self) -> None:
        """Synchronizes CUDA and drops captured graph pools / host staging buffers."""
        try:
            self._clear_graphs()
        except Exception:
            self._graphs.clear()
        if hasattr(self, "_host_prm"):
            self._host_prm = None
        if self.is_cuda:
            try:
                torch.cuda.empty_cache()
            except Exception:
                pass

    def __del__(self) -> None:  # pragma: no cover - defensive destructor
        try:
            if getattr(self, "_graphs", None):
                self._graphs.clear()
        except Exception:
            pass

    # -------------------------------------------------------- Black-76 + SVI
    @torch.no_grad()
    def _price_b76(
        self,
        X: torch.Tensor,
        tau: torch.Tensor,
        strike: torch.Tensor,
        phi: torch.Tensor,
        iv0: torch.Tensor,
        X0: torch.Tensor,
        m0: torch.Tensor,
        ivfac: torch.Tensor,
        need_greeks: bool,
    ) -> Dict[str, torch.Tensor]:
        """Vectorized Black-76 pricing + SVI smile (and exact Spot-Forward Greeks)."""
        c, f32 = self.cfg, torch.float32
        r, q = c.risk_free, c.dividend_yield
        carry = r - q
        sqrt_tau = torch.sqrt(tau)
        S = torch.exp(X)
        F = S * torch.exp(carry * tau)
        mlog = torch.log(strike) - X - carry * tau

        # Wing-bounded SVI-inspired hyperbolic smile anchored identically at (X0, m0)
        w_sq = c.svi_width * c.svi_width
        rad = torch.sqrt(mlog * mlog + w_sq)
        rad0 = torch.sqrt(m0 * m0 + w_sq)
        smile = c.svi_b * (c.svi_rho * mlog + rad)
        smile0 = c.svi_b * (c.svi_rho * m0 + rad0)
        sig_raw = iv0 + c.skew_beta * (X - X0) + (smile - smile0)
        sig_unclamped = sig_raw * ivfac
        sig = sig_unclamped.clamp(c.iv_min, c.iv_max)

        vs = sig * sqrt_tau
        d1 = (0.5 * sig * sig * tau - mlog) / vs
        d2 = d1 - vs
        disc = torch.exp(-r * tau)
        c1 = torch.special.ndtr(phi * d1)
        c2 = torch.special.ndtr(phi * d2)
        raw = disc * phi * (F * c1 - strike * c2)
        prem = raw.clamp_min(c.min_premium)

        if not need_greeks:
            return {"prem": prem}

        eq = torch.exp(-q * tau)
        nd1 = torch.exp(-0.5 * d1 * d1) / _SQRT_2PI
        delta = phi * eq * c1
        gamma = eq * nd1 / (S * vs)
        vega = disc * F * nd1 * sqrt_tau
        # Exact Spot-Forward Theta = -dV/dtau holding spot S fixed (F = S*exp((r-q)*tau))
        theta_yr = (
            -disc * F * nd1 * sig / (2.0 * sqrt_tau)
            - phi * r * strike * disc * c2
            + phi * q * S * eq * c1
        )
        theta5 = theta_yr * self._dtau
        # Exact Spot Vanna (dDelta/dSig = dVega/dS) and Volga (d^2V/dSig^2)
        vanna = -eq * nd1 * d2 / sig
        volga = vega * d1 * d2 / sig
        # Exact ivfac-aware, clamp-masked SVI Shadow Delta
        dsmile_dm = c.svi_b * (c.svi_rho + mlog / rad)
        in_bounds = ((sig_unclamped > c.iv_min) & (sig_unclamped < c.iv_max)).to(f32)
        dsig_dS = in_bounds * ivfac * (c.skew_beta - dsmile_dm) / S
        shadow_delta = delta + vega * dsig_dS

        return {
            "prem": prem,
            "S": S,
            "sig": sig,
            "delta": delta,
            "shadow_delta": shadow_delta,
            "gamma": gamma,
            "vega": vega,
            "theta5": theta5,
            "vanna": vanna,
            "volga": volga,
        }

    @staticmethod
    def _apply_adverse_bgk_shift(
        x_lo: torch.Tensor,
        x_hi: torch.Tensor,
        x_prev: torch.Tensor,
        x_curr: torch.Tensor,
        v_step: torch.Tensor,
        is_call: torch.Tensor,
        poll_seconds: float,
    ) -> Tuple[torch.Tensor, torch.Tensor]:
        """Broadie-Glasserman-Kou (0.5826) poll correction on STOP/adverse side ONLY (resting target = 0 lag)."""
        x_min_ep = torch.minimum(x_prev, x_curr)
        x_max_ep = torch.maximum(x_prev, x_curr)
        if poll_seconds < 300.0:
            m_poll = 300.0 / max(0.5, float(poll_seconds))
            bgk = 0.5825971579 * torch.sqrt((v_step / m_poll).clamp_min(1e-18))
            x_adv = torch.where(
                is_call,
                torch.minimum(x_min_ep, x_lo + bgk),
                torch.maximum(x_max_ep, x_hi - bgk),
            )
        else:
            x_adv = torch.where(is_call, x_lo, x_hi)
        x_fav = torch.where(is_call, x_hi, x_lo)
        return x_adv, x_fav

    def _substep_bridge_extremes(
        self,
        *,
        x_prev: torch.Tensor,
        x_cont_end: torch.Tensor,
        j_arr: torch.Tensor,
        v_bb: torch.Tensor,
        sk_arr: torch.Tensor,
        ln_iv_cum: torch.Tensor,
        kvec: torch.Tensor,
        tau_cl: torch.Tensor,
        strike: torch.Tensor,
        phi: torch.Tensor,
        iv0: torch.Tensor,
        x0: torch.Tensor,
        m0: torch.Tensor,
        is_call: torch.Tensor,
        m_sub: int = 5,
    ) -> Tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        """Vectorized m_sub-substep intrabar bridge with joint (X, iv) correlation and adverse-only BGK."""
        c, dev, f32 = self.cfg, x_prev.device, torch.float32
        K, P = x_prev.shape
        starts: List[torch.Tensor] = []
        ends: List[torch.Tensor] = []
        cur_x = x_prev
        for s in range(m_sub - 1):
            rem_s = float(m_sub - s)
            alpha_s = 1.0 / rem_s
            std_s = torch.sqrt((((rem_s - 1.0) / (rem_s * float(m_sub))) * v_bb).clamp_min(1e-18))
            nxt_x = cur_x + alpha_s * (x_cont_end - cur_x) + std_s * torch.randn(K, P, device=dev)
            starts.append(cur_x)
            ends.append(nxt_x)
            cur_x = nxt_x
        starts.append(cur_x)
        ends.append(x_cont_end)
        x0_c = torch.stack(starts, dim=0)
        x1_c = torch.stack(ends, dim=0)

        v_sub = (v_bb / float(m_sub)).unsqueeze(0)
        lo_c, hi_c = sample_brownian_bridge_extremes(x0_c, x1_c, v_sub)

        j_slot = torch.randint(0, m_sub, (1, K, P), device=dev)
        s_grid = torch.arange(m_sub, device=dev).view(m_sub, 1, 1)
        after_j = (s_grid > j_slot).to(f32) * j_arr.unsqueeze(0)
        at_j = (s_grid == j_slot).to(f32) * j_arr.unsqueeze(0)
        x0_sub = x0_c + after_j
        x1_sub = x1_c + after_j + at_j
        lo_sub = torch.minimum(
            torch.minimum(lo_c + after_j, lo_c + after_j + at_j.clamp_max(0.0)),
            torch.minimum(x0_sub, x1_sub),
        )
        hi_sub = torch.maximum(
            torch.maximum(hi_c + after_j, hi_c + after_j + at_j.clamp_min(0.0)),
            torch.maximum(x0_sub, x1_sub),
        )

        x_adv_sub, x_fav_sub = self._apply_adverse_bgk_shift(
            lo_sub, hi_sub, x0_sub, x1_sub, v_bb.unsqueeze(0), is_call, c.executor_poll_seconds
        )
        jmid = ((torch.arange(m_sub, device=dev, dtype=f32) + 0.5) / float(m_sub)).view(m_sub, 1, 1)
        tau_sub = ((1.0 - jmid) * tau_cl[:-1].unsqueeze(0) + jmid * tau_cl[1:].unsqueeze(0)).clamp_min(1e-7)
        ln_iv_base = (
            ln_iv_cum[:-1].unsqueeze(0)
            + jmid * (ln_iv_cum[1:] - ln_iv_cum[:-1]).unsqueeze(0)
            - 0.5 * (c.iv_noise_per_bar ** 2) * (kvec[:-1].unsqueeze(0) + jmid)
        )
        iv_slope = ((c.iv_noise_per_bar * c.spot_vol_corr) / sk_arr.clamp_min(1e-6)).unsqueeze(0)
        chord_sub = 0.5 * (x0_sub + x1_sub)
        max_dx = 4.0 * sk_arr.unsqueeze(0)
        dx_adv = (x_adv_sub - chord_sub).clamp(-max_dx, max_dx)
        dx_fav = (x_fav_sub - chord_sub).clamp(-max_dx, max_dx)
        ivfac_sub = torch.stack(
            [torch.exp(ln_iv_base + iv_slope * dx_adv), torch.exp(ln_iv_base + iv_slope * dx_fav)],
            dim=0,
        )
        prem_sub = self._price_b76(
            torch.stack([x_adv_sub, x_fav_sub], dim=0),
            tau_sub.unsqueeze(0),
            strike,
            phi,
            iv0,
            x0,
            m0,
            ivfac_sub,
            need_greeks=False,
        )["prem"]
        prem_adv_sub, prem_fav_sub = prem_sub.unbind(0)
        x_fav_bar = torch.where(is_call, x_fav_sub.max(dim=0).values, x_fav_sub.min(dim=0).values)
        return prem_adv_sub.min(dim=0).values, prem_fav_sub.max(dim=0).values, torch.exp(x_fav_bar)

    # ------------------------------------------------------------ GPU kernel
    @torch.no_grad()
    def _core(self, prm: torch.Tensor, entry_bar: int, K: int, use_sub5: bool = False) -> Dict[str, torch.Tensor]:
        """Full APEX simulation pipeline. Pure device code: zero .item(), zero host branch."""
        c, dev, P, f32 = self.cfg, self.device, self.P, torch.float32
        (
            s0,
            strike,
            phi,
            tau0,
            iv0,
            dvol,
            vwap0,
            cwall,
            pwall,
            coi,
            poi,
            tgt,
            slp,
            qty,
            qpart,
            lots_f,
            alpha,
            wexit,
        ) = prm.unbind(0)

        sl = slice(entry_bar, entry_bar + K)
        sqrt_w = self._sqrt_w[sl].unsqueeze(1)                               # [K, 1]
        mu_k = self._mu_k[sl]                                                 # [K]

        # Exact truncated jump Merton compensator kappa = E[expm1(J_trunc * dvol)]
        kappa_ex = (
            (
                c.jump_p_up * torch.expm1(self._gl_jup * dvol)
                + (1.0 - c.jump_p_up) * torch.expm1(self._gl_jdn * dvol)
            )
            * self._gl_w
        ).sum()

        # ============ 1. Bulk RNG pre-draws, time-major [K, P] ================
        n_gen = P // 2 if c.antithetic else P
        z_half = torch.randn(K, n_gen, device=dev)
        tmix_h = _t_mixer((K, n_gen), c.diffusion_df, dev) * self._eps_norm
        eps_h = z_half * tmix_h
        if c.antithetic:
            eps = torch.cat([eps_h, -eps_h], dim=1)
            tmix = torch.cat([tmix_h, tmix_h], dim=1)
        else:
            eps = eps_h
            tmix = tmix_h

        # Pre-draw up to 4 truncated asymmetric Student-t jump candidates per bar in one vectorized batch
        up_j = torch.rand(4, K, P, device=dev) < c.jump_p_up
        tj_j = torch.randn(4, K, P, device=dev).abs() * _t_mixer((4, K, P), c.jump_df, dev)
        jm_all = (
            torch.where(up_j, c.jump_scale_up, -c.jump_scale_dn) * tj_j
        ).clamp(-c.jump_cap_sigma, c.jump_cap_sigma) * dvol
        jm1, jm2, jm3, jm4 = jm_all.unbind(0)

        u_pois = torch.rand(K, P, device=dev)
        u_hmm = torch.rand(K, P, device=dev)

        # Path-level vol uncertainty & stationary initial HMM state
        pscale = torch.exp(
            c.vol_uncertainty * torch.randn(1, P, device=dev)
            - 0.5 * (c.vol_uncertainty ** 2)
        )
        base_bar_sig = sqrt_w * (dvol * self._sqrt_1mj)                       # [K, 1]
        sig_base = pscale * base_bar_sig                                      # [K, P]
        u_init = torch.rand(P, device=dev)
        st = (u_init > self._hmm_pi0).to(torch.int64) + (u_init > self._hmm_pi01).to(
            torch.int64
        )

        # Compact [1, 2] asymmetric OI-wall constants
        lnw = torch.log(torch.stack([cwall, pwall])).unsqueeze(0)             # [1, 2]
        oi_vec = torch.stack([coi, poi]).unsqueeze(0)                         # [1, 2]
        inv_w = 1.0 / c.wall_width_pct

        # Path-dependent live VWAP coefficients (static for given entry_bar, K)
        vw = self._vol_w_np
        w_prior = max(float(vw[:entry_bar].sum()), float(vw[entry_bar]))
        wk = vw[sl]
        cum = w_prior + np.cumsum(wk)
        b_arr = wk / cum
        if c.vwap_min_weight > 0.0:
            b_arr = np.maximum(b_arr, min(1.0, float(c.vwap_min_weight)))
        a_k = (1.0 - b_arr).tolist()
        b_k = b_arr.tolist()

        # ============ 2. Sequential spot + Hawkes + HMM recursion =============
        x = torch.log(s0) + torch.zeros(P, device=dev, dtype=f32)
        v = vwap0 + torch.zeros(P, device=dev, dtype=f32)
        lnv0 = torch.log(vwap0)
        # Stationary Hawkes cold-start initialization for entry_bar
        h0_val = float(c.jump_intensity_per_day * c.hawkes_branching * self._w_np[entry_bar])
        H = torch.full((P,), h0_val, device=dev, dtype=f32)

        dyn_vwap = c.dynamic_vwap
        is_0dte_t = (tau0 * 365.0) <= 0.35
        if c.expiry_ou_cutoff_bar > 0:
            bar_idx_t = torch.arange(entry_bar, entry_bar + K, device=dev)
            ou_mult_k = torch.where(
                is_0dte_t & (bar_idx_t >= c.expiry_ou_cutoff_bar),
                torch.zeros(K, device=dev, dtype=f32),
                torch.ones(K, device=dev, dtype=f32),
            )
        else:
            ou_mult_k = torch.ones(K, device=dev, dtype=f32)
        use_rv_stoch = c.realized_volvol > 0.0
        if use_rv_stoch:
            z_rv_ind = torch.randn(K, P, device=dev)
            ell_shift = self._rv_ell_shift
            ell = self._rv_sigma_stat * torch.randn(P, device=dev)
            phi_rv = c.realized_vol_persistence
            nu_rv = c.realized_volvol
            rho_rv = c.spot_realized_vol_corr
            orth_rv = self._rv_corr_orth
        c_dev = -c.breakout_sharpness / dvol
        b_dev = c.breakout_sharpness * c.breakout_z
        gamma_h, alpha_h, lam_cap = self._gamma_h, self._alpha_h, c.hawkes_lam_cap
        gam_pin, dmp_pin = c.wall_drift_gamma, c.wall_vol_damp
        sq_gain, vol_exp = c.wall_squeeze_gain, c.wall_vol_expand
        sign_brk, sign_pin = self._sign_brk, self._sign_pin
        hmm_tbl = self._hmm_tbl
        one_p_kap = 1.0 + kappa_ex
        kap_m1 = kappa_ex
        kap_m2 = one_p_kap * one_p_kap - 1.0
        kap_m3 = one_p_kap * one_p_kap * one_p_kap - 1.0
        kap_m4 = (one_p_kap * one_p_kap) ** 2 - 1.0

        xs: List[torch.Tensor] = [x]
        js: List[torch.Tensor] = []
        sks: List[torch.Tensor] = []
        hs: List[torch.Tensor] = []
        nks: List[torch.Tensor] = []
        wproxs: List[torch.Tensor] = []
        wbrks: List[torch.Tensor] = []
        use_iv_comp = float(c.jump_vol_beta) != 0.0
        iv_m1, iv_m2, iv_m3, iv_m4 = self._iv_moments
        iv_comps: List[torch.Tensor] = []

        for k in range(K):
            # (a) Hawkes intensity & branchless 4-jump exact truncated Poisson
            lam = (H + mu_k[k]).clamp_max(lam_cap)
            el = torch.exp(-lam)
            lam2 = 0.5 * lam * lam
            lam3 = (lam2 * lam) / 3.0
            p1 = el * (1.0 + lam)
            p2 = el * (1.0 + lam + lam2)
            p3 = el * (1.0 + lam + lam2 + lam3)
            upk = u_pois[k]
            b1 = (upk > el).to(f32)
            b2 = (upk > p1).to(f32)
            b3 = (upk > p2).to(f32)
            b4 = (upk > p3).to(f32)
            nk = b1 + b2 + b3 + b4
            jk = b1 * jm1[k] + b2 * jm2[k] + b3 * jm3[k] + b4 * jm4[k]
            mgf_delta = (
                (p1 - el) * kap_m1
                + (p2 - p1) * kap_m2
                + (p3 - p2) * kap_m3
                + (1.0 - p3) * kap_m4
            ).clamp_min(-0.9999)
            comp_k = torch.log1p(mgf_delta)
            if use_iv_comp:
                iv_mgf_delta = (
                    (p1 - el) * iv_m1
                    + (p2 - p1) * iv_m2
                    + (p3 - p2) * iv_m3
                    + (1.0 - p3) * iv_m4
                ).clamp_min(-0.9999)
                iv_comps.append(torch.log1p(iv_mgf_delta))

            # (b) 3-state HMM gather + transition
            row = hmm_tbl[st]                                                 # [P, 5]
            uhk = u_hmm[k]
            st = (uhk > row[:, 0]).to(torch.int64) + (uhk > row[:, 1]).to(torch.int64)
            kmr_k = row[:, 2] * ou_mult_k[k]
            dr_k = row[:, 3]
            vm_k = row[:, 4]

            # (c) OU pull to VWAP (smoothly detached in breakout & Trend states)
            d = (x - torch.log(v)) if dyn_vwap else (x - lnv0)
            w_ou = torch.sigmoid(torch.abs(d) * c_dev + b_dev)

            # (d) Compact asymmetric OI walls: pinning on approach, gamma squeeze on breakout
            z = (x.unsqueeze(1) - lnw) * inv_w                                # [P, 2]
            g = torch.exp(-0.5 * (z * z))                                     # [P, 2]
            brk_ex = (z * sign_brk - 0.5).clamp_min(0.0)                      # >0 only past wall
            oi_g = g * oi_vec                                                 # [P, 2]
            w_drift = gam_pin * (sign_pin * (1.0 - sq_gain * brk_ex) * oi_g).sum(dim=1)
            w_vol_adj = (
                1.0 + ((-dmp_pin + vol_exp * brk_ex) * oi_g).sum(dim=1)
            ).clamp(0.50, 1.50)

            sk = sig_base[k] * vm_k * w_vol_adj
            if use_rv_stoch:
                sk = sk * torch.exp((ell - ell_shift).clamp(-2.0, 2.0))
            dx = torch.addcmul(jk - comp_k, kmr_k * w_ou, d, value=-1.0)
            dx = torch.addcmul(dx, w_drift + dr_k + alpha, sk)
            dx = torch.addcmul(dx, sk, eps[k])
            dx = torch.addcmul(dx, sk, sk, value=-0.5)
            x = x + dx

            if use_rv_stoch:
                # Causal Wang-Mykland leverage: spot drop (eps<0) with rho_rv<0 lifts next-bar vol
                eps_rv = rho_rv * eps[k] + orth_rv * z_rv_ind[k]
                ell = ell * phi_rv + eps_rv * nu_rv

            xs.append(x)
            js.append(jk)
            sks.append(sk)
            hs.append(H)
            nks.append(nk)
            wproxs.append(oi_g.sum(dim=1))
            wbrks.append((oi_g * brk_ex.clamp_max(1.5)).sum(dim=1))

            if dyn_vwap:
                v = torch.add(v * a_k[k], torch.exp(x), alpha=b_k[k])
            H = H * gamma_h + nk * alpha_h

        X = torch.stack(xs, dim=0)                                            # [K+1, P]
        J_arr = torch.stack(js, dim=0)                                        # [K, P]
        sk_arr = torch.stack(sks, dim=0)                                      # [K, P]
        H_arr = torch.stack(hs, dim=0)                                        # [K, P]
        N_arr = torch.stack(nks, dim=0)                                       # [K, P]
        wprox_arr = torch.stack(wproxs, dim=0)                                # [K, P]
        wbrk_arr = torch.stack(wbrks, dim=0)                                  # [K, P]

        # ============ 3. Correlated IV Dynamics (Spot-Vol + Jump-in-Vol) ======
        z_iv_ind = torch.randn(K, P, device=dev)
        d_ln_iv = c.iv_noise_per_bar * (c.spot_vol_corr * eps + self._iv_corr_orth * z_iv_ind)
        if use_iv_comp:
            d_ln_iv = (
                d_ln_iv
                + c.jump_vol_beta * (-J_arr / dvol).clamp_min(0.0)
                - torch.stack(iv_comps, dim=0)
            )
        ln_iv_cum = torch.cat(
            [torch.zeros(1, P, device=dev, dtype=f32), torch.cumsum(d_ln_iv, dim=0)],
            dim=0,
        )
        kvec = torch.arange(K + 1, device=dev, dtype=f32).unsqueeze(1)        # [K+1, 1]
        ivfac = torch.exp(ln_iv_cum - 0.5 * (c.iv_noise_per_bar ** 2) * kvec) # [K+1, P]

        # ============ 4. Black-76 Close Grid + Exact Greeks ===================
        w_sl = self._sqrt_w[sl].square()
        tau_cl, tau_mid_grid = build_session_tau_grid(
            tau0,
            w_sl,
            self._dtau,
            K,
            sync_variance_clock=bool(c.sync_variance_clock),
            use_expiry_settle_tau=bool(c.use_expiry_settle_tau),
        )
        X0 = X[0, 0]
        m0 = torch.log(strike) - X0 - (c.risk_free - c.dividend_yield) * tau_cl[0, 0]

        g_cl_out = self._price_b76(
            X, tau_cl, strike, phi, iv0, X0, m0, ivfac, need_greeks=True
        )
        prem_cl = g_cl_out["prem"]                                            # [K+1, P]
        S_cl = g_cl_out["S"]                                                  # [K+1, P]
        sig_cl = g_cl_out["sig"]                                              # [K+1, P]

        # ============ 5. Brownian Bridge + Metwally-Atiya Intrabar Extrema ====
        if c.use_brownian_bridge:
            X_prev = X[:-1]
            X_curr = X[1:]
            v_bb = (sk_arr * tmix).square().clamp_min(1e-18)
            X_cont_end = X_curr - J_arr
            is_call = phi > 0.0

            if use_sub5:
                prem_lo_raw, prem_hi_raw, S_fav = self._substep_bridge_extremes(
                    x_prev=X_prev,
                    x_cont_end=X_cont_end,
                    j_arr=J_arr,
                    v_bb=v_bb,
                    sk_arr=sk_arr,
                    ln_iv_cum=ln_iv_cum,
                    kvec=kvec,
                    tau_cl=tau_cl,
                    strike=strike,
                    phi=phi,
                    iv0=iv0,
                    x0=X0,
                    m0=m0,
                    is_call=is_call,
                    m_sub=5,
                )
                prem_lo = torch.minimum(prem_lo_raw, prem_cl[1:])
                prem_hi = torch.maximum(prem_hi_raw, prem_cl[1:])
            else:
                u_lo1 = torch.rand(K, P, device=dev).clamp(1e-12, 1.0)
                u_hi1 = torch.rand(K, P, device=dev).clamp(1e-12, 1.0)
                bb_lo_c, bb_hi_c = sample_brownian_bridge_extremes(
                    X_prev, X_cont_end, v_bb, u_lo1, u_hi1
                )

                if c.use_jump_split_bridge:
                    has_j = J_arr.abs() > 1e-12
                    th = torch.empty(K, P, device=dev).uniform_(0.02, 0.98)
                    x_th = (
                        X_prev
                        + th * (X_cont_end - X_prev)
                        + torch.sqrt((th * (1.0 - th) * v_bb).clamp_min(1e-18))
                        * torch.randn(K, P, device=dev)
                    )
                    u_lo2 = torch.rand(K, P, device=dev).clamp(1e-12, 1.0)
                    u_hi2 = torch.rand(K, P, device=dev).clamp(1e-12, 1.0)
                    lo_pre, hi_pre = sample_brownian_bridge_extremes(
                        X_prev, x_th, th * v_bb, u_lo1, u_hi1
                    )
                    lo_post, hi_post = sample_brownian_bridge_extremes(
                        x_th + J_arr, X_curr, (1.0 - th) * v_bb, u_lo2, u_hi2
                    )
                    X_lo = torch.where(has_j, torch.minimum(lo_pre, lo_post), bb_lo_c)
                    X_hi = torch.where(has_j, torch.maximum(hi_pre, hi_post), bb_hi_c)
                else:
                    X_lo = torch.minimum(bb_lo_c, bb_lo_c + J_arr.clamp_max(0.0))
                    X_hi = torch.maximum(bb_hi_c, bb_hi_c + J_arr.clamp_min(0.0))

                X_lo = torch.minimum(X_lo, torch.minimum(X_prev, X_curr))
                X_hi = torch.maximum(X_hi, torch.maximum(X_prev, X_curr))

                if c.bridge_mode == "joint_o1":
                    X_adv, X_fav = self._apply_adverse_bgk_shift(
                        X_lo, X_hi, X_prev, X_curr, v_bb, is_call, c.executor_poll_seconds
                    )
                    ln_iv_mid = (
                        0.5 * (ln_iv_cum[:-1] + ln_iv_cum[1:])
                        - 0.5 * (c.iv_noise_per_bar ** 2) * (kvec[:-1] + 0.5)
                    )
                    iv_slope = (c.iv_noise_per_bar * c.spot_vol_corr) / sk_arr.clamp_min(1e-6)
                    chord = 0.5 * (X_prev + X_curr)
                    max_dx = 4.0 * sk_arr
                    dx_adv = (X_adv - chord).clamp(-max_dx, max_dx)
                    dx_fav = (X_fav - chord).clamp(-max_dx, max_dx)
                    ivfac_ext = torch.stack(
                        [torch.exp(ln_iv_mid + iv_slope * dx_adv), torch.exp(ln_iv_mid + iv_slope * dx_fav)],
                        dim=0,
                    )
                else:
                    X_adv = torch.where(is_call, X_lo, X_hi)
                    X_fav = torch.where(is_call, X_hi, X_lo)
                    ivfac_ext = (0.5 * (ivfac[:-1] + ivfac[1:])).unsqueeze(0)

                S_fav = torch.exp(X_fav)
                X_ext = torch.stack([X_adv, X_fav], dim=0)                        # [2, K, P]
                tau_mid = tau_mid_grid.unsqueeze(0)                               # [1, K, 1]
                prem_ext = self._price_b76(
                    X_ext, tau_mid, strike, phi, iv0, X0, m0, ivfac_ext, need_greeks=False
                )["prem"]
                prem_lo, prem_hi = prem_ext.unbind(0)
                prem_lo = torch.minimum(prem_lo, prem_cl[1:])
                prem_hi = torch.maximum(prem_hi, prem_cl[1:])
        else:
            prem_lo = prem_cl[1:]
            prem_hi = prem_cl[1:]
            S_fav = S_cl[1:]

        # ============ 6. Dynamic Bid-Ask Spread & Depth Impact ================
        vol_excess = (sk_arr / base_bar_sig.clamp_min(1e-8) - 1.0).clamp_min(0.0)
        dyn_mult = (
            1.0
            + c.vol_slippage_beta * vol_excess
            + c.hawkes_slippage_beta * H_arr
            + c.wall_prox_slippage_beta * wprox_arr
            + c.wall_brk_slippage_beta * wbrk_arr
        )
        depth_impact = c.depth_impact_per_sqrt_lot * torch.sqrt(
            (lots_f - 1.0).clamp_min(0.0)
        )
        tick_half_k = (0.5 * c.tick_size) / prem_cl[1:].clamp_min(c.min_premium)
        slip_k = torch.maximum(
            c.base_slippage_pct * dyn_mult + depth_impact, tick_half_k
        ).clamp(0.0, c.max_slippage_pct)

        e_mid = prem_cl[0, 0]
        tick_half_entry = (0.5 * c.tick_size) / e_mid.clamp_min(c.min_premium)
        entry_slip = torch.maximum(
            c.base_slippage_pct + depth_impact, tick_half_entry
        ).clamp(0.0, c.max_slippage_pct)

        # ============ 7. Discrete Integer-Lot Lifecycle + Statutory Fees ======
        lc = self._lifecycle(
            prem_cl=prem_cl,
            prem_lo=prem_lo,
            prem_hi=prem_hi,
            S_fav=S_fav,
            slip_k=slip_k,
            entry_slip=entry_slip,
            phi=phi,
            tgt=tgt,
            slp=slp,
            qty=qty,
            qpart=qpart,
            wexit=wexit,
        )
        net, gross, cost = lc["net"], lc["gross"], lc["cost"]
        reason, exit_idx, bk, k2 = lc["reason"], lc["exit_idx"], lc["booked"], lc["k2"]

        # ============ 8. On-Device Statistical Aggregation ====================
        win = net > 0.0
        gp = net.clamp_min(0.0).sum()
        gl = (-net).clamp_min(0.0).sum()
        n_win = win.to(f32).sum()
        n_loss = (net < 0.0).to(f32).sum()
        avg_win = gp / n_win.clamp_min(1.0)
        avg_loss = gl / n_loss.clamp_min(1.0)
        onehot = (
            reason.unsqueeze(0) == torch.arange(7, device=dev).unsqueeze(1)
        ).to(f32).mean(dim=1)
        srt = torch.sort(net).values
        n_tail = max(1, int(P * 0.05))

        # Live-quantity-adjusted 2nd-order Greek P&L attribution
        bar_grid = torch.arange(K, device=dev).unsqueeze(1)                   # [K, 1]
        held_full = (bar_grid <= exit_idx.unsqueeze(0)).to(f32)
        after_part = ((bk > 0.5).unsqueeze(0) & (bar_grid > k2.unsqueeze(0))).to(f32)
        qty_live = held_full * (qty - qpart * after_part)                     # [K, P]

        dS = S_cl[1:] - S_cl[:K]
        dsig = sig_cl[1:] - sig_cl[:K]
        theta_pnl = (g_cl_out["theta5"][:K] * qty_live).sum(dim=0)
        vega_pnl = (g_cl_out["vega"][:K] * dsig * qty_live).sum(dim=0)
        vanna_pnl = (g_cl_out["vanna"][:K] * dS * dsig * qty_live).sum(dim=0)
        volga_pnl = (0.5 * g_cl_out["volga"][:K] * dsig * dsig * qty_live).sum(dim=0)

        # On-device 5-minute return raw kurtosis (Fisher=False)
        ret5 = X[1:] - X[:-1]
        rc = ret5 - ret5.mean()
        rvar = rc.square().mean().clamp_min(1e-18)
        kurt5 = rc.square().square().mean() / (rvar * rvar)

        named = [(f"p_{n}", onehot[i]) for i, n in enumerate(REASON_NAMES)] + [
            ("p_intrabar_wick_stop", lc["is_wick_stop"].mean()),
            ("p_wick_hard_stop", lc["is_wick_hard_stop"].mean()),
            ("p_lpp_chase_stop", lc["is_lpp_chase"].mean()),
            ("expected_value_inr", net.mean()),
            ("ev_gross_inr", gross.mean()),
            ("avg_total_cost_inr", cost.mean()),
            ("pnl_std_inr", net.std()),
            ("profit_factor", gp / gl.clamp_min(1e-9)),
            ("win_loss_ratio", avg_win / avg_loss.clamp_min(1e-9)),
            ("win_rate", win.to(f32).mean()),
            ("avg_win_inr", avg_win),
            ("avg_loss_inr", avg_loss),
            ("cvar5_inr", srt[:n_tail].mean()),
            ("worst_inr", srt[0]),
            ("best_inr", srt[-1]),
            ("avg_hold_minutes", (exit_idx.to(f32) + 1.0).mean() * BAR_MINUTES),
            ("p_partial_booked", bk.mean()),
            ("avg_exit_slip_bps", lc["slip_x"].mean() * 1e4),
            ("entry_slip_bps", entry_slip * 1e4),
            ("entry_premium", e_mid),
            ("entry_capital_required_inr", qty * lc["e_fill"]),
            ("entry_delta", g_cl_out["delta"][0, 0]),
            ("entry_shadow_delta", g_cl_out["shadow_delta"][0, 0]),
            ("entry_gamma", g_cl_out["gamma"][0, 0]),
            ("entry_vega_per_vol_pt", g_cl_out["vega"][0, 0] * 0.01),
            ("entry_theta_per_5min", g_cl_out["theta5"][0, 0]),
            ("entry_vanna", g_cl_out["vanna"][0, 0]),
            ("entry_volga", g_cl_out["volga"][0, 0]),
            ("mean_theta_pnl_inr", theta_pnl.mean()),
            ("mean_vega_pnl_inr", vega_pnl.mean()),
            ("mean_vanna_pnl_inr", vanna_pnl.mean()),
            ("mean_volga_pnl_inr", volga_pnl.mean()),
            ("return_5m_kurtosis", kurt5),
            ("avg_jumps_per_session", N_arr.sum(dim=0).mean()),
            ("cost_brokerage_inr", lc["brk"].mean()),
            ("cost_stt_inr", lc["stt"].mean()),
            ("cost_nse_txn_inr", lc["txn"].mean()),
            ("cost_sebi_inr", lc["sebi"].mean()),
            ("cost_stamp_inr", lc["stamp"].mean()),
            ("cost_gst_inr", lc["gst"].mean()),
        ]
        self._stat_names = [n for n, _ in named]
        stats = torch.stack([t.to(f32) for _, t in named])
        return {
            "stats": stats,
            "net": net,
            "reason": reason,
            "exit_idx": exit_idx,
            "spot": S_cl,
            "premium": prem_cl,
            "ivfac": ivfac,
            "n_jumps": N_arr,
        }

    # ------------------------------------------------- lifecycle & tax ledger
    @torch.no_grad()
    def _lifecycle(
        self,
        *,
        prem_cl: torch.Tensor,
        prem_lo: torch.Tensor,
        prem_hi: torch.Tensor,
        S_fav: torch.Tensor,
        slip_k: torch.Tensor,
        entry_slip: torch.Tensor,
        phi: torch.Tensor,
        tgt: torch.Tensor,
        slp: torch.Tensor,
        qty: torch.Tensor,
        qpart: torch.Tensor,
        wexit: torch.Tensor,
    ) -> Dict[str, torch.Tensor]:
        """Discrete integer-lot Gate-5 state machine + float64 April 2026 NSE fee ledger."""
        c, dev, f32, f64 = self.cfg, prem_cl.device, torch.float32, torch.float64
        K, P = prem_cl.shape[0] - 1, prem_cl.shape[1]

        e_mid = prem_cl[0, 0]
        e_fill = e_mid * (1.0 + entry_slip)
        g_cl = prem_cl[1:] / e_fill - 1.0                                     # [K, P]
        g_lo = prem_lo / e_fill - 1.0                                         # [K, P]
        g_hi = prem_hi / e_fill - 1.0                                         # [K, P]
        r1_cfg, r2_cfg = float(c.ratchet_be_trigger), float(c.ratchet_partial_trigger)
        r1 = torch.where(tgt > r1_cfg, r1_cfg, 1e9)
        r2 = torch.where(tgt > r2_cfg, r2_cfg, 1e9)

        # Running intrabar high-water mark strictly BEFORE bar k (prevents lookahead)
        cm_hi = torch.cummax(g_hi, dim=0).values
        mprev = torch.cat(
            [torch.full((1, P), -1e9, device=dev, dtype=f32), cm_hi[:-1]], dim=0
        )
        # Active SL for bar k: both 1-lot and multi-lot trail directly to +15% once mprev >= +25%
        stop_lvl = torch.where(
            mprev >= r2,
            c.trail_sl_after_partial,
            torch.where(mprev >= r1, 0.0, -slp),
        )

        kk = torch.arange(1, K + 1, device=dev).unsqueeze(1)                  # bar 1..K
        hit_stop = g_lo <= stop_lvl
        hit_tgt = g_hi >= tgt
        hit_wall = (phi * (S_fav - wexit)) >= 0.0
        band = (g_cl >= c.stagnation_lo) & (g_cl <= c.stagnation_hi)
        if c.time_stop_rolling:
            hit_time = (kk >= c.stagnation_bars) & band & (mprev < r2)
        else:
            hit_time = (kk == c.stagnation_bars) & band
        is_eod = kk == K
        ev = hit_stop | hit_tgt | hit_wall | hit_time | is_eod

        cs = ev.to(torch.int32).cumsum(dim=0)
        first = ev & (cs == 1)                                                # one-hot exit bar
        exit_idx = (cs == 0).sum(dim=0)                                       # 0-based exit index
        fm = first.to(f32)

        pm_cl_x = (prem_cl[1:] * fm).sum(dim=0)
        pm_lo_x = (prem_lo * fm).sum(dim=0)
        g_cl_x = (g_cl * fm).sum(dim=0)
        sl_x = (stop_lvl * fm).sum(dim=0)
        slip_x = (slip_k * fm).sum(dim=0)
        mprev_x = torch.where(first, mprev, 0.0).sum(dim=0)

        f_stop = (first & hit_stop).any(dim=0)
        f_tgt = (first & hit_tgt).any(dim=0)
        f_wall = (first & hit_wall).any(dim=0)
        f_time = (first & hit_time).any(dim=0)

        # Conservative priority on same-bar collision: STOP > TARGET > WALL > TIME > EOD
        stage = torch.where(mprev_x >= r2, 2, torch.where(mprev_x >= r1, 1, 0))
        reason = torch.full((P,), EOD_EXIT, dtype=torch.int64, device=dev)
        reason = torch.where(f_time, TIME_STOP, reason)
        reason = torch.where(f_wall, WALL_EXIT, reason)
        reason = torch.where(f_tgt, TARGET, reason)
        reason = torch.where(f_stop, stage, reason)

        # Intrabar wick-stop diagnostics: stop fired intrabar while bar closed above SL
        is_wick_stop = (f_stop & (g_cl_x > sl_x)).to(f32)
        is_wick_hard_stop = (f_stop & (stage == 0) & (g_cl_x > sl_x)).to(f32)

        # Exit prices with dynamic spread & NSE SL-L / LPP gap-chase drag.
        # A POLLED executor (guardian.py, default --poll 4.0) detects the trigger and sends a
        # market order within one poll interval, so it cannot fill at the whole bar's low. A
        # diffusive barrier excursion overshoots by ~sigma*sqrt(tau), while the distance from
        # the trigger to the bar extreme is ~sigma*sqrt(T): the realised gap therefore scales
        # with sqrt(poll/bar). Default poll = bar length reproduces the legacy bar-extreme fill
        # exactly (exposure 1.0), so this is inert unless a real poll interval is configured.
        stop_px = e_fill * (1.0 + sl_x)
        gap_below_bar = (pm_lo_x - stop_px).clamp_max(0.0)
        poll_exposure = math.sqrt(min(1.0, max(0.0, float(c.executor_poll_seconds) / (BAR_MINUTES * 60.0))))
        gap_below = gap_below_bar * poll_exposure
        gap_pct = (-gap_below) / stop_px.clamp_min(c.min_premium)
        is_lpp_chase = f_stop & (gap_pct > c.lpp_gap_threshold)
        chase_pen = torch.where(is_lpp_chase, c.lpp_chase_penalty_pct, 0.0)
        eff_stop_slip = (slip_x + chase_pen).clamp_max(0.25)

        stop_fill = (stop_px + c.stop_gap_fill_weight * gap_below) * (1.0 - eff_stop_slip)
        mkt_fill = pm_cl_x * (1.0 - slip_x)
        tgt_fill = e_fill * (1.0 + tgt)                                       # resting limit
        exit_px = torch.where(
            f_stop, stop_fill, torch.where(f_tgt, tgt_fill, mkt_fill)
        ).clamp_min(c.min_premium)

        # Integer-lot partial booking at +25% (strictly skipped if lots == 1 -> qpart == 0 or tgt <= r2)
        c2m = g_hi >= r2
        k2 = (c2m.to(torch.int32).cumsum(dim=0) == 0).sum(dim=0)              # first bar g_hi>=r2
        booked = (qpart > 0.0) & (tgt > r2_cfg) & ((k2 < exit_idx) | ((k2 == exit_idx) & (~f_stop)))
        bk = booked.to(f32)
        q1 = qpart * bk
        q2 = qty - q1
        p_part = e_fill * (1.0 + r2)

        # Statutory NSE April 2026 fee ledger in float64 (eliminates fp32 micro-rate truncation)
        buy_val64 = qty.to(f64) * e_fill.to(f64)
        sell_val64 = q1.to(f64) * p_part.to(f64) + q2.to(f64) * exit_px.to(f64)
        gross64 = sell_val64 - buy_val64

        brk64 = c.brokerage_per_order * (2.0 + bk.to(f64))
        turnover64 = buy_val64 + sell_val64
        txn64 = c.nse_txn_pct * turnover64
        sebi64 = c.sebi_pct * turnover64
        stt64 = c.stt_sell_pct * sell_val64
        stamp64 = c.stamp_buy_pct * buy_val64
        gst64 = c.gst_pct * (brk64 + txn64 + sebi64)
        cost64 = brk64 + txn64 + sebi64 + stt64 + stamp64 + gst64
        net64 = gross64 - cost64

        return {
            "net": net64.to(f32),
            "gross": gross64.to(f32),
            "cost": cost64.to(f32),
            "cost64": cost64,
            "reason": reason,
            "exit_idx": exit_idx,
            "booked": bk,
            "k2": k2,
            "is_wick_stop": is_wick_stop,
            "is_wick_hard_stop": is_wick_hard_stop,
            "is_lpp_chase": is_lpp_chase.to(f32),
            "slip_x": slip_x,
            "brk": brk64.to(f32),
            "txn": txn64.to(f32),
            "sebi": sebi64.to(f32),
            "stt": stt64.to(f32),
            "stamp": stamp64.to(f32),
            "gst": gst64.to(f32),
            "exit_px": exit_px,
            "e_fill": e_fill,
        }

    # ------------------------------------------------------- CUDA Graph cache
    def _get_runner(
        self, entry_bar: int, K: int, host_prm: torch.Tensor, use_sub5: bool = False
    ) -> dict:
        key = (entry_bar, K, bool(use_sub5))
        ent = self._graphs.get(key)
        if ent is not None:
            return ent

        prm = torch.empty(_N_PARAMS, dtype=torch.float32, device=self.device)
        prm.copy_(host_prm)
        ent = {"prm": prm, "graph": None, "out": None}

        if self._use_graph:
            saved_cpu_rng = torch.get_rng_state()
            saved_cuda_rng = torch.cuda.get_rng_state(self.device)
            try:
                side = torch.cuda.Stream()
                side.wait_stream(torch.cuda.current_stream())
                with torch.cuda.stream(side):
                    for _ in range(3):                                        # warm-up allocator
                        self._core(prm, entry_bar, K, use_sub5=use_sub5)
                torch.cuda.current_stream().wait_stream(side)
                torch.cuda.synchronize()
                # Warm-up and capture draw from the global RNG. Restore it so a seeded
                # call is reproducible whether the graph is new or already cached.
                torch.set_rng_state(saved_cpu_rng)
                torch.cuda.set_rng_state(saved_cuda_rng, self.device)

                graph = torch.cuda.CUDAGraph()
                with torch.cuda.graph(graph):
                    out = self._core(prm, entry_bar, K, use_sub5=use_sub5)
                ent["graph"], ent["out"] = graph, out
            except Exception as exc:                                          # pragma: no cover
                warnings.warn(
                    f"CUDA-graph capture failed ({exc!r}); falling back to eager mode "
                    "(expect ~3-5x higher latency)."
                )
                self._use_graph = False
                try:
                    torch.cuda.synchronize()
                except Exception:
                    pass
            finally:
                torch.set_rng_state(saved_cpu_rng)
                torch.cuda.set_rng_state(saved_cuda_rng, self.device)

        if len(self._graphs) >= self._max_graphs:
            if self.is_cuda:
                torch.cuda.synchronize()                                      # prevent live-pool free
            self._graphs.pop(next(iter(self._graphs)))
        self._graphs[key] = ent
        return ent

    # ------------------------------------------------------------ public API
    def simulate(
        self,
        *,
        spot: float,
        strike: float,
        option_type: str,
        days_to_expiry: float,
        iv: Optional[float] = None,
        entry_premium: Optional[float] = None,
        vwap: Optional[float] = None,
        daily_vol: Optional[float] = None,
        call_wall: Optional[float] = None,
        put_wall: Optional[float] = None,
        call_oi_density: float = 0.0,
        put_oi_density: float = 0.0,
        lot_size: int = 65,
        lots: int = 1,
        target_pct: float = 0.40,
        stop_loss_pct: float = 0.20,
        entry_bar: int = 0,
        alpha_drift: float = 0.0,
        seed: Optional[int] = None,
        return_paths: bool = False,
    ) -> Dict[str, object]:
        """
        Execute one Monte Carlo batch of `n_paths` intraday NSE option trades.

        Notes:
          * NIFTY lot_size = 65, BANKNIFTY = 30, FINNIFTY = 60, MIDCPNIFTY = 120
            (per NSE circular NSE/FAOP/70616 effective Jan 2026 series).
          * For 0-DTE trades at 09:15 IST, pass days_to_expiry = 375/1440 = 0.2604
            (calendar days remaining until 15:30 expiry) and supply ATR-based daily_vol.
          * SEBI upfront margin requires 100% of buy premium upfront; realized intraday
            profits remain locked until T+1 settlement and are not recycled into margin.
        """
        c = self.cfg
        opt = option_type.upper()
        if opt not in ("CE", "PE"):
            raise ValueError("option_type must be 'CE' or 'PE'")
        phi = 1 if opt == "CE" else -1
        K = c.eod_bar - entry_bar
        if not (0 <= entry_bar < c.eod_bar) or K < 1:
            raise ValueError(f"entry_bar must be in [0, {c.eod_bar - 1}]")
        if spot <= 0 or strike <= 0 or days_to_expiry <= 0:
            raise ValueError("spot, strike, and days_to_expiry must be positive")
        if not isinstance(lots, int) or isinstance(lots, bool) or lots < 1:
            raise ValueError("lots must be a positive integer (fractional lots are not tradable)")
        if not isinstance(lot_size, int) or isinstance(lot_size, bool) or lot_size < 1:
            raise ValueError("lot_size must be a positive integer")
        if target_pct <= 0.01:
            raise ValueError("target_pct must exceed 1%")
        if not (0.0 < stop_loss_pct < 1.0):
            raise ValueError("stop_loss_pct must be in (0, 1)")

        tau0 = days_to_expiry / 365.0
        tau0_inv = (
            settle_tau_years_scalar(tau0)
            if (c.use_expiry_settle_tau and days_to_expiry <= 0.35)
            else tau0
        )
        F0 = spot * math.exp((c.risk_free - c.dividend_yield) * tau0_inv)
        if entry_premium is not None:
            iv_used = implied_vol_black76(
                entry_premium, F0, strike, tau0_inv, phi, c.risk_free
            )
            if not (c.iv_min <= iv_used <= c.iv_max):
                warnings.warn(
                    f"Backed-out IV {iv_used:.3f} outside [{c.iv_min}, {c.iv_max}]; "
                    "clamped in pricing grid."
                )
        elif iv is not None:
            iv_used = iv / 100.0 if iv > 2.5 else iv
            if iv > 2.5:
                warnings.warn("iv > 2.5 interpreted as percentage")
        else:
            raise ValueError("provide either iv or entry_premium")

        if daily_vol is None:
            if entry_premium is not None and days_to_expiry < 0.5:
                # 0-DTE calendar days_to_expiry puts tau0 on a 24h clock, inflating iv_used ~2.37x.
                # Recover remaining-session stdev = iv_used * sqrt(tau0_inv) and scale to 1 trading day.
                rem_frac = max(1.0 / max(1.0, float(c.eod_bar)), float(K) / max(1.0, float(c.eod_bar)))
                daily_vol = max(0.0025, min(0.08, c.rv_iv_ratio * (iv_used * math.sqrt(tau0_inv)) / math.sqrt(rem_frac)))
            else:
                daily_vol = c.rv_iv_ratio * iv_used / math.sqrt(TRADING_DAYS)
        vwap = spot if vwap is None else vwap

        cw = call_wall if (call_wall is not None and call_wall > spot) else spot
        pw = put_wall if (put_wall is not None and put_wall < spot) else spot
        coi = float(call_oi_density) if (call_wall is not None and call_wall > spot) else 0.0
        poi = float(put_oi_density) if (put_wall is not None and put_wall < spot) else 0.0
        wexit = (
            (call_wall if (call_wall is not None and call_wall > spot) else 1e12)
            if opt == "CE"
            else (put_wall if (put_wall is not None and put_wall < spot) else -1e12)
        )

        # Discrete integer-lot sizing: 1 lot -> skip partial (0); >=2 lots -> floor(N/2)
        partial_lots = 0 if lots < 2 else (lots // 2)
        qty = float(lots * lot_size)
        qpart = float(partial_lots * lot_size)

        host = self._host_prm
        host.numpy()[:] = np.array(
            [
                spot,
                strike,
                phi,
                tau0,
                iv_used,
                daily_vol,
                vwap,
                cw,
                pw,
                coi,
                poi,
                target_pct,
                stop_loss_pct,
                qty,
                qpart,
                float(lots),
                alpha_drift,
                wexit,
            ],
            dtype=np.float32,
        )

        if seed is not None:
            torch.manual_seed(seed)

        is_otm = (phi * (math.log(strike) - math.log(spot))) > 0.002
        use_sub5 = (c.bridge_mode == "substeps5") or (c.bridge_mode == "joint_o1" and is_otm)

        t_wall0 = time.perf_counter()
        ent = self._get_runner(entry_bar, K, host, use_sub5=use_sub5)
        prm = ent["prm"]

        if self.is_cuda:
            ev0 = torch.cuda.Event(enable_timing=True)
            ev1 = torch.cuda.Event(enable_timing=True)
            ev0.record()
            prm.copy_(host, non_blocking=True)
            if ent["graph"] is not None:
                ent["graph"].replay()
                out = ent["out"]
            else:
                out = self._core(prm, entry_bar, K, use_sub5=use_sub5)
            ev1.record()
            ev1.synchronize()                                                 # single host sync
            gpu_ms = ev0.elapsed_time(ev1)
        else:
            t0 = time.perf_counter()
            prm.copy_(host)
            out = self._core(prm, entry_bar, K, use_sub5=use_sub5)
            gpu_ms = (time.perf_counter() - t0) * 1e3

        vals = out["stats"].cpu().tolist()
        res: Dict[str, object] = dict(zip(self._stat_names, vals))
        wall_ms = (time.perf_counter() - t_wall0) * 1e3

        p = {n: float(res[f"p_{n}"]) for n in REASON_NAMES}
        headline = {
            "p_win_target": p["target"] + p["wall_exit"],
            "p_breakeven_scratch": p["be_ratchet"] + p["time_stop"],
            "p_loss_hard_stop": p["hard_stop"],
            "p_intrabar_wick_stop": float(res["p_intrabar_wick_stop"]),
            "expected_value_inr": float(res["expected_value_inr"]),
            "cvar5_inr": float(res["cvar5_inr"]),
            "profit_factor": (
                float("inf")
                if float(res["avg_loss_inr"]) < 1e-9
                else float(res["profit_factor"])
            ),
            "win_loss_ratio": float(res["win_loss_ratio"]),
            "gpu_execution_ms": float(gpu_ms),
        }
        res = {**headline, **res}
        res["p_trail_stop_win"] = p["trail_stop"]
        res["p_eod_flat"] = p["eod_exit"]
        res["p_net_profit"] = float(res["win_rate"])
        res["lots"] = lots
        res["partial_lots"] = partial_lots
        res["runner_lots"] = lots - partial_lots
        res["wall_clock_ms"] = wall_ms
        res["iv_used"] = iv_used
        res["daily_vol_used"] = daily_vol
        res["n_paths"] = self.P
        res["graph_mode"] = ent["graph"] is not None
        if return_paths:
            res["paths"] = {
                k: out[k].clone()
                for k in ("spot", "premium", "ivfac", "net", "reason", "exit_idx", "n_jumps")
            }
        return res

    # --------------------------------------------------------------- benchmark
    def benchmark(
        self, n_runs: int = 50, warmup: int = 5, **sim_kwargs
    ) -> Dict[str, float]:
        """Measure pure GPU pipeline latency via CUDA events (warm-up excluded)."""
        for i in range(warmup):
            self.simulate(**sim_kwargs, seed=1000 + i)
        times = []
        for i in range(n_runs):
            times.append(
                float(self.simulate(**sim_kwargs, seed=2000 + i)["gpu_execution_ms"])
            )
        arr = np.asarray(times, dtype=np.float64)
        return {
            "median_ms": float(np.median(arr)),
            "mean_ms": float(arr.mean()),
            "p95_ms": float(np.percentile(arr, 95)),
            "min_ms": float(arr.min()),
            "max_ms": float(arr.max()),
            "runs": float(n_runs),
        }


# --------------------------------------------------------------------------- #
# Institutional Report Formatter
# --------------------------------------------------------------------------- #
def format_report(res: Dict[str, object]) -> str:
    pf = float(res["profit_factor"])
    lines = [
        f"APEX Paths: {res['n_paths']:,}  |  Lots: {res['lots']} "
        f"(partial={res['partial_lots']}, runner={res['runner_lots']})  |  "
        f"IV: {res['iv_used']:.1%}  |  Daily Vol: {res['daily_vol_used']:.2%}  |  "
        f"Graph: {res['graph_mode']}",
        f"Entry Prem: Rs {res['entry_premium']:.2f}  |  Upfront Capital: Rs {res['entry_capital_required_inr']:,.0f}  |  "
        f"Delta {res['entry_delta']:.3f} (Shadow {res['entry_shadow_delta']:.3f})",
        f"Greeks: Gamma {res['entry_gamma']:.5f}  |  Vega/pt {res['entry_vega_per_vol_pt']:.3f}  |  "
        f"Theta/5m {res['entry_theta_per_5min']:.4f}  |  Vanna {res['entry_vanna']:.3f}  |  "
        f"Volga {res['entry_volga']:.1f}",
        "-" * 78,
        f"p_win_target          : {res['p_win_target']:7.2%}   (target + OI-wall exits)",
        f"p_breakeven_scratch   : {res['p_breakeven_scratch']:7.2%}   "
        f"(BE ratchet {res['p_be_ratchet']:.2%} + 45m time-stop {res['p_time_stop']:.2%})",
        f"p_loss_hard_stop      : {res['p_loss_hard_stop']:7.2%}   "
        f"(initial SL; wick hard-stops {res['p_wick_hard_stop']:.2%})",
        f"p_intrabar_wick_stop  : {res['p_intrabar_wick_stop']:7.2%}   "
        f"(all stops hit intrabar while bar closed above SL)",
        f"  trail-stop wins     : {res['p_trail_stop_win']:7.2%}   "
        f"EOD flat: {res['p_eod_flat']:.2%}   LPP/SL-L chase: {res['p_lpp_chase_stop']:.2%}",
        f"P(net P&L > 0)        : {res['p_net_profit']:7.2%}   "
        f"partial booked: {res['p_partial_booked']:.2%}   "
        f"avg slip: {res['avg_exit_slip_bps']:.1f} bps",
        "-" * 78,
        f"expected_value_inr    : Rs {res['expected_value_inr']:,.2f}  "
        f"(gross Rs {res['ev_gross_inr']:,.2f}, costs Rs {res['avg_total_cost_inr']:,.2f})",
        f"cvar5_inr             : Rs {res['cvar5_inr']:,.2f}  "
        f"(worst Rs {res['worst_inr']:,.0f}, best Rs {res['best_inr']:,.0f})",
        f"profit_factor         : {pf:.3f}" if math.isfinite(pf) else "profit_factor         : inf",
        f"win_loss_ratio        : {res['win_loss_ratio']:.3f}  "
        f"(avg win Rs {res['avg_win_inr']:,.0f} / avg loss Rs {res['avg_loss_inr']:,.0f})",
        f"Attribution (avg Rs)  : Theta {res['mean_theta_pnl_inr']:+,.0f} | "
        f"Vega {res['mean_vega_pnl_inr']:+,.0f} | Vanna {res['mean_vanna_pnl_inr']:+,.0f} | "
        f"Volga {res['mean_volga_pnl_inr']:+,.0f}",
        f"Tail / Hawkes Diag    : 5m raw kurtosis {res['return_5m_kurtosis']:.1f} | "
        f"avg jumps/session {res['avg_jumps_per_session']:.2f} | "
        f"avg hold {res['avg_hold_minutes']:.0f} min",
        f"Apr-2026 Cost Split   : brk Rs {res['cost_brokerage_inr']:.2f} | "
        f"STT Rs {res['cost_stt_inr']:.2f} | NSE txn Rs {res['cost_nse_txn_inr']:.2f} | "
        f"SEBI Rs {res['cost_sebi_inr']:.3f} | stamp Rs {res['cost_stamp_inr']:.2f} | "
        f"GST Rs {res['cost_gst_inr']:.2f}",
        f"gpu_execution_ms      : {res['gpu_execution_ms']:.2f} ms  "
        f"(wall incl. sync: {res['wall_clock_ms']:.2f} ms)",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Institutional Self-Test Suite (--selftest)
# --------------------------------------------------------------------------- #
def selftest(device: Optional[str] = None, n_paths: int = 20_000) -> None:
    def ok(cond: bool, msg: str) -> None:
        print(("PASS  " if cond else "FAIL  ") + msg)
        if not cond:
            raise AssertionError(msg)

    dev = torch.device(device or ("cuda" if torch.cuda.is_available() else "cpu"))
    f32 = torch.float32
    print(f"Running APEX self-test suite on {dev} ...")

    # =========================================================================
    # TEST 1: Brownian Bridge Extreme-Value Distribution Correctness
    # =========================================================================
    torch.manual_seed(2026)
    N_bb = 200_000
    s_t, s_tp1 = 25_000.0, 25_025.0
    x_t = torch.full((N_bb,), math.log(s_t), device=dev, dtype=f32)
    x_tp1 = torch.full((N_bb,), math.log(s_tp1), device=dev, dtype=f32)
    sig_step = 0.0020                                                         # 20 bps 5-min std
    var_t = torch.full((N_bb,), sig_step * sig_step, device=dev, dtype=f32)
    x_min, x_max = sample_brownian_bridge_extremes(x_t, x_tp1, var_t)

    max_err_lo = 0.0
    for B_stop in (24_987.5, 24_975.0, 24_950.0):
        b_log = math.log(B_stop)
        p_exact = math.exp(
            -2.0 * (math.log(s_t) - b_log) * (math.log(s_tp1) - b_log) / (sig_step ** 2)
        )
        p_emp = float((x_min <= b_log).to(f32).mean().cpu())
        max_err_lo = max(max_err_lo, abs(p_emp - p_exact))

    max_err_hi = 0.0
    for B_hi in (25_037.5, 25_050.0, 25_075.0):
        b_log = math.log(B_hi)
        p_exact = math.exp(
            -2.0 * (b_log - math.log(s_t)) * (b_log - math.log(s_tp1)) / (sig_step ** 2)
        )
        p_emp = float((x_max >= b_log).to(f32).mean().cpu())
        max_err_hi = max(max_err_hi, abs(p_emp - p_exact))

    ok(
        max_err_lo < 0.006 and max_err_hi < 0.006,
        f"Test 1a [Brownian Bridge exact CDF]: max_err_low={max_err_lo:.5f}, "
        f"max_err_high={max_err_hi:.5f} (< 0.006 across 200k draws)",
    )

    # Verify intrabar wick-stop capture vs bar-close-only baseline (paired CRN)
    base = dict(
        spot=25_000.0,
        strike=25_100.0,
        option_type="CE",
        days_to_expiry=2.0,
        iv=0.14,
        daily_vol=0.0075,
        lot_size=65,
        lots=1,
        target_pct=0.40,
        stop_loss_pct=0.20,
        entry_bar=3,
    )
    mc_bb = EnhancedAPEXOptionMonteCarlo(
        APEXConfig(n_paths=n_paths, use_cuda_graph=False, use_brownian_bridge=True),
        device=str(dev),
    )
    mc_cl = EnhancedAPEXOptionMonteCarlo(
        APEXConfig(n_paths=n_paths, use_cuda_graph=False, use_brownian_bridge=False),
        device=str(dev),
    )
    r_bb = mc_bb.simulate(**base, seed=11)
    r_cl = mc_cl.simulate(**base, seed=11)
    tot_prob = sum(float(r_bb[f"p_{n}"]) for n in REASON_NAMES)
    ok(
        abs(tot_prob - 1.0) < 1e-5
        and float(r_bb["p_intrabar_wick_stop"]) > 0.10
        and float(r_cl["p_intrabar_wick_stop"]) == 0.0
        and float(r_bb["p_win_target"]) < float(r_cl["p_win_target"]),
        f"Test 1b [Intrabar Wick-Stop Capture & Partition]: sum(p)={tot_prob:.6f}, "
        f"BB wick_stop={r_bb['p_intrabar_wick_stop']:.2%} (close-only={r_cl['p_intrabar_wick_stop']:.2%}), "
        f"target win {r_cl['p_win_target']:.2%} -> {r_bb['p_win_target']:.2%}",
    )

    # =========================================================================
    # TEST 2: Fat-Tail Kurtosis (> 15.0) + Hawkes Clustering + Martingale
    # =========================================================================
    res_free = mc_bb.simulate(
        spot=25_000.0,
        strike=25_000.0,
        option_type="CE",
        days_to_expiry=3.0,
        iv=0.14,
        lot_size=65,
        lots=2,
        target_pct=0.40,
        stop_loss_pct=0.20,
        seed=2,
        return_paths=True,
    )
    S_f = res_free["paths"]["spot"]
    N_f = res_free["paths"]["n_jumps"]
    kurt5 = float(res_free["return_5m_kurtosis"])
    ok(
        kurt5 > 15.0,
        f"Test 2a [Fat-Tail Kurtosis]: 5-min raw kurtosis = {kurt5:.2f} (> 15.0)",
    )

    j_ind = (N_f > 0).to(f32).cpu().numpy()
    lag1_corr = float(np.corrcoef(j_ind[:-1].ravel(), j_ind[1:].ravel())[0, 1])
    ok(
        lag1_corr > 0.05,
        f"Test 2b [Hawkes Jump Clustering]: lag-1 arrival corr = {lag1_corr:+.4f} (> 0.05)",
    )

    mean_ret = float((S_f[-1].mean() / S_f[0, 0] - 1.0).cpu())
    se_ret = float((S_f[-1].std() / S_f[0, 0]).cpu()) / math.sqrt(S_f.shape[1])
    ok(
        abs(mean_ret) < 5.0 * se_ret + 5e-4,
        f"Test 2c [Exact Martingale Compensation]: E[S_T/S0]-1 = {mean_ret:+.5f} "
        f"(5*SE = {5.0 * se_ret:.5f})",
    )

    # Exact Spot-Forward Theta finite-difference sanity check
    S_chk, K_chk, tau_chk, iv_chk = 25_000.0, 25_100.0, 2.0 / 365.0, 0.14
    r_g = mc_bb.simulate(
        spot=S_chk, strike=K_chk, option_type="CE", days_to_expiry=2.0, iv=iv_chk, seed=5
    )
    dt_h = 1e-6
    F_up = S_chk * math.exp(mc_bb.cfg.risk_free * (tau_chk + dt_h))
    F_dn = S_chk * math.exp(mc_bb.cfg.risk_free * (tau_chk - dt_h))
    fd_theta5 = (
        -(
            black76_price_py(F_up, K_chk, tau_chk + dt_h, iv_chk, 1, mc_bb.cfg.risk_free)
            - black76_price_py(F_dn, K_chk, tau_chk - dt_h, iv_chk, 1, mc_bb.cfg.risk_free)
        )
        / (2.0 * dt_h)
        * (BAR_MINUTES / CAL_YEAR_MINUTES)
    )
    ok(
        abs(float(r_g["entry_theta_per_5min"]) - fd_theta5) < 5e-4,
        f"Test 2d [Spot-Forward Theta Fix]: analytic={r_g['entry_theta_per_5min']:.5f} "
        f"vs FD={fd_theta5:.5f}",
    )

    # =========================================================================
    # TEST 3: Call & Put Wall Soft Barrier Damping
    # =========================================================================
    nw_S = mc_bb.simulate(
        spot=25_000.0, strike=25_000.0, option_type="CE", days_to_expiry=3.0, iv=0.14,
        seed=3, return_paths=True,
    )["paths"]["spot"]
    cw_S = mc_bb.simulate(
        spot=25_000.0, strike=25_000.0, option_type="CE", days_to_expiry=3.0, iv=0.14,
        call_wall=25_080.0, call_oi_density=1.0, seed=3, return_paths=True,
    )["paths"]["spot"]
    pw_S = mc_bb.simulate(
        spot=25_000.0, strike=25_000.0, option_type="PE", days_to_expiry=3.0, iv=0.14,
        put_wall=24_920.0, put_oi_density=1.0, seed=3, return_paths=True,
    )["paths"]["spot"]

    p_cw_nw = float((nw_S.max(dim=0).values >= 25_080.0).to(f32).mean().cpu())
    p_cw = float((cw_S.max(dim=0).values >= 25_080.0).to(f32).mean().cpu())
    p_pw_nw = float((nw_S.min(dim=0).values <= 24_920.0).to(f32).mean().cpu())
    p_pw = float((pw_S.min(dim=0).values <= 24_920.0).to(f32).mean().cpu())
    ok(
        p_cw < p_cw_nw - 0.05 and p_pw < p_pw_nw - 0.05,
        f"Test 3 [Call/Put Wall Soft Damping]: CallWall touch {p_cw_nw:.2%} -> {p_cw:.2%}, "
        f"PutWall touch {p_pw_nw:.2%} -> {p_pw:.2%}",
    )

    # =========================================================================
    # TEST 4 & TEST 5: Exact Apr-2026 Statutory Fees (4 dec) + Integer-Lot Branches
    # =========================================================================
    cfg_unit = APEXConfig(
        n_paths=4,
        use_cuda_graph=False,
        antithetic=False,
        base_slippage_pct=0.0,
        depth_impact_per_sqrt_lot=0.0,
        tick_size=0.0,
        lpp_chase_penalty_pct=0.0,
    )
    lm = EnhancedAPEXOptionMonteCarlo(cfg_unit, device=str(dev))
    T = lambda x: torch.tensor(x, dtype=f32, device=dev)
    Kb = 12

    # Build 4 deterministic paths (entry = 100.0):
    #   Col 0: trail_after_25  (touches +26% at bar 2, drops to +14% at bar 3 -> TRAIL_STOP at 114.5)
    #   Col 1: target_after_25 (touches +26% at bar 2, hits +40% target at bar 3)
    #   Col 2: wick_hard_stop  (bar 1 closes at 92 [-8%], intrabar low hits 78 [-22%] -> WICK HARD_STOP)
    #   Col 3: flat_time_stop  (flat at 100 for 12 bars -> TIME_STOP at bar 9)
    cl_cols = [
        [100.0] + [110.0, 126.0, 114.0] + [114.0] * (Kb - 3),
        [100.0] + [110.0, 126.0, 141.0] + [141.0] * (Kb - 3),
        [100.0] + [92.0] + [92.0] * (Kb - 1),
        [100.0] + [100.0] * Kb,
    ]
    lo_cols = [
        [105.0, 120.0, 114.0] + [114.0] * (Kb - 3),
        [105.0, 120.0, 126.0] + [126.0] * (Kb - 3),
        [78.0] + [92.0] * (Kb - 1),                                           # intrabar wick <= 80
        [100.0] * Kb,
    ]
    hi_cols = [
        [110.0, 126.0, 125.0] + [114.0] * (Kb - 3),
        [110.0, 126.0, 141.0] + [141.0] * (Kb - 3),
        [102.0] + [95.0] * (Kb - 1),
        [100.0] * Kb,
    ]
    prem_cl = torch.tensor(cl_cols, dtype=f32, device=dev).T.contiguous()     # [Kb+1, 4]
    prem_lo = torch.tensor(lo_cols, dtype=f32, device=dev).T.contiguous()     # [Kb, 4]
    prem_hi = torch.tensor(hi_cols, dtype=f32, device=dev).T.contiguous()     # [Kb, 4]
    S_fav = torch.full((Kb, 4), 25_000.0, dtype=f32, device=dev)
    slip_0 = torch.zeros((Kb, 4), dtype=f32, device=dev)

    # Check lots=1 (skip partial, trail SL directly to +15%, brk=40),
    # lots=2 (book 1, trail 1, brk=60), lots=3 (book floor(3/2)=1, trail 2, brk=60),
    # and lots=10 (high-turnover statutory fee precision check)
    lot_specs = [
        (1, 0, 65.0 * 14.5, 40.0, 65.0 * 100.0, 65.0 * 114.5, False),
        (2, 1, 65.0 * 25.0 + 65.0 * 14.5, 60.0, 130.0 * 100.0, 65.0 * 125.0 + 65.0 * 114.5, True),
        (3, 1, 65.0 * 25.0 + 130.0 * 14.5, 60.0, 195.0 * 100.0, 65.0 * 125.0 + 130.0 * 114.5, True),
        (10, 5, 325.0 * 25.0 + 325.0 * 14.5, 60.0, 650.0 * 100.0, 325.0 * 125.0 + 325.0 * 114.5, True),
    ]
    for lots_i, p_lots, exp_gross, exp_brk, bv, sv, has_p in lot_specs:
        lc = lm._lifecycle(
            prem_cl=prem_cl,
            prem_lo=prem_lo,
            prem_hi=prem_hi,
            S_fav=S_fav,
            slip_k=slip_0,
            entry_slip=T(0.0),
            phi=T(1.0),
            tgt=T(0.40),
            slp=T(0.20),
            qty=T(float(lots_i * 65)),
            qpart=T(float(p_lots * 65)),
            wexit=T(1e12),
        )
        # Col 0: trail after +25% integer-lot branch + statutory precision
        got_reason = int(lc["reason"][0].cpu())
        got_gross = float(lc["gross"][0].cpu())
        got_brk = float(lc["brk"][0].cpu())
        got_bk = float(lc["booked"][0].cpu())
        got_cost64 = float(lc["cost64"][0].cpu())
        ref_fee = compute_exact_nse_statutory_fees(bv, sv, has_p, cfg_unit)["total"]
        fee_err = abs(got_cost64 - ref_fee)

        ok(
            got_reason == TRAIL_STOP
            and abs(got_gross - exp_gross) < 1e-3
            and abs(got_brk - exp_brk) < 1e-6
            and got_bk == (1.0 if has_p else 0.0),
            f"Test 5 [Integer-Lot lots={lots_i:2d} -> book={p_lots}, trail={lots_i - p_lots}]: "
            f"reason={REASON_NAMES[got_reason]}, gross=Rs {got_gross:.2f} == {exp_gross:.2f}, "
            f"brk=Rs {got_brk:.0f}",
        )
        ok(
            fee_err < 1e-4,
            f"Test 4 [Apr-2026 Statutory Fees lots={lots_i:2d}]: sim=Rs {got_cost64:.6f} "
            f"vs exact=Rs {ref_fee:.6f} (err={fee_err:.2e} < 1e-4)",
        )

        # Col 1 (target after +25%), Col 2 (wick hard stop), Col 3 (45m flat time stop)
        if lots_i in (1, 2):
            exp_tgt_gross = (
                65.0 * 40.0 if lots_i == 1 else (65.0 * 25.0 + 65.0 * 40.0)
            )
            ok(
                int(lc["reason"][1].cpu()) == TARGET
                and abs(float(lc["gross"][1].cpu()) - exp_tgt_gross) < 1e-3
                and abs(float(lc["brk"][1].cpu()) - exp_brk) < 1e-6,
                f"Test 5a [Target Branch lots={lots_i}]: reason=target, "
                f"gross=Rs {float(lc['gross'][1].cpu()):.2f}, brk=Rs {float(lc['brk'][1].cpu()):.0f}",
            )
        if lots_i == 1:
            ok(
                int(lc["reason"][2].cpu()) == HARD_STOP
                and float(lc["is_wick_stop"][2].cpu()) == 1.0
                and float(lc["is_wick_hard_stop"][2].cpu()) == 1.0
                and abs(float(lc["gross"][2].cpu()) - (65.0 * (79.0 - 100.0))) < 1e-3,
                f"Test 5b [Intrabar Wick Hard-Stop Branch]: reason=hard_stop, "
                f"wick_flag=1, gross=Rs {float(lc['gross'][2].cpu()):.2f}",
            )
            flat_ref = compute_exact_nse_statutory_fees(6500.0, 6500.0, False, cfg_unit)["total"]
            ok(
                int(lc["reason"][3].cpu()) == TIME_STOP
                and int(lc["exit_idx"][3].cpu()) == 8
                and abs(float(lc["cost64"][3].cpu()) - flat_ref) < 1e-4,
                f"Test 5c [45-min Time-Stop Branch]: bar=9, "
                f"cost=Rs {float(lc['cost64'][3].cpu()):.6f} == {flat_ref:.6f}",
            )

    print("All APEX self-tests PASSED.")


# --------------------------------------------------------------------------- #
# Executable Benchmark & CLI
# --------------------------------------------------------------------------- #
def _demo() -> None:
    import argparse

    ap = argparse.ArgumentParser(
        description="EnhancedAPEXOptionMonteCarlo -- NSE F&O CUDA Option Simulator"
    )
    ap.add_argument("--selftest", action="store_true", help="Run full verification suite")
    ap.add_argument("--paths", type=int, default=10_000, help="Number of Monte Carlo paths")
    ap.add_argument("--runs", type=int, default=50, help="Benchmark replay iterations")
    ap.add_argument("--lots", type=int, default=1, help="Integer lot count (1, 2, 3, ...)")
    ap.add_argument("--no-graph", action="store_true", help="Disable CUDA Graph capture")
    args = ap.parse_args()

    if args.selftest:
        selftest()
        return

    cfg = APEXConfig(n_paths=args.paths, use_cuda_graph=not args.no_graph)
    mc = EnhancedAPEXOptionMonteCarlo(cfg)
    if mc.is_cuda:
        cap = torch.cuda.get_device_capability(0)
        print(
            f"Device: {torch.cuda.get_device_name(0)} (sm_{cap[0]}{cap[1]}) | "
            f"PyTorch {torch.__version__} | CUDA {torch.version.cuda}"
        )
    else:
        print(f"Device: CPU | PyTorch {torch.__version__} (CUDA unavailable)")

    # Illustrative NIFTY 50 option trade (replace with live Sensibull / broker feed)
    trade = dict(
        spot=25_000.0,
        strike=25_100.0,
        option_type="CE",
        days_to_expiry=2.0,
        entry_premium=95.0,                  # live LTP -> Black-76 IV backed out
        vwap=24_985.0,
        daily_vol=0.0075,                    # 0.75%/day ATR-based realized spot vol
        call_wall=25_300.0,
        call_oi_density=0.80,
        put_wall=24_800.0,
        put_oi_density=0.60,
        lot_size=65,                         # NIFTY lot size (NSE/FAOP/70616)
        lots=args.lots,
        target_pct=0.40,
        stop_loss_pct=0.20,
        entry_bar=3,                         # 09:30 IST entry
    )

    _ = mc.simulate(**trade, seed=7)         # warm-up + CUDA Graph capture
    res = mc.simulate(**trade, seed=7)
    print(format_report(res))

    bench = mc.benchmark(n_runs=args.runs, **trade)
    print("\n--- Required Benchmark Summary Keys ---")
    summary = {
        "p_win_target": round(float(res["p_win_target"]), 6),
        "p_breakeven_scratch": round(float(res["p_breakeven_scratch"]), 6),
        "p_loss_hard_stop": round(float(res["p_loss_hard_stop"]), 6),
        "p_intrabar_wick_stop": round(float(res["p_intrabar_wick_stop"]), 6),
        "expected_value_inr": round(float(res["expected_value_inr"]), 2),
        "cvar5_inr": round(float(res["cvar5_inr"]), 2),
        "profit_factor": round(float(res["profit_factor"]), 4),
        "win_loss_ratio": round(float(res["win_loss_ratio"]), 4),
        "gpu_execution_ms": round(float(bench["median_ms"]), 3),
    }
    for k, v in summary.items():
        print(f"  {k:<22s}: {v}")
    print(
        f"\nCUDA-Event Latency (graph_mode={res['graph_mode']}, runs={int(bench['runs'])}): "
        f"median {bench['median_ms']:.2f} ms | p95 {bench['p95_ms']:.2f} ms | "
        f"min {bench['min_ms']:.2f} ms | max {bench['max_ms']:.2f} ms"
    )
    if bench["median_ms"] > 5.0:
        print(
            "TUNING NOTE: median > 5.0 ms. Confirm graph_mode=True, power profile >= 80W TGP "
            "on RTX 5050 Laptop, or set APEXConfig(dynamic_vwap=False) to trim ~15% loop kernels."
        )


if __name__ == "__main__":
    _demo()