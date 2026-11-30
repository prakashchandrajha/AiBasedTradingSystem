#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gpu_enhanced_mc.py  --  EnhancedGPUOptionMonteCarlo
====================================================
GPU-vectorised intraday option-path simulator for NSE F&O (long CE / PE buyer).

Pipeline (everything stays in VRAM; ONE host sync at the very end):

  1. SPOT LAYER        jump-diffusion on log-spot, 5-minute bars
        * Student-t diffusion shocks, per-path vol uncertainty (fat tails)
        * Asymmetric Poisson (Bernoulli/bar) Student-t jumps, Merton-compensated
        * empirical NSE U-shaped intraday variance profile (75 bars)
        * Ornstein-Uhlenbeck pull to a path-dependent live VWAP, switched off
          smoothly in breakout regimes + a latent "trend-day" regime
  2. OI ELASTICITY     Call/Put walls as soft Gaussian barriers: drift penalty
                       proportional to OI density + volatility damping
  3. DERIVATIVES       Black-76 price + Delta/Gamma/Vega/Theta every bar;
                       IV = f(spot displacement, smile, IV noise) -> shadow delta
  4. LIFECYCLE         vectorised state machine (no per-path Python):
                       +15% -> SL to BE, +25% -> book 50% & trail SL to +15%,
                       target / OI-wall -> exit runner, 45-min stagnation stop,
                       hard EOD exit (bar 72 = 15:15 IST)
  5. FRICTION          STT 0.15% (sell side), NSE txn 0.03553% (both sides),
                       SEBI fee, stamp duty, GST 18%, flat brokerage/order,
                       configurable slippage
  6. STATISTICS        reduced on-device into one stats vector -> single .cpu()

Speed design: the sequential part is the 72-step spot recursion (OU + OI barrier
+ VWAP are state-dependent).  Everything else is computed time-major [bars, paths]
in one shot, and the whole pipeline is captured in a CUDA Graph, so the ~2k tiny
kernels replay with near-zero launch overhead.  Falls back to eager mode if graph
capture is unavailable.  Latency is measured with CUDA events -- run
`python gpu_enhanced_mc.py` on your RTX 5050 to get *your* number.

Conventions (read these -- they change the answer):
  * Bar t closes at 09:15 + 5*t minutes.  t=72 -> 15:15 (forced exit), t=75 -> 15:30.
  * Events are evaluated on bar CLOSES (no intrabar highs/lows).  Stops that are
    "touched" intrabar but recover by the close are NOT seen -> p_loss_hard_stop is
    biased LOW, and stop fills use a gap-fill blend (see MCConfig.stop_gap_fill_weight).
  * `daily_vol` (spot realised vol per trading day) is SEPARATE from option IV.
    IV is quoted on a calendar-time basis, which is badly inflated on expiry day;
    do NOT back daily_vol out of IV for 0-1 DTE trades -- use ATR / realised vol.
  * Spot dynamics are real-world (P-measure); the option is repriced with IV
    (Q-measure) every bar.  EV therefore contains the variance-risk-premium edge
    implied by (daily_vol vs IV) -- it is an input, not a free lunch.
  * STT is charged on the SELL leg premium only (0.15% from 1-Apr-2026).

Tuning (if `gpu_execution_ms` is not under your budget on your card):
  1. Check `graph_mode` in the result is True.  Eager mode is ~3-5x slower.
  2. Keep `entry_bar` on a coarse grid: each distinct (entry_bar) captures its own
     graph on first use (~0.1-1 s) and holds ~0.2-0.3 GB of VRAM at 10k paths.
     Raise `max_cached_graphs` if you scan many entry times.
  3. MCConfig(dynamic_vwap=False) removes ~15% of the sequential-loop kernels.
  4. Fewer paths (5k) roughly halves the elementwise part; the 72-step loop is
     launch-/latency-bound, so it does not shrink proportionally.
  5. Last resort: fuse the loop body with torch.compile (needs Triton; on Windows
     use the triton-windows wheel) -- not enabled here to keep the file dependency-free.

Author's note: market-structure parameters (jump intensity, wall gamma, skew beta,
U-curve knots, ...) are sensible priors, NOT calibrated to your data.  Calibrate
them on your own 5-minute history before trusting the rupee EV.
"""
from __future__ import annotations

import math
import time
import warnings
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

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

# exit-reason codes
HARD_STOP, BE_RATCHET, TRAIL_STOP, TARGET, WALL_EXIT, TIME_STOP, EOD_EXIT = range(7)
REASON_NAMES = ("hard_stop", "be_ratchet", "trail_stop", "target",
                "wall_exit", "time_stop", "eod_exit")

# device-parameter vector layout (market inputs that change call-to-call)
(_P_S0, _P_K, _P_PHI, _P_TAU0, _P_IV, _P_DVOL, _P_VWAP, _P_CW, _P_PW, _P_COI,
 _P_POI, _P_TGT, _P_SL, _P_QTY, _P_QPART, _P_ALPHA, _P_WEXIT) = range(17)
_N_PARAMS = 17


# --------------------------------------------------------------------------- #
# Configuration (structural / model parameters; frozen -> graphs stay valid)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class MCConfig:
    n_paths: int = 10_000
    eod_bar: int = 72                      # 15:15 IST hard liquidation
    antithetic: bool = True                # antithetic diffusion shocks
    use_cuda_graph: bool = True            # capture the whole pipeline

    # ---- spot layer -------------------------------------------------------
    diffusion_df: float = 8.0              # Student-t dof of diffusion shocks (>2)
    vol_uncertainty: float = 0.20          # lognormal dispersion of path vol
    rv_iv_ratio: float = 0.85              # default daily_vol = ratio * IV / sqrt(252)
    jump_intensity_per_day: float = 1.5    # expected institutional sweeps / day
    jump_df: float = 3.5                   # Student-t dof of jump magnitude (>2)
    jump_scale_up: float = 0.18            # up-jump scale, in daily-sigma units
    jump_scale_dn: float = 0.25            # down-jump scale (heavier -> crash skew)
    jump_p_up: float = 0.45                # P(jump is up)
    jump_cap_sigma: float = 2.5            # truncate |jump| at this many daily sigma
    ou_half_life_bars: float = 30.0        # OU half-life toward VWAP
    dynamic_vwap: bool = True              # path-dependent VWAP (False = fixed live VWAP, ~15% fewer kernels)
    breakout_z: float = 1.0                # |spot-VWAP| in daily sigma => breakout
    breakout_sharpness: float = 4.0
    p_trend_day: float = 0.20              # latent trend-day regime (OU off)
    trend_drift_sigma: float = 0.06        # trend drift per bar, in step sigma
    trend_follow_prob: float = 0.60        # P(trend continues away from VWAP)

    # ---- OI elasticity layer ------------------------------------------------
    wall_width_pct: float = 0.0025         # Gaussian kernel width (0.25% of spot)
    wall_drift_gamma: float = 0.35         # drift penalty at wall, step-sigma/bar
    wall_vol_damp: float = 0.25            # step-vol reduction at a full-OI wall

    # ---- IV dynamics (shadow delta) -------------------------------------------
    skew_beta: float = -0.50               # d(ATM IV)/d ln S   (spot up -> IV down)
    smile_slope: float = -0.40             # IV slope in ln(K/F)
    smile_curv: float = 4.00               # IV curvature in ln(K/F)
    iv_noise_per_bar: float = 0.0035       # log-IV shock std per 5-min bar
    iv_min: float = 0.04
    iv_max: float = 3.00
    risk_free: float = 0.06
    dividend_yield: float = 0.0

    # ---- trade lifecycle ("Gate 5") ----------------------------------------------
    ratchet_be_trigger: float = 0.15       # +15% -> SL to breakeven
    ratchet_partial_trigger: float = 0.25  # +25% -> book partial, trail SL
    partial_fraction: float = 0.50
    trail_sl_after_partial: float = 0.15   # trail runner SL to +15%
    stagnation_bars: int = 9               # 45 minutes
    stagnation_lo: float = -0.05
    stagnation_hi: float = 0.10
    time_stop_rolling: bool = True         # re-check every bar >= stagnation_bars
    slippage_pct: float = 0.002            # per market order (buy & sell)
    stop_gap_fill_weight: float = 0.5      # 0: fill at stop level, 1: at bar close
    min_premium: float = 0.05              # one tick

    # ---- statutory friction (NSE options, rates in force from 1-Apr-2026) --------
    stt_sell_pct: float = 0.0015           # 0.15% of premium, SELL side only
    nse_txn_pct: float = 0.0003553         # 0.03553% of premium, both sides
    sebi_pct: float = 0.000001             # Rs 10 / crore
    stamp_buy_pct: float = 0.00003         # 0.003%, buy side
    gst_pct: float = 0.18                  # on brokerage + txn + SEBI
    brokerage_per_order: float = 20.0      # flat; 2 orders = Rs 40 round trip,
                                           # +Rs 20 when a partial exit adds an order

    def __post_init__(self):
        if self.diffusion_df <= 2 or self.jump_df <= 2:
            raise ValueError("Student-t dof must be > 2 (finite variance)")
        if not (0 < self.ratchet_be_trigger < self.ratchet_partial_trigger):
            raise ValueError("need 0 < be_trigger < partial_trigger")
        if self.eod_bar > BARS_PER_DAY or self.eod_bar < 2:
            raise ValueError("eod_bar must be within 2..75")
        if self.wall_vol_damp > 0.45:
            raise ValueError("wall_vol_damp must be <= 0.45")


# --------------------------------------------------------------------------- #
# Empirical intraday variance profile
# --------------------------------------------------------------------------- #
# Knots: minutes since 09:15  ->  relative 5-min volatility multiplier.
# 09:15-10:00 open auction/institutional flow, 11:30-13:30 midday chop,
# 14:00-15:15 afternoon gamma / expiry-hedging ramp.
_PROFILE_MIN = (0, 15, 45, 75, 135, 195, 255, 285, 315, 345, 360, 375)
_PROFILE_VOL = (2.3, 1.6, 1.2, 1.0, 0.8, 0.72, 0.8, 0.95, 1.1, 1.3, 1.45, 1.7)


def default_intraday_variance_profile() -> np.ndarray:
    """Share of daily variance in each of the 75 five-minute bars (sums to 1)."""
    t_mid = (np.arange(BARS_PER_DAY) + 0.5) * BAR_MINUTES
    vol = np.exp(np.interp(t_mid, _PROFILE_MIN, np.log(_PROFILE_VOL)))
    w = vol ** 2
    return w / w.sum()


def calibrate_intraday_variance_profile(returns_5m: np.ndarray) -> np.ndarray:
    """Calibrate the U-curve from history: `returns_5m` is [days, 75] log returns."""
    r = np.asarray(returns_5m, dtype=np.float64)
    if r.ndim != 2 or r.shape[1] != BARS_PER_DAY:
        raise ValueError("returns_5m must have shape [n_days, 75]")
    w = (r ** 2).mean(axis=0)
    w = np.convolve(np.pad(w, (1, 1), mode="edge"), [0.25, 0.5, 0.25], mode="valid")
    return w / w.sum()


# --------------------------------------------------------------------------- #
# Host-side Black-76 helpers (one-off scalar work: implied vol, tests)
# --------------------------------------------------------------------------- #
def _ncdf(x: float) -> float:
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


def black76_price_py(F: float, K: float, tau: float, sigma: float,
                     phi: int, r: float) -> float:
    vs = sigma * math.sqrt(tau)
    d1 = (math.log(F / K) + 0.5 * vs * vs) / vs
    d2 = d1 - vs
    return math.exp(-r * tau) * phi * (F * _ncdf(phi * d1) - K * _ncdf(phi * d2))


def implied_vol_black76(premium: float, F: float, K: float, tau: float,
                        phi: int, r: float, lo: float = 1e-3, hi: float = 6.0) -> float:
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


# --------------------------------------------------------------------------- #
# Device helpers
# --------------------------------------------------------------------------- #
def _t_mixer(shape: Tuple[int, ...], df: float, device: torch.device) -> torch.Tensor:
    """sqrt(df / chi2_df) -- multiply a N(0,1) draw by this to get Student-t(df)."""
    g = torch._standard_gamma(torch.full(shape, 0.5 * df, device=device,
                                         dtype=torch.float32))
    return torch.rsqrt((2.0 * g / df).clamp_min(1e-12))


# --------------------------------------------------------------------------- #
# The engine
# --------------------------------------------------------------------------- #
class EnhancedGPUOptionMonteCarlo:
    """Vectorised intraday option path simulator.  See module docstring."""

    def __init__(self, config: Optional[MCConfig] = None,
                 device: Optional[str] = None,
                 variance_profile: Optional[np.ndarray] = None,
                 max_cached_graphs: int = 4):
        self.cfg = config or MCConfig()
        self.device = torch.device(device or ("cuda" if torch.cuda.is_available() else "cpu"))
        self.is_cuda = self.device.type == "cuda"
        P = self.cfg.n_paths
        if self.cfg.antithetic and P % 2:
            P += 1
        self.P = P
        self._use_graph = bool(self.cfg.use_cuda_graph and self.is_cuda)
        self._max_graphs = max_cached_graphs
        self._graphs: Dict[Tuple[int, int], dict] = {}
        self._stat_names: List[str] = []
        self._host_prm = torch.zeros(_N_PARAMS, dtype=torch.float32,
                                     pin_memory=self.is_cuda)
        self._dtau = BAR_MINUTES / CAL_YEAR_MINUTES
        self._derive_constants()
        self.set_variance_profile(variance_profile)

    # ----------------------------------------------------------------- setup
    def _derive_constants(self) -> None:
        c = self.cfg
        nu = c.jump_df
        e_abs_t = (2.0 * math.sqrt(nu) * math.exp(math.lgamma((nu + 1) / 2) - math.lgamma(nu / 2))
                   / ((nu - 1.0) * math.sqrt(math.pi)))            # E|t_nu|
        e_t2 = nu / (nu - 2.0)                                       # E[t_nu^2]
        pu = c.jump_p_up
        self._EJ = (pu * c.jump_scale_up - (1 - pu) * c.jump_scale_dn) * e_abs_t
        self._EJ2 = (pu * c.jump_scale_up ** 2 + (1 - pu) * c.jump_scale_dn ** 2) * e_t2
        jvs = c.jump_intensity_per_day * self._EJ2                   # jump share of variance
        if jvs >= 0.8:
            raise ValueError(f"jump variance share {jvs:.2f} >= 0.8; lower intensity/scales")
        self._jump_var_share = jvs
        self._sqrt_1mj = math.sqrt(1.0 - jvs)
        self._eps_norm = math.sqrt((c.diffusion_df - 2.0) / c.diffusion_df)
        self._kappa = 1.0 - math.exp(-math.log(2.0) / c.ou_half_life_bars)

    def set_variance_profile(self, w: Optional[np.ndarray] = None) -> None:
        """Install a 75-bar variance-share profile (default: empirical NSE U-curve)."""
        w = default_intraday_variance_profile() if w is None else np.asarray(w, np.float64)
        if w.shape != (BARS_PER_DAY,) or (w <= 0).any():
            raise ValueError("variance profile must be 75 positive numbers")
        w = w / w.sum()
        self._w_np = w
        vol_w = np.sqrt(w)                                           # volume proxy for VWAP
        self._vol_w_np = vol_w / vol_w.mean()
        dev, f32 = self.device, torch.float32
        self._sqrt_w = torch.tensor(np.sqrt(w), dtype=f32, device=dev)
        lam = self.cfg.jump_intensity_per_day * w
        self._lam = torch.tensor(lam, dtype=f32, device=dev)
        self._pj = torch.tensor(1.0 - np.exp(-lam), dtype=f32, device=dev)
        self._graphs.clear()                                         # constants are baked in graphs

    # ------------------------------------------------------------- GPU kernel
    @torch.no_grad()
    def _core(self, prm: torch.Tensor, entry_bar: int, K: int) -> Dict[str, torch.Tensor]:
        """Whole simulation. Pure device code: no .item(), no host branching."""
        c, dev, P, f32 = self.cfg, self.device, self.P, torch.float32
        (s0, strike, phi, tau0, iv0, dvol, vwap0, cwall, pwall, coi, poi,
         tgt, slp, qty, qpart, alpha, wexit) = prm.unbind(0)
        r, q = c.risk_free, c.dividend_yield

        sl = slice(entry_bar, entry_bar + K)
        sqrt_w = self._sqrt_w[sl].unsqueeze(1)                       # [K,1]
        lam = self._lam[sl]                                          # [K]
        pj = self._pj[sl].unsqueeze(1)                               # [K,1]

        # ============ 1. random numbers, time-major [K, P] =====================
        n_gen = P // 2 if c.antithetic else P
        eps = (torch.randn(K, n_gen, device=dev)
               * _t_mixer((K, n_gen), c.diffusion_df, dev) * self._eps_norm)
        if c.antithetic:
            eps = torch.cat([eps, -eps], dim=1)

        # asymmetric Student-t jumps (Bernoulli per bar ~ Poisson for small lambda)
        jm = (torch.rand(K, P, device=dev) < pj).to(f32)
        up = torch.rand(K, P, device=dev) < c.jump_p_up
        tj = torch.randn(K, P, device=dev).abs() * _t_mixer((K, P), c.jump_df, dev)
        jmag = torch.where(up, c.jump_scale_up, -c.jump_scale_dn) * tj
        jump_u = (jm * jmag).clamp(-c.jump_cap_sigma, c.jump_cap_sigma)   # daily-sigma units
        comp = lam * (self._EJ * dvol + 0.5 * self._EJ2 * dvol * dvol)    # Merton compensator [K]
        jumps = jump_u * dvol - comp.unsqueeze(1)                         # [K,P] log-return

        # per-path vol uncertainty + regime flags
        pscale = torch.exp(c.vol_uncertainty * torch.randn(1, P, device=dev)
                           - 0.5 * c.vol_uncertainty ** 2)
        sig_step = pscale * sqrt_w * (dvol * self._sqrt_1mj)              # [K,P]
        trend = (torch.rand(P, device=dev) < c.p_trend_day).to(f32)
        p_up = 0.5 + (c.trend_follow_prob - 0.5) * torch.sign(s0 - vwap0)
        dirn = torch.where(torch.rand(P, device=dev) < p_up, 1.0, -1.0)
        drift_sig = trend * dirn * c.trend_drift_sigma + alpha            # [P] per-bar, sigma units
        kmr = (1.0 - trend) * self._kappa                                 # OU rate per path

        # IV noise (vol-of-vol), cumulated in time
        ivn = torch.cumsum(torch.randn(K, P, device=dev) * c.iv_noise_per_bar, 0)
        ivn = torch.cat([torch.zeros(1, P, device=dev), ivn], 0)
        kvec = torch.arange(K + 1, device=dev, dtype=f32).unsqueeze(1)    # [K+1,1]
        ivfac = torch.exp(ivn - 0.5 * c.iv_noise_per_bar ** 2 * kvec)

        # OI-wall machinery
        lnw = torch.log(torch.stack([cwall, pwall])).unsqueeze(0)         # [1,2]
        inv_w = 1.0 / c.wall_width_pct
        gam, dmp = c.wall_drift_gamma, c.wall_vol_damp
        Mw = torch.stack([torch.stack([-gam * coi, dmp * coi]),           # call wall: pushes DOWN
                          torch.stack([gam * poi, dmp * poi])])           # put wall : pushes UP

        # path-dependent live VWAP: v_k = a_k * v_{k-1} + b_k * S_k  (host-side constants)
        vw = self._vol_w_np
        w_prior = max(float(vw[:entry_bar].sum()), float(vw[entry_bar]))
        wk = vw[sl]
        cum = w_prior + np.cumsum(wk)
        a_k = ((cum - wk) / cum).tolist()
        b_k = (wk / cum).tolist()

        # ============ 2. sequential spot recursion (state-dependent) ============
        x = torch.log(s0) + torch.zeros(P, device=dev)
        v = vwap0 + torch.zeros(P, device=dev)
        lnv0 = torch.log(vwap0)
        dyn_vwap = c.dynamic_vwap
        c_dev = -c.breakout_sharpness / dvol
        b_dev = c.breakout_sharpness * c.breakout_z
        xs = [x]
        for k in range(K):
            d = (x - torch.log(v)) if dyn_vwap else (x - lnv0)            # ln(S/VWAP)
            w_ou = torch.sigmoid(torch.abs(d) * c_dev + b_dev)            # 1 -> mean-reverting, 0 -> breakout
            dx = torch.addcmul(jumps[k], kmr * w_ou, d, value=-1.0)       # OU pull + jumps
            kern = ((x.unsqueeze(1) - lnw) * inv_w)
            kern = kern.square_().mul_(-0.5).exp_()                       # [P,2] Gaussian proximity
            wm = kern @ Mw                                                # [P,2]: (drift pen, vol damp)
            sk = sig_step[k] * (1.0 - wm[:, 1])
            dx = torch.addcmul(dx, wm[:, 0] + drift_sig, sk)              # wall + trend/alpha drift
            dx = torch.addcmul(dx, sk, eps[k])                            # diffusion
            dx = torch.addcmul(dx, sk, sk, value=-0.5)                    # Ito
            x = x + dx
            xs.append(x)
            if dyn_vwap:
                v = torch.add(v * a_k[k], torch.exp(x), alpha=b_k[k])
        X = torch.stack(xs, 0)                                            # [K+1,P]
        S = torch.exp(X)

        # ============ 3. Black-76 premium + Greeks on the whole grid ============
        tau = (tau0 - self._dtau * kvec).clamp_min(1e-7)                  # [K+1,1] calendar years
        sqrt_tau = torch.sqrt(tau)
        carry = r - q
        F = S * torch.exp(carry * tau)
        mlog = torch.log(strike) - X - carry * tau                        # ln(K/F)
        m0 = mlog[0, 0]
        sig = (iv0 + c.skew_beta * (X - X[0, 0])                          # spot-vol leverage
               + c.smile_slope * (mlog - m0)                              # sticky-moneyness smile
               + c.smile_curv * (mlog * mlog - m0 * m0))
        sig = (sig * ivfac).clamp(c.iv_min, c.iv_max)
        vs = sig * sqrt_tau
        d1 = (0.5 * sig * sig * tau - mlog) / vs
        d2 = d1 - vs
        disc = torch.exp(-r * tau)
        nd1 = torch.exp(-0.5 * d1 * d1) / _SQRT_2PI
        c1 = torch.special.ndtr(phi * d1)
        c2 = torch.special.ndtr(phi * d2)
        raw = disc * phi * (F * c1 - strike * c2)
        prem = raw.clamp_min(c.min_premium)                               # [K+1,P] option LTP
        eq = torch.exp(-q * tau)
        delta = phi * eq * c1
        gamma = eq * nd1 / (S * vs)
        vega = disc * F * nd1 * sqrt_tau                                  # per 1.00 vol
        theta5 = (r * raw - disc * F * nd1 * sig / (2.0 * sqrt_tau)) * self._dtau   # Rs/unit per bar
        dsig_dS = (c.skew_beta - c.smile_slope - 2.0 * c.smile_curv * mlog) / S
        shadow = delta + vega * dsig_dS                                   # skew-adjusted ("shadow") delta

        # ============ 4-5. lifecycle state machine + friction ==================
        e_mid = prem[0, 0]
        lc = self._lifecycle(prem, S, phi, tgt, slp, qty, qpart, wexit)
        net, gross, cost = lc["net"], lc["gross"], lc["cost"]
        reason, exit_idx, bk = lc["reason"], lc["exit_idx"], lc["booked"]
        brk, txn, sebi, stt, stamp, gst = (lc[k] for k in ("brk", "txn", "sebi", "stt", "stamp", "gst"))

        # ============ 6. on-device statistics ==================================
        win = net > 0
        gp = net.clamp_min(0.0).sum()
        gl = (-net).clamp_min(0.0).sum()
        n_win = win.to(f32).sum()
        n_loss = (net < 0).to(f32).sum()
        avg_win = gp / n_win.clamp_min(1.0)
        avg_loss = gl / n_loss.clamp_min(1.0)
        onehot = (reason.unsqueeze(0) == torch.arange(7, device=dev).unsqueeze(1)).to(f32).mean(1)
        srt = torch.sort(net).values
        n_tail = max(1, int(P * 0.05))
        held = (torch.arange(K, device=dev).unsqueeze(1) <= exit_idx.unsqueeze(0)).to(f32)
        theta_pnl = (theta5[:K] * held).sum(0) * qty                      # theta bleed over holding period
        vega_pnl = (vega[:K] * (sig[1:] - sig[:K]) * held).sum(0) * qty   # IV-change P&L

        named = [(f"p_{n}", onehot[i]) for i, n in enumerate(REASON_NAMES)] + [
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
            ("entry_premium", e_mid),
            ("entry_delta", delta[0, 0]),
            ("entry_shadow_delta", shadow[0, 0]),
            ("entry_gamma", gamma[0, 0]),
            ("entry_vega_per_vol_pt", vega[0, 0] * 0.01),
            ("entry_theta_per_5min", theta5[0, 0]),
            ("mean_theta_pnl_inr", theta_pnl.mean()),
            ("mean_vega_pnl_inr", vega_pnl.mean()),
            ("cost_brokerage_inr", brk.mean()),
            ("cost_stt_inr", stt.mean()),
            ("cost_nse_txn_inr", txn.mean()),
            ("cost_sebi_stamp_inr", (sebi + stamp).mean()),
            ("cost_gst_inr", gst.mean()),
        ]
        self._stat_names = [n for n, _ in named]
        stats = torch.stack([t.to(f32) for _, t in named])
        return {"stats": stats, "net": net, "reason": reason, "exit_idx": exit_idx,
                "spot": S, "premium": prem}

    @torch.no_grad()
    def _lifecycle(self, prem: torch.Tensor, S: torch.Tensor, phi: torch.Tensor,
                   tgt: torch.Tensor, slp: torch.Tensor, qty: torch.Tensor,
                   qpart: torch.Tensor, wexit: torch.Tensor) -> Dict[str, torch.Tensor]:
        """Gate-5 ratchet / stops / targets / friction on premium paths [K+1, P]."""
        c, dev, f32 = self.cfg, prem.device, torch.float32
        K, P = prem.shape[0] - 1, prem.shape[1]
        # ============ 4. lifecycle state machine (vectorised over bars) =========
        slip = c.slippage_pct
        e_mid = prem[0, 0]
        e_fill = e_mid * (1.0 + slip)
        pm = prem[1:]                                                     # [K,P]
        g = pm / e_fill - 1.0                                             # gain vs entry fill
        r1, r2 = c.ratchet_be_trigger, c.ratchet_partial_trigger

        cm = torch.cummax(g, dim=0).values
        mprev = torch.cat([torch.full((1, P), -1e9, device=dev), cm[:-1]], 0)   # running max BEFORE bar k
        stop_lvl = torch.where(mprev >= r2, c.trail_sl_after_partial,
                               torch.where(mprev >= r1, 0.0, -slp))             # SL in force during bar k

        kk = torch.arange(1, K + 1, device=dev).unsqueeze(1)              # bar number 1..K
        hit_stop = g <= stop_lvl
        hit_tgt = g >= tgt
        hit_wall = (phi * (S[1:] - wexit)) >= 0.0                         # spot reached target-side OI wall
        band = (g >= c.stagnation_lo) & (g <= c.stagnation_hi)
        if c.time_stop_rolling:
            hit_time = (kk >= c.stagnation_bars) & band & (mprev < r2)
        else:
            hit_time = (kk == c.stagnation_bars) & band
        is_eod = kk == K
        ev = hit_stop | hit_tgt | hit_wall | hit_time | is_eod

        cs = ev.to(torch.int32).cumsum(0)
        first = ev & (cs == 1)                                            # one-hot exit bar per path
        exit_idx = (cs == 0).sum(0)                                       # 0-based bar index of exit
        fm = first.to(f32)
        pm_x = (pm * fm).sum(0)
        sl_x = (stop_lvl * fm).sum(0)
        mprev_x = torch.where(first, mprev, 0.0).sum(0)

        f_stop = (first & hit_stop).any(0)
        f_tgt = (first & hit_tgt).any(0)
        f_wall = (first & hit_wall).any(0)
        f_time = (first & hit_time).any(0)
        stage = torch.where(mprev_x >= r2, 2, torch.where(mprev_x >= r1, 1, 0))
        reason = torch.full((P,), EOD_EXIT, dtype=torch.int64, device=dev)
        reason = torch.where(f_time, TIME_STOP, reason)
        reason = torch.where(f_wall, WALL_EXIT, reason)
        reason = torch.where(f_tgt, TARGET, reason)
        reason = torch.where(f_stop, stage, reason)                       # HARD / BE / TRAIL by stage

        # exit prices
        stop_px = e_fill * (1.0 + sl_x)
        stop_fill = (stop_px + c.stop_gap_fill_weight * (pm_x - stop_px).clamp_max(0.0)) * (1.0 - slip)
        mkt_fill = pm_x * (1.0 - slip)
        tgt_fill = e_fill * (1.0 + tgt)                                   # resting limit
        exit_px = torch.where(f_stop, stop_fill, torch.where(f_tgt, tgt_fill, mkt_fill))
        exit_px = exit_px.clamp_min(c.min_premium)

        # partial booking at +25% (resting limit, no slippage)
        c2m = g >= r2
        k2 = (c2m.to(torch.int32).cumsum(0) == 0).sum(0)                  # first bar with g >= r2 (K if never)
        booked = (k2 <= exit_idx) & (qpart > 0)
        bk = booked.to(f32)
        q1 = qpart * bk
        q2 = qty - q1
        p_part = e_fill * (1.0 + r2)
        buy_val = qty * e_fill
        sell_val = q1 * p_part + q2 * exit_px
        gross = sell_val - buy_val

        # ============ 5. statutory friction ====================================
        brk = c.brokerage_per_order * (2.0 + bk)
        turnover = buy_val + sell_val
        txn = c.nse_txn_pct * turnover
        sebi = c.sebi_pct * turnover
        stt = c.stt_sell_pct * sell_val
        stamp = c.stamp_buy_pct * buy_val
        gst = c.gst_pct * (brk + txn + sebi)
        cost = brk + txn + sebi + stt + stamp + gst
        net = gross - cost

        return {"net": net, "gross": gross, "cost": cost, "reason": reason,
                "exit_idx": exit_idx, "booked": bk, "brk": brk, "txn": txn,
                "sebi": sebi, "stt": stt, "stamp": stamp, "gst": gst,
                "exit_px": exit_px, "e_fill": e_fill}

    # ----------------------------------------------------------------- driver
    def _get_runner(self, entry_bar: int, K: int, host_prm: torch.Tensor) -> dict:
        key = (entry_bar, K)
        ent = self._graphs.get(key)
        if ent is not None:
            return ent
        prm = torch.empty(_N_PARAMS, dtype=torch.float32, device=self.device)
        prm.copy_(host_prm)
        ent = {"prm": prm, "graph": None, "out": None}
        if self._use_graph:
            try:
                side = torch.cuda.Stream()
                side.wait_stream(torch.cuda.current_stream())
                with torch.cuda.stream(side):                             # warm-up outside capture
                    for _ in range(3):
                        self._core(prm, entry_bar, K)
                torch.cuda.current_stream().wait_stream(side)
                torch.cuda.synchronize()
                graph = torch.cuda.CUDAGraph()
                with torch.cuda.graph(graph):
                    out = self._core(prm, entry_bar, K)
                ent["graph"], ent["out"] = graph, out
            except Exception as exc:                                      # pragma: no cover
                warnings.warn(f"CUDA-graph capture failed ({exc!r}); running eagerly "
                              f"(expect ~3-5x higher latency).")
                self._use_graph = False
                try:
                    torch.cuda.synchronize()
                except Exception:
                    pass
        if len(self._graphs) >= self._max_graphs:
            self._graphs.pop(next(iter(self._graphs)))
        self._graphs[key] = ent
        return ent

    def simulate(self, *, spot: float, strike: float, option_type: str,
                 days_to_expiry: float,
                 iv: Optional[float] = None, entry_premium: Optional[float] = None,
                 vwap: Optional[float] = None, daily_vol: Optional[float] = None,
                 call_wall: Optional[float] = None, put_wall: Optional[float] = None,
                 call_oi_density: float = 0.0, put_oi_density: float = 0.0,
                 lot_size: int = 65, lots: int = 1,
                 target_pct: float = 0.40, stop_loss_pct: float = 0.20,
                 entry_bar: int = 0, alpha_drift: float = 0.0,
                 seed: Optional[int] = None, return_paths: bool = False) -> Dict[str, object]:
        """
        Run one batch of `n_paths` simulated trades.

        spot, strike          : underlying price / option strike
        option_type           : "CE" or "PE" (long option only)
        days_to_expiry        : calendar days from entry to expiry (fractional ok, e.g. 0.2)
        iv | entry_premium    : option IV (decimal, 0.14) OR entry LTP (IV is backed out)
        vwap                  : live intraday VWAP (default = spot)
        daily_vol             : spot realised vol per TRADING DAY, decimal (0.0075 = 0.75%).
                                Default = rv_iv_ratio * iv / sqrt(252).  Override on expiry day.
        call_wall / put_wall  : strikes of the major Call / Put OI walls (None = ignore)
        *_oi_density          : 0..1 wall strength (e.g. wall OI / max OI in chain)
        entry_bar             : bars elapsed at entry (0 = 09:15 open, 12 = 10:15 ...)
        target_pct            : premium target for the runner (e.g. 0.40 = +40%)
        stop_loss_pct         : initial premium stop (e.g. 0.20 = -20%)
        alpha_drift           : optional directional edge, in per-bar step-sigma units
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
            raise ValueError("spot, strike, days_to_expiry must be positive")
        if target_pct <= c.ratchet_partial_trigger:
            raise ValueError("target_pct must exceed the partial-booking trigger "
                             f"({c.ratchet_partial_trigger:.0%})")
        if not (0 < stop_loss_pct < 1):
            raise ValueError("stop_loss_pct must be in (0,1)")

        tau0 = days_to_expiry / 365.0
        F0 = spot * math.exp((c.risk_free - c.dividend_yield) * tau0)
        if entry_premium is not None:
            iv_used = implied_vol_black76(entry_premium, F0, strike, tau0, phi, c.risk_free)
        elif iv is not None:
            iv_used = iv / 100.0 if iv > 2.5 else iv
            if iv > 2.5:
                warnings.warn("iv > 2.5 interpreted as percent")
        else:
            raise ValueError("provide iv or entry_premium")
        if daily_vol is None:
            daily_vol = c.rv_iv_ratio * iv_used / math.sqrt(TRADING_DAYS)
        vwap = spot if vwap is None else vwap

        cw = call_wall if call_wall is not None else spot
        pw = put_wall if put_wall is not None else spot
        coi = float(call_oi_density) if call_wall is not None else 0.0
        poi = float(put_oi_density) if put_wall is not None else 0.0
        if opt == "CE":
            wexit = call_wall if call_wall is not None else 1e12
        else:
            wexit = put_wall if put_wall is not None else -1e12
        qty = float(lots * lot_size)
        qpart = float(int(lots * c.partial_fraction) * lot_size)          # whole lots only

        host = self._host_prm
        host.numpy()[:] = np.array(
            [spot, strike, phi, tau0, iv_used, daily_vol, vwap, cw, pw, coi, poi,
             target_pct, stop_loss_pct, qty, qpart, alpha_drift, wexit], dtype=np.float32)

        if seed is not None:
            torch.manual_seed(seed)
        t_wall0 = time.perf_counter()
        ent = self._get_runner(entry_bar, K, host)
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
                out = self._core(prm, entry_bar, K)
            ev1.record()
            ev1.synchronize()                                             # <- the single sync point
            gpu_ms = ev0.elapsed_time(ev1)
        else:
            t0 = time.perf_counter()
            prm.copy_(host)
            out = self._core(prm, entry_bar, K)
            gpu_ms = (time.perf_counter() - t0) * 1e3

        vals = out["stats"].cpu().tolist()
        res: Dict[str, object] = dict(zip(self._stat_names, vals))
        wall_ms = (time.perf_counter() - t_wall0) * 1e3

        p = {n: res[f"p_{n}"] for n in REASON_NAMES}
        headline = {
            "p_win_target": p["target"] + p["wall_exit"],
            "p_breakeven_scratch": p["be_ratchet"] + p["time_stop"],
            "p_loss_hard_stop": p["hard_stop"],
            "expected_value_inr": res["expected_value_inr"],
            "profit_factor": (float("inf") if res["avg_loss_inr"] < 1e-9 else res["profit_factor"]),
            "win_loss_ratio": res["win_loss_ratio"],
            "gpu_execution_ms": gpu_ms,
        }
        res = {**headline, **res}
        res["p_trail_stop_win"] = p["trail_stop"]
        res["p_eod_flat"] = p["eod_exit"]
        res["p_net_profit"] = res["win_rate"]
        res["wall_clock_ms"] = wall_ms
        res["iv_used"] = iv_used
        res["daily_vol_used"] = daily_vol
        res["n_paths"] = self.P
        res["graph_mode"] = ent["graph"] is not None
        if return_paths:
            res["paths"] = {k: out[k].clone() for k in ("spot", "premium", "net", "reason", "exit_idx")}
        return res

    # --------------------------------------------------------------- benchmark
    def benchmark(self, n_runs: int = 50, warmup: int = 5, **sim_kwargs) -> Dict[str, float]:
        """Latency of the GPU pipeline (CUDA events), warm-up/capture excluded."""
        for i in range(warmup):
            self.simulate(**sim_kwargs, seed=1000 + i)
        t = []
        for i in range(n_runs):
            t.append(self.simulate(**sim_kwargs, seed=2000 + i)["gpu_execution_ms"])
        t = np.array(t)
        return {"median_ms": float(np.median(t)), "mean_ms": float(t.mean()),
                "p95_ms": float(np.percentile(t, 95)), "min_ms": float(t.min()),
                "max_ms": float(t.max()), "runs": n_runs}


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #
def format_report(res: Dict[str, object]) -> str:
    pf = res["profit_factor"]
    L = [
        f"Paths: {res['n_paths']:,}   IV used: {res['iv_used']:.1%}   "
        f"daily vol: {res['daily_vol_used']:.2%}   graph: {res['graph_mode']}",
        f"Entry premium: Rs {res['entry_premium']:.2f}   delta {res['entry_delta']:.3f} "
        f"(shadow {res['entry_shadow_delta']:.3f})   gamma {res['entry_gamma']:.5f}   "
        f"vega/pt {res['entry_vega_per_vol_pt']:.3f}   theta/5m {res['entry_theta_per_5min']:.3f}",
        "-" * 72,
        f"p_win_target         : {res['p_win_target']:7.2%}   (target + OI-wall exits)",
        f"p_breakeven_scratch  : {res['p_breakeven_scratch']:7.2%}   (BE ratchet + 45m time-stop)",
        f"p_loss_hard_stop     : {res['p_loss_hard_stop']:7.2%}   (initial SL)",
        f"  trail-stop wins    : {res['p_trail_stop_win']:7.2%}   EOD flat: {res['p_eod_flat']:.2%}",
        f"P(net P&L > 0)       : {res['p_net_profit']:7.2%}   partial booked: {res['p_partial_booked']:.2%}",
        "-" * 72,
        f"expected_value_inr   : Rs {res['expected_value_inr']:,.2f}  (gross {res['ev_gross_inr']:,.2f}, "
        f"costs {res['avg_total_cost_inr']:,.2f})",
        f"profit_factor        : {pf:.3f}" if math.isfinite(pf) else "profit_factor        : inf",
        f"win_loss_ratio       : {res['win_loss_ratio']:.3f}  (avg win Rs {res['avg_win_inr']:,.0f} / "
        f"avg loss Rs {res['avg_loss_inr']:,.0f})",
        f"CVaR(5%)             : Rs {res['cvar5_inr']:,.0f}   worst Rs {res['worst_inr']:,.0f}   "
        f"best Rs {res['best_inr']:,.0f}",
        f"avg hold             : {res['avg_hold_minutes']:.0f} min   "
        f"theta P&L Rs {res['mean_theta_pnl_inr']:,.0f}   vega P&L Rs {res['mean_vega_pnl_inr']:,.0f}",
        f"cost split (avg Rs)  : brokerage {res['cost_brokerage_inr']:.1f}  STT {res['cost_stt_inr']:.1f}  "
        f"NSE txn {res['cost_nse_txn_inr']:.1f}  SEBI+stamp {res['cost_sebi_stamp_inr']:.1f}  "
        f"GST {res['cost_gst_inr']:.1f}",
        f"gpu_execution_ms     : {res['gpu_execution_ms']:.2f}   (wall incl. sync: {res['wall_clock_ms']:.2f})",
    ]
    return "\n".join(L)


# --------------------------------------------------------------------------- #
# Self-tests (math + bookkeeping sanity; run: python gpu_enhanced_mc.py --selftest)
# --------------------------------------------------------------------------- #
def selftest(device: Optional[str] = None, n_paths: int = 20_000) -> None:
    def ok(cond: bool, msg: str):
        print(("PASS  " if cond else "FAIL  ") + msg)
        if not cond:
            raise AssertionError(msg)

    w = default_intraday_variance_profile()
    ok(abs(w.sum() - 1) < 1e-12 and w[0] > 2 * w[35] and w[74] > w[35] and w[3] > w[20],
       "variance profile: sums to 1, U-shaped (open > midday < close)")

    cfg = MCConfig(n_paths=n_paths, use_cuda_graph=False)
    mc = EnhancedGPUOptionMonteCarlo(cfg, device=device)
    base = dict(spot=25000.0, strike=25000.0, option_type="CE", days_to_expiry=3.0,
                iv=0.14, lot_size=65, lots=2, target_pct=0.40, stop_loss_pct=0.20)

    # Black-76 consistency: entry premium & delta vs independent scalar implementation
    res = mc.simulate(**base, seed=1)
    F0 = 25000.0 * math.exp(cfg.risk_free * 3 / 365)
    ref = black76_price_py(F0, 25000.0, 3 / 365, 0.14, 1, cfg.risk_free)
    ok(abs(res["entry_premium"] - ref) < 1e-2, f"Black-76 entry premium {res['entry_premium']:.3f} == {ref:.3f}")
    d1 = (math.log(F0 / 25000.0) + 0.5 * 0.14 ** 2 * 3 / 365) / (0.14 * math.sqrt(3 / 365))
    ok(abs(res["entry_delta"] - _ncdf(d1)) < 1e-4, "analytic delta matches scalar N(d1)")
    # finite-difference delta (premium bump)
    h = 1.0
    fd = (black76_price_py((25000 + h) * math.exp(cfg.risk_free * 3 / 365), 25000.0, 3 / 365, 0.14, 1, cfg.risk_free)
          - black76_price_py((25000 - h) * math.exp(cfg.risk_free * 3 / 365), 25000.0, 3 / 365, 0.14, 1, cfg.risk_free)) / (2 * h)
    ok(abs(fd - res["entry_delta"]) < 5e-4, "delta matches finite difference")
    # put-call parity
    cp = black76_price_py(F0, 24900.0, 3 / 365, 0.15, 1, cfg.risk_free)
    pp = black76_price_py(F0, 24900.0, 3 / 365, 0.15, -1, cfg.risk_free)
    ok(abs((cp - pp) - math.exp(-cfg.risk_free * 3 / 365) * (F0 - 24900.0)) < 1e-6, "put-call parity")

    # probabilities form a partition
    tot = sum(res[f"p_{n}"] for n in REASON_NAMES)
    ok(abs(tot - 1.0) < 1e-5, f"exit-reason probabilities sum to 1 ({tot:.6f})")

    # spot martingale (no walls, vwap = spot, symmetric regimes)
    res = mc.simulate(**base, seed=2, return_paths=True)
    S = res["paths"]["spot"]
    mean_ret = float(S[-1].mean() / S[0, 0] - 1.0)
    se = float(S[-1].std() / S[0, 0]) / math.sqrt(S.shape[1])
    ok(abs(mean_ret) < 5 * se + 5e-4, f"spot ~ martingale: E[S_T]/S0-1 = {mean_ret:+.5f} (5*se={5 * se:.5f})")
    ret = torch.log(S[1:] / S[:-1])
    var_day = float(ret.var(dim=1).sum())
    dv = res["daily_vol_used"]
    ok(0.8 < var_day / dv ** 2 < 1.2, f"simulated variance over session ~ daily_vol^2 (ratio {var_day / dv ** 2:.2f})")
    k = float(((ret - ret.mean()) ** 4).mean() / ret.var() ** 2)
    ok(k > 4.0, f"fat tails: kurtosis of 5-min returns = {k:.1f} (> 3 Gaussian)")

    # OI wall slows the approach: more paths stay below a call wall just above spot
    nowall = mc.simulate(**{**base, "option_type": "CE"}, seed=3, return_paths=True)["paths"]["spot"]
    wall = mc.simulate(**base, call_wall=25080.0, call_oi_density=1.0, seed=3, return_paths=True)["paths"]["spot"]
    ok(float((wall.max(0).values >= 25080).float().mean()) < float((nowall.max(0).values >= 25080).float().mean()),
       "call wall (full OI) reduces probability of touching the wall")

    # ---- lifecycle state machine on hand-built premium paths (known answers) ----
    lm = EnhancedGPUOptionMonteCarlo(
        MCConfig(n_paths=8, use_cuda_graph=False, slippage_pct=0.0, antithetic=False), device=device)
    dv_, f32 = lm.device, torch.float32
    Kb = 20
    cases = {                      # premium after each bar, entry premium = 100, Q = 2 lots x 65
        "hard_stop":  [95, 90, 79],
        "be_ratchet": [105, 116, 99],
        "trail":      [110, 126, 125, 114],
        "target":     [110, 126, 141],
        "time_stop":  [100] * 12,
        "eod":        [112] * 20,
        "wall":       [101, 102, 108],
        "gap_target": [100, 160],
    }
    cols = [[100.0] + (p + [p[-1]] * (Kb - len(p))) for p in cases.values()]
    prem = torch.tensor(cols, dtype=f32, device=dv_).T.contiguous()            # [K+1, 8]
    Sx = torch.full_like(prem, 25000.0)
    Sx[3:, list(cases).index("wall")] = 25100.0                                  # crosses wall at bar 3
    T = lambda v: torch.tensor(v, dtype=f32, device=dv_)
    lc = lm._lifecycle(prem, Sx, T(1.0), T(0.40), T(0.20), T(130.0), T(65.0), T(25050.0))
    names = list(cases)
    exp = {   # reason, 0-based exit bar, gross P&L (Rs), brokerage
        "hard_stop":  (HARD_STOP, 2, 130 * (79.5 - 100), 40),
        "be_ratchet": (BE_RATCHET, 2, 130 * (99.5 - 100), 40),
        "trail":      (TRAIL_STOP, 3, 65 * 25 + 65 * (114.5 - 100), 60),
        "target":     (TARGET, 2, 65 * 25 + 65 * 40, 60),
        "time_stop":  (TIME_STOP, 8, 0.0, 40),
        "eod":        (EOD_EXIT, 19, 130 * 12, 40),
        "wall":       (WALL_EXIT, 2, 130 * 8, 40),
        "gap_target": (TARGET, 1, 65 * 25 + 65 * 40, 60),
    }
    for i, n in enumerate(names):
        er, ei, eg, eb = exp[n]
        good = (int(lc["reason"][i]) == er and int(lc["exit_idx"][i]) == ei
                and abs(float(lc["gross"][i]) - eg) < 0.05 and abs(float(lc["brk"][i]) - eb) < 1e-4)
        ok(good, f"lifecycle[{n:10s}] reason={REASON_NAMES[int(lc['reason'][i])]:10s} bar={int(lc['exit_idx'][i])+1:2d} "
                 f"gross={float(lc['gross'][i]):9.2f} brokerage={float(lc['brk'][i]):.0f}")
    # exact statutory-cost arithmetic for the flat time-stop path (buy 13,000 / sell 13,000)
    i = names.index("time_stop")
    buy = sell = 130 * 100.0
    txn_, sebi_ = 0.0003553 * (buy + sell), 1e-6 * (buy + sell)
    want = 40 + txn_ + sebi_ + 0.0015 * sell + 0.00003 * buy + 0.18 * (40 + txn_ + sebi_)
    ok(abs(float(lc["cost"][i]) - want) < 1e-3,
       f"statutory costs Rs {float(lc['cost'][i]):.4f} == hand calc Rs {want:.4f} (STT sell-only, GST on brk+txn+SEBI)")
    print("All self-tests passed.")


# --------------------------------------------------------------------------- #
# Demo / benchmark
# --------------------------------------------------------------------------- #
def _demo() -> None:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--paths", type=int, default=10_000)
    ap.add_argument("--runs", type=int, default=50)
    ap.add_argument("--no-graph", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        selftest()
        return

    cfg = MCConfig(n_paths=a.paths, use_cuda_graph=not a.no_graph)
    mc = EnhancedGPUOptionMonteCarlo(cfg)
    print(f"device: {mc.device}"
          + (f"  ({torch.cuda.get_device_name(0)})" if mc.is_cuda else ""))

    # ---- ILLUSTRATIVE inputs: replace with your live feed / Sensibull readings ----
    trade = dict(
        spot=25_000.0, strike=25_100.0, option_type="CE", days_to_expiry=2.0,
        entry_premium=95.0,                    # live LTP -> IV is backed out
        vwap=24_985.0,
        daily_vol=0.0075,                      # 0.75%/day realised (ATR-based)
        call_wall=25_300.0, call_oi_density=0.8,
        put_wall=24_800.0, put_oi_density=0.6,
        lot_size=65, lots=1,                   # verify current NSE lot size
        target_pct=0.40, stop_loss_pct=0.20,
        entry_bar=3,                           # 09:30 entry
    )
    res = mc.simulate(**trade, seed=7)         # first call = warm-up + graph capture
    res = mc.simulate(**trade, seed=7)
    print(format_report(res))
    bench = mc.benchmark(n_runs=a.runs, **trade)
    print("\nLatency (GPU events, graph mode={}): median {:.2f} ms | p95 {:.2f} ms | min {:.2f} ms | max {:.2f} ms".format(
        res["graph_mode"], bench["median_ms"], bench["p95_ms"], bench["min_ms"], bench["max_ms"]))
    if bench["median_ms"] >= 10.0:
        print("NOTE: median >= 10 ms. See 'Tuning' in the module docstring / reduce --paths.")


if __name__ == "__main__":
    _demo()
