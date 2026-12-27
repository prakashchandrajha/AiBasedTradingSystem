#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gpu_desk_mc.py  --  NSE OPTION TRADE DESK ENGINE (v3)
=====================================================
A GPU-vectorised decision engine for a long-option intraday trader on NSE F&O.
It answers four questions a desk actually asks before pressing the button:

  1. What is this trade worth, NET of every rupee of friction, if I manage it
     exactly the way my executor will?               -> DeskEngine.simulate()
  2. How much edge must my AI signal really have?    -> DeskEngine.required_edge()
  3. Which strike / target / stop is best, and is
     that ranking real or a selection artefact?      -> DeskEngine.scan()
  4. Can a Rs 50k account survive taking it, N times? -> DeskEngine.account_risk()
     ...and a single gate that combines all four       -> DeskEngine.decide()

WHAT CHANGED vs gpu_enhanced_mc.py (v1) -- measured, not claimed (see --selftest,
--convergence, --compare):
  * Intrabar monitoring.  Spot is refined inside every 5-min bar by an exact
    Brownian bridge on a `substeps` grid; adverse/favourable EXTREMES of every
    sub-interval are sampled exactly and the option is REPRICED EXACTLY there
    (measured: a 2nd-order price expansion errs 0.3% on 0-DTE ATM and 24% on a
    Rs 2 OTM option at an ordinary 5-min move, so it is not used).  Event ORDER
    inside a bar is resolved to sub-interval resolution; a single bridge per bar
    cannot do this (min and max are drawn independently) and was measured to
    misallocate exit reasons by 3-5 points on an expiry-day trade (--convergence).
  * Fast path: when VWAP reversion and OI walls are off, the 69-step recursion has
    no state dependence and collapses to one cumsum (~5x fewer kernels; asserted
    equal to the loop to 1e-8).
  * monitoring="bar_close" reproduces a polled executor, "intrabar" a broker-side
    resting-order executor.  Your simulator must mirror your executor.
  * NSE reality: SL-M is banned in index options (NSE/FAOP/49677, 27-Sep-2021), so
    stops are SL-L with a trigger and a limit.  Jump gap-through-limit -> chase fill.
    Targets are resting limits that need to trade through by `limit_through_ticks`.
  * Neutral baseline: no hidden directional drift.  Alpha is explicit and comes
    from your AI as a calibrated probability (alpha_from_prob), with a horizon.
  * Exact martingale: truncated-jump compensator from exact moments; day-level
    vol uncertainty has E[scale^2]=1; Cox (vol-driven) jump clustering; AR(1)
    intraday vol state seeded from `recent_vol_ratio`.
  * Statistical honesty: every EV carries a standard error (antithetic-pair
    aware); scan() ranks on one half of the paths and reports the other half.
  * Greek fixes: spot-forward theta, ivfac/clamp-aware shadow delta, attribution
    on live quantity.  Statutory fee ledger in float64.

CONVENTIONS THAT CHANGE THE ANSWER
  * Bar t closes at 09:15 + 5t min.  t=72 -> 15:15 (forced exit).
  * `daily_vol` (expected spot vol per TRADING day) is separate from option IV.
    IV is quoted on a calendar clock and is inflated on expiry day.  Never back
    daily_vol out of IV for 0-1 DTE trades; use HAR-RV / ATR (desk_calibrate).
  * days_to_expiry is CALENDAR days to 15:30 on expiry (use calendar_dte()).
    A full session is 375/1440 = 0.26 days, NOT 1.0.
  * Spot is simulated in the real-world measure; the option is priced with IV
    (risk-neutral).  EV therefore contains your realised-vs-implied view.
  * STT is charged on the SELL leg only (0.15% from 1-Apr-2026).

QUICK START
    from simulator.gpu_desk_mc import DeskEngine, DeskConfig, calendar_dte, NSE
    eng = DeskEngine(DeskConfig())                       # CUDA graph + exact intrabar monitoring
    eng.simulate(spot=25000, strike=25100, option_type="CE", days_to_expiry=2.0, entry_premium=95.0,
                 daily_vol=0.0075, entry_bar=3, p_favourable=0.58)
    eng.required_edge(...same kwargs without p_*...)     # break-even hit-rate of your signal
    eng.decide(spot=..., contracts=[...], signal_p_up=0.60, capital=50_000, ...)
    # calibrate on your data:  python desk_calibrate.py --csv nifty_5m.csv --save calib.json
    # tests: python gpu_desk_mc.py --selftest ; study: --convergence ; latency: run with no flags on your GPU

WHAT IS *NOT* CALIBRATED  (read before risking money)
  Every structural parameter in DeskConfig is a PRIOR.  desk_calibrate.py fits the
  variance profile, daily-vol forecast, jump/tail/vol-state parameters (simulated
  method of moments), OU/VWAP, IV skew/time-of-day, spread and stop slippage from
  YOUR data.  Until you run it, treat rupee EVs as relative, not absolute.
"""
from __future__ import annotations

import datetime as _dt
import math
import time
import warnings
from dataclasses import dataclass, field, replace
from statistics import NormalDist
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import torch

try:
    from simulator.mcuda import (
        _SQRT_2PI,
        _ncdf,
        _t_mixer,
        black76_price_py,
        build_session_tau_grid,
        implied_vol_black76,
        settle_tau_years_scalar,
    )
except ImportError:  # pragma: no cover - direct `python gpu_desk_mc.py` inside simulator/
    from mcuda import (
        _SQRT_2PI,
        _ncdf,
        _t_mixer,
        black76_price_py,
        build_session_tau_grid,
        implied_vol_black76,
        settle_tau_years_scalar,
    )

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #
BARS_PER_DAY = 75
BAR_MINUTES = 5
TRADING_DAYS = 252.0
CAL_YEAR_MINUTES = 365.0 * 24.0 * 60.0
_NEG = -1.0e9
_trapz = getattr(np, "trapezoid", None) or getattr(np, "trapz")   # NumPy 1.x / 2.x

HARD_STOP, BE_RATCHET, TRAIL_STOP, TARGET, WALL_EXIT, TIME_STOP, EOD_EXIT = range(7)
REASON_NAMES = ("hard_stop", "be_ratchet", "trail_stop", "target",
                "wall_exit", "time_stop", "eod_exit")

# device parameter vectors ---------------------------------------------------
# spot-level (shared by every contract of one scan)
(_S_S0, _S_DVOL, _S_VWAP, _S_CW, _S_PW, _S_COI, _S_POI, _S_ALPHA, _S_AHOR,
 _S_PTREND, _S_TBIAS, _S_ELL0) = range(12)
_N_SP = 12
# contract-level
(_C_K, _C_PHI, _C_TAU0, _C_IV, _C_TGT, _C_SL, _C_QTY, _C_QPART, _C_WEXIT, _C_LOTS) = range(10)
_N_CP = 10


# --------------------------------------------------------------------------- #
# NSE market rules (verified against NSE circulars / exchange FAQs, Nov-2026)
# --------------------------------------------------------------------------- #
class NSE:
    """Static exchange facts.  Everything here is a fact you can look up; none of it
    is a model parameter.  Re-verify before live use -- rules change."""
    OPEN_MIN, CLOSE_MIN = 9 * 60 + 15, 15 * 60 + 30
    TICK = 0.05                       # index options (stock options <Rs250 underlying: 0.01)
    # market lots for expiries from Jan-2026 (NSE circular of 3-Oct-2025, effective 30-Dec-2025) -- re-verify
    LOT = {"NIFTY": 65, "BANKNIFTY": 30, "FINNIFTY": 60, "MIDCPNIFTY": 120, "NIFTYNXT50": 25}
    # NIFTY is the only NSE index with weekly options (Tuesday expiry); others monthly.
    WEEKLY_EXPIRY_WEEKDAY = {"NIFTY": 1}          # Mon=0 ... Tue=1
    # SL-M orders in index & stock options discontinued 27-Sep-2021 (NSE/FAOP/49677):
    SLM_ALLOWED_IN_OPTIONS = False
    # Limit Price Protection (NSE LPP FAQs): an order's limit price must lie within reference +/- Rs 20
    # (ref <= Rs 50) or +/- 40% of reference (ref > Rs 50).  Reference = 30-second average of LTP.

    @staticmethod
    def round_tick(price: float, tick: float = 0.05, mode: str = "nearest") -> float:
        q = price / tick
        q = {"nearest": round(q), "down": math.floor(q + 1e-9), "up": math.ceil(q - 1e-9)}[mode]
        return round(q * tick, 2)

    @staticmethod
    def lpp_band(ref_price: float, tick: float = 0.05) -> Tuple[float, float]:
        half = 20.0 if ref_price <= 50.0 else 0.40 * ref_price
        return max(tick, round(ref_price - half, 2)), round(ref_price + half, 2)

    @staticmethod
    def plan_sll_order(entry_price: float, stop_pct: float, buffer_pct: float = 0.03,
                       tick: float = 0.05) -> Dict[str, object]:
        """Trigger/limit for a long option's protective SL-L sell order.
        Limit sits `buffer_pct` below trigger.  Returns LPP validity against the
        entry price as the reference (the live reference is a 30-s average and moves)."""
        trig = NSE.round_tick(entry_price * (1.0 - stop_pct), tick, "up")
        lim = NSE.round_tick(trig * (1.0 - buffer_pct), tick, "down")
        lo, hi = NSE.lpp_band(entry_price, tick)
        # a sell limit above the (lagging) band is rejected when price falls fast:
        # the highest reference at which this limit is still valid is lim - band-half
        ref_floor = lim / 1.4 if lim > 50 else max(tick, lim - 20.0)
        return {"trigger": trig, "limit": lim, "lpp_band_at_entry": (lo, hi),
                "valid_at_entry": lo <= lim <= hi,
                "fails_if_reference_drops_below": round(ref_floor, 2)}


def calendar_dte(now: _dt.datetime, expiry_date: _dt.date) -> float:
    """Calendar days from `now` (IST, naive) to 15:30 on expiry date.  This -- not
    whole days -- is what IV is quoted against.  Full session at 09:15 on expiry
    day = 0.2604 days."""
    exp = _dt.datetime.combine(expiry_date, _dt.time(15, 30))
    return max((exp - now).total_seconds() / 86400.0, 1e-6)


def bar_clock(t: int) -> str:
    mins = NSE.OPEN_MIN + BAR_MINUTES * t
    return f"{mins // 60:02d}:{mins % 60:02d}"


# --------------------------------------------------------------------------- #
# Configuration -- structural/model parameters (frozen => cached graphs stay valid)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class DeskConfig:
    # ---- run shape ----------------------------------------------------------
    n_paths: int = 10_000
    eod_bar: int = 72                       # 15:15 IST hard liquidation
    monitoring: str = "intrabar"            # "intrabar" (resting orders) | "bar_close" (polled)
    substeps: int = 3                       # intrabar grid per 5-min bar (see --convergence)
    antithetic: bool = True
    use_cuda_graph: bool = True

    # ---- spot: diffusion & volatility ----------------------------------------
    diffusion_df: float = 8.0               # Student-t dof of diffusion shocks (>2)
    vol_uncertainty: float = 0.15           # day-level log-sd of realised vs forecast vol
    volvol: float = 0.20                    # intraday log-vol AR(1): stationary sd
    vol_persistence: float = 0.92           # per-bar AR(1) coefficient
    rv_iv_ratio: float = 0.85               # default daily_vol = ratio*IV/sqrt(252)

    # ---- spot: jumps (Cox process driven by the vol state) ---------------------
    jump_intensity_per_day: float = 1.5
    jump_vol_beta: float = 0.8              # jump intensity sensitivity to vol state
    jump_df: float = 3.5
    jump_scale_up: float = 0.18             # in daily-sigma units
    jump_scale_dn: float = 0.25
    jump_p_up: float = 0.45
    jump_cap_sigma: float = 2.5

    # ---- spot: VWAP reversion & regime ---------------------------------------
    ou_half_life_bars: float = 40.0         # inf = off.  NOTE: with spot != VWAP this IS a directional assumption
    ou_mode: str = "dynamic"                # "dynamic": reversion to the LIVE (path-dependent) VWAP + within-day
                                            #   breakout fade -- the semantics fit_ou_vwap() calibrates (sequential loop)
                                            # "linear" : reversion to a FIXED anchor (entry VWAP), no fade, one matmul.
                                            #   A STRONGER assumption (a fixed anchor can only converge by price moving:
                                            #   ~5x the drift of "dynamic" for the same half-life).  Not what the
                                            #   calibrator estimates; use only for a deliberate static-anchor view.
    dynamic_vwap: bool = True               # (dynamic mode only)
    breakout_z: float = 1.0
    breakout_sharpness: float = 4.0
    p_trend_day: float = 0.20               # default; override per call from your classifier
    trend_drift_sigma: float = 0.05         # trend drift per bar, in step-sigma

    # ---- OI walls (weakest-evidence component; keep effect small until validated) --
    wall_width_pct: float = 0.0025
    wall_drift_gamma: float = 0.15
    wall_vol_damp: float = 0.15
    wall_breach_ratio: float = 0.5          # pin fades 2x faster once the wall is breached

    # ---- implied-vol dynamics -------------------------------------------------
    skew_beta: float = -0.50                # d(ATM IV)/d ln S  (sticky-backbone)
    smile_slope: float = -0.40
    smile_curv: float = 4.00
    smile_width: float = 0.02               # bounded smile: linear wings (SVI-like)
    iv_noise_per_bar: float = 0.003
    iv_vol_beta: float = 0.25               # IV level response to the vol state
    iv_jump_beta: float = 0.0               # IV spike on down-jumps (enable after calibrating)
    iv_min: float = 0.04
    iv_max: float = 3.00
    risk_free: float = 0.06
    dividend_yield: float = 0.0

    # ---- execution frictions ----------------------------------------------------
    tick_size: float = 0.05
    min_premium: float = 0.05
    half_spread_floor_pct: float = 0.0005   # liquid ATM: ~1 tick on Rs 100
    exec_slippage_pct: float = 0.0010       # market/chase slippage beyond half-spread
    vol_spread_beta: float = 0.8            # spread widening per unit vol-state excess
    impact_pct_per_sqrt_lot: float = 0.0    # book-walking (irrelevant at 1-3 lots)
    sll_buffer_pct: float = 0.03            # SL-L limit sits this far below the trigger
    chase_slippage_pct: float = 0.010       # extra drag when a jump gaps through the limit
    limit_through_ticks: float = 1.0        # resting limit fills only if traded through

    # ---- trade lifecycle ("Gate 5") --------------------------------------------
    ratchet_be_trigger: float = 0.15
    ratchet_partial_trigger: float = 0.25
    partial_fraction: float = 0.50
    trail_sl_after_partial: float = 0.15
    stagnation_bars: int = 9                # 45 minutes
    stagnation_lo: float = -0.05
    stagnation_hi: float = 0.10
    time_stop_rolling: bool = True

    # ---- statutory friction (NSE options, rates in force 1-Apr-2026) --------------
    stt_sell_pct: float = 0.0015
    nse_txn_pct: float = 0.0003553
    sebi_pct: float = 0.000001
    stamp_buy_pct: float = 0.00003
    gst_pct: float = 0.18
    brokerage_per_order: float = 20.0
    sync_variance_clock: bool = True
    use_expiry_settle_tau: bool = True

    def __post_init__(self):
        if self.diffusion_df <= 2 or self.jump_df <= 2:
            raise ValueError("Student-t dof must be > 2")
        if not (0 < self.ratchet_be_trigger < self.ratchet_partial_trigger):
            raise ValueError("need 0 < be_trigger < partial_trigger")
        if not (2 <= self.eod_bar <= BARS_PER_DAY):
            raise ValueError("eod_bar must be in 2..75")
        if self.monitoring not in ("intrabar", "bar_close"):
            raise ValueError("monitoring must be 'intrabar' or 'bar_close'")
        if self.ou_mode not in ("linear", "dynamic"):
            raise ValueError("ou_mode must be 'linear' or 'dynamic'")
        if self.substeps < 1:
            raise ValueError("substeps >= 1")
        if not (0.0 <= self.vol_persistence < 1.0):
            raise ValueError("vol_persistence in [0,1)")
        if self.wall_vol_damp > 0.45:
            raise ValueError("wall_vol_damp <= 0.45")
        if not (self.ou_half_life_bars > 0.0):
            raise ValueError("ou_half_life_bars must be > 0 (use float('inf') to disable)")
        if not (0.0 < self.partial_fraction < 1.0):
            raise ValueError("partial_fraction must be in (0,1)")
        if not (0.0 <= self.jump_p_up <= 1.0):
            raise ValueError("jump_p_up must be in [0,1]")
        if not (self.iv_min > 0.0 and self.iv_max > self.iv_min):
            raise ValueError("need 0 < iv_min < iv_max")
        if min(self.half_spread_floor_pct, self.exec_slippage_pct, self.chase_slippage_pct) < 0.0:
            raise ValueError("execution friction parameters must be non-negative")


# --------------------------------------------------------------------------- #
# Variance profile (NSE U-curve prior; calibrate with desk_calibrate)
# --------------------------------------------------------------------------- #
_PROFILE_MIN = (0, 15, 45, 75, 135, 195, 255, 285, 315, 345, 360, 375)
_PROFILE_VOL = (2.3, 1.6, 1.2, 1.0, 0.8, 0.72, 0.8, 0.95, 1.1, 1.3, 1.45, 1.7)


def default_variance_profile() -> np.ndarray:
    t_mid = (np.arange(BARS_PER_DAY) + 0.5) * BAR_MINUTES
    vol = np.exp(np.interp(t_mid, _PROFILE_MIN, np.log(_PROFILE_VOL)))
    w = vol ** 2
    return w / w.sum()


# --------------------------------------------------------------------------- #
# Host-side maths (scalars; float64)
# `_ncdf`, `black76_price_py`, `implied_vol_black76` and `_t_mixer` are imported
# from simulator.mcuda so both engines share one implementation.
# --------------------------------------------------------------------------- #


def truncated_jump_moments(df: float, su: float, sd: float, pu: float, cap: float,
                           nmom: int = 4) -> List[float]:
    """Exact raw moments E[j^n], n=1..nmom, of the asymmetric Student-t jump
    j = +su*|T| (prob pu) / -sd*|T| (prob 1-pu), CLAMPED to [-cap, cap]
    (daily-sigma units).  Used for the exact Merton compensator and the exact
    jump variance share -- no untruncated-vs-clamped mismatch."""
    c = math.exp(math.lgamma((df + 1) / 2) - math.lgamma(df / 2)) / math.sqrt(df * math.pi)
    pdf = lambda t: c * (1.0 + t * t / df) ** (-(df + 1) / 2)      # Student-t density (vectorised)

    def branch(scale: float) -> List[float]:
        tcap = cap / scale
        t = np.linspace(0.0, tcap, 40001)
        f = 2.0 * pdf(t)
        tt = np.geomspace(tcap, 1e8, 40001)                         # tail mass beyond the cap
        tail = float(_trapz(2.0 * pdf(tt), tt))
        out = []
        for n in range(1, nmom + 1):
            body = float(_trapz((scale * t) ** n * f, t))
            out.append(body + (cap ** n) * tail)
        return out
    up, dn = branch(su), branch(sd)
    return [pu * up[n - 1] + (1 - pu) * ((-1.0) ** n) * dn[n - 1] for n in range(1, nmom + 1)]


def alpha_from_prob(p_fav: float, horizon_bars: int, entry_bar: int = 0,
                    variance_profile: Optional[np.ndarray] = None) -> float:
    """Map a CALIBRATED directional probability to the engine's alpha units
    (drift per bar in step-sigma units, applied for `horizon_bars` bars).
        P(favourable over horizon) = Phi( alpha * sum(s_k) / sqrt(sum(s_k^2)) ),
    s_k = bar vol.  p_fav = P(spot ends the horizon in the trade's favour)."""
    if not (0.0 < p_fav < 1.0):
        raise ValueError("p_fav in (0,1)")
    w = default_variance_profile() if variance_profile is None else np.asarray(variance_profile)
    s = np.sqrt(w[entry_bar: entry_bar + max(1, horizon_bars)])
    z = NormalDist().inv_cdf(p_fav)
    return float(z * math.sqrt(np.sum(s * s)) / np.sum(s))


def prob_from_alpha(alpha: float, horizon_bars: int, entry_bar: int = 0,
                    variance_profile: Optional[np.ndarray] = None) -> float:
    w = default_variance_profile() if variance_profile is None else np.asarray(variance_profile)
    s = np.sqrt(w[entry_bar: entry_bar + max(1, horizon_bars)])
    return NormalDist().cdf(alpha * float(np.sum(s)) / math.sqrt(float(np.sum(s * s))))


# --------------------------------------------------------------------------- #
# The engine
# --------------------------------------------------------------------------- #
class DeskEngine:
    """See module docstring.  One instance = one DeskConfig = one set of cached graphs."""

    def __init__(self, config: Optional[DeskConfig] = None, device: Optional[str] = None,
                 variance_profile: Optional[np.ndarray] = None,
                 iv_tod: Optional[np.ndarray] = None, max_cached_graphs: int = 4):
        self.cfg = config or DeskConfig()
        self.device = torch.device(device or ("cuda" if torch.cuda.is_available() else "cpu"))
        self.is_cuda = self.device.type == "cuda"
        P = self.cfg.n_paths
        if self.cfg.antithetic and P % 2:
            P += 1
        if self.cfg.antithetic and P % 4:
            P += 4 - P % 4                      # pairs split cleanly into selection / evaluation halves
        self.P = P
        self._intrabar = self.cfg.monitoring == "intrabar"
        self._m = self.cfg.substeps if self._intrabar else 1
        self._use_graph = bool(self.cfg.use_cuda_graph and self.is_cuda)
        self._max_graphs = max_cached_graphs
        self._graphs: Dict[tuple, dict] = {}
        self._stat_names: List[str] = []
        self._dtau = BAR_MINUTES / CAL_YEAR_MINUTES
        self._host_sp = torch.zeros(_N_SP, dtype=torch.float32, pin_memory=self.is_cuda)
        self._host_cps: Dict[int, torch.Tensor] = {}
        self._derive_constants()
        self.set_variance_profile(variance_profile)
        self.set_iv_tod(iv_tod)
        self._keep_debug = False
        self._debug: Dict[str, torch.Tensor] = {}

    # ----------------------------------------------------------------- setup
    def _derive_constants(self) -> None:
        c, dev, f32 = self.cfg, self.device, torch.float32
        self._M = truncated_jump_moments(c.jump_df, c.jump_scale_up, c.jump_scale_dn,
                                         c.jump_p_up, c.jump_cap_sigma)
        jvs = c.jump_intensity_per_day * self._M[1]          # exact (truncated) jump variance share
        if jvs >= 0.8:
            raise ValueError(f"jump variance share {jvs:.2f} >= 0.8; lower intensity/scales")
        self._jump_var_share = jvs
        self._sqrt1mj = math.sqrt(1.0 - jvs)
        self._eps_norm = math.sqrt((c.diffusion_df - 2.0) / c.diffusion_df)
        hl = c.ou_half_life_bars
        self._kappa = 0.0 if not math.isfinite(hl) else 1.0 - math.exp(-math.log(2.0) / hl)
        self._ou_on = self._kappa > 0.0
        self._force_loop = False                     # tests: force the sequential path
        # AR(1) log-vol state:  ell_k = phi*ell_{k-1} + nu*sqrt(1-phi^2)*z_k   (k = bars after entry)
        phi, nu = c.vol_persistence, c.volvol
        n = BARS_PER_DAY
        idx = np.arange(n)
        lag = idx[:, None] - idx[None, :]
        L = np.where(lag >= 0, (phi ** np.clip(lag, 0, None)) * nu * math.sqrt(1 - phi * phi), 0.0)
        self._Lmat = torch.tensor(L, dtype=f32, device=dev)                       # [75,75]
        self._phik = torch.tensor(phi ** (idx + 1.0), dtype=f32, device=dev)      # phi^k, k=1..75
        self._nrm = torch.tensor(nu * nu * (1.0 - phi ** (2.0 * (idx + 1.0))), dtype=f32, device=dev)
        # small constant tensors (must exist BEFORE graph capture: no H2D copies inside capture)
        self._sgnw = torch.tensor([[1.0, -1.0]], dtype=f32, device=dev)
        a_ou = 1.0 - self._kappa                                                   # linear OU: y_k = a y_{k-1} + kappa*L + g_k
        self._Tou = torch.tensor(np.where(lag >= 0, a_ou ** np.clip(lag, 0, None), 0.0), dtype=f32, device=dev)
        m = self._m
        self._frac = torch.arange(1, m + 1, dtype=f32, device=dev) / m            # (j+1)/m
        self._jidx = torch.arange(m, dtype=f32, device=dev)                       # j
        self._dec = torch.arange(7, device=dev).unsqueeze(1)

    def set_variance_profile(self, w: Optional[np.ndarray] = None) -> None:
        w = default_variance_profile() if w is None else np.asarray(w, np.float64)
        if w.shape != (BARS_PER_DAY,) or (w <= 0).any():
            raise ValueError("variance profile must be 75 positive numbers")
        w = w / w.sum()
        self._w_np = w
        vol_w = np.sqrt(w)
        self._vol_w_np = vol_w / vol_w.mean()                                     # VWAP volume proxy
        self._w = torch.tensor(w, dtype=torch.float32, device=self.device)
        self._sqrt_w = torch.sqrt(self._w)
        self._graphs.clear()

    def set_iv_tod(self, tod: Optional[np.ndarray] = None) -> None:
        """Multiplicative intraday IV shape over bar nodes 0..75 (default flat).  The engine
        uses tod[entry+k]/tod[entry]; calibrate with desk_calibrate.fit_iv_tod()."""
        t = np.ones(BARS_PER_DAY + 1) if tod is None else np.asarray(tod, np.float64)
        if t.shape != (BARS_PER_DAY + 1,) or (t <= 0).any():
            raise ValueError("iv_tod must be 76 positive numbers (bar nodes 0..75)")
        self._tod_np = t
        self._tod = torch.tensor(t, dtype=torch.float32, device=self.device)
        self._graphs.clear()

    def _clear_graphs(self) -> None:
        if self._graphs and self.is_cuda:
            torch.cuda.synchronize()
        self._graphs.clear()

    def release(self) -> None:
        """Synchronizes CUDA and drops captured graph pools / staging buffers."""
        try:
            self._clear_graphs()
        except Exception:
            self._graphs.clear()
        if hasattr(self, "_debug"):
            self._debug.clear()
        if hasattr(self, "_host_cps"):
            self._host_cps.clear()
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

    # ------------------------------------------------------------ spot stage
    @torch.no_grad()
    def _spot_stage(self, sp: torch.Tensor, entry_bar: int, K: int,
                    walls: bool = True) -> Dict[str, torch.Tensor]:
        """Spot paths in DISPLACEMENT coordinates y = ln(S/S0) (fp32-safe), bar nodes +
        (intrabar) an exact Brownian-bridge refinement with per-sub-interval extremes.

        The 69-step sequential loop exists ONLY for state-dependent effects (VWAP reversion, OI walls).
        With both off the increments do not depend on the path, so Y is a single cumsum (fast path).
        `walls` is a STRUCTURAL flag (baked into the CUDA graph)."""
        c, dev, P, f32 = self.cfg, self.device, self.P, torch.float32
        (s0, dvol, vwap0, cwall, pwall, coi, poi, alpha0, alpha_h, p_trend, tbias, ell0) = sp.unbind(0)
        sl = slice(entry_bar, entry_bar + K)
        sqrt_w = self._sqrt_w[sl].unsqueeze(1)                                     # [K,1]
        w = self._w[sl].unsqueeze(1)
        kk = torch.arange(1, K + 1, device=dev, dtype=f32).unsqueeze(1)           # bars 1..K

        # --- 1. diffusion shocks: Student-t scale mixture, antithetic pairs share the mixer
        n_gen = P // 2 if c.antithetic else P
        mixer = _t_mixer((K, n_gen), c.diffusion_df, dev) * self._eps_norm        # sqrt(M_k), E[M]=1
        z = torch.randn(K, n_gen, device=dev)
        if c.antithetic:
            mixer = torch.cat([mixer, mixer], 1)
            eps = torch.cat([z, -z], 1) * mixer
        else:
            eps = z * mixer
        msq = mixer * mixer                                                        # conditional variance mult.

        # --- 2. volatility state (AR(1) in log vol via one [K,K]@[K,P] matmul) + day-level scale
        ell = self._Lmat[:K, :K] @ torch.randn(K, P, device=dev) + self._phik[:K].unsqueeze(1) * ell0
        nrm = self._nrm[:K].unsqueeze(1)
        vm = torch.exp(ell - nrm)                                                  # E[vm^2]=1 when ell0=0
        pscale = torch.exp(c.vol_uncertainty * torch.randn(1, P, device=dev) - c.vol_uncertainty ** 2)
        sig_step = pscale * sqrt_w * (dvol * self._sqrt1mj) * vm                   # [K,P] diffusion step vol
        ell_full = torch.cat([ell0 + torch.zeros(1, P, device=dev), ell], 0)       # [K+1,P]
        vm_full = torch.cat([torch.exp(ell0) + torch.zeros(1, P, device=dev), vm], 0)

        # --- 3. jumps: Cox process (intensity follows the vol state), exact truncated compensator
        bJ = c.jump_vol_beta
        lam = c.jump_intensity_per_day * w * torch.exp(bJ * ell - 0.5 * bJ * bJ * nrm)
        pj = 1.0 - torch.exp(-lam)
        jm = (torch.rand(K, P, device=dev) < pj).to(f32)
        up = torch.rand(K, P, device=dev) < c.jump_p_up
        tj = torch.randn(K, P, device=dev).abs() * _t_mixer((K, P), c.jump_df, dev)
        jump_u = (jm * torch.where(up, c.jump_scale_up, -c.jump_scale_dn) * tj).clamp(
            -c.jump_cap_sigma, c.jump_cap_sigma)
        Jraw = jump_u * dvol                                                       # actual jump (log-return)
        M1, M2, M3, M4 = self._M
        kap = dvol * M1 + 0.5 * dvol ** 2 * M2 + dvol ** 3 * M3 / 6.0 + dvol ** 4 * M4 / 24.0   # E[e^J-1]
        jumps_c = Jraw - pj * kap                                                  # martingale-compensated

        # --- 4. regime + explicit alpha (NO hidden drift: tbias=0 => symmetric trend direction)
        trend = (torch.rand(P, device=dev) < p_trend).to(f32)
        p_dir = 0.5 + 0.5 * tbias
        dirn = torch.where(torch.rand(P, device=dev) < p_dir, 1.0, -1.0)
        alpha_k = alpha0 * (kk <= alpha_h).to(f32)                                 # [K,1] drift in step-sigma
        tdr = (trend * dirn * c.trend_drift_sigma).unsqueeze(0) + alpha_k          # [K,P]

        # --- 5. IV level factor (noise + vol-state response + optional down-jump spike)
        ivn = torch.cumsum(torch.randn(K, P, device=dev) * c.iv_noise_per_bar, 0) \
            - 0.5 * c.iv_noise_per_bar ** 2 * kk
        lniv = ivn + c.iv_vol_beta * (ell - ell0)
        if c.iv_jump_beta != 0.0:
            lniv = lniv + c.iv_jump_beta * torch.cumsum((-jump_u).clamp_min(0.0), 0)
        lniv_full = torch.cat([torch.zeros(1, P, device=dev), lniv], 0)            # [K+1,P]

        # --- 6. spot recursion
        loop = walls or self._force_loop or (self._ou_on and c.ou_mode == "dynamic")
        if not loop:                                                              # FAST PATH: no loop
            g = jumps_c + tdr * sig_step + sig_step * eps - 0.5 * sig_step * sig_step
            if self._ou_on:                                                       # linear OU to the entry VWAP (range days)
                Lv = torch.log(vwap0 / s0)
                Yr = self._Tou[:K, :K] @ (g + self._kappa * Lv)                    # Toeplitz solve = ONE matmul
                Ys = torch.where((trend > 0.5).unsqueeze(0), torch.cumsum(g, 0), Yr)   # trend days: no reversion
            else:
                Ys = torch.cumsum(g, 0)
            Y = torch.cat([torch.zeros(1, P, device=dev), Ys], 0)
            SK = sig_step
        else:
            if walls:
                lnw = torch.stack([torch.log(cwall / s0), torch.log(pwall / s0)]).unsqueeze(0)    # [1,2]
                inv_n = 1.0 / c.wall_width_pct
                inv_p = inv_n / c.wall_breach_ratio
                gam, dmp = c.wall_drift_gamma, c.wall_vol_damp
                Mw = torch.stack([torch.stack([-gam * coi, dmp * coi]),                    # call wall pushes DOWN
                                  torch.stack([gam * poi, dmp * poi])])                    # put wall pushes UP
            ou_on = self._ou_on
            dyn = c.dynamic_vwap and ou_on and c.ou_mode == "dynamic"
            if ou_on:
                kmr = (1.0 - trend) * self._kappa                                      # OU only on range days
                vw = self._vol_w_np
                w_prior = max(float(vw[:entry_bar].sum()), float(vw[entry_bar]))
                wk = vw[sl]
                cum = w_prior + np.cumsum(wk)
                a_k = ((cum - wk) / cum).tolist()
                b_k = (wk / cum).tolist()
                vwr = vwap0 / s0 + torch.zeros(P, device=dev)                          # VWAP / S0
                lv0 = torch.log(vwap0 / s0)
                c_dev = -c.breakout_sharpness / dvol
                b_dev = c.breakout_sharpness * c.breakout_z
            y = torch.zeros(P, device=dev)
            ys, sks = [y], []
            for k in range(K):
                if ou_on:
                    d = (y - torch.log(vwr)) if dyn else (y - lv0)                     # ln(S/VWAP)
                    w_ou = torch.sigmoid(torch.abs(d) * c_dev + b_dev)                 # ->0 in breakout
                    dx = torch.addcmul(jumps_c[k], kmr * w_ou, d, value=-1.0)          # OU pull + jumps
                else:
                    dx = jumps_c[k]
                if walls:
                    u = (y.unsqueeze(1) - lnw) * self._sgnw                            # >0: wall breached
                    zz = u * torch.where(u > 0, inv_p, inv_n)
                    kern = zz.square_().mul_(-0.5).exp_()                              # [P,2] proximity
                    wm = kern @ Mw                                                     # (pin drift, vol damp)
                    sk = sig_step[k] * (1.0 - wm[:, 1])
                    dx = torch.addcmul(dx, wm[:, 0] + tdr[k], sk)                      # pin + trend + alpha
                else:
                    sk = sig_step[k]
                    dx = torch.addcmul(dx, tdr[k], sk)                                 # trend + alpha
                dx = torch.addcmul(dx, sk, eps[k])                                     # diffusion
                dx = torch.addcmul(dx, sk, sk, value=-0.5)                             # Ito
                y = y + dx
                ys.append(y)
                sks.append(sk)
                if dyn:
                    vwr = torch.add(vwr * a_k[k], torch.exp(y), alpha=b_k[k])
            Y = torch.stack(ys, 0)                                                     # [K+1,P]
            SK = torch.stack(sks, 0)                                                   # [K,P]
        out: Dict[str, torch.Tensor] = {"Y": Y, "lniv": lniv_full, "vm": vm_full, "ell": ell_full,
                                        "Jraw": Jraw}
        if not self._intrabar:
            return out

        # --- 7. exact Brownian-bridge refinement inside every bar (post-loop, fully vectorised)
        m = self._m
        N = K * m
        D = Y[1:] - Y[:-1] - Jraw                                                  # diffusive+drift part
        vbar = SK * SK * msq                                                       # conditional bar variance
        sd_sub = torch.sqrt(vbar / m).unsqueeze(1)                                 # [K,1,P]
        Wc = torch.cumsum(torch.randn(K, m, P, device=dev) * sd_sub, 1)
        frac = self._frac.view(1, m, 1)
        Dd = frac * D.unsqueeze(1) + (Wc - frac * Wc[:, m - 1:m, :])               # bridged diffusive path
        Dprev = torch.cat([torch.zeros(K, 1, P, device=dev), Dd[:, :-1, :]], 1)
        delta = Dd - Dprev                                                         # diffusive increments
        u0 = torch.floor(torch.rand(K, P, device=dev) * m).clamp_max(m - 1.0)      # jump lands at END of sub-int u0
        jidx = self._jidx.view(1, m, 1)
        after = (jidx >= u0.unsqueeze(1)).to(f32)
        Ysub = Y[:-1].unsqueeze(1) + Dd + after * Jraw.unsqueeze(1)                # [K,m,P] sub-interval closes
        A = torch.cat([Y[:-1].unsqueeze(1), Ysub[:, :-1, :]], 1)                   # sub-interval starts
        ssum = 2.0 * A + delta                                                     # start + pre-jump end
        v_sub = (vbar / m).unsqueeze(1)
        ul = torch.rand(K, m, P, device=dev).clamp(1e-12, 1.0)
        uh = torch.rand(K, m, P, device=dev).clamp(1e-12, 1.0)
        rad_lo = torch.sqrt((delta * delta - 2.0 * v_sub * torch.log(ul)).clamp_min(0.0))
        rad_hi = torch.sqrt((delta * delta - 2.0 * v_sub * torch.log(uh)).clamp_min(0.0))
        Ylo = torch.minimum(0.5 * (ssum - rad_lo), Ysub)                           # exact bridge extremes
        Yhi = torch.maximum(0.5 * (ssum + rad_hi), Ysub)
        jf = (jidx == u0.unsqueeze(1)) & (Jraw != 0).unsqueeze(1)
        out.update(Ysub=Ysub.reshape(N, P), Ylo=Ylo.reshape(N, P), Yhi=Yhi.reshape(N, P),
                   jf=jf.reshape(N, P))
        return out

    # --------------------------------------------------------- option pricing
    def _smile(self, m: torch.Tensor) -> torch.Tensor:
        c = self.cfg
        w = c.smile_width
        return c.smile_slope * m + (2.0 * c.smile_curv * w) * (torch.sqrt(m * m + w * w) - w)

    def _dsmile(self, m: torch.Tensor) -> torch.Tensor:
        c = self.cfg
        w = c.smile_width
        return c.smile_slope + (2.0 * c.smile_curv * w) * m / torch.sqrt(m * m + w * w)

    def _b76(self, y, tau, ivf, s0, strike, phi, iv0, mk0, sm0, greeks: bool = False):
        """Exact Black-76 premium (and optionally Greeks) at displacement y=ln(S/S0), calendar
        time-to-expiry tau (years) and IV factor ivf.  IV = (iv0 + beta*y + smile(m) - smile(m0))*ivf
        with m = ln(K/F): sticky-backbone skew + bounded smile riding the moneyness."""
        c = self.cfg
        r, q = c.risk_free, c.dividend_yield
        carry = r - q
        sqrt_tau = torch.sqrt(tau)
        m = mk0 - carry * tau - y                                   # ln(K/F)
        sig_raw = (iv0 + c.skew_beta * y + self._smile(m) - sm0) * ivf
        sig = sig_raw.clamp(c.iv_min, c.iv_max)
        vs = sig * sqrt_tau
        d1 = (0.5 * sig * sig * tau - m) / vs
        d2 = d1 - vs
        S = s0 * torch.exp(y)
        F = S * torch.exp(carry * tau)
        disc = torch.exp(-r * tau)
        c1 = torch.special.ndtr(phi * d1)
        c2 = torch.special.ndtr(phi * d2)
        raw = disc * phi * (F * c1 - strike * c2)
        prem = raw.clamp_min(c.min_premium)
        if not greeks:
            return prem
        nd1 = torch.exp(-0.5 * d1 * d1) / _SQRT_2PI
        eq = torch.exp(-q * tau)
        delta = phi * eq * c1
        gamma = eq * nd1 / (S * vs)
        vega = disc * F * nd1 * sqrt_tau                            # per 1.00 vol
        # spot-forward theta (S fixed, F = S e^{(r-q)tau} evolving): Black-76 futures theta
        # MINUS the carry term  delta*(r-q)*S   [fixes the v1/APEX-audit bug]
        theta_yr = r * raw - disc * F * nd1 * sig / (2.0 * sqrt_tau) - delta * carry * S
        in_b = ((sig_raw > c.iv_min) & (sig_raw < c.iv_max)).to(torch.float32)
        dsig_dy = in_b * ivf * (c.skew_beta - self._dsmile(m))      # ivf- and clamp-aware
        shadow = delta + vega * dsig_dy / S
        return {"prem": prem, "delta": delta, "gamma": gamma, "vega": vega,
                "theta5": theta_yr * self._dtau, "shadow": shadow, "sig": sig}

    # ------------------------------------------------------- contract stage
    @torch.no_grad()
    def _contract_stage(self, pack: Dict[str, torch.Tensor], sp: torch.Tensor, cp: torch.Tensor,
                        entry_bar: int, K: int) -> Dict[str, torch.Tensor]:
        c, dev, P, f32, f64 = self.cfg, self.device, self.P, torch.float32, torch.float64
        s0 = sp[_S_S0]
        strike, phi, tau0, iv0, tgt, slp, qty, qpart, wexit, lots = cp.unbind(0)
        carry = c.risk_free - c.dividend_yield
        Y, lniv, vm = pack["Y"], pack["lniv"], pack["vm"]
        w_sl = self._w[entry_bar : entry_bar + K]
        tau_n, _ = build_session_tau_grid(
            tau0,
            w_sl,
            self._dtau,
            K,
            sync_variance_clock=bool(c.sync_variance_clock),
            use_expiry_settle_tau=bool(c.use_expiry_settle_tau),
        )
        tod = self._tod[entry_bar: entry_bar + K + 1]
        tod_n = (tod / tod[0]).unsqueeze(1)                                         # [K+1,1]
        ivf_n = torch.exp(lniv) * tod_n                                             # [K+1,P]
        mk0 = torch.log(strike / s0)
        sm0 = self._smile(mk0 - carry * tau_n[0, 0])

        # ---- bar-node pricing with Greeks (exact)
        g = self._b76(Y, tau_n, ivf_n, s0, strike, phi, iv0, mk0, sm0, greeks=True)
        prem_n = g["prem"]                                                          # [K+1,P]
        hs_n = (c.tick_size / (2.0 * prem_n)).clamp_min(c.half_spread_floor_pct) \
            * (1.0 + c.vol_spread_beta * (vm - 1.0).clamp_min(0.0))                 # half-spread fraction
        slip = c.exec_slippage_pct + c.impact_pct_per_sqrt_lot * torch.sqrt((lots - 1.0).clamp_min(0.0))
        e_mid = prem_n[0, 0]
        e_fill = e_mid * (1.0 + hs_n[0, 0] + slip)                                  # pay the ask + slippage
        y_w = torch.log(wexit / s0)                                                 # wall in displacement coords

        # ---- sub-grid: exact repricing of adverse / favourable extremes of every sub-interval
        if self._intrabar:
            m = self._m
            N = K * m
            Ylo, Yhi = pack["Ylo"], pack["Yhi"]
            y_adv = torch.where(phi > 0, Ylo, Yhi)
            y_fav = torch.where(phi > 0, Yhi, Ylo)
            hit_wall = (phi * (y_fav - y_w)) >= 0.0                                 # wall touched in sub-interval
            y_fav_eff = torch.where(phi > 0, torch.minimum(y_fav, y_w), torch.maximum(y_fav, y_w))
            jmid = ((self._jidx + 0.5) / m).view(1, m, 1)
            tsub = ((1.0 - jmid) * tau_n[:-1].unsqueeze(1) + jmid * tau_n[1:].unsqueeze(1)).clamp_min(1e-7)  # [K,m,1]
            dL = (lniv[1:] - lniv[:-1]).unsqueeze(1)
            lsub = lniv[:-1].unsqueeze(1) + jmid * dL
            todl = tod_n[:-1].unsqueeze(1) + jmid * (tod_n[1:] - tod_n[:-1]).unsqueeze(1)
            ivf_s = torch.exp(lsub) * todl                                          # [K,m,P]
            Pa = self._b76(y_adv.view(K, m, P), tsub, ivf_s, s0, strike, phi, iv0, mk0, sm0)
            Pf = self._b76(y_fav_eff.view(K, m, P), tsub, ivf_s, s0, strike, phi, iv0, mk0, sm0)
            Pa, Pf = Pa.reshape(N, P), Pf.reshape(N, P)
            jf = pack["jf"]
        else:
            Pa = Pf = prem_n[1:]
            hit_wall = (phi * (Y[1:] - y_w)) >= 0.0
            jf = None

        lc = self._lifecycle(Pa, Pf, hit_wall, jf, prem_n, hs_n[1:], e_fill, slip, phi, tgt, slp,
                             qty, qpart)

        # ---- Greek attribution on LIVE quantity (bar level)
        bidx = torch.arange(K, device=dev).unsqueeze(1)
        held = (bidx <= lc["exit_bar"].unsqueeze(0)).to(f32)
        live = qty - lc["q1"].to(f32) * (bidx > lc["k2_bar"].unsqueeze(0)).to(f32)
        sig_n = g["sig"]
        theta_pnl = (g["theta5"][:K] * held * live).sum(0)
        vega_pnl = (g["vega"][:K] * (sig_n[1:] - sig_n[:K]) * held * live).sum(0)

        stats = self._stats(lc, e_mid, e_fill, qty, g, theta_pnl, vega_pnl)
        out = {"stats": stats, "net": lc["net"], "reason": lc["reason"], "exit_idx": lc["exit_idx"],
               "prem": prem_n, "Y": Y}
        if self._keep_debug:
            self._debug = {"Pa": Pa, "Pf": Pf, "hit_wall": hit_wall, "prem_n": prem_n, "g": g,
                           "e_fill": e_fill, "lc": lc, "Y": Y, "pack": pack}
        return out

    # ----------------------------------------------------------- lifecycle
    @torch.no_grad()
    def _lifecycle(self, Pa, Pf, hit_wall, jf, prem_n, hs_bar, e_fill, slip, phi, tgt, slp,
                   qty, qpart) -> Dict[str, torch.Tensor]:
        """Gate-5 ratchet / SL-L stops / resting limits / stagnation stop / EOD + statutory
        friction, on [N,P] sub-interval extremes (N = bars * m).  Event order inside a
        sub-interval is conservative: adverse before favourable."""
        c, dev, f32, f64 = self.cfg, Pa.device, torch.float32, torch.float64
        N, P = Pa.shape
        m = self._m
        K = N // m
        intr = self._intrabar
        r1, r2 = c.ratchet_be_trigger, c.ratchet_partial_trigger
        off = (c.limit_through_ticks * c.tick_size / e_fill) if intr else 0.0
        ga = Pa / e_fill - 1.0
        gf = Pf / e_fill - 1.0
        cm = torch.cummax(gf, 0).values                                             # running favourable max
        mprev = torch.cat([torch.full((1, P), _NEG, device=dev), cm[:-1]], 0)       # stage uses PAST sub-steps only
        L = torch.where(mprev >= r2, c.trail_sl_after_partial, torch.where(mprev >= r1, 0.0, -slp))
        idx = torch.arange(N, device=dev).unsqueeze(1)
        hit_stop = ga <= L                                                          # SL-L trigger touched
        hit_tgt = gf >= (tgt + off)                                                 # resting limit traded through
        # stagnation stop: evaluated on bar-CLOSE gains (executor polls the clock, not ticks)
        gb = prem_n[1:] / e_fill - 1.0                                              # [K,P]
        cm_bar = cm.view(K, m, P)[:, m - 1, :]
        bno = torch.arange(1, K + 1, device=dev).unsqueeze(1)
        tsm = (bno >= c.stagnation_bars) if c.time_stop_rolling else (bno == c.stagnation_bars)
        band = (gb >= c.stagnation_lo) & (gb <= c.stagnation_hi)
        ht_bar = tsm & band & (cm_bar < r2)
        hit_time = torch.cat([torch.zeros(K, m - 1, P, dtype=torch.bool, device=dev),
                              ht_bar.unsqueeze(1)], 1).reshape(N, P)
        ev = hit_stop | hit_tgt | hit_wall | hit_time | (idx == (N - 1))
        cs = ev.to(torch.int32).cumsum(0)
        exit_idx = (cs == 0).sum(0)                                                 # first event, [P]
        ix = exit_idx.unsqueeze(0)
        gat = lambda t: t.gather(0, ix).squeeze(0)
        ga_x, gf_x, L_x, mp_x = gat(ga), gat(gf), gat(L), gat(mprev)
        Pa_x, Pf_x = gat(Pa), gat(Pf)
        hw_x = gat(hit_wall.to(torch.int8)).bool()
        ht_x = gat(hit_time.to(torch.int8)).bool()
        jf_x = gat(jf.to(torch.int8)).bool() if intr else torch.zeros_like(hw_x)

        f_stop = ga_x <= L_x                                                        # priority: stop >
        f_tgt = (~f_stop) & (gf_x >= (tgt + off))                                   # target >
        f_wall = (~f_stop) & (~f_tgt) & hw_x                                        # wall >
        f_time = (~f_stop) & (~f_tgt) & (~f_wall) & ht_x                            # time > eod
        stage = torch.where(mp_x >= r2, 2, torch.where(mp_x >= r1, 1, 0))
        reason = torch.full((P,), EOD_EXIT, dtype=torch.int64, device=dev)
        reason = torch.where(f_time, TIME_STOP, reason)
        reason = torch.where(f_wall, WALL_EXIT, reason)
        reason = torch.where(f_tgt, TARGET, reason)
        reason = torch.where(f_stop, stage, reason)                                 # HARD / BE / TRAIL

        # ---- fills
        b_x = exit_idx // m                                                         # bar of exit (0-based)
        hs_x = hs_bar.gather(0, b_x.unsqueeze(0)).squeeze(0)
        pb_x = prem_n.gather(0, (b_x + 1).unsqueeze(0)).squeeze(0)                  # node premium at bar close
        mk = 1.0 - hs_x - slip
        p_mkt = pb_x * mk
        if intr:
            T = e_fill * (1.0 + L_x)                                                # SL-L trigger price
            gap = jf_x & (ga_x < (L_x - c.sll_buffer_pct))                          # jump through the LIMIT
            p_stop = torch.where(gap, Pa_x * (mk - c.chase_slippage_pct), T * mk)
            p_tgt = e_fill * (1.0 + tgt)                                            # resting limit, no slippage
            p_wall = Pf_x * mk                                                      # premium AT the wall
        else:
            p_stop = p_tgt = p_wall = p_mkt                                         # polled: market at the close
        exit_px = torch.where(f_stop, p_stop, torch.where(f_tgt, p_tgt,
                              torch.where(f_wall, p_wall, p_mkt))).clamp_min(c.min_premium)

        # ---- partial booking at +25% (whole lots; blocked if stopped in the same sub-interval)
        k2 = (cm < (r2 + off)).sum(0)                                               # first sub-step with max >= thr
        booked = (qpart > 0) & (k2 < N) & ((k2 < exit_idx) | ((k2 == exit_idx) & (~f_stop)))
        k2c = k2.clamp_max(N - 1)
        if intr:
            p_part = e_fill * (1.0 + r2)
        else:
            hs2 = hs_bar.gather(0, (k2c // m).unsqueeze(0)).squeeze(0)
            p_part = Pf.gather(0, k2c.unsqueeze(0)).squeeze(0) * (1.0 - hs2 - slip)

        # ---- P&L and statutory ledger in float64
        bk = booked.to(f64)
        q1 = qpart.to(f64) * bk
        q2 = qty.to(f64) - q1
        buy = qty.to(f64) * e_fill.to(f64)
        sell = q1 * p_part.to(f64) + q2 * exit_px.to(f64)
        gross = sell - buy
        brk = c.brokerage_per_order * (2.0 + bk)
        turn = buy + sell
        txn = c.nse_txn_pct * turn
        sebi = c.sebi_pct * turn
        stt = c.stt_sell_pct * sell
        stamp = c.stamp_buy_pct * buy
        gst = c.gst_pct * (brk + txn + sebi)
        cost = brk + txn + sebi + stt + stamp + gst
        g_bar_x = pb_x / e_fill - 1.0
        wick = f_stop & (g_bar_x > L_x) if intr else torch.zeros_like(f_stop)
        return {"net": gross - cost, "gross": gross, "cost": cost, "reason": reason,
                "exit_idx": exit_idx, "exit_bar": b_x, "k2_bar": k2c // m, "q1": q1, "booked": bk,
                "brk": brk, "txn": txn, "sebi": sebi, "stt": stt, "stamp": stamp, "gst": gst,
                "exit_px": exit_px, "wick": wick, "gap": (f_stop & jf_x & (ga_x < (L_x - c.sll_buffer_pct))),
                "buy": buy}

    # ------------------------------------------------------------ statistics
    def _stats(self, lc, e_mid, e_fill, qty, g, theta_pnl, vega_pnl) -> torch.Tensor:
        c, dev, P, f32, f64 = self.cfg, self.device, self.P, torch.float32, torch.float64
        net = lc["net"]
        reason = lc["reason"]
        pairs = (0.5 * (net[: P // 2] + net[P // 2:])) if c.antithetic else net      # antithetic pair means
        npair = pairs.numel()
        h = npair // 2
        pA, pB = pairs[:h], pairs[h:]
        win = net > 0
        gp = net.clamp_min(0.0).sum()
        gl = (-net).clamp_min(0.0).sum()
        n_win = win.to(f64).sum()
        n_loss = (net < 0).to(f64).sum()
        avg_win = gp / n_win.clamp_min(1.0)
        avg_loss = gl / n_loss.clamp_min(1.0)
        onehot = (reason.unsqueeze(0) == self._dec).to(f64).mean(1)
        srt = torch.sort(net).values
        n_tail = max(1, int(P * 0.05))
        named = [(f"p_{n}", onehot[i]) for i, n in enumerate(REASON_NAMES)] + [
            ("expected_value_inr", net.mean()),
            ("ev_se_inr", pairs.std() / math.sqrt(npair)),
            ("ev_gross_inr", lc["gross"].mean()),
            ("avg_total_cost_inr", lc["cost"].mean()),
            ("pnl_std_inr", net.std()),
            ("profit_factor", gp / gl.clamp_min(1e-9)),
            ("win_loss_ratio", avg_win / avg_loss.clamp_min(1e-9)),
            ("win_rate", win.to(f64).mean()),
            ("avg_win_inr", avg_win),
            ("avg_loss_inr", avg_loss),
            ("cvar5_inr", srt[:n_tail].mean()),
            ("worst_inr", srt[0]),
            ("best_inr", srt[-1]),
            ("avg_hold_minutes", (lc["exit_idx"].to(f64) + 1.0).mean() * (BAR_MINUTES / self._m)),
            ("p_partial_booked", lc["booked"].mean()),
            ("p_wick_stop", lc["wick"].to(f64).mean()),
            ("p_gap_through_stop", lc["gap"].to(f64).mean()),
            ("entry_premium", e_mid.to(f64)),
            ("entry_fill", e_fill.to(f64)),
            ("capital_required_inr", (qty * e_fill).to(f64)),
            ("entry_delta", g["delta"][0, 0].to(f64)),
            ("entry_shadow_delta", g["shadow"][0, 0].to(f64)),
            ("entry_gamma", g["gamma"][0, 0].to(f64)),
            ("entry_vega_per_vol_pt", (g["vega"][0, 0] * 0.01).to(f64)),
            ("entry_theta_per_5min", g["theta5"][0, 0].to(f64)),
            ("mean_theta_pnl_inr", theta_pnl.mean().to(f64)),
            ("mean_vega_pnl_inr", vega_pnl.mean().to(f64)),
            ("cost_brokerage_inr", lc["brk"].mean()),
            ("cost_stt_inr", lc["stt"].mean()),
            ("cost_nse_txn_inr", lc["txn"].mean()),
            ("cost_sebi_stamp_inr", (lc["sebi"] + lc["stamp"]).mean()),
            ("cost_gst_inr", lc["gst"].mean()),
            ("ev_sel_inr", pA.mean()), ("ev_sel_se_inr", pA.std() / math.sqrt(h)),   # selection half
            ("ev_oos_inr", pB.mean()), ("ev_oos_se_inr", pB.std() / math.sqrt(h)),   # evaluation half
        ]
        self._stat_names = [n for n, _ in named]
        return torch.stack([t.to(f64) for _, t in named])

    # ------------------------------------------------------------- pipeline
    @torch.no_grad()
    def _pipeline(self, sp: torch.Tensor, cps: torch.Tensor, entry_bar: int, K: int,
                  Nc: int, walls: bool) -> Dict[str, torch.Tensor]:
        pack = self._spot_stage(sp, entry_bar, K, walls)                 # spot paths generated ONCE ...
        stats, nets, reasons = [], [], []
        first = None
        for j in range(Nc):                                       # ... and shared by every contract (CRN)
            r = self._contract_stage(pack, sp, cps[j], entry_bar, K)
            stats.append(r["stats"])
            nets.append(r["net"])
            reasons.append(r["reason"])
            if j == 0:
                first = r
        return {"stats": torch.stack(stats), "net": torch.stack(nets), "reason": torch.stack(reasons),
                "Y": first["Y"], "prem": first["prem"], "exit_idx": first["exit_idx"]}

    def _get_runner(self, entry_bar: int, K: int, Nc: int, walls: bool, host_sp, host_cps) -> dict:
        key = (entry_bar, K, Nc, walls)
        ent = self._graphs.get(key)
        if ent is not None:
            return ent
        sp = torch.empty(_N_SP, dtype=torch.float32, device=self.device)
        cps = torch.empty(Nc, _N_CP, dtype=torch.float32, device=self.device)
        sp.copy_(host_sp)
        cps.copy_(host_cps)
        ent = {"sp": sp, "cps": cps, "graph": None, "out": None}
        if self._use_graph:
            saved_cpu_rng = torch.get_rng_state()
            saved_cuda_rng = torch.cuda.get_rng_state(self.device)
            try:
                side = torch.cuda.Stream()
                side.wait_stream(torch.cuda.current_stream())
                with torch.cuda.stream(side):                                  # warm-up outside capture
                    for _ in range(3):
                        self._pipeline(sp, cps, entry_bar, K, Nc, walls)
                torch.cuda.current_stream().wait_stream(side)
                torch.cuda.synchronize()
                # Warm-up and capture draw from the global RNG. Restore it so a seeded
                # call is reproducible whether the graph is new or already cached.
                torch.set_rng_state(saved_cpu_rng)
                torch.cuda.set_rng_state(saved_cuda_rng, self.device)
                graph = torch.cuda.CUDAGraph()
                with torch.cuda.graph(graph):
                    out = self._pipeline(sp, cps, entry_bar, K, Nc, walls)
                ent["graph"], ent["out"] = graph, out
            except Exception as exc:                                           # pragma: no cover
                warnings.warn(f"CUDA-graph capture failed ({exc!r}); running eagerly "
                              f"(expect several-fold higher latency).")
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
                torch.cuda.synchronize()                                       # never free an in-flight graph
            self._graphs.pop(next(iter(self._graphs)))
        self._graphs[key] = ent
        return ent

    def _run(self, sp_vals: Sequence[float], cp_rows: Sequence[Sequence[float]], entry_bar: int,
             K: int, seed: Optional[int], walls: bool = True) -> Tuple[np.ndarray, Dict[str, torch.Tensor], float, bool]:
        Nc = len(cp_rows)
        host_sp = self._host_sp
        host_sp.numpy()[:] = np.asarray(sp_vals, dtype=np.float32)
        host_cps = self._host_cps.get(Nc)
        if host_cps is None:
            host_cps = torch.zeros(Nc, _N_CP, dtype=torch.float32, pin_memory=self.is_cuda)
            self._host_cps[Nc] = host_cps
        host_cps.numpy()[:] = np.asarray(cp_rows, dtype=np.float32)
        if seed is not None:
            torch.manual_seed(seed)
        ent = self._get_runner(entry_bar, K, Nc, walls, host_sp, host_cps)
        if self.is_cuda:
            e0 = torch.cuda.Event(enable_timing=True)
            e1 = torch.cuda.Event(enable_timing=True)
            e0.record()
            ent["sp"].copy_(host_sp, non_blocking=True)
            ent["cps"].copy_(host_cps, non_blocking=True)
            if ent["graph"] is not None:
                ent["graph"].replay()
                out = ent["out"]
            else:
                out = self._pipeline(ent["sp"], ent["cps"], entry_bar, K, Nc, walls)
            e1.record()
            e1.synchronize()                                                   # the single sync point
            gpu_ms = e0.elapsed_time(e1)
        else:
            t0 = time.perf_counter()
            ent["sp"].copy_(host_sp)
            ent["cps"].copy_(host_cps)
            out = self._pipeline(ent["sp"], ent["cps"], entry_bar, K, Nc, walls)
            gpu_ms = (time.perf_counter() - t0) * 1e3
        stats = out["stats"].cpu().numpy()                                     # [Nc, S]
        return stats, out, gpu_ms, ent["graph"] is not None

    # ------------------------------------------------------- input assembly
    def _spot_vector(self, spot, vwap, daily_vol, call_wall, put_wall, call_oi, put_oi,
                     p_up, alpha_drift, alpha_horizon_bars, p_trend_day, trend_bias,
                     recent_vol_ratio, entry_bar) -> List[float]:
        c = self.cfg
        if p_up is not None and alpha_drift:
            raise ValueError("give p_up OR alpha_drift, not both")
        if p_up is not None:
            alpha = alpha_from_prob(p_up, alpha_horizon_bars, entry_bar, self._w_np)
        else:
            alpha = float(alpha_drift or 0.0)
        ell0 = math.log(min(max(recent_vol_ratio, 0.5), 2.0))
        cw = call_wall if call_wall is not None else spot
        pw = put_wall if put_wall is not None else spot
        return [spot, daily_vol, vwap if vwap is not None else spot, cw, pw,
                float(call_oi) if call_wall is not None else 0.0,
                float(put_oi) if put_wall is not None else 0.0,
                alpha, float(alpha_horizon_bars),
                c.p_trend_day if p_trend_day is None else p_trend_day, trend_bias, ell0]

    def _contract_row(self, spot, strike, option_type, days_to_expiry, iv, entry_premium, lot_size,
                      lots, target_pct, stop_loss_pct, call_wall, put_wall) -> Tuple[List[float], float]:
        c = self.cfg
        opt = option_type.upper()
        if opt not in ("CE", "PE"):
            raise ValueError("option_type must be 'CE' or 'PE'")
        phi = 1 if opt == "CE" else -1
        if int(lots) != lots or lots < 1:
            raise ValueError("lots must be a positive integer (NSE options trade in whole lots)")
        if target_pct <= c.ratchet_partial_trigger:
            raise ValueError(f"target_pct must exceed the partial trigger ({c.ratchet_partial_trigger:.0%})")
        if not (0 < stop_loss_pct < 1):
            raise ValueError("stop_loss_pct in (0,1)")
        if spot <= 0 or strike <= 0 or days_to_expiry <= 0:
            raise ValueError("spot, strike, days_to_expiry must be positive")
        tau0 = days_to_expiry / 365.0
        tau0_inv = (
            settle_tau_years_scalar(tau0)
            if (c.use_expiry_settle_tau and days_to_expiry <= 0.35)
            else tau0
        )
        F0 = spot * math.exp((c.risk_free - c.dividend_yield) * tau0_inv)
        if entry_premium is not None:
            iv_used = implied_vol_black76(entry_premium, F0, strike, tau0_inv, phi, c.risk_free)
        elif iv is not None:
            iv_used = iv / 100.0 if iv > 2.5 else iv
        else:
            raise ValueError("provide iv or entry_premium")
        if not (c.iv_min <= iv_used <= c.iv_max):
            warnings.warn(f"implied vol {iv_used:.3f} outside [{c.iv_min}, {c.iv_max}]: simulated entry "
                          f"premium will not match the quote")
        if opt == "CE":
            wexit = call_wall if call_wall is not None else 1e12
        else:
            wexit = put_wall if put_wall is not None else 1e-6
        qty = float(lots * lot_size)
        qpart = float(int(lots * c.partial_fraction) * lot_size)
        return [strike, phi, tau0, iv_used, target_pct, stop_loss_pct, qty, qpart, wexit,
                float(lots)], iv_used

    # --------------------------------------------------------------- results
    def _decode(self, vals: np.ndarray, gpu_ms: float, graph_mode: bool, wall_ms: float,
                iv_used: float, daily_vol: float) -> Dict[str, object]:
        res: Dict[str, object] = dict(zip(self._stat_names, [float(v) for v in vals]))
        p = {n: res[f"p_{n}"] for n in REASON_NAMES}
        ev, se = res["expected_value_inr"], res["ev_se_inr"]
        head = {
            "p_win_target": p["target"] + p["wall_exit"],
            "p_breakeven_scratch": p["be_ratchet"] + p["time_stop"],
            "p_loss_hard_stop": p["hard_stop"],
            "expected_value_inr": ev,
            "profit_factor": float("inf") if res["avg_loss_inr"] < 1e-9 else res["profit_factor"],
            "win_loss_ratio": res["win_loss_ratio"],
            "gpu_execution_ms": gpu_ms,
        }
        res = {**head, **res}
        res["p_trail_stop_win"] = p["trail_stop"]
        res["p_eod_flat"] = p["eod_exit"]
        res["p_net_profit"] = res["win_rate"]
        res["ev_ci95_inr"] = (ev - 1.96 * se, ev + 1.96 * se)
        res["ev_z"] = ev / se if se > 0 else float("nan")
        res["ev_pct_of_capital"] = 100.0 * ev / max(res["capital_required_inr"], 1e-9)
        res["ev_to_cost_ratio"] = ev / max(res["avg_total_cost_inr"], 1e-9)
        res["wall_clock_ms"] = wall_ms
        res["iv_used"] = iv_used
        res["daily_vol_used"] = daily_vol
        res["n_paths"] = self.P
        res["graph_mode"] = graph_mode
        res["monitoring"] = self.cfg.monitoring
        res["device"] = str(self.device)
        res["substeps"] = self._m
        return res

    # ------------------------------------------------------------- simulate
    def simulate(self, *, spot: float, strike: float, option_type: str, days_to_expiry: float,
                 iv: Optional[float] = None, entry_premium: Optional[float] = None,
                 vwap: Optional[float] = None, daily_vol: Optional[float] = None,
                 call_wall: Optional[float] = None, put_wall: Optional[float] = None,
                 call_oi_density: float = 0.0, put_oi_density: float = 0.0,
                 lot_size: int = NSE.LOT["NIFTY"], lots: int = 1,
                 target_pct: float = 0.40, stop_loss_pct: float = 0.20, entry_bar: int = 0,
                 p_up: Optional[float] = None, p_favourable: Optional[float] = None,
                 alpha_drift: float = 0.0, alpha_horizon_bars: int = 6,
                 p_trend_day: Optional[float] = None, trend_bias: float = 0.0,
                 recent_vol_ratio: float = 1.0, seed: Optional[int] = None,
                 return_paths: bool = False) -> Dict[str, object]:
        """
        Simulate `n_paths` managed trades of ONE long option and return net-of-friction statistics.

        spot, strike, option_type ("CE"/"PE"), days_to_expiry (CALENDAR days to 15:30 expiry; see calendar_dte)
        iv | entry_premium   : option IV (decimal) or entry LTP (IV is backed out)
        daily_vol            : expected spot vol per TRADING day (decimal).  Default rv_iv_ratio*IV/sqrt(252);
                               override with HAR-RV/ATR, ALWAYS on expiry day.
        call_wall/put_wall   : Sensibull OI wall strikes + *_oi_density in 0..1  (weak evidence; small effect)
        p_up                 : your AI's calibrated P(spot higher at the end of `alpha_horizon_bars`)
        p_favourable         : same, in the trade's favour (CE: up, PE: down)
        alpha_drift          : raw drift per bar in step-sigma units (alternative to p_up)
        p_trend_day          : P(today is a trend day) from your regime classifier (default cfg)
        recent_vol_ratio     : last ~30 min realised vol / its normal level (seeds the vol state)
        entry_bar            : bars elapsed at entry (0 = 09:15, 12 = 10:15)
        """
        c = self.cfg
        K = c.eod_bar - entry_bar
        if not (0 <= entry_bar < c.eod_bar) or K < 1:
            raise ValueError(f"entry_bar must be in [0, {c.eod_bar - 1}]")
        phi = 1 if option_type.upper() == "CE" else -1
        if p_favourable is not None:
            if p_up is not None:
                raise ValueError("give p_up OR p_favourable")
            p_up = p_favourable if phi > 0 else 1.0 - p_favourable
        row, iv_used = self._contract_row(spot, strike, option_type, days_to_expiry, iv, entry_premium,
                                          lot_size, lots, target_pct, stop_loss_pct, call_wall, put_wall)
        if daily_vol is None:
            daily_vol = c.rv_iv_ratio * iv_used / math.sqrt(TRADING_DAYS)
        spv = self._spot_vector(spot, vwap, daily_vol, call_wall, put_wall, call_oi_density,
                                put_oi_density, p_up, alpha_drift, alpha_horizon_bars, p_trend_day,
                                trend_bias, recent_vol_ratio, entry_bar)
        t0 = time.perf_counter()
        walls = bool((call_wall is not None and call_oi_density > 0) or (put_wall is not None and put_oi_density > 0))
        stats, out, gpu_ms, gm = self._run(spv, [row], entry_bar, K, seed, walls)
        res = self._decode(stats[0], gpu_ms, gm, (time.perf_counter() - t0) * 1e3, iv_used, daily_vol)
        if return_paths:
            res["paths"] = {"spot": float(spot) * torch.exp(out["Y"]).clone(), "premium": out["prem"].clone(),
                            "net": out["net"][0].clone(), "reason": out["reason"][0].clone(),
                            "exit_idx": out["exit_idx"].clone()}
        return res

    # ------------------------------------------------------------ benchmark
    def benchmark(self, n_runs: int = 30, warmup: int = 3, **trade) -> Dict[str, float]:
        """GPU-event latency of one full pipeline replay (graph capture excluded)."""
        for i in range(warmup):
            self.simulate(**trade, seed=1000 + i)
        t = np.array([self.simulate(**trade, seed=2000 + i)["gpu_execution_ms"] for i in range(n_runs)])
        return {"median_ms": float(np.median(t)), "mean_ms": float(t.mean()),
                "p95_ms": float(np.percentile(t, 95)), "min_ms": float(t.min()),
                "max_ms": float(t.max()), "runs": n_runs}

    # ====================================================================== #
    #  DECISION LAYER                                                        #
    # ====================================================================== #
    @staticmethod
    def _no_alpha(trade: dict) -> None:
        for k in ("p_up", "p_favourable", "alpha_drift"):
            if trade.get(k) not in (None, 0.0):
                raise ValueError(f"'{k}' is controlled by this method; do not pass it")
            trade.pop(k, None)

    def edge_curve(self, p_grid: Sequence[float] = (0.46, 0.50, 0.54, 0.58, 0.62, 0.66, 0.70),
                   horizon_bars: int = 6, seed: int = 11, **trade) -> List[Dict[str, float]]:
        """Net EV as a function of the directional edge of your signal.  `p` is the probability
        that spot ends `horizon_bars` bars in the trade's favour.  Common random numbers: the curve
        is smooth and each point's noise is the same draw."""
        self._no_alpha(trade)
        rows = []
        for p in p_grid:
            r = self.simulate(**trade, p_favourable=p, alpha_horizon_bars=horizon_bars, seed=seed)
            rows.append({"p_favourable": p, "ev_inr": r["expected_value_inr"], "se_inr": r["ev_se_inr"],
                         "p_net_profit": r["p_net_profit"], "p_win_target": r["p_win_target"],
                         "p_loss_hard_stop": r["p_loss_hard_stop"], "cvar5_inr": r["cvar5_inr"]})
        return rows

    def required_edge(self, *, target_ev_inr: float = 0.0, horizon_bars: int = 6,
                      p_lo: float = 0.35, p_hi: float = 0.92, seed: int = 11, max_iter: int = 16,
                      **trade) -> Dict[str, object]:
        """The most useful number a signal-driven option buyer can compute: the hit-rate your AI
        MUST have, over its prediction horizon, for this exact trade to earn `target_ev_inr` net of
        every rupee of friction.  Solved by bisection under common random numbers."""
        self._no_alpha(trade)

        def ev_at(p: float) -> Tuple[float, float]:
            r = self.simulate(**trade, p_favourable=p, alpha_horizon_bars=horizon_bars, seed=seed)
            return r["expected_value_inr"] - target_ev_inr, r["ev_se_inr"]

        f_lo, _ = ev_at(p_lo)
        f_hi, _ = ev_at(p_hi)
        out: Dict[str, object] = {"horizon_bars": horizon_bars, "target_ev_inr": target_ev_inr}
        if f_lo >= 0:
            out.update(status="positive_at_any_edge", p_required=p_lo)
            return out
        if f_hi < 0:
            out.update(status="unreachable", p_required=None,
                       note=f"EV < target even at p={p_hi:.0%}: costs/theta/IV dominate; skip this contract")
            return out
        lo, hi = p_lo, p_hi
        for _ in range(max_iter):
            mid = 0.5 * (lo + hi)
            f, _ = ev_at(mid)
            lo, hi = (mid, hi) if f < 0 else (lo, mid)
        p_star = 0.5 * (lo + hi)
        f_a, se_a = ev_at(min(p_star + 0.01, 0.99))
        f_b, se_b = ev_at(max(p_star - 0.01, 0.01))
        slope = (f_a - f_b) / 0.02                                              # Rs per unit probability
        ci = 1.96 * math.hypot(se_a, se_b) / max(abs(slope), 1e-9)
        out.update(status="ok", p_required=p_star,
                   alpha_required=alpha_from_prob(p_star, horizon_bars, trade.get("entry_bar", 0), self._w_np),
                   ev_slope_inr_per_pp=slope / 100.0, p_required_ci95=(p_star - ci, p_star + ci))
        return out

    def net_pnl(self, **trade) -> torch.Tensor:
        """Per-path net P&L (float64 tensor on the engine device) for one trade."""
        return self.simulate(**trade, return_paths=True)["paths"]["net"]

    # ------------------------------------------------------------------ scan
    def scan(self, *, spot: float, contracts: List[Dict[str, object]],
             days_to_expiry: Optional[float] = None, vwap: Optional[float] = None,
             daily_vol: Optional[float] = None, call_wall: Optional[float] = None,
             put_wall: Optional[float] = None, call_oi_density: float = 0.0, put_oi_density: float = 0.0,
             lot_size: int = NSE.LOT["NIFTY"], lots: int = 1, entry_bar: int = 0,
             p_up: Optional[float] = None, alpha_drift: float = 0.0, alpha_horizon_bars: int = 6,
             p_trend_day: Optional[float] = None, trend_bias: float = 0.0,
             recent_vol_ratio: float = 1.0, rank_by: str = "ev_per_capital",
             seed: Optional[int] = None, max_batch: int = 8) -> List[Dict[str, object]]:
        """Evaluate many contracts / target / stop variants on the SAME simulated spot paths
        (common random numbers => differences are signal, not noise).  Ranking uses the
        SELECTION half of the paths; the reported `ev_oos_*` is the untouched EVALUATION half,
        which removes the winner's-curse bias of picking the best of many noisy estimates.

        contracts: dicts with strike, option_type, entry_premium|iv, [days_to_expiry, target_pct,
                   stop_loss_pct, label].   rank_by: 'ev' | 'ev_per_capital' | 'ev_per_cvar'."""
        c = self.cfg
        K = c.eod_bar - entry_bar
        if not (0 <= entry_bar < c.eod_bar) or K < 1:
            raise ValueError("bad entry_bar")
        rows, ivs, metas = [], [], []
        for d in contracts:
            row, iv_used = self._contract_row(
                spot, d["strike"], d["option_type"], d.get("days_to_expiry", days_to_expiry),
                d.get("iv"), d.get("entry_premium"), lot_size, lots, d.get("target_pct", 0.40),
                d.get("stop_loss_pct", 0.20), call_wall, put_wall)
            rows.append(row)
            ivs.append(iv_used)
            metas.append(d)
        if daily_vol is None:
            daily_vol = c.rv_iv_ratio * float(np.median(ivs)) / math.sqrt(TRADING_DAYS)
        spv = self._spot_vector(spot, vwap, daily_vol, call_wall, put_wall, call_oi_density,
                                put_oi_density, p_up, alpha_drift, alpha_horizon_bars, p_trend_day,
                                trend_bias, recent_vol_ratio, entry_bar)
        seed = 12345 if seed is None else seed
        walls = bool((call_wall is not None and call_oi_density > 0) or (put_wall is not None and put_oi_density > 0))
        out: List[Dict[str, object]] = []
        for i in range(0, len(rows), max_batch):
            chunk = rows[i: i + max_batch]
            stats, _, gpu_ms, gm = self._run(spv, chunk, entry_bar, K, seed, walls)    # same seed => same spot paths
            for j, row in enumerate(chunk):
                r = self._decode(stats[j], gpu_ms / len(chunk), gm, 0.0, ivs[i + j], daily_vol)
                m = metas[i + j]
                r["label"] = m.get("label", f"{m['option_type'].upper()} {m['strike']:.0f}")
                r["contract"] = {k: v for k, v in m.items() if k != "label"}
                out.append(r)
        cap = lambda r: max(r["capital_required_inr"], 1e-9)
        key = {"ev": lambda r: r["ev_sel_inr"],
               "ev_per_capital": lambda r: r["ev_sel_inr"] / cap(r),
               "ev_per_cvar": lambda r: r["ev_sel_inr"] / max(abs(r["cvar5_inr"]), 1e-9)}[rank_by]
        out.sort(key=key, reverse=True)
        scale = {"ev": lambda r: 1.0, "ev_per_capital": lambda r: 1.0 / cap(r),
                 "ev_per_cvar": lambda r: 1.0 / max(abs(r["cvar5_inr"]), 1e-9)}[rank_by]
        b = out[0]
        b_m, b_se = b["ev_oos_inr"] * scale(b), b["ev_oos_se_inr"] * scale(b)
        for rk, r in enumerate(out, 1):
            r["rank"] = rk
            r["oos_ev_z"] = r["ev_oos_inr"] / r["ev_oos_se_inr"] if r["ev_oos_se_inr"] > 0 else float("nan")
            r["winners_curse_inr"] = r["ev_sel_inr"] - r["ev_oos_inr"]
            m_, se_ = r["ev_oos_inr"] * scale(r), r["ev_oos_se_inr"] * scale(r)
            # statistical tie on the untouched half (conservative: ignores the CRN correlation)
            r["tied_with_best"] = abs(m_ - b_m) < 1.96 * math.hypot(se_, b_se)
        return out

    # ------------------------------------------------------------ account risk
    def account_risk(self, nets: Sequence[torch.Tensor], *, weights: Optional[Sequence[float]] = None,
                     capital: float = 50_000.0, n_trades: int = 100, n_seq: int = 20_000,
                     ruin_equity: Optional[float] = None, seed: int = 0,
                     iid_trades: bool = True) -> Dict[str, float]:
        """Equity-curve Monte Carlo for a fixed-size plan of `n_trades` repeated trades.
        `nets` = one per-path P&L vector per EDGE SCENARIO (e.g. true edge / half edge / no edge);
        the scenario is drawn once per sequence (edge uncertainty is persistent, not per-trade).
        Ruin = equity touches `ruin_equity` (default 50% of capital).
        iid_trades=True draws an independent path for each trade.  iid_trades=False uses ONE
        path per sequence for every trade (a persistent-regime stress case: the same market path
        repeats), so serial dependence cannot be hidden by averaging."""
        dev = self.device
        S = torch.stack([n.to(dev, torch.float64) for n in nets])                # [Sc, P]
        w = torch.ones(S.shape[0], dtype=torch.float64, device=dev) if weights is None else \
            torch.tensor(list(weights), dtype=torch.float64, device=dev)
        gen = torch.Generator(device=dev)
        gen.manual_seed(seed)
        sc = torch.multinomial(w / w.sum(), n_seq, replacement=True, generator=gen)
        if iid_trades:
            idx = torch.randint(0, S.shape[1], (n_seq, n_trades), device=dev, generator=gen)
        else:
            idx = torch.randint(0, S.shape[1], (n_seq, 1), device=dev, generator=gen).expand(n_seq, n_trades)
        pnl = S[sc.unsqueeze(1), idx]                                            # [n_seq, n_trades]
        eq = capital + torch.cumsum(pnl, 1)
        eq0 = torch.cat([torch.full((n_seq, 1), capital, dtype=torch.float64, device=dev), eq], 1)
        peak = torch.cummax(eq0, 1).values
        dd = ((peak - eq0) / peak).max(1).values
        floor = 0.5 * capital if ruin_equity is None else ruin_equity
        ruined = (eq0.min(1).values <= floor)
        fin = eq[:, -1]
        growth = torch.log(fin.clamp_min(1.0) / capital) / n_trades
        q = torch.quantile(fin, torch.tensor([0.05, 0.5, 0.95], dtype=torch.float64, device=dev))
        res = {"p_ruin": float(ruined.double().mean()), "p_drawdown_gt_30pct": float((dd > 0.30).double().mean()),
               "p_profit_after_n": float((fin > capital).double().mean()), "median_final": float(q[1]),
               "p5_final": float(q[0]), "p95_final": float(q[2]), "mean_final": float(fin.mean()),
               "mean_log_growth_per_trade": float(growth.mean()), "median_max_drawdown": float(dd.median()),
               "n_trades": n_trades, "capital": capital}
        return res

    # ------------------------------------------------------------ decision gate
    def _size_plan(self, trade: dict, pol: "DecisionPolicy", signal_pf: Optional[float], horizon_bars: int,
                   capital: float, n_trades_plan: int, seed: int) -> List[Dict[str, object]]:
        """Lots 1..max_lots, each stress-tested under edge scenarios (full / shrunk / none) with an
        equity-curve Monte Carlo.  Stops at the first lot count that breaches a limit."""
        rows: List[Dict[str, object]] = []
        for n in range(1, pol.max_lots + 1):
            scen, wts, head = [], [], None
            for shrink, wgt in pol.edge_scenarios:
                kw = dict(trade, lots=n)
                kw.pop("p_up", None)
                if signal_pf is not None:
                    kw["p_favourable"] = 0.5 + (signal_pf - 0.5) * shrink
                    kw["alpha_horizon_bars"] = horizon_bars
                r = self.simulate(**kw, seed=seed, return_paths=True)
                scen.append(r["paths"]["net"])
                wts.append(wgt)
                head = head or r
            risk = self.account_risk(scen, weights=wts, capital=capital, n_trades=n_trades_plan, seed=seed)
            ok = (head["capital_required_inr"] <= pol.max_deploy_frac * capital
                  and abs(head["cvar5_inr"]) <= pol.max_cvar_frac * capital and risk["p_ruin"] <= pol.max_p_ruin)
            rows.append({"lots": n, "capital_required_inr": head["capital_required_inr"],
                         "ev_inr": head["expected_value_inr"], "cvar5_inr": head["cvar5_inr"],
                         "p_ruin": risk["p_ruin"], "median_final": risk["median_final"],
                         "p_profit_after_n": risk["p_profit_after_n"], "ok": ok})
            if not ok:
                break
        return rows

    def decide(self, *, spot: float, contracts: List[Dict[str, object]], capital: float = 50_000.0,
               policy: Optional["DecisionPolicy"] = None, signal_p_up: Optional[float] = None,
               horizon_bars: int = 6, n_trades_plan: int = 100, seed: int = 7,
               **market) -> Dict[str, object]:
        """One call from 'AI says X' to 'trade / no-trade + order plan'.

        1. scan candidates on common random numbers (1 lot); rank on the SELECTION half
        2. walk down the ranking; each candidate must (a) be profitable on the untouched EVALUATION half
           net of costs (z-test, EV/cost), (b) fit capital / tail-loss / ruin limits for >=1 lot under
           edge-uncertainty scenarios, (c) have a break-even hit-rate your CALIBRATED signal beats by a margin
        3. first candidate to clear everything is sized (largest feasible whole lots) and given an
           NSE-valid order plan (tick grid, SL-L with LPP check).  Otherwise NO_TRADE + per-candidate reasons."""
        pol = policy or DecisionPolicy()
        c = self.cfg
        ranked = self.scan(spot=spot, contracts=contracts, p_up=signal_p_up, alpha_horizon_bars=horizon_bars,
                           seed=seed, **market)
        out: Dict[str, object] = {"action": "NO_TRADE", "reasons": [], "rejected": [], "scan": ranked,
                                  "best": None, "sizing": [], "lots": 0}
        for cand in ranked[: pol.max_candidates]:
            why: List[str] = []
            if cand["ev_oos_inr"] < pol.min_ev_inr:
                why.append(f"out-of-sample EV Rs {cand['ev_oos_inr']:.0f} < Rs {pol.min_ev_inr:.0f}")
            if cand["oos_ev_z"] < pol.min_oos_z:
                why.append(f"OOS EV not significant (z={cand['oos_ev_z']:.2f} < {pol.min_oos_z})")
            if cand["ev_to_cost_ratio"] < pol.min_ev_to_cost:
                why.append(f"EV/cost {cand['ev_to_cost_ratio']:.2f} < {pol.min_ev_to_cost}")
            if why:
                out["rejected"].append((cand["label"], why))
                continue
            ct = dict(cand["contract"])
            phi = 1 if str(ct["option_type"]).upper() == "CE" else -1
            trade = dict(spot=spot, strike=ct["strike"], option_type=ct["option_type"],
                         days_to_expiry=ct.get("days_to_expiry", market.get("days_to_expiry")),
                         entry_premium=ct.get("entry_premium"), iv=ct.get("iv"),
                         target_pct=ct.get("target_pct", 0.40), stop_loss_pct=ct.get("stop_loss_pct", 0.20),
                         **{k: v for k, v in market.items() if k != "days_to_expiry"})
            trade.setdefault("lot_size", NSE.LOT["NIFTY"])
            pf = None if signal_p_up is None else (signal_p_up if phi > 0 else 1.0 - signal_p_up)
            sizing = self._size_plan(trade, pol, pf, horizon_bars, capital, n_trades_plan, seed)
            lots = max([s["lots"] for s in sizing if s["ok"]], default=0)
            if lots == 0:
                s1 = sizing[0]
                out["rejected"].append((cand["label"], [
                    f"1 lot breaches limits: capital Rs {s1['capital_required_inr']:,.0f} "
                    f"(max Rs {pol.max_deploy_frac * capital:,.0f}), CVaR5 Rs {s1['cvar5_inr']:,.0f} "
                    f"(max Rs {pol.max_cvar_frac * capital:,.0f}), P(ruin) {s1['p_ruin']:.1%} (max {pol.max_p_ruin:.0%})"]))
                continue
            re = self.required_edge(horizon_bars=horizon_bars, seed=seed, **trade)
            if pf is not None and re["status"] == "ok":
                margin = pf - re["p_required"]
                if margin < pol.edge_margin:
                    out["rejected"].append((cand["label"], [
                        f"signal hit-rate {pf:.3f} beats break-even {re['p_required']:.3f} by only "
                        f"{margin:+.3f} (< {pol.edge_margin})"]))
                    continue
                out["edge_margin"], out["signal_p_favourable"] = margin, pf
            elif re["status"] == "unreachable":
                out["rejected"].append((cand["label"], [re["note"]]))
                continue
            out.update(action="TRADE", best=cand, sizing=sizing, lots=lots, required_edge=re)
            e_fill = cand["entry_fill"]
            sll = NSE.plan_sll_order(cand["entry_fill"], ct.get("stop_loss_pct", 0.20), c.sll_buffer_pct, c.tick_size)   # stops are measured from the FILL
            out["order_plan"] = {
                "contract": cand["label"], "lots": lots, "qty": lots * trade["lot_size"],
                "entry": {"type": "LIMIT (marketable)", "price": NSE.round_tick(e_fill, c.tick_size, "up")},
                "stop_loss_SL_L": sll,
                "partial_limit_sell": (NSE.round_tick(e_fill * (1 + c.ratchet_partial_trigger), c.tick_size, "up")
                                       if lots >= 2 else None),
                "target_limit_sell": NSE.round_tick(e_fill * (1 + ct.get("target_pct", 0.40)), c.tick_size, "up"),
                "ratchets": f"+{c.ratchet_be_trigger:.0%} -> SL to breakeven; +{c.ratchet_partial_trigger:.0%} -> "
                            f"{'book half & ' if lots >= 2 else ''}trail SL to +{c.trail_sl_after_partial:.0%}",
                "time_stop": f"{c.stagnation_bars * BAR_MINUTES} min stagnation; hard exit {bar_clock(c.eod_bar)}",
                "note": "SL-M is not accepted in index options (NSE/FAOP/49677): protect with SL-L only."}
            break
        if out["action"] == "NO_TRADE":
            out["reasons"] = [f"{lab}: {'; '.join(w)}" for lab, w in out["rejected"]] or ["no candidates"]
        return out


@dataclass(frozen=True)
class DecisionPolicy:
    """Gate thresholds for DeskEngine.decide().  Defaults are deliberately conservative."""
    min_ev_inr: float = 0.0                 # out-of-sample net EV must exceed this
    min_oos_z: float = 1.28                 # one-sided ~90% significance of the OOS EV
    min_ev_to_cost: float = 0.5             # EV at least half of the all-in costs paid
    edge_margin: float = 0.02               # signal must beat break-even hit-rate by 2 points
    max_deploy_frac: float = 0.35           # premium outlay as a fraction of capital
    max_cvar_frac: float = 0.04             # 5%-CVaR of one trade <= 4% of capital
    max_p_ruin: float = 0.05
    max_lots: int = 3
    max_candidates: int = 3                 # how far down the ranking to look
    edge_scenarios: Tuple[Tuple[float, float], ...] = ((1.0, 0.5), (0.5, 0.3), (0.0, 0.2))


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #
def format_report(r: Dict[str, object]) -> str:
    pf = r["profit_factor"]
    ci = r["ev_ci95_inr"]
    L = [
        f"{r['n_paths']:,} paths | monitoring={r['monitoring']} (substeps={r['substeps']}) | IV {r['iv_used']:.1%} | "
        f"daily vol {r['daily_vol_used']:.2%} | graph={r['graph_mode']}",
        f"entry: mid Rs {r['entry_premium']:.2f}, fill Rs {r['entry_fill']:.2f} | capital Rs {r['capital_required_inr']:,.0f} | "
        f"delta {r['entry_delta']:.3f} (shadow {r['entry_shadow_delta']:.3f}) gamma {r['entry_gamma']:.5f} "
        f"vega/pt {r['entry_vega_per_vol_pt']:.2f} theta/5m {r['entry_theta_per_5min']:.3f}",
        "-" * 92,
        f"p_win_target         {r['p_win_target']:7.2%}   target {r['p_target']:.2%} + OI-wall {r['p_wall_exit']:.2%}",
        f"p_breakeven_scratch  {r['p_breakeven_scratch']:7.2%}   BE-ratchet {r['p_be_ratchet']:.2%} + 45-min time-stop {r['p_time_stop']:.2%}",
        f"p_loss_hard_stop     {r['p_loss_hard_stop']:7.2%}   of which intrabar wicks the bar-close would have MISSED: {r['p_wick_stop']:.2%}"
        f"; jump gap-through-limit: {r['p_gap_through_stop']:.2%}",
        f"other exits          trail-stop wins {r['p_trail_stop_win']:.2%} | EOD flat {r['p_eod_flat']:.2%} | "
        f"P(net>0) {r['p_net_profit']:.2%} | partial booked {r['p_partial_booked']:.2%}",
        "-" * 92,
        f"expected_value_inr   Rs {r['expected_value_inr']:,.2f}  +/- {r['ev_se_inr']:.2f} (95% CI {ci[0]:,.1f} .. {ci[1]:,.1f}; z={r['ev_z']:.1f})"
        f"   gross {r['ev_gross_inr']:,.1f}  costs {r['avg_total_cost_inr']:,.1f}",
        f"profit_factor        {pf:.3f}" if math.isfinite(pf) else "profit_factor        inf",
        f"win_loss_ratio       {r['win_loss_ratio']:.3f}   (avg win Rs {r['avg_win_inr']:,.0f} / avg loss Rs {r['avg_loss_inr']:,.0f})",
        f"tail                 CVaR5 Rs {r['cvar5_inr']:,.0f} | worst Rs {r['worst_inr']:,.0f} | best Rs {r['best_inr']:,.0f} | "
        f"avg hold {r['avg_hold_minutes']:.0f} min",
        f"greeks P&L           theta Rs {r['mean_theta_pnl_inr']:,.0f} | vega Rs {r['mean_vega_pnl_inr']:,.0f}",
        f"cost ledger (avg Rs) brokerage {r['cost_brokerage_inr']:.1f} | STT {r['cost_stt_inr']:.1f} | NSE txn "
        f"{r['cost_nse_txn_inr']:.1f} | SEBI+stamp {r['cost_sebi_stamp_inr']:.1f} | GST {r['cost_gst_inr']:.1f}",
        (f"gpu_execution_ms     {r['gpu_execution_ms']:.2f}   (wall incl. host prep + sync: {r['wall_clock_ms']:.2f})"
         if str(r.get("device", "")).startswith("cuda") else
         f"execution_ms (CPU)   {r['gpu_execution_ms']:.0f}   <- CPU eager fallback, NOT a GPU number"),
    ]
    return "\n".join(L)


def format_scan(rows: List[Dict[str, object]]) -> str:
    h = f"{'#':>2} {'contract':<12}{'prem':>8}{'cap Rs':>9}{'EV_sel':>9}{'EV_oos':>9}{'+/-se':>7}{'z':>6}" \
        f"{'EV/cap':>8}{'P(net>0)':>9}{'P(stop)':>8}{'CVaR5':>8}  note"
    L = [h, "-" * len(h)]
    for r in rows:
        note = "TIE w/ best" if r.get("tied_with_best") and r["rank"] > 1 else ""
        L.append(f"{r['rank']:>2} {r['label']:<12}{r['entry_premium']:>8.2f}{r['capital_required_inr']:>9,.0f}"
                 f"{r['ev_sel_inr']:>9.1f}{r['ev_oos_inr']:>9.1f}{r['ev_oos_se_inr']:>7.1f}{r['oos_ev_z']:>6.1f}"
                 f"{r['ev_pct_of_capital']:>7.2f}%{r['p_net_profit']:>9.1%}{r['p_loss_hard_stop']:>8.1%}"
                 f"{r['cvar5_inr']:>8,.0f}  {note}")
    return "\n".join(L)


def format_decision(d: Dict[str, object]) -> str:
    L = [f"DECISION: {d['action']}"]
    for lab, why in d["rejected"]:
        L.append(f"  x {lab}: " + "; ".join(why))
    if d["action"] != "TRADE":
        return "\n".join(L + ["  => no candidate cleared every gate; staying flat is the position."])
    re = d["required_edge"]
    if re.get("status") == "ok":
        ci = re["p_required_ci95"]
        L.append(f"  chosen {d['order_plan']['contract']}: break-even hit-rate {re['p_required']:.3f} "
                 f"(95% CI {ci[0]:.3f}..{ci[1]:.3f}) over {re['horizon_bars']} bars; +1pp edge = Rs {re['ev_slope_inr_per_pp']:.1f}")
    if "signal_p_favourable" in d:
        L.append(f"  signal hit-rate {d['signal_p_favourable']:.3f} -> margin {d['edge_margin']:+.3f}")
    L.append("  sizing (edge scenarios full/half/none):")
    for s in d["sizing"]:
        L.append(f"    {s['lots']} lot: capital Rs {s['capital_required_inr']:,.0f}, EV Rs {s['ev_inr']:,.0f}, CVaR5 "
                 f"Rs {s['cvar5_inr']:,.0f}, P(ruin) {s['p_ruin']:.1%}, median equity after plan Rs "
                 f"{s['median_final']:,.0f}  {'OK' if s['ok'] else 'x'}")
    op = d["order_plan"]
    L.append(f"  ORDER PLAN  {op['contract']} x{op['lots']} lot(s) = {op['qty']} qty")
    L.append(f"    entry   {op['entry']['type']} @ {op['entry']['price']}")
    s = op["stop_loss_SL_L"]
    L.append(f"    stop    SL-L trigger {s['trigger']} / limit {s['limit']} (LPP-valid at entry: {s['valid_at_entry']}; "
             f"REJECTED if the 30-s reference falls below {s['fails_if_reference_drops_below']})")
    if op["partial_limit_sell"]:
        L.append(f"    partial limit sell @ {op['partial_limit_sell']} (50% of lots)")
    L.append(f"    target  limit sell @ {op['target_limit_sell']}")
    L.append(f"    rules   {op['ratchets']}; {op['time_stop']}")
    L.append(f"    note    {op['note']}")
    return "\n".join(L)


# --------------------------------------------------------------------------- #
# Self-tests: maths, bookkeeping, lifecycle (hand-computed), statistics
# --------------------------------------------------------------------------- #
def _ok(cond: bool, msg: str) -> None:
    print(("PASS  " if cond else "FAIL  ") + msg)
    if not cond:
        raise AssertionError(msg)


def _lifecycle_tests(device: str) -> None:
    K, m = 20, 3
    N = K * m
    zero_fric = dict(n_paths=16, antithetic=False, half_spread_floor_pct=0.0, exec_slippage_pct=0.0,
                     vol_spread_beta=0.0, limit_through_ticks=0.0, use_cuda_graph=False)
    f32 = torch.float32

    def T(v):
        return torch.tensor(v, dtype=f32, device=device)

    # ----- intrabar (resting SL-L / limit orders) --------------------------------------------------
    eng = DeskEngine(DeskConfig(substeps=m, monitoring="intrabar", **zero_fric), device=device)
    names = ["hard_stop", "gap_stop", "be_ratchet", "collision", "trail", "target", "same_subint", "time",
             "eod", "wall", "lots1_trail"]
    n = len(names)
    Pa = torch.full((N, n), 100.0, device=device)
    Pf = Pa.clone()
    hw = torch.zeros(N, n, dtype=torch.bool, device=device)
    jf = hw.clone()
    prem_n = torch.full((K + 1, n), 100.0, device=device)
    col = {nm: i for i, nm in enumerate(names)}
    def base(nm, start, level):                      # premium level that sits ABOVE the post-ratchet stop
        Pa[start:, col[nm]] = Pf[start:, col[nm]] = level
    Pa[4, col["hard_stop"]] = 79.0
    Pa[4, col["gap_stop"]], jf[4, col["gap_stop"]] = 70.0, True
    base("be_ratchet", 3, 108.0)
    Pf[2, col["be_ratchet"]], Pa[5, col["be_ratchet"]] = 116.0, 99.0
    Pf[2, col["collision"]], Pa[2, col["collision"]] = 126.0, 79.0
    base("trail", 4, 120.0)
    Pf[3, col["trail"]], Pa[6, col["trail"]] = 126.0, 114.0
    base("target", 4, 120.0)
    Pf[3, col["target"]], Pf[5, col["target"]] = 126.0, 141.0
    Pf[3, col["same_subint"]] = 160.0
    Pa[:, col["eod"]] = Pf[:, col["eod"]] = 112.0
    prem_n[:, col["eod"]] = 112.0
    hw[5, col["wall"]], Pf[5, col["wall"]] = True, 108.0
    base("lots1_trail", 4, 120.0)
    Pf[3, col["lots1_trail"]], Pa[6, col["lots1_trail"]] = 126.0, 114.0
    qty = torch.full((n,), 130.0, device=device)
    qpart = torch.full((n,), 65.0, device=device)
    qty[col["lots1_trail"]], qpart[col["lots1_trail"]] = 65.0, 0.0
    hs = torch.zeros(K, n, device=device)
    lc = eng._lifecycle(Pa, Pf, hw, jf, prem_n, hs, T(100.0), T(0.0), T(1.0), T(0.4), T(0.2), qty, qpart)
    exp = {  # reason, 0-based sub-step, gross, brokerage
        "hard_stop": (HARD_STOP, 4, 130 * (80 - 100), 40), "gap_stop": (HARD_STOP, 4, 130 * (69.3 - 100), 40),
        "be_ratchet": (BE_RATCHET, 5, 0.0, 40), "collision": (HARD_STOP, 2, 130 * (80 - 100), 40),
        "trail": (TRAIL_STOP, 6, 65 * 25 + 65 * 15, 60), "target": (TARGET, 5, 65 * 25 + 65 * 40, 60),
        "same_subint": (TARGET, 3, 65 * 25 + 65 * 40, 60), "time": (TIME_STOP, 26, 0.0, 40),
        "eod": (EOD_EXIT, 59, 130 * 12, 40), "wall": (WALL_EXIT, 5, 130 * 8, 40),
        "lots1_trail": (TRAIL_STOP, 6, 65 * 15, 40)}
    for nm in names:
        i = col[nm]
        er, ei, eg, eb = exp[nm]
        got = (int(lc["reason"][i]), int(lc["exit_idx"][i]), float(lc["gross"][i]), float(lc["brk"][i]))
        _ok(got[0] == er and got[1] == ei and abs(got[2] - eg) < 0.05 and abs(got[3] - eb) < 1e-6,
            f"intrabar lifecycle[{nm:11s}] reason={REASON_NAMES[got[0]]:10s} substep={got[1]:2d} "
            f"gross={got[2]:9.2f} brokerage={got[3]:.0f}")
    i = col["time"]
    buy = sell = 130 * 100.0
    txn_, sebi_ = 0.0003553 * (buy + sell), 1e-6 * (buy + sell)
    want = 40 + txn_ + sebi_ + 0.0015 * sell + 0.00003 * buy + 0.18 * (40 + txn_ + sebi_)
    _ok(abs(float(lc["cost"][i]) - want) < 1e-6,
        f"statutory ledger Rs {float(lc['cost'][i]):.4f} == hand calc Rs {want:.4f} (STT sell-only; GST on brk+txn+SEBI)")

    # ----- resting limit must be TRADED THROUGH by limit_through_ticks (queue realism) -----------------
    eng2 = DeskEngine(DeskConfig(substeps=m, monitoring="intrabar", **{**zero_fric, "limit_through_ticks": 1.0}),
                      device=device)
    Pa2 = torch.full((N, 2), 120.0, device=device)
    Pf2 = Pa2.clone()
    Pf2[4, 0] = 140.02                      # touches +40.02%: NOT through target(40%)+1 tick(0.05%)
    Pf2[4, 1] = 140.10                      # trades through
    pn2 = torch.full((K + 1, 2), 120.0, device=device)
    lc2 = eng2._lifecycle(Pa2, Pf2, torch.zeros(N, 2, dtype=torch.bool, device=device),
                          torch.zeros(N, 2, dtype=torch.bool, device=device), pn2, torch.zeros(K, 2, device=device),
                          T(100.0), T(0.0), T(1.0), T(0.4), T(0.2), T([65.0, 65.0]), T([0.0, 0.0]))
    _ok(int(lc2["reason"][0]) == EOD_EXIT and int(lc2["reason"][1]) == TARGET and int(lc2["exit_idx"][1]) == 4,
        "resting target needs to trade through by 1 tick (140.02 no fill, 140.10 fills)")

    # ----- bar_close (polled executor): market exits at the close, no trigger-price fills -------------
    eng3 = DeskEngine(DeskConfig(monitoring="bar_close", **zero_fric), device=device)
    Kb = 20
    pn = torch.full((Kb + 1, 3), 100.0, device=device)
    pn[3, 0] = 79.0                                                    # close through the stop
    pn[3, 1], pn[4:, 1], pn[6, 1] = 126.0, 120.0, 141.0                # partial, hold above trail, then target
    pn[1:, 2] = 112.0
    lc3 = eng3._lifecycle(pn[1:], pn[1:], torch.zeros(Kb, 3, dtype=torch.bool, device=device), None, pn,
                          torch.zeros(Kb, 3, device=device), T(100.0), T(0.0), T(1.0), T(0.4), T(0.2),
                          T(130.0).expand(3).clone(), T(65.0).expand(3).clone())
    ok3 = (int(lc3["reason"][0]) == HARD_STOP and abs(float(lc3["gross"][0]) - 130 * (79 - 100)) < 0.05
           and int(lc3["reason"][1]) == TARGET and abs(float(lc3["gross"][1]) - (65 * 26 + 65 * 41)) < 0.05
           and int(lc3["reason"][2]) == EOD_EXIT)
    _ok(ok3, "bar_close lifecycle: stop fills at the CLOSE (79, not the 80 trigger); partial/target at closes")


def selftest(device: Optional[str] = None) -> None:
    dev = device or ("cuda" if torch.cuda.is_available() else "cpu")
    print(f"device for tests: {dev}")
    w = default_variance_profile()
    _ok(abs(w.sum() - 1) < 1e-12 and w[0] > 2 * w[35] and w[74] > w[35], "variance profile: sums to 1, U-shaped")

    # NSE rules against the circular's worked examples
    _ok(NSE.lpp_band(45) == (25.0, 65.0) and NSE.lpp_band(100) == (60.0, 140.0) and NSE.lpp_band(25) == (5.0, 45.0),
        "LPP bands: ref 45 -> 25..65, ref 100 -> 60..140, ref 25 -> 5..45")
    _ok(NSE.round_tick(95.03) == 95.05 and NSE.round_tick(95.02, mode="down") == 95.0 and NSE.LOT["NIFTY"] == 65,
        "tick rounding & NIFTY lot 65")
    _ok(abs(calendar_dte(_dt.datetime(2026, 12, 1, 9, 15), _dt.date(2026, 12, 1)) - 375 / 1440) < 1e-9,
        "expiry-day session = 375/1440 = 0.2604 calendar days")

    # exact truncated moments vs Monte Carlo
    M = truncated_jump_moments(3.5, 0.18, 0.25, 0.45, 2.5)
    rng = np.random.default_rng(1)
    Tt = np.abs(rng.standard_t(3.5, 2_000_000))
    j = np.clip(np.where(rng.random(2_000_000) < 0.45, 0.18 * Tt, -0.25 * Tt), -2.5, 2.5)
    _ok(all(abs(M[k] - (j ** (k + 1)).mean()) < 2e-3 for k in range(4)),
        f"exact truncated-jump moments match Monte Carlo ({M[1]:.4f} vs {(j ** 2).mean():.4f})")
    a = alpha_from_prob(0.58, 6, 3)
    _ok(abs(prob_from_alpha(a, 6, 3) - 0.58) < 1e-9, "alpha <-> probability round trip")

    # pricer & Greeks (float64 through the engine's own tensors)
    cfg = DeskConfig(n_paths=40_000, use_cuda_graph=False)
    eng = DeskEngine(cfg, device=dev)
    t64 = lambda v: torch.tensor(float(v), dtype=torch.float64, device=dev)
    c = cfg

    def px(y=0.0, tau=2 / 365, ivf=1.0, K=25100.0, iv0=0.18, phi=1.0, S0=25000.0, greeks=True):
        mk0 = math.log(K / S0)
        sm0 = eng._smile(t64(mk0 - (c.risk_free - c.dividend_yield) * (2 / 365)))
        return eng._b76(t64(y), t64(tau), t64(ivf), t64(S0), t64(K), t64(phi), t64(iv0), t64(mk0), sm0, greeks)

    g0 = px()
    F0 = 25000 * math.exp(c.risk_free * 2 / 365)
    ref = black76_price_py(F0, 25100.0, 2 / 365, 0.18, 1, c.risk_free)
    _ok(abs(float(g0["prem"]) - ref) < 1e-9, f"engine Black-76 == scalar reference ({float(g0['prem']):.6f})")
    h = 1e-5
    fd_shadow = float((px(y=h)["prem"] - px(y=-h)["prem"]) / (2 * h)) / 25000.0
    _ok(abs(fd_shadow - float(g0["shadow"])) < 1e-7, f"shadow delta {float(g0['shadow']):.6f} == finite diff")
    fd_vega = float((px(iv0=0.18 + 1e-6)["prem"] - px(iv0=0.18 - 1e-6)["prem"]) / 2e-6)
    _ok(abs(fd_vega - float(g0["vega"])) < 1e-3, f"vega {float(g0['vega']):.3f} == finite diff")
    ht = 1e-7
    fd_theta = -float((px(tau=2 / 365 + ht)["prem"] - px(tau=2 / 365 - ht)["prem"]) / (2 * ht))
    _ok(abs(fd_theta - float(g0["theta5"]) / eng._dtau) / abs(fd_theta) < 0.005,
        "spot-forward theta (carry-corrected) == finite diff within 0.5%")
    pc, pp = px(K=24900.0, phi=1.0, greeks=False), px(K=24900.0, phi=-1.0, greeks=False)
    pcr = math.exp(-c.risk_free * 2 / 365) * (F0 - 24900.0)
    # parity holds for the FLOORED prices only if neither floor binds -> check on raw Black-76 via py ref
    _ok(abs((black76_price_py(F0, 24900.0, 2 / 365, 0.2, 1, c.risk_free)
             - black76_price_py(F0, 24900.0, 2 / 365, 0.2, -1, c.risk_free)) - pcr) < 1e-9, "put-call parity")

    # hand-computed lifecycle & fee ledger, both monitoring modes
    _lifecycle_tests(dev)

    # spot process statistics (intrabar engine, 40k paths)
    base = dict(spot=25000., strike=25000., option_type="CE", days_to_expiry=2.0, iv=0.16, vwap=25000.,
                daily_vol=0.0075, lots=2, target_pct=0.40, stop_loss_pct=0.20, entry_bar=0)
    r = eng.simulate(**base, seed=1, return_paths=True)
    S = r["paths"]["spot"]
    mean_ret = float(S[-1].mean() / S[0, 0] - 1)
    se = float(S[-1].std() / S[0, 0]) / math.sqrt(S.shape[1])
    _ok(abs(mean_ret) < 5 * se + 1e-5, f"spot is a martingale: E[S_T]/S0-1 = {mean_ret:+.6f} (5se {5 * se:.6f})")
    Y = torch.log(S / S[0, 0])
    ret = Y[1:] - Y[:-1]
    ratio = float(ret.var(dim=1).sum()) / 0.0075 ** 2
    want = float(eng._w_np[:72].sum())
    _ok(abs(ratio - want) < 0.04, f"session variance / daily_vol^2 = {ratio:.3f} (profile share of 72 bars {want:.3f})")
    rc = ret - ret.mean()
    kurt = float((rc ** 4).mean() / (rc ** 2).mean() ** 2) - 3
    ab = ret.abs() - ret.abs().mean()
    ac1 = float((ab[1:] * ab[:-1]).mean() / (ab * ab).mean())
    _ok(kurt > 5 and ac1 > 0.05, f"fat tails (excess kurtosis {kurt:.1f}) and vol clustering (lag-1 |r| corr {ac1:.2f})")
    pb = Y[1:] - Y[:-1]
    _ok(abs(float(r["paths"]["premium"][0, 0]) - r["entry_premium"]) < 1e-3, "path premium[0] == reported entry premium")

    # bridge geometry
    eng._keep_debug = True
    eng.simulate(**base, seed=2)
    pk = eng._debug["pack"]
    Ys, Yl, Yh, Yn = pk["Ysub"].view(72, 3, -1), pk["Ylo"].view(72, 3, -1), pk["Yhi"].view(72, 3, -1), pk["Y"]
    A = torch.cat([Yn[:-1].unsqueeze(1), Ys[:, :-1, :]], 1)
    _ok(float((Ys[:, 2, :] - Yn[1:]).abs().max()) < 1e-6 and bool((Yl <= torch.minimum(A, Ys) + 1e-6).all())
        and bool((Yh >= torch.maximum(A, Ys) - 1e-6).all()),
        "bridge: sub-grid closes hit every bar close; extremes bracket start/end of each sub-interval")
    eng._keep_debug = False

    # intrabar vs polled: resting orders see wicks the bar-close misses
    trade = dict(spot=25000., strike=25100., option_type="CE", days_to_expiry=2.0, entry_premium=95.0,
                 vwap=24985., daily_vol=0.0075, lots=1, target_pct=0.40, stop_loss_pct=0.20, entry_bar=3)
    e_bc = DeskEngine(replace(cfg, monitoring="bar_close", n_paths=10_000), device=dev)
    e_ib = DeskEngine(replace(cfg, n_paths=10_000), device=dev)
    rb, ri = e_bc.simulate(**trade, seed=3), e_ib.simulate(**trade, seed=3)
    tot_stop_ib = ri["p_loss_hard_stop"] + ri["p_be_ratchet"]
    tot_stop_bc = rb["p_loss_hard_stop"] + rb["p_be_ratchet"]
    _ok(tot_stop_ib > tot_stop_bc and ri["p_wick_stop"] > 0.05 and ri["p_win_target"] < rb["p_win_target"],
        f"intrabar sees what bar-close misses: stops(hard+BE) {tot_stop_bc:.1%}->{tot_stop_ib:.1%}, "
        f"targets {rb['p_win_target']:.1%}->{ri['p_win_target']:.1%}, wick-stops {ri['p_wick_stop']:.1%}")
    tot = sum(ri[f"p_{n}"] for n in REASON_NAMES)
    _ok(abs(tot - 1) < 1e-9, "exit reasons partition the paths (sum = 1)")

    # statistics: CRN determinism, monotone EV in edge, antithetic SE, required edge
    e10 = DeskEngine(replace(cfg, n_paths=10_000), device=dev)
    r1, r2 = e10.simulate(**trade, p_favourable=0.55, seed=9), e10.simulate(**trade, p_favourable=0.55, seed=9)
    _ok(r1["expected_value_inr"] == r2["expected_value_inr"], "same seed -> bit-identical result (CRN)")
    curve = e10.edge_curve(**trade, p_grid=(0.45, 0.50, 0.55, 0.60, 0.65))
    evs = [x["ev_inr"] for x in curve]
    _ok(all(b > a for a, b in zip(evs, evs[1:])), f"EV strictly increasing in edge: {[round(v) for v in evs]}")
    re = e10.required_edge(**trade)
    r_at = e10.simulate(**trade, p_favourable=re["p_required"], seed=11)
    _ok(re["status"] == "ok" and abs(r_at["expected_value_inr"]) < 1.0 + 0.5 * r_at["ev_se_inr"],
        f"required_edge solves EV=0: p*={re['p_required']:.3f} (CI {re['p_required_ci95'][0]:.3f}..{re['p_required_ci95'][1]:.3f}), "
        f"EV(p*)={r_at['expected_value_inr']:+.2f}")
    naive = r1["pnl_std_inr"] / math.sqrt(e10.P)
    _ok(r1["ev_se_inr"] < naive * 1.0001, f"antithetic pair-SE {r1['ev_se_inr']:.2f} <= naive SE {naive:.2f}")

    # scan: CE profit / PE loss under a bullish signal; CRN; selection vs evaluation halves
    pr = lambda k, ph: black76_price_py(25000 * math.exp(0.06 * 2 / 365), k, 2 / 365, 0.18, ph, 0.06)
    cons = [dict(strike=k, option_type=o, entry_premium=round(pr(k, 1 if o == "CE" else -1), 2), days_to_expiry=2.0)
            for k in (25000, 25100) for o in ("CE", "PE")]
    sc = e10.scan(spot=25000., contracts=cons, vwap=24990., daily_vol=0.0075, entry_bar=3, p_up=0.60, seed=5)
    _ok(all(x["ev_oos_inr"] > 0 for x in sc if x["label"].startswith("CE")) and
        all(x["ev_oos_inr"] < 0 for x in sc if x["label"].startswith("PE")),
        "bullish signal: both CEs positive, both PEs negative (out-of-sample half)")

    # fast paths (no loop) == sequential recursion, identical random draws
    spv = torch.tensor([25000., 0.0075, 24950., 25000., 25000., 0., 0., 0.04, 6., 0.3, 0., 0.1], dtype=torch.float32,
                       device=dev)
    for nm, ck in (("OU off", dict(ou_half_life_bars=float("inf"))),
                   ("linear OU (half-life 12, range+trend days)", dict(ou_half_life_bars=12.0, ou_mode="linear",
                                                                       breakout_z=1e9, dynamic_vwap=False))):
        ef = DeskEngine(replace(cfg, n_paths=4000, **ck), device=dev)
        torch.manual_seed(5)
        fast = ef._spot_stage(spv, 3, 69, walls=False)
        ef._force_loop = True
        torch.manual_seed(5)
        slow = ef._spot_stage(spv, 3, 69, walls=False)
        _ok(float((fast["Y"] - slow["Y"]).abs().max()) < 1e-5 and float((fast["Ylo"] - slow["Ylo"]).abs().max()) < 1e-5,
            f"no-loop fast path == sequential recursion to 1e-5 [{nm}]: max|dY| {float((fast['Y'] - slow['Y']).abs().max()):.1e}")

    # VWAP reversion: spot 0.8% above VWAP, short half-life, range days => negative drift; none when OU off
    eo = DeskEngine(replace(cfg, n_paths=20_000, ou_half_life_bars=10.0, p_trend_day=0.0), device=dev)
    rr = eo.simulate(**{**base, "vwap": 24800.0}, seed=4, return_paths=True)["paths"]["spot"]
    drift = float(rr[-1].mean() / rr[0, 0] - 1)
    se_o = float(rr[-1].std() / rr[0, 0]) / math.sqrt(rr.shape[1])
    _ok(drift < -4 * se_o, f"OU pulls spot toward VWAP (-0.8% away, half-life 10): E[S_T]/S0-1 = {drift:+.5f} (se {se_o:.5f})")

    # OI wall: a full-OI call wall 0.3% above spot lowers the probability of reaching it
    ew = DeskEngine(replace(cfg, n_paths=20_000), device=dev)
    nw = ew.simulate(**base, seed=6, return_paths=True)["paths"]["spot"]
    ww = ew.simulate(**base, call_wall=25075.0, call_oi_density=1.0, seed=6, return_paths=True)["paths"]["spot"]
    p_nw, p_w = float((nw.max(0).values >= 25075).float().mean()), float((ww.max(0).values >= 25075).float().mean())
    _ok(p_w < p_nw - 0.02, f"call wall (OI 1.0) reduces P(touch wall): {p_nw:.1%} -> {p_w:.1%}")

    # IV time-of-day decay lowers the value of a long option (common random numbers)
    et = DeskEngine(replace(cfg, n_paths=10_000), device=dev)
    flat = et.simulate(**trade, seed=8)["expected_value_inr"]
    et.set_iv_tod(np.linspace(1.15, 0.85, BARS_PER_DAY + 1))
    decay = et.simulate(**trade, seed=8)["expected_value_inr"]
    _ok(decay < flat - 10, f"intraday IV decay (-26%) lowers long-option EV: {flat:+.1f} -> {decay:+.1f}")

    # robustness of config variants (odd path count, no antithetic, polled scan)
    er = DeskEngine(DeskConfig(n_paths=1001, antithetic=False, monitoring="bar_close", use_cuda_graph=False), device=dev)
    rr2 = er.simulate(**trade, seed=2)
    scn = er.scan(spot=25000., contracts=cons[:2], vwap=24990., daily_vol=0.0075, entry_bar=3, seed=2)
    _ok(np.isfinite(rr2["expected_value_inr"]) and len(scn) == 2 and rr2["n_paths"] == 1001,
        "odd path count / no antithetic / bar_close scan run cleanly")

    # account risk sanity
    good = torch.full((1000,), 100.0, dtype=torch.float64, device=dev)
    bad = torch.cat([torch.full((500,), 1500.0), torch.full((500,), -1700.0)]).to(dev).double()
    rk_g = e10.account_risk([good], capital=50_000, n_trades=50)
    rk_b = e10.account_risk([bad], capital=50_000, n_trades=50)
    rk_b2 = e10.account_risk([bad], capital=100_000, n_trades=50)
    _ok(rk_g["p_ruin"] == 0.0 and rk_b["p_ruin"] > rk_b2["p_ruin"],
        f"account risk: sure-win ruin=0; negative-EV ruin falls with capital ({rk_b['p_ruin']:.2f} -> {rk_b2['p_ruin']:.2f})")
    print("All self-tests passed.")


# --------------------------------------------------------------------------- #
# Convergence study: how fine must the intrabar grid be?  (truth = very fine grid)
# --------------------------------------------------------------------------- #
def convergence_study(trade: Optional[dict] = None, substeps: Sequence[int] = (1, 2, 3, 5, 10, 30),
                      total_paths: int = 100_000, chunk: int = 10_000, device: Optional[str] = None) -> List[dict]:
    dev = device or ("cuda" if torch.cuda.is_available() else "cpu")
    trade = trade or dict(spot=25000., strike=25100., option_type="CE", days_to_expiry=2.0, entry_premium=95.0,
                          vwap=24985., daily_vol=0.0075, lots=1, target_pct=0.40, stop_loss_pct=0.20, entry_bar=3)
    keys = ("expected_value_inr", "p_hard_stop", "p_be_ratchet", "p_trail_stop", "p_target", "p_time_stop",
            "p_wick_stop")
    rows = []
    modes = [("bar_close", 1)] + [("intrabar", m) for m in substeps]
    for mode, m in modes:
        ch = chunk if m <= 5 else max(2000, chunk * 5 // m)
        eng = DeskEngine(DeskConfig(n_paths=ch, monitoring=mode, substeps=m, use_cuda_graph=False), device=dev)
        acc = {k: 0.0 for k in keys}
        n = total_paths // ch
        t0 = time.perf_counter()
        for i in range(n):
            r = eng.simulate(**trade, seed=100 + i)
            for k in keys:
                acc[k] += r[k] / n
        rows.append({"mode": mode, "substeps": m, "seconds": time.perf_counter() - t0, **acc})
    return rows


def format_convergence(rows: List[dict]) -> str:
    truth = rows[-1]
    h = f"{'mode':<10}{'m':>3}{'EV Rs':>9}{'dEV vs fine':>12}{'P(stop)':>9}{'P(BE)':>8}{'P(trail)':>9}{'P(tgt)':>8}{'P(time)':>8}{'wick':>7}{'sec':>7}"
    L = [h, "-" * len(h)]
    for r in rows:
        L.append(f"{r['mode']:<10}{r['substeps']:>3}{r['expected_value_inr']:>9.1f}{r['expected_value_inr'] - truth['expected_value_inr']:>+12.1f}"
                 f"{r['p_hard_stop']:>9.2%}{r['p_be_ratchet']:>8.2%}{r['p_trail_stop']:>9.2%}{r['p_target']:>8.2%}"
                 f"{r['p_time_stop']:>8.2%}{r['p_wick_stop']:>7.2%}{r['seconds']:>7.1f}")
    return "\n".join(L)


# --------------------------------------------------------------------------- #
# Demo / CLI
# --------------------------------------------------------------------------- #
def _demo_trade() -> dict:
    return dict(spot=25_000.0, strike=25_100.0, option_type="CE", days_to_expiry=2.0, entry_premium=95.0,
                vwap=24_985.0, daily_vol=0.0075, call_wall=25_300.0, call_oi_density=0.8,
                put_wall=24_800.0, put_oi_density=0.6, lots=1, target_pct=0.40, stop_loss_pct=0.20, entry_bar=3)


def _demo(a) -> None:
    cfg = DeskConfig(n_paths=a.paths, monitoring=a.monitoring, substeps=a.substeps,
                     use_cuda_graph=not a.no_graph)
    eng = DeskEngine(cfg)
    gpu = f" ({torch.cuda.get_device_name(0)}, torch {torch.__version__}, cuda {torch.version.cuda})" if eng.is_cuda else ""
    print(f"device: {eng.device}{gpu}")
    if eng.is_cuda:
        cap = torch.cuda.get_device_capability(0)
        print(f"compute capability sm_{cap[0]}{cap[1]}")
    trade = _demo_trade()
    eng.simulate(**trade, seed=7)                                              # capture / warm-up
    res = eng.simulate(**trade, seed=7)
    print("\n=== single trade (neutral: no directional edge assumed) ===")
    print(format_report(res))
    b = eng.benchmark(n_runs=a.runs, **trade)
    print(f"\nLatency (GPU events, graph={res['graph_mode']}, {res['n_paths']:,} paths, {res['monitoring']}/m={res['substeps']}): "
          f"median {b['median_ms']:.2f} ms | p95 {b['p95_ms']:.2f} | min {b['min_ms']:.2f} | max {b['max_ms']:.2f}")
    if a.no_decision:
        return
    tr = {k: v for k, v in trade.items() if k not in ("strike", "option_type", "entry_premium")}
    print("\n=== required edge (what hit-rate must your AI have?) ===")
    re = eng.required_edge(**trade, horizon_bars=6)
    print(f"break-even hit-rate over 30 min: {re['p_required']:.3f}  (95% CI {re['p_required_ci95'][0]:.3f}..{re['p_required_ci95'][1]:.3f}); "
          f"+1pp of edge = Rs {re['ev_slope_inr_per_pp']:.1f}")
    pr = lambda k, ph: black76_price_py(25000 * math.exp(0.06 * 2 / 365), k, 2 / 365, 0.18, ph, 0.06)
    cons = [dict(strike=k, option_type=o, entry_premium=round(pr(k, 1 if o == "CE" else -1), 2), days_to_expiry=2.0)
            for k in (24900, 25000, 25100, 25200) for o in ("CE", "PE")]
    mk = {k: v for k, v in tr.items() if k not in ("spot", "lots", "target_pct", "stop_loss_pct", "days_to_expiry")}
    print("\n=== decision gate: AI says P(up in 30 min) = 0.60 ===")
    d = eng.decide(spot=25000.0, contracts=cons, signal_p_up=0.60, capital=50_000.0, **mk)
    print(format_scan(d["scan"]))
    print()
    print(format_decision(d))
    print("\nNEXT: every number above rests on PRIOR parameters.  Run  python desk_calibrate.py --csv <your 5-min file> --save calib.json  and "
          "load it before trusting rupee EVs.")


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser(description="NSE option trade desk engine")
    ap.add_argument("--selftest", action="store_true", help="run the full test suite")
    ap.add_argument("--convergence", action="store_true", help="intrabar grid convergence study")
    ap.add_argument("--paths", type=int, default=10_000)
    ap.add_argument("--runs", type=int, default=30)
    ap.add_argument("--monitoring", default="intrabar", choices=["intrabar", "bar_close"])
    ap.add_argument("--substeps", type=int, default=3)
    ap.add_argument("--no-graph", action="store_true")
    ap.add_argument("--no-decision", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        selftest()
    elif a.convergence:
        print(format_convergence(convergence_study()))
    else:
        _demo(a)


if __name__ == "__main__":
    main()
