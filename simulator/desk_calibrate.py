#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
desk_calibrate.py -- fit DeskEngine to YOUR data, then check it honestly.

An uncalibrated simulator gives you a number; a calibrated and validated one gives you a
distribution you can bet on.  Every estimator below has an identification argument and is
unit-tested by PARAMETER RECOVERY on synthetic data with known truth (--selftest).

INPUT   5-minute NSE index bars, 09:15..15:25 (75 per day): CSV with columns
        datetime,open,high,low,close[,volume]  (use futures or index; volume only feeds VWAP).
        Optional: ATM implied-vol per bar (75 per day) for the IV block.

ESTIMATORS (what -> how)
  variance profile       bar-wise mean r^2 (U-curve), 3-tap smoothed            -> set_variance_profile
  daily-vol forecast     HAR-RV on log daily realised vol (+ noise correction)   -> daily_vol (NOT IV!)
  vol state & day level  autocovariance of log|z| (z = r / forecast/profile):
                         gamma_h = c + nu^2 phi^h  => phi, nu (intraday AR(1)) and c = day-level
                         vol uncertainty^2, separated by the long-lag plateau  -> volvol/persistence/vol_uncertainty
  VWAP reversion         day-clustered OLS of r_{k+1} on ln(close/VWAP)          -> ou_half_life_bars (+ t-stat)
  tails / jumps          simulated method of moments on the engine's own spot
                         generator (kurtosis, skew, 0.1/1/99/99.9% quantiles)    -> jump intensity/scale, diffusion_df
  IV skew/noise/TOD      regression of dIV on dlnS; day-normalised time-of-day IV -> skew_beta, iv_noise, set_iv_tod
  realised/implied       median RV / (IV/sqrt(252)) by DTE bucket                 -> daily_vol_from_iv()
  spread, stop slippage  quote and fill logs                                      -> half_spread_floor_pct, exec/chase slip
VALIDATION
  spot_forecast_pit      HIGH-POWER check: realised forward returns on every entry bar scored in the engine's
                         predictive distribution (detects a 20% vol under-forecast, 40% over-forecast)
  pit_report             PIT uniformity (KS), central and tail coverage.  Trade-level P&L PIT has LOW power
                         (measured: a 2x vol error survives 160 trades) -- use it only as a sanity check
  reliability            calibration of P(profit) / P(target) forecasts + Brier score
  walk_forward           re-simulate historical trades with the info available at the time

WHAT THIS CANNOT DO: estimate OI-wall effects, signal edge (that is your model's job) or event
risk.  Wall parameters stay small priors; treat them as untested.
"""
from __future__ import annotations

import csv
import datetime as _dt
import math
import os
import tempfile
import time
from dataclasses import dataclass, field, replace
from statistics import NormalDist
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
import torch

try:
    from simulator.gpu_desk_mc import (BARS_PER_DAY, DeskConfig, DeskEngine, NSE, default_variance_profile)
except ImportError:  # direct run: python simulator/desk_calibrate.py
    from gpu_desk_mc import (BARS_PER_DAY, DeskConfig, DeskEngine, NSE, default_variance_profile)


# --------------------------------------------------------------------------- #
# Data container & loaders
# --------------------------------------------------------------------------- #
@dataclass
class Intraday:
    dates: List[str]
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray
    atm_iv: Optional[np.ndarray] = None          # [D,75] decimal, optional

    @property
    def n_days(self) -> int:
        return self.close.shape[0]

    def returns(self) -> np.ndarray:
        """Intraday log returns [D,75]; bar 0 is open->close (the overnight gap is not simulated)."""
        r = np.empty_like(self.close)
        r[:, 0] = np.log(self.close[:, 0] / self.open[:, 0])
        r[:, 1:] = np.log(self.close[:, 1:] / self.close[:, :-1])
        return r

    def vwap(self) -> np.ndarray:
        tp = (self.high + self.low + self.close) / 3.0
        v = self.volume if float(self.volume.sum()) > 0 else np.ones_like(tp)
        cv = np.cumsum(v, 1)
        return np.cumsum(tp * v, 1) / np.maximum(cv, 1e-12)


_TS_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%d/%m/%Y %H:%M")


def load_csv(path: str, n_bars: int = BARS_PER_DAY) -> Intraday:
    """CSV with a datetime column (datetime/timestamp/date/time) + open/high/low/close[/volume].
    Days missing any of the first `n_bars` regular 5-min bars (`75` pre-CAS/expiry, `78` post-CAS)
    are dropped and counted."""
    with open(path, newline="") as fh:
        rows = list(csv.DictReader(fh))
    if not rows:
        raise ValueError("empty CSV")
    keys = {k.lower().strip(): k for k in rows[0].keys()}
    tcol = next((keys[k] for k in ("datetime", "timestamp", "date", "time") if k in keys), None)
    if tcol is None or any(k not in keys for k in ("open", "high", "low", "close")):
        raise ValueError("need columns: datetime/timestamp, open, high, low, close[, volume]")
    days: Dict[str, Dict[int, tuple]] = {}
    for r in rows:
        ts = r[tcol].strip().replace("T", " ")[:19]
        t = None
        for f in _TS_FORMATS:
            try:
                t = _dt.datetime.strptime(ts, f)
                break
            except ValueError:
                continue
        if t is None:
            raise ValueError(f"unparseable timestamp {r[tcol]!r}")
        idx = (t.hour * 60 + t.minute - NSE.OPEN_MIN) // 5
        if 0 <= idx < n_bars:
            vol = float(r[keys["volume"]]) if "volume" in keys and r[keys["volume"]] != "" else 0.0
            days.setdefault(t.strftime("%Y-%m-%d"), {})[idx] = (
                float(r[keys["open"]]), float(r[keys["high"]]), float(r[keys["low"]]),
                float(r[keys["close"]]), vol)
    good = sorted(d for d, b in days.items() if len(b) == n_bars)
    if len(good) < 30:
        raise ValueError(f"only {len(good)} complete {n_bars}-bar days found; need >= 30 (ideally 250+)")
    arr = np.array([[days[d][i] for i in range(n_bars)] for d in good], dtype=np.float64)
    return Intraday(good, arr[:, :, 0], arr[:, :, 1], arr[:, :, 2], arr[:, :, 3], arr[:, :, 4])


# --------------------------------------------------------------------------- #
# Estimators
# --------------------------------------------------------------------------- #
def fit_variance_profile(R: np.ndarray) -> np.ndarray:
    """Share of daily variance per bar (sums to 1): mean of each day's normalised r^2, 3-tap smoothed."""
    if R.ndim != 2 or R.shape[1] != BARS_PER_DAY:
        raise ValueError("R must be [days, 75]")
    sq = R ** 2
    share = sq / sq.sum(1, keepdims=True)           # each day's variance SHARE: removes day-level vol swings,
    w = share.mean(0)                               # which otherwise let a few high-vol days dominate the mean
    w = np.convolve(np.pad(w, (1, 1), mode="edge"), [0.25, 0.5, 0.25], mode="valid")
    return w / w.sum()


def rv_noise_var(R: np.ndarray) -> float:
    """Sampling variance of log(daily RV): odd/even-bar split.  Var(log RVodd - log RVeven) = 2 m_half^2 and the
    full-day RV has about half that, so m^2 ~ Var(diff)/4."""
    a = np.log(np.sqrt((R[:, 0::2] ** 2).sum(1)) + 1e-12)
    b = np.log(np.sqrt((R[:, 1::2] ** 2).sum(1)) + 1e-12)
    return float(np.var(a - b) / 4.0)


def har_next_dvol(beta: Sequence[float], vu: float, rv_hist: Sequence[float]) -> float:
    """Next-day expected daily vol (decimal) from the last >=22 daily realised vols (sqrt of summed squared 5-min
    returns).  Engine convention E[scale^2]=1  =>  daily_vol = median forecast * exp(vol_uncertainty^2)."""
    yy = np.log(np.asarray(rv_hist, dtype=float))
    x = np.array([1.0, yy[-1], yy[-5:].mean(), yy[-22:].mean()])
    return float(math.exp(float(x @ np.asarray(beta)) + vu * vu))


def fit_har(R: np.ndarray) -> Dict[str, object]:
    """HAR-RV on log daily realised vol:  y_{t+1} = b0 + b1 y_t + b2 mean5 + b3 mean22 + e.
    Returns the in-sample ex-ante forecast for every day (median), the residual log-sd corrected for RV
    sampling noise (= day-level vol uncertainty around the forecast) and a next-day forecaster."""
    rv = np.sqrt((R ** 2).sum(1))
    y = np.log(rv)
    D = len(y)
    if D < 60:
        raise ValueError("need >= 60 days for HAR")

    def feats(t: int) -> np.ndarray:
        return np.array([1.0, y[t], y[max(0, t - 4): t + 1].mean(), y[max(0, t - 21): t + 1].mean()])

    X = np.array([feats(t) for t in range(21, D - 1)])
    tgt = y[22:]
    beta, *_ = np.linalg.lstsq(X, tgt, rcond=None)
    res = tgt - X @ beta
    s2 = float(res.var(ddof=4))
    m2 = rv_noise_var(R)
    vu = math.sqrt(max(s2 - m2, 0.0))
    f_med = np.empty(D)
    f_med[:22] = math.exp(y[:22].mean())                       # warm-up: unconditional
    for t in range(21, D - 1):
        f_med[t + 1] = math.exp(float(feats(t) @ beta))
    r2 = 1.0 - res.var() / tgt.var()

    def next_dvol(rv_hist: Sequence[float]) -> float:
        return har_next_dvol(beta, vu, rv_hist)

    return {"beta": beta, "resid_sd": math.sqrt(s2), "rv_noise_sd": math.sqrt(m2), "vol_uncertainty": vu,
            "r2": r2, "f_med": f_med, "next_dvol": next_dvol, "rv": rv}


def _vol_state_core(y: np.ndarray, max_lag: int) -> Tuple[float, float, float]:
    h = np.arange(1, max_lag + 1)
    gam = np.array([np.mean(y[:, :-k] * y[:, k:]) for k in h])
    best = None
    for phi in np.linspace(0.40, 0.995, 120):
        B = np.column_stack([np.ones(len(h)), phi ** h])
        coef, *_ = np.linalg.lstsq(B, gam, rcond=None)
        if coef[1] < 0:
            coef = np.array([gam.mean(), 0.0])
        sse = float(np.sum((gam - B @ coef) ** 2))
        if best is None or sse < best[0]:
            best = (sse, phi, coef[0], coef[1])
    _, phi, c, A = best
    return float(phi), float(math.sqrt(max(A, 0.0))), float(math.sqrt(max(c, 0.0)))


def fit_vol_state(R: np.ndarray, w: np.ndarray, f_med: np.ndarray, max_lag: int = 24, n_boot: int = 30,
                  prior_phi: Tuple[float, float] = (0.92, 0.04), seed: int = 0) -> Dict[str, float]:
    """Intraday log-vol AR(1) + day-level vol uncertainty from the autocovariance of log|z|,
    z = r / (forecast * sqrt(w)).  gamma_h = c + nu^2 phi^h: the plateau c is the day-level dispersion, the
    decay gives (phi, nu).  Shock noise log|eps| is independent across bars so it drops out for h >= 1.

    The persistence signal is weak (log-vol variance ~0.04 against ~1.4 of shock noise per bar), so the
    estimate is noisy on short histories (sd ~0.12 at 700 days, ~0.014 at 2000).  We bootstrap days for
    standard errors and SHRINK phi toward `prior_phi=(mean, sd)` with precision weights, so a short history
    cannot produce a confidently wrong persistence.  `phi_raw` and `phi_se` are returned for inspection."""
    z = R / (f_med[:, None] * np.sqrt(w)[None, :])
    y = np.log(np.maximum(np.abs(z), 1e-3))
    y = y - y.mean(0, keepdims=True)
    phi, nu, vu = _vol_state_core(y, max_lag)
    rng = np.random.default_rng(seed)
    boots = np.array([_vol_state_core(y[rng.integers(0, len(y), len(y))], max_lag) for _ in range(n_boot)])
    se = boots.std(0)
    pm, ps = prior_phi
    wt = (1.0 / max(se[0], 1e-3) ** 2) / (1.0 / max(se[0], 1e-3) ** 2 + 1.0 / ps ** 2)
    phi_shrunk = float(wt * phi + (1 - wt) * pm)
    return {"vol_persistence": phi_shrunk, "phi_raw": phi, "phi_se": float(se[0]), "phi_weight_on_data": float(wt),
            "volvol": nu, "volvol_se": float(se[1]), "vol_uncertainty": vu, "vol_uncertainty_se": float(se[2])}


def garman_klass_var(data: Intraday) -> np.ndarray:
    """Bar-level Garman-Klass range variance (~7.4x-14x lower noise than r^2)."""
    o = np.maximum(data.open, 1e-8)
    h = np.maximum(data.high, o)
    l = np.minimum(np.maximum(data.low, 1e-8), o)
    c = np.maximum(data.close, 1e-8)
    u = np.log(h / o)
    d = np.log(l / o)
    co = np.log(c / o)
    return np.maximum(0.5 * (u - d) ** 2 - (2.0 * math.log(2.0) - 1.0) * (co ** 2), 1e-12)


def fit_vol_state_gk(
    data: Intraday,
    w: np.ndarray,
    f_med: np.ndarray,
    max_lag: int = 24,
    n_boot: int = 30,
    prior_phi: Tuple[float, float] = (0.92, 0.04),
    seed: int = 0,
) -> Dict[str, float]:
    """AR(1) log-vol + day-level dispersion via Garman-Klass OHLC range variance (higher SNR than log|r|)."""
    v_gk = garman_klass_var(data)
    z_sq = v_gk / np.maximum((f_med[:, None] ** 2) * w[None, :], 1e-18)
    y = 0.5 * np.log(np.maximum(z_sq, 1e-8))
    y = y - y.mean(0, keepdims=True)
    phi, nu, vu = _vol_state_core(y, max_lag)
    rng = np.random.default_rng(seed)
    boots = np.array([_vol_state_core(y[rng.integers(0, len(y), len(y))], max_lag) for _ in range(n_boot)])
    se = boots.std(0)
    pm, ps = prior_phi
    wt = (1.0 / max(se[0], 1e-3) ** 2) / (1.0 / max(se[0], 1e-3) ** 2 + 1.0 / ps ** 2)
    phi_shrunk = float(wt * phi + (1 - wt) * pm)
    return {
        "vol_persistence": phi_shrunk,
        "phi_raw": phi,
        "phi_se": float(se[0]),
        "phi_weight_on_data": float(wt),
        "volvol": nu,
        "volvol_se": float(se[1]),
        "vol_uncertainty": vu,
        "vol_uncertainty_se": float(se[2]),
        "estimator": "garman_klass",
    }


def fit_spot_vol_rho(
    R: np.ndarray,
    data: Intraday,
    w: np.ndarray,
    f_med: np.ndarray,
    phi: float = 0.90,
) -> Dict[str, float]:
    """Wang-Mykland discrete leverage: correlation between standardized spot return z_k and
    the next-bar AR(1) Garman-Klass log-vol innovation (g_{k+1} - phi * g_k)."""
    z = R / np.maximum(f_med[:, None] * np.sqrt(w)[None, :], 1e-12)
    v_gk = garman_klass_var(data)
    g = 0.5 * np.log(np.maximum(v_gk / np.maximum((f_med[:, None] ** 2) * w[None, :], 1e-18), 1e-8))
    g = g - g.mean(0, keepdims=True)
    if g.shape[1] < 3:
        return {"spot_vol_rho": 0.0, "se": 1.0, "n_pairs": 0}
    dg = (g[:, 2:] - float(phi) * g[:, 1:-1]).ravel()
    zx = z[:, 1:-1].ravel()
    mask = np.isfinite(dg) & np.isfinite(zx) & (np.abs(zx) < 8.0)
    dg_c = dg[mask] - dg[mask].mean()
    zx_c = zx[mask] - zx[mask].mean()
    denom = float(np.sqrt((dg_c ** 2).sum() * (zx_c ** 2).sum()))
    rho = float(np.clip((dg_c * zx_c).sum() / max(denom, 1e-12), -0.95, 0.95))
    n_pairs = int(mask.sum())
    return {
        "spot_vol_rho": rho,
        "se": round(1.0 / math.sqrt(max(n_pairs, 1)), 4),
        "n_pairs": n_pairs,
    }


def fit_ou_vwap(data: Intraday) -> Dict[str, float]:
    """Day-clustered OLS of next-bar return on ln(close/VWAP).  Slope = -kappa per bar (pooled over range and
    trend days, so it understates the range-day kappa by (1-p_trend))."""
    R, vw = data.returns(), data.vwap()
    dev = np.log(data.close / vw)[:, 5:70]
    nxt = R[:, 6:71]
    sxx_d = (dev * dev).sum(1)
    sxy_d = (dev * nxt).sum(1)
    slope = sxy_d.sum() / sxx_d.sum()
    e = nxt - slope * dev
    score = (dev * e).sum(1)
    se = math.sqrt(float((score ** 2).sum())) / float(sxx_d.sum())
    kappa = -slope
    t = slope / se
    hl = math.log(2) / kappa if kappa > 1e-9 else float("inf")
    rec = ("set ou_half_life_bars = inf (no significant reversion)" if t > -2.0 else
           f"set ou_half_life_bars ~ {hl:.0f}")
    return {"kappa_per_bar": kappa, "t_stat": t, "half_life_bars": hl, "recommendation": rec}


def nelder_mead(f: Callable[[np.ndarray], float], x0: np.ndarray, step: float = 0.35, max_iter: int = 80,
                tol: float = 1e-5) -> Tuple[np.ndarray, float]:
    n = len(x0)
    sim = [np.array(x0, dtype=float)]
    for i in range(n):
        x = np.array(x0, dtype=float)
        x[i] += step
        sim.append(x)
    fs = [f(x) for x in sim]
    for _ in range(max_iter):
        o = np.argsort(fs)
        sim, fs = [sim[i] for i in o], [fs[i] for i in o]
        if abs(fs[-1] - fs[0]) < tol:
            break
        cen = np.mean(sim[:-1], axis=0)
        xr = cen + (cen - sim[-1])
        fr = f(xr)
        if fr < fs[0]:
            xe = cen + 2 * (cen - sim[-1])
            fe = f(xe)
            sim[-1], fs[-1] = (xe, fe) if fe < fr else (xr, fr)
        elif fr < fs[-2]:
            sim[-1], fs[-1] = xr, fr
        else:
            xc = cen + 0.5 * (sim[-1] - cen)
            fc = f(xc)
            if fc < fs[-1]:
                sim[-1], fs[-1] = xc, fc
            else:
                for i in range(1, n + 1):
                    sim[i] = sim[0] + 0.5 * (sim[i] - sim[0])
                    fs[i] = f(sim[i])
    i = int(np.argmin(fs))
    return sim[i], fs[i]


def _tail_moments(z: np.ndarray) -> np.ndarray:
    u = z.ravel()
    u = u / u.std()
    q = np.quantile(u, [0.001, 0.01, 0.99, 0.999])
    return np.array([(u ** 4).mean() - 3.0, (u ** 3).mean(), q[0], q[1], q[2], q[3], np.median(np.abs(u))])


def _sim_standardised(cfg: DeskConfig, w: np.ndarray, n_paths: int, seed: int, device: str) -> np.ndarray:
    """z-scores of the ENGINE's 5-minute returns, standardised exactly like the data (forecast*sqrt(w))."""
    eng = DeskEngine(replace(cfg, monitoring="bar_close", n_paths=n_paths, eod_bar=BARS_PER_DAY,
                             use_cuda_graph=False), device=device, variance_profile=w)
    f0 = 0.0075
    sp = torch.tensor([1.0, f0, 1.0, 1.0, 1.0, 0.0, 0.0, 0.0, 0.0, cfg.p_trend_day, 0.0, 0.0],
                      dtype=torch.float32, device=eng.device)
    torch.manual_seed(seed)
    Y = eng._spot_stage(sp, 0, BARS_PER_DAY, walls=False)["Y"]
    r = (Y[1:] - Y[:-1]).cpu().numpy().T                                   # [P,75]
    return r / (f0 * np.sqrt(w)[None, :])


def fit_tails_smm(R: np.ndarray, w: np.ndarray, f_med: np.ndarray, base: DeskConfig, n_paths: int = 20_000,
                  max_iter: int = 60, device: str = "cpu", verbose: bool = False) -> Dict[str, object]:
    """Simulated method of moments for (jump intensity, down-jump scale, diffusion dof): choose them so the
    engine's standardised 5-min returns reproduce the data's kurtosis, skew, 0.1/1/99/99.9% quantiles and
    median|z|.  (Vol-state and day-level parameters in `base` should already be calibrated.)"""
    z_obs = R / (f_med[:, None] * np.sqrt(w)[None, :])
    m_obs = _tail_moments(z_obs)
    scale = 0.15 * np.abs(m_obs) + 0.05

    def to_cfg(th: np.ndarray) -> DeskConfig:
        lam = float(np.clip(math.exp(th[0]), 0.1, 8.0))
        sd = float(np.clip(math.exp(th[1]), 0.05, 0.8))
        df = float(np.clip(2.0 + math.exp(th[2]), 3.0, 40.0))
        try:
            return replace(base, jump_intensity_per_day=lam, jump_scale_dn=sd, jump_scale_up=0.72 * sd,
                           diffusion_df=df)
        except ValueError:
            return replace(base, jump_intensity_per_day=0.1, jump_scale_dn=0.05, jump_scale_up=0.036)

    def obj(th: np.ndarray) -> float:
        try:
            m = _tail_moments(_sim_standardised(to_cfg(th), w, n_paths, 1234, device))
        except ValueError:
            return 1e6
        val = float(np.sum(((m - m_obs) / scale) ** 2))
        if verbose:
            print(f"   smm obj {val:9.3f}  lam={to_cfg(th).jump_intensity_per_day:.2f} sd={to_cfg(th).jump_scale_dn:.3f} "
                  f"df={to_cfg(th).diffusion_df:.1f}")
        return val

    th0 = np.array([math.log(base.jump_intensity_per_day), math.log(base.jump_scale_dn),
                    math.log(base.diffusion_df - 2.0)])
    f0 = obj(th0)
    th, fbest = nelder_mead(obj, th0, max_iter=max_iter)
    cfg = to_cfg(th)
    return {"config": cfg, "moments_obs": m_obs, "moments_fit": _tail_moments(_sim_standardised(cfg, w, n_paths, 1234, device)),
            "moments_init": _tail_moments(_sim_standardised(to_cfg(th0), w, n_paths, 1234, device)),
            "objective_init": f0, "objective_final": fbest,
            "jump_intensity_per_day": cfg.jump_intensity_per_day, "jump_scale_dn": cfg.jump_scale_dn,
            "jump_scale_up": cfg.jump_scale_up, "diffusion_df": cfg.diffusion_df}


# ---- implied-vol block -------------------------------------------------------
def fit_skew_beta(close: np.ndarray, atm_iv: np.ndarray) -> Dict[str, float]:
    """dIV (decimal) per unit dlnS, pooled over bars, day-clustered SE.  Expect about -0.3 .. -0.8 on NIFTY."""
    dS = np.log(close[:, 1:] / close[:, :-1])
    dI = atm_iv[:, 1:] - atm_iv[:, :-1]
    sxx, sxy = (dS * dS).sum(1), (dS * dI).sum(1)
    b = sxy.sum() / sxx.sum()
    e = dI - b * dS
    se = math.sqrt(float(((dS * e).sum(1) ** 2).sum())) / float(sxx.sum())
    resid = e - e.mean()
    return {"skew_beta": float(b), "se": se, "iv_noise_per_bar": float(np.sqrt(np.mean(resid ** 2)) / np.mean(atm_iv))}


def fit_iv_tod(atm_iv: np.ndarray) -> np.ndarray:
    """Day-normalised time-of-day IV shape, 76 bar nodes (node 0 extrapolated), mean 1."""
    rel = atm_iv / atm_iv.mean(1, keepdims=True)
    t = rel.mean(0)
    t = np.convolve(np.pad(t, (1, 1), mode="edge"), [0.25, 0.5, 0.25], mode="valid")
    out = np.concatenate([[t[0] + (t[0] - t[1])], t])
    return out / out.mean()


def fit_vrp(R: np.ndarray, iv_open: np.ndarray, dte_days: np.ndarray) -> Dict[str, float]:
    """Median of [realised daily vol] / [IV_open/sqrt(252)] by DTE bucket (0-1, 1-3, >=3 calendar days).  Use the
    bucket ratio to set daily_vol = ratio * IV / sqrt(252); NEVER use a single ratio across DTEs."""
    rv = np.sqrt((R ** 2).sum(1))
    ratio = rv / (iv_open / math.sqrt(252.0))
    out = {}
    for name, lo, hi in (("dte<1", 0, 1), ("1<=dte<3", 1, 3), ("dte>=3", 3, 1e9)):
        m = (dte_days >= lo) & (dte_days < hi)
        out[name] = float(np.median(ratio[m])) if m.sum() >= 10 else float("nan")
    return out


# ---- execution block ------------------------------------------------------------
def fit_spread(bid: np.ndarray, ask: np.ndarray, tick: float = 0.05) -> Dict[str, float]:
    """Half-spread as a fraction of mid: floor (liquid options) and the tick-bound regime (cheap options)."""
    mid = 0.5 * (bid + ask)
    hs = 0.5 * (ask - bid) / mid
    liquid = mid > 80
    return {"half_spread_floor_pct": float(np.median(hs[liquid])) if liquid.sum() > 20 else float(np.median(hs)),
            "median_cheap_option_hs_pct": float(np.median(hs[mid < 20])) if (mid < 20).sum() > 20 else float("nan"),
            "tick_bound_prediction": tick / (2.0 * 10.0)}


def fit_execution(trigger: Sequence[float], fill: Sequence[float], buffer_pct: float = 0.03,
                  half_spread_pct: float = 0.0) -> Dict[str, float]:
    """Calibrate the engine's execution friction from live SL-L fills.

    Engine convention (DeskEngine._lifecycle): a normal stop fill loses half-spread +
    exec_slippage_pct relative to the trigger; a jump that trades through the SL-L limit
    loses an extra chase_slippage_pct.  `buffer_pct` is the limit distance below the trigger
    (DeskConfig.sll_buffer_pct).  Pass `half_spread_pct` from fit_spread() so spread is not
    counted twice.  Returns standard errors and the gap-through frequency.
    """
    trig = np.asarray(trigger, dtype=float)
    fil = np.asarray(fill, dtype=float)
    ok = np.isfinite(trig) & np.isfinite(fil) & (trig > 0.0)
    trig, fil = trig[ok], fil[ok]
    if trig.size < 20:
        raise ValueError("need >= 20 valid (trigger, fill) pairs")
    s = (trig - fil) / trig
    gap = s > buffer_pct
    normal = s[~gap]
    base_src = normal if normal.size >= 10 else s
    base_total = float(np.median(base_src))                    # half-spread + exec slippage
    exec_pct = max(base_total - max(float(half_spread_pct), 0.0), 0.0)
    exec_se = float(np.std(base_src, ddof=1) / math.sqrt(base_src.size)) if base_src.size > 1 else float("nan")
    if gap.any():
        chase = float(np.mean(s[gap]) - buffer_pct - base_total)
        chase_se = float(np.std(s[gap], ddof=1) / math.sqrt(gap.sum())) if gap.sum() > 1 else float("nan")
    else:
        chase = float("nan")
        chase_se = float("nan")
    return {"exec_slippage_pct": exec_pct, "exec_slippage_se": exec_se,
            "chase_slippage_pct": chase, "chase_slippage_se": chase_se,
            "p_gap_through": float(gap.mean()), "n_fills": int(trig.size), "n_gap": int(gap.sum()),
            "half_spread_pct": float(half_spread_pct), "mean_total_slippage_pct": float(np.mean(s))}


def fit_stop_slippage(trigger: np.ndarray, fill: np.ndarray, buffer_pct: float = 0.03,
                      half_spread_pct: float = 0.0) -> Dict[str, float]:
    """Deprecated alias for fit_execution()."""
    return fit_execution(trigger, fill, buffer_pct=buffer_pct, half_spread_pct=half_spread_pct)


def load_fills_csv(path: str) -> Dict[str, object]:
    """CSV with columns trigger,fill[,half_spread_pct] (case-insensitive)."""
    with open(path, newline="") as fh:
        rows = list(csv.DictReader(fh))
    if not rows:
        raise ValueError("empty fills CSV")
    keys = {k.lower().strip(): k for k in rows[0].keys()}
    if "trigger" not in keys or "fill" not in keys:
        raise ValueError("fills CSV needs columns: trigger,fill[,half_spread_pct]")
    trig = np.array([float(r[keys["trigger"]]) for r in rows], dtype=float)
    fil = np.array([float(r[keys["fill"]]) for r in rows], dtype=float)
    hs_vals = []
    if "half_spread_pct" in keys:
        hs_vals = [float(r[keys["half_spread_pct"]]) for r in rows
                   if r[keys["half_spread_pct"]] not in ("", None)]
    return {"trigger": trig, "fill": fil,
            "half_spread_pct": float(np.median(hs_vals)) if hs_vals else None}


# --------------------------------------------------------------------------- #
# One-call calibration
# --------------------------------------------------------------------------- #
@dataclass
class Calibration:
    config: DeskConfig
    variance_profile: np.ndarray
    iv_tod: Optional[np.ndarray]
    report: Dict[str, object]
    har: Dict[str, object] = field(repr=False, default_factory=dict)

    def engine(self, device: Optional[str] = None) -> DeskEngine:
        return DeskEngine(self.config, device=device, variance_profile=self.variance_profile, iv_tod=self.iv_tod)

    def next_dvol(self, rv_hist: Sequence[float]) -> float:
        """Tomorrow's `daily_vol` from the last >=22 daily realised vols (HAR-RV).  Never derive it from IV."""
        return har_next_dvol(self.har["beta"], self.report["vol_uncertainty"], rv_hist)

    def save(self, path: str) -> None:
        """JSON: calibrate offline (nightly), load inside the trading process or mcuda.APEXConfig."""
        import json
        cfg = {k: ("inf" if isinstance(v, float) and math.isinf(v) else v) for k, v in self.config.__dict__.items()}
        rep = {k: v for k, v in self.report.items() if isinstance(v, (int, float, str)) and not isinstance(v, bool)}
        params = {k: v for k, v in cfg.items() if v != "inf"}
        vol_state = {
            "phi": float(self.config.vol_persistence),
            "nu": float(self.config.volvol),
            "vu": float(self.config.vol_uncertainty),
        }
        blob = {
            "config": cfg,
            "params": params,
            "vol_state": vol_state,
            "spot_vol_rho": float(self.report.get("spot_vol_rho", 0.0)),
            "variance_profile": list(map(float, self.variance_profile)),
            "iv_tod": None if self.iv_tod is None else list(map(float, self.iv_tod)),
            "har_beta": list(map(float, self.har["beta"])) if "beta" in self.har else None,
            "report": rep,
            "format": 1,
        }
        with open(path, "w") as fh:
            json.dump(blob, fh, indent=1)

    def summary(self) -> str:
        r = self.report
        L = [f"days used                  : {r['n_days']}",
             f"HAR-RV                     : R^2 {r['har_r2']:.2f}; forecast error log-sd {r['har_resid_sd']:.3f} "
             f"(RV sampling noise {r['rv_noise_sd']:.3f})",
             f"vol state (AR1, {r.get('vol_state_estimator', 'log_abs')}) : persistence {r['vol_persistence']:.3f} "
             f"(raw {r['phi_raw']:.3f} +/- {r['phi_se']:.3f}; weight on data {r['phi_weight_on_data']:.0%}), "
             f"volvol {r['volvol']:.3f} +/- {r['volvol_se']:.3f}, "
             f"day-level uncertainty {r['vol_uncertainty']:.3f} +/- {r['vol_uncertainty_se']:.3f}",
             f"spot-vol leverage (WM)     : rho {r.get('spot_vol_rho', 0.0):+.3f} +/- {r.get('spot_vol_rho_se', 0.0):.3f}",
             f"VWAP reversion             : kappa/bar {r['ou']['kappa_per_bar']:+.4f} (t {r['ou']['t_stat']:+.1f}) -> {r['ou']['recommendation']}"]
        if "tails" in r:
            t = r["tails"]
            L.append(f"tails (SMM)                : jumps/day {t['jump_intensity_per_day']:.2f}, down-scale {t['jump_scale_dn']:.3f}, "
                     f"diffusion dof {t['diffusion_df']:.1f}; objective {t['objective_init']:.1f} -> {t['objective_final']:.1f}")
            L.append("  moments  [kurt, skew, q.1%, q1%, q99%, q99.9%, med|z|]")
            L.append("  data     " + " ".join(f"{x:7.2f}" for x in t["moments_obs"]))
            L.append("  fitted   " + " ".join(f"{x:7.2f}" for x in t["moments_fit"]))
        if "iv" in r:
            L.append(f"IV                         : skew_beta {r['iv']['skew_beta']:+.2f} (se {r['iv']['se']:.2f}), noise/bar {r['iv']['iv_noise_per_bar']:.4f}")
        if "execution" in r:
            ex = r["execution"]
            L.append(f"execution (SL-L fills)     : exec_slip {ex['exec_slippage_pct']:.4f} +/- {ex['exec_slippage_se']:.4f}, "
                     f"chase {ex['chase_slippage_pct']:.4f} +/- {ex['chase_slippage_se']:.4f}, "
                     f"gap share {ex['p_gap_through']:.1%} (n={ex['n_fills']}, gaps={ex['n_gap']})")
        L.append(f"next-day daily_vol (HAR)   : {r['next_dvol']:.4%}   <- pass as daily_vol (not IV-derived)")
        return "\n".join(L)


def calibrate_all(data: Intraday, base: Optional[DeskConfig] = None, smm: bool = True, smm_iter: int = 60,
                  device: str = "cpu", verbose: bool = False,
                  stop_fills: Optional[Tuple[Sequence[float], Sequence[float]]] = None,
                  half_spread_pct: float = 0.0) -> Calibration:
    base = base or DeskConfig()
    R = data.returns()
    w = fit_variance_profile(R)
    har = fit_har(R)
    has_ohlc_range = float((data.high > data.low).mean()) > 0.5
    vs = fit_vol_state_gk(data, w, har["f_med"]) if has_ohlc_range else fit_vol_state(R, w, har["f_med"])
    lev = fit_spot_vol_rho(R, data, w, har["f_med"], phi=vs["vol_persistence"]) if has_ohlc_range else {
        "spot_vol_rho": 0.0, "se": 1.0, "n_pairs": 0
    }
    ou = fit_ou_vwap(data)
    cfg = replace(base, vol_persistence=vs["vol_persistence"], volvol=vs["volvol"],
                  vol_uncertainty=min(vs["vol_uncertainty"], 0.6),
                  ou_half_life_bars=(ou["half_life_bars"] if ou["t_stat"] < -2.0 else float("inf")),
                  ou_mode="dynamic")                       # fit_ou_vwap estimates reversion to the MOVING VWAP
    ex: Optional[Dict[str, float]] = None
    if stop_fills is not None:
        ex = fit_execution(stop_fills[0], stop_fills[1], buffer_pct=cfg.sll_buffer_pct,
                           half_spread_pct=half_spread_pct)
        cfg = replace(cfg, exec_slippage_pct=ex["exec_slippage_pct"],
                      **({"chase_slippage_pct": max(ex["chase_slippage_pct"], 0.0)}
                         if math.isfinite(ex["chase_slippage_pct"]) else {}))
    report: Dict[str, object] = {
        "n_days": data.n_days,
        "har_r2": har["r2"],
        "har_resid_sd": har["resid_sd"],
        "rv_noise_sd": har["rv_noise_sd"],
        "vol_state_estimator": vs.get("estimator", "log_abs"),
        "spot_vol_rho": lev["spot_vol_rho"],
        "spot_vol_rho_se": lev["se"],
        "ou": ou,
        **{k: vs[k] for k in ("vol_persistence", "phi_raw", "phi_se", "phi_weight_on_data",
                               "volvol", "volvol_se", "vol_uncertainty", "vol_uncertainty_se")},
    }
    if ex is not None:
        report["execution"] = ex
    if smm:
        tl = fit_tails_smm(R, w, har["f_med"], cfg, max_iter=smm_iter, device=device, verbose=verbose)
        cfg = tl["config"]
        report["tails"] = tl
    tod = None
    if data.atm_iv is not None:
        sk = fit_skew_beta(data.close, data.atm_iv)
        cfg = replace(cfg, skew_beta=sk["skew_beta"], iv_noise_per_bar=max(sk["iv_noise_per_bar"], 1e-4))
        tod = fit_iv_tod(data.atm_iv)
        report["iv"] = sk
    report["next_dvol"] = har["next_dvol"](har["rv"])
    return Calibration(cfg, w, tod, report, har)


def load_calibration(path: str) -> Calibration:
    import json
    with open(path) as fh:
        b = json.load(fh)
    cfg = DeskConfig(**{k: (float("inf") if v == "inf" else v) for k, v in b["config"].items()})
    har = {"beta": np.array(b["har_beta"])} if b.get("har_beta") else {}
    return Calibration(cfg, np.array(b["variance_profile"]),
                       None if b["iv_tod"] is None else np.array(b["iv_tod"]), b["report"], har)


# --------------------------------------------------------------------------- #
# Validation: does the simulated distribution match what actually happened?
# --------------------------------------------------------------------------- #
def pit_values(sim_samples: Sequence[np.ndarray], realised: Sequence[float], rng=None) -> np.ndarray:
    """Randomised probability-integral transform of each realised P&L in its own simulated distribution."""
    rng = rng or np.random.default_rng(0)
    u = []
    for s, x in zip(sim_samples, realised):
        lo, hi = float((s < x).mean()), float((s <= x).mean())
        u.append(lo + rng.random() * (hi - lo))
    return np.array(u)


def pit_report(u: np.ndarray, n_eff: Optional[int] = None) -> Dict[str, float]:
    """KS distance of PIT from U(0,1) (calibrated => u ~ U), central-interval and TAIL coverage.
    `n_eff` = number of independent observations (use #days when entry windows overlap within a day)."""
    n = len(u)
    uu = np.sort(u)
    ks = float(max(np.max(np.arange(1, n + 1) / n - uu), np.max(uu - np.arange(0, n) / n)))
    crit = 1.36 / math.sqrt(n_eff or n)                                  # 5% KS critical value
    return {"n": n, "ks": ks, "ks_crit_5pct": crit, "calibrated": ks < crit,
            "coverage_50": float(((u > 0.25) & (u < 0.75)).mean()),
            "coverage_90": float(((u > 0.05) & (u < 0.95)).mean()),
            "tail_lo_1pct": float((u < 0.01).mean()), "tail_hi_1pct": float((u > 0.99).mean()),
            "mean_pit": float(u.mean())}


def spot_forecast_pit(data: Intraday, cal: "Calibration", horizon_bars: int = 6,
                      entries: Sequence[int] = tuple(range(0, 66, 6)), n_paths: int = 20_000, n_ell: int = 9,
                      f_scale: float = 1.0, seed: int = 0, device: str = "cpu") -> np.ndarray:
    """HIGH-POWER validation of the spot generator.  For every day and every entry bar in `entries`, the realised
    `horizon_bars` forward return is scored in the engine's predictive distribution (conditioned on the day's HAR
    vol forecast, marginal over the intraday vol state).  Thousands of continuous observations: measured on synthetic
    data it rejects a 20% vol UNDER-forecast clearly (KS 0.065 vs 0.039) and a 40% over-forecast, while trade-level
    P&L validation cannot see even a 2x error at 160 trades.  (Over-forecasts are the harder side to detect.)
    `f_scale` multiplies the forecast (use it to test sensitivity)."""
    R = data.returns()
    cfg = cal.config
    f_med = cal.har["f_med"] * f_scale
    eng = DeskEngine(replace(cfg, monitoring="bar_close", n_paths=n_paths, eod_bar=BARS_PER_DAY,
                             use_cuda_graph=False), device=device, variance_profile=cal.variance_profile)
    f0 = 0.0075
    zq = [NormalDist().inv_cdf((i + 0.5) / n_ell) for i in range(n_ell)]       # stationary vol-state quantiles
    dvol_d = f_med * math.exp(cfg.vol_uncertainty ** 2)                        # engine convention
    us = []
    for e in entries:
        pooled = []
        for z in zq:
            sp = torch.tensor([1.0, f0, 1.0, 1.0, 1.0, 0.0, 0.0, 0.0, 0.0, cfg.p_trend_day, 0.0, cfg.volvol * z],
                              dtype=torch.float32, device=eng.device)
            torch.manual_seed(seed + e)
            pooled.append(eng._spot_stage(sp, e, horizon_bars, walls=False)["Y"][-1].cpu().numpy() / f0)
        pooled = np.sort(np.concatenate(pooled))
        real = R[:, e: e + horizon_bars].sum(1) / dvol_d
        us.append(np.searchsorted(pooled, real) / len(pooled))
    return np.concatenate(us)


def reliability(p_pred: np.ndarray, outcome: np.ndarray, bins: int = 5) -> Dict[str, object]:
    """Reliability table of probability forecasts + Brier score + skill vs the base rate."""
    p, y = np.asarray(p_pred, float), np.asarray(outcome, float)
    edges = np.quantile(p, np.linspace(0, 1, bins + 1))
    rows = []
    for i in range(bins):
        m = (p >= edges[i]) & ((p <= edges[i + 1]) if i == bins - 1 else (p < edges[i + 1]))
        if m.sum():
            rows.append((float(p[m].mean()), float(y[m].mean()), int(m.sum())))
    brier = float(np.mean((p - y) ** 2))
    base = float(np.mean((y.mean() - y) ** 2))
    return {"table": rows, "brier": brier, "brier_skill_vs_base_rate": 1.0 - brier / max(base, 1e-12)}


def walk_forward(engine: DeskEngine, trades: Sequence[Dict[str, object]], seed: int = 1) -> Dict[str, object]:
    """Each trade: dict(engine kwargs ... , realised_net_inr=float, [seed]).  Re-simulates every trade with
    ONLY the inputs known at entry and scores the realised outcome in the simulated distribution."""
    samples, real, p_prof, won = [], [], [], []
    for i, t in enumerate(trades):
        t = dict(t)
        x = float(t.pop("realised_net_inr"))
        r = engine.simulate(**t, seed=seed + i, return_paths=True)
        samples.append(r["paths"]["net"].cpu().numpy())
        real.append(x)
        p_prof.append(r["p_net_profit"])
        won.append(1.0 if x > 0 else 0.0)
    u = pit_values(samples, real)
    return {"pit": pit_report(u), "reliability_p_profit": reliability(np.array(p_prof), np.array(won))}


# --------------------------------------------------------------------------- #
# Synthetic history with KNOWN parameters (test bench for the estimators)
# --------------------------------------------------------------------------- #
def make_synthetic_history(cfg: Optional[DeskConfig] = None, n_days: int = 600, seed: int = 0,
                           day_vol_sd: float = 0.25, day_vol_persistence: float = 0.96,
                           base_dvol: float = 0.0075, with_iv: bool = True, iv_skew_beta: float = -0.5,
                           device: str = "cpu") -> Intraday:
    """5-minute OHLCV(+ATM IV) generated by the engine's own spot process (single bridge per bar for H/L) with a
    persistent day-level vol path.  Truth = the DeskConfig passed in."""
    cfg = cfg or DeskConfig()
    eng = DeskEngine(replace(cfg, monitoring="intrabar", substeps=1, n_paths=n_days, eod_bar=BARS_PER_DAY,
                             use_cuda_graph=False), device=device)
    sp = torch.tensor([1.0, 0.0075, 1.0, 1.0, 1.0, 0.0, 0.0, 0.0, 0.0, cfg.p_trend_day, 0.0, 0.0],
                      dtype=torch.float32, device=eng.device)
    torch.manual_seed(seed)
    pk = eng._spot_stage(sp, 0, BARS_PER_DAY, walls=False)
    P = eng.P
    rng = np.random.default_rng(seed)
    lv = np.zeros(P)
    for d in range(1, P):
        lv[d] = day_vol_persistence * lv[d - 1] + day_vol_sd * math.sqrt(1 - day_vol_persistence ** 2) * rng.standard_normal()
    scale = (base_dvol / 0.0075) * np.exp(lv - lv.mean())
    sc = torch.tensor(scale, dtype=torch.float32, device=eng.device).unsqueeze(0)
    Y = (pk["Y"] * sc).cpu().numpy().T                                  # [P,76]
    Ylo = (pk["Ylo"] * sc).cpu().numpy().T
    Yhi = (pk["Yhi"] * sc).cpu().numpy().T
    S0 = 25000.0 * np.exp(rng.normal(0, 0.05, P))
    close = S0[:, None] * np.exp(Y[:, 1:])
    open_ = S0[:, None] * np.exp(Y[:, :-1])
    high = S0[:, None] * np.exp(np.maximum(Yhi, Y[:, 1:]))
    low = S0[:, None] * np.exp(np.minimum(Ylo, Y[:, 1:]))
    w = eng._w_np
    vol = (1e5 * np.sqrt(w)[None, :] * np.exp(0.3 * rng.standard_normal((P, BARS_PER_DAY)))).round()
    iv = None
    if with_iv:
        tod = 1.0 + 0.06 * np.exp(-np.arange(BARS_PER_DAY + 1) / 10.0) - 0.03 * np.arange(BARS_PER_DAY + 1) / 75.0
        base_iv = 0.15 * np.exp(0.25 * lv)
        dY = Y[:, 1:] - Y[:, :1]
        noise = np.cumsum(rng.standard_normal((P, BARS_PER_DAY)) * 0.0015, 1)
        iv = base_iv[:, None] * tod[None, 1:] + iv_skew_beta * dY + noise
    dates = [(_dt.date(2020, 1, 1) + _dt.timedelta(days=i)).isoformat() for i in range(P)]
    return Intraday(dates, open_, high, low, close, vol, iv)


# --------------------------------------------------------------------------- #
# Self-test: parameter recovery on synthetic data with KNOWN truth
# --------------------------------------------------------------------------- #
def _ok(cond: bool, msg: str) -> None:
    print(("PASS  " if cond else "FAIL  ") + msg)
    if not cond:
        raise AssertionError(msg)


def selftest(device: str = "cpu") -> None:
    truth = DeskConfig(vol_persistence=0.92, volvol=0.20, vol_uncertainty=0.15, jump_intensity_per_day=2.5,
                       jump_scale_dn=0.30, jump_scale_up=0.216, diffusion_df=6.0, ou_half_life_bars=float("inf"),
                       skew_beta=-0.5, iv_noise_per_bar=0.003)
    t0 = time.time()
    data = make_synthetic_history(truth, n_days=2500, seed=3, device=device)
    print(f"synthetic history: {data.n_days} days x 75 bars generated in {time.time() - t0:.1f}s "
          f"(truth: persistence 0.92, volvol 0.20, day-level 0.15 [+ forecast noise], jumps 2.5/day, df 6, OU off)")
    R = data.returns()

    import os, tempfile
    with tempfile.TemporaryDirectory() as td:                                   # CSV loader round trip
        p = os.path.join(td, "bars.csv")
        with open(p, "w", newline="") as fh:
            fh.write("datetime,open,high,low,close,volume\n")
            for d in range(60):
                day = _dt.date.fromisoformat(data.dates[d])
                for k in range(BARS_PER_DAY):
                    tt = _dt.datetime.combine(day, _dt.time(9, 15)) + _dt.timedelta(minutes=5 * k)
                    fh.write(f"{tt:%Y-%m-%d %H:%M:%S},{data.open[d,k]:.4f},{data.high[d,k]:.4f},{data.low[d,k]:.4f},"
                             f"{data.close[d,k]:.4f},{data.volume[d,k]:.0f}\n")
            fh.write("2020-03-01 09:15:00,1,1,1,1,1\n")                         # incomplete day must be dropped
        back = load_csv(p)
        _ok(back.n_days == 60 and float(np.abs(back.close - data.close[:60]).max()) < 1e-3,
            "CSV loader: 60 complete days round-trip, incomplete day dropped")

    w = fit_variance_profile(R)
    w0 = DeskEngine(truth, device=device)._w_np
    _ok(float(np.abs(w - w0).sum()) < 0.12, f"variance profile recovered (L1 error {float(np.abs(w - w0).sum()):.3f})")

    har = fit_har(R)
    _ok(har["r2"] > 0.2 and abs(har["beta"][1] + har["beta"][2] + har["beta"][3] - 1.0) < 0.35,
        f"HAR-RV: persistence found (R^2 {har['r2']:.2f}); forecast error log-sd {har['resid_sd']:.3f}, noise {har['rv_noise_sd']:.3f}")

    vs = fit_vol_state(R, w, har["f_med"])
    _ok(abs(vs["phi_raw"] - 0.92) < 0.06 and abs(vs["volvol"] - 0.20) < 0.06,
        f"vol state recovered (2500 d): persistence {vs['phi_raw']:.3f} +/- {vs['phi_se']:.3f} (truth .92), "
        f"volvol {vs['volvol']:.3f} +/- {vs['volvol_se']:.3f} (truth .20), day-level {vs['vol_uncertainty']:.3f}")
    Rs = R[:500]
    vs_s = fit_vol_state(Rs, w, har["f_med"][:500])
    _ok(vs_s["phi_se"] > vs["phi_se"] and abs(vs_s["vol_persistence"] - 0.92) <= abs(vs_s["phi_raw"] - 0.92) + 0.02,
        f"short history (500 d): phi se {vs_s['phi_se']:.3f} > {vs['phi_se']:.3f}; shrunk {vs_s['vol_persistence']:.3f} "
        f"(raw {vs_s['phi_raw']:.3f}, {vs_s['phi_weight_on_data']:.0%} weight on data)")
    vs_gk = fit_vol_state_gk(data, w, har["f_med"])
    _ok(abs(vs_gk["phi_raw"] - 0.92) < 0.04 and abs(vs_gk["volvol"] - 0.20) < 0.05 and vs_gk["phi_se"] < vs["phi_se"],
        f"GK range vol state (2500 d): phi {vs_gk['phi_raw']:.3f} +/- {vs_gk['phi_se']:.3f} (< {vs['phi_se']:.3f}), "
        f"nu {vs_gk['volvol']:.3f} +/- {vs_gk['volvol_se']:.3f}")
    lev = fit_spot_vol_rho(R, data, w, har["f_med"], phi=vs_gk["vol_persistence"])
    _ok(abs(lev["spot_vol_rho"]) < 0.05 and lev["n_pairs"] > 100_000,
        f"Wang-Mykland leverage on zero-rho synthetic OHLC: rho={lev['spot_vol_rho']:+.4f} +/- {lev['se']:.4f}")

    ou = fit_ou_vwap(data)
    _ok(ou["t_stat"] > -2.5, f"VWAP reversion absent in OU-off data: kappa {ou['kappa_per_bar']:+.4f}, t={ou['t_stat']:+.1f}")
    truth_ou = replace(truth, ou_half_life_bars=15.0, p_trend_day=0.0)
    d_ou = make_synthetic_history(truth_ou, n_days=500, seed=4, with_iv=False, device=device)
    ou2 = fit_ou_vwap(d_ou)
    _ok(ou2["kappa_per_bar"] > 0.004 and ou2["t_stat"] < -3.0,
        f"VWAP reversion detected in OU-on data (half-life 15): kappa {ou2['kappa_per_bar']:+.4f}, t={ou2['t_stat']:+.1f}")

    rng_x = np.random.default_rng(7)
    n_x = 2000
    trig_x = np.full(n_x, 100.0)
    gap_x = rng_x.random(n_x) < 0.10
    tot_x = 0.002 + 0.003 + rng_x.normal(0.0, 0.001, n_x)
    tot_x[gap_x] = 0.03 + 0.005 + 0.02 + rng_x.normal(0.0, 0.002, int(gap_x.sum()))
    ex_x = fit_execution(trig_x, trig_x * (1.0 - tot_x), buffer_pct=0.03, half_spread_pct=0.002)
    _ok(abs(ex_x["exec_slippage_pct"] - 0.003) < 0.0002 and abs(ex_x["chase_slippage_pct"] - 0.02) < 0.002
        and abs(ex_x["p_gap_through"] - 0.10) < 0.02,
        f"execution friction recovered from SL-L fills: exec {ex_x['exec_slippage_pct']:.4f} (truth 0.003), "
        f"chase {ex_x['chase_slippage_pct']:.4f} (truth 0.020), gap share {ex_x['p_gap_through']:.1%}")
    sk = fit_skew_beta(data.close, data.atm_iv)
    _ok(abs(sk["skew_beta"] + 0.5) < 0.1, f"IV skew beta recovered: {sk['skew_beta']:+.2f} +/- {sk['se']:.2f} (truth -0.50)")
    tod = fit_iv_tod(data.atm_iv)
    _ok(tod[1] > tod[40] > tod[75] * 0.97 and abs(tod.mean() - 1) < 1e-9, "IV time-of-day shape recovered (open rich, decays)")

    # tails: SMM should reproduce the data's tail moments starting from a mis-specified config
    base = replace(truth, jump_intensity_per_day=1.0, jump_scale_dn=0.15, jump_scale_up=0.108, diffusion_df=15.0,
                   vol_persistence=vs["vol_persistence"], volvol=vs["volvol"], vol_uncertainty=vs["vol_uncertainty"])
    t0 = time.time()
    tl = fit_tails_smm(R, w, har["f_med"], base, n_paths=12_000, max_iter=45, device=device)
    err0 = np.abs(tl["moments_init"] - tl["moments_obs"])
    err1 = np.abs(tl["moments_fit"] - tl["moments_obs"])
    _ok(tl["objective_final"] < 0.35 * tl["objective_init"],
        f"SMM tails: objective {tl['objective_init']:.1f} -> {tl['objective_final']:.1f} in {time.time() - t0:.0f}s; "
        f"kurtosis {tl['moments_init'][0]:.1f} -> {tl['moments_fit'][0]:.1f} (data {tl['moments_obs'][0]:.1f})")
    print("      fitted: jumps/day %.2f  down-scale %.3f  diffusion dof %.1f   (truth 2.5 / 0.30 / 6; tail parameters are only "
          "weakly separately identified -- moments are what is matched)" % (tl["jump_intensity_per_day"], tl["jump_scale_dn"], tl["diffusion_df"]))

    # one-call API
    cal = calibrate_all(data, base=truth, smm=False, device=device)
    _ok(cal.config.skew_beta < -0.3 and math.isinf(cal.config.ou_half_life_bars), "calibrate_all assembles a DeskConfig")
    print(cal.summary())
    with tempfile.TemporaryDirectory() as td:                                   # save / load round trip
        pth = os.path.join(td, "calib.json")
        cal.save(pth)
        back = load_calibration(pth)
        tr = dict(spot=25000., strike=25000., option_type="CE", days_to_expiry=2.0, iv=0.16, daily_vol=0.0075, entry_bar=2)
        ra = replace(cal.config, n_paths=2000, use_cuda_graph=False)
        rb = replace(back.config, n_paths=2000, use_cuda_graph=False)
        e1 = DeskEngine(ra, device=device, variance_profile=cal.variance_profile, iv_tod=cal.iv_tod)
        e2 = DeskEngine(rb, device=device, variance_profile=back.variance_profile, iv_tod=back.iv_tod)
        _ok(back.config == cal.config and e1.simulate(**tr, seed=3)["expected_value_inr"] == e2.simulate(**tr, seed=3)["expected_value_inr"]
            and abs(cal.next_dvol(cal.har["rv"]) - back.next_dvol(cal.har["rv"])) < 1e-12,
            "calibration JSON round trip: identical config, identical simulation, identical HAR forecast")

    # validation 1 (HIGH POWER): spot generator vs realised forward returns on every entry bar of every day
    cal2 = calibrate_all(data, base=truth, smm=False, device=device)
    sub = Intraday(data.dates[:1200], data.open[:1200], data.high[:1200], data.low[:1200], data.close[:1200],
                   data.volume[:1200], None)
    cal2.har = {**cal2.har, "f_med": cal2.har["f_med"][:1200]}
    nd = sub.n_days
    for nm, fs, want in (("correct vol forecast", 1.0, True), ("forecast 40% too high", 1.40, False),
                         ("forecast 20% too low", 0.80, False)):
        u = spot_forecast_pit(sub, cal2, f_scale=fs, device=device)
        rep = pit_report(u, n_eff=nd)
        _ok(rep["calibrated"] == want,
            f"spot-PIT [{nm:22s}] n={rep['n']}: KS {rep['ks']:.3f} vs crit {rep['ks_crit_5pct']:.3f}; "
            f"90% cover {rep['coverage_90']:.0%}, tails {rep['tail_lo_1pct']:.1%}/{rep['tail_hi_1pct']:.1%} (ideal 1%)")

    # validation 2 (LOW POWER, documented): trade-level P&L PIT -- fine as a sanity check, useless as a detector
    eng_ok = DeskEngine(replace(truth, n_paths=2000, use_cuda_graph=False), device=device)
    rng = np.random.default_rng(5)
    smp, real = [], []
    for i in range(40):
        bt = dict(spot=25000.0, strike=float(25000 + 50 * rng.integers(-2, 3)),
                  option_type="CE" if rng.random() < 0.5 else "PE", days_to_expiry=2.0, iv=0.17, daily_vol=0.0075,
                  lots=1, entry_bar=int(rng.integers(0, 20)))
        smp.append(eng_ok.simulate(**bt, seed=1 + i, return_paths=True)["paths"]["net"].cpu().numpy())
        real.append(float(eng_ok.simulate(**bt, seed=10_000 + i, return_paths=True)["paths"]["net"][7]))
    rep = pit_report(pit_values(smp, real))
    _ok(rep["calibrated"], f"trade-level PIT accepts the correct model (KS {rep['ks']:.3f}).  NOTE: measured power is low -- a 2x "
                           f"vol error is NOT rejected at 160 trades; validate the spot generator (spot_forecast_pit) instead")
    print("All calibration tests passed.")


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--csv", help="5-minute OHLCV CSV to calibrate on")
    ap.add_argument("--fills-csv", help="SL-L fills CSV columns trigger,fill[,half_spread_pct]")
    ap.add_argument("--no-smm", action="store_true")
    ap.add_argument("--save", help="write the calibration to this JSON file")
    ap.add_argument("--device", default=None)
    a = ap.parse_args()
    dev = a.device or ("cuda" if torch.cuda.is_available() else "cpu")
    if a.selftest or not a.csv:
        selftest(dev if a.device else "cpu")
    else:
        stop_fills, half_spread = None, 0.0
        if a.fills_csv:
            fl = load_fills_csv(a.fills_csv)
            stop_fills = (fl["trigger"], fl["fill"])
            if fl["half_spread_pct"] is not None:
                half_spread = float(fl["half_spread_pct"])
        cal = calibrate_all(load_csv(a.csv), smm=not a.no_smm, device=dev, verbose=True,
                            stop_fills=stop_fills, half_spread_pct=half_spread)
        print(cal.summary())
        if a.save:
            cal.save(a.save)
            print(f"saved -> {a.save}  (load with desk_calibrate.load_calibration(path).engine())")
