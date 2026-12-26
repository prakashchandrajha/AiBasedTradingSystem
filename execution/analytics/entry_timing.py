#!/usr/bin/env python3
"""
Shadow Optimal Entry Timing, Pooled Mid-Quote Variance Ratio & Spitzer Filter (`P4`).

Design rules (`md files/whattodopart2.md` Items 45-50):
1. Computes Variance Ratios strictly on underlying SPOT/FUTURES MID-QUOTES with `>= 30` ticks guard
   (option bid-ask bounce fakes microstructure statistics).
2. Uses pooled multi-day OU `kappa` (`nifty_5m.csv` + `tape_*.db`) — never estimates `kappa` live
   from a tiny 30-observation 1m window (`SE ~ 0.40`).
3. Preserves `confirm_polls=2` in production triggers and `J=0` jump-free reclaim default until
   counterfactual replay proves higher net edge.
4. Strictly SHADOW-ONLY (`shadow_only=True`, no blocking or live order calls).
"""
from __future__ import annotations

import csv
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

MIN_MIDQUOTE_VR_TICKS = 30
DEFAULT_RECLAIM_J = 0
DEFAULT_POOLED_VR_1M_4S = 1.009
DEFAULT_POOLED_VR_5M_1M = 0.679


def _norm_cdf(x: float) -> float:
    return 0.5 * math.erfc(-float(x) / math.sqrt(2.0))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * float(x) * float(x)) / math.sqrt(2.0 * math.pi)


def mills(u: float) -> float:
    """Standard normal inverse Mills ratio `(1 - Phi(u)) / phi(u)`."""
    u_v = float(u)
    p = _norm_pdf(u_v)
    if p <= 1e-300:
        return 0.0
    return (0.5 * math.erfc(u_v / math.sqrt(2.0))) / p


def pullback_depth(expected_move_net_cost_pts: float, sigma_wait_pts: float) -> float:
    """Optimal limit pullback depth in points before buying (0.0 => enter immediately at market)."""
    s = max(1e-9, float(sigma_wait_pts or 0.0))
    g0 = float(expected_move_net_cost_pts or 0.0)
    a = g0 / s
    if a >= math.sqrt(math.pi / 2.0):
        return 0.0
    lo, hi = 0.0, max(10.0, 2.0 - a)
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        if mid < 30.0 and (mills(mid) - mid - a) > 0.0:
            lo = mid
        else:
            hi = mid
    return round(s * lo, 3)


def survive_probs(theta: float, n_polls: int) -> List[float]:
    """Spitzer identity: probability all partial sums `S_1 > 0 .. S_k > 0` for `k = 0..n_polls`."""
    th = float(theta)
    n = max(0, int(n_polls))
    probs = [1.0]
    for k in range(1, n + 1):
        val = sum(_norm_cdf(th * math.sqrt(float(j))) * probs[k - j] for j in range(1, k + 1)) / float(k)
        probs.append(val)
    return probs


def best_confirm_polls(
    prior_true: float,
    gain_pts: float,
    loss_pts: float,
    theta1: float,
    theta0: float,
    drift_cost_per_poll: float,
    nmax: int = 8,
) -> Tuple[Optional[int], float]:
    """Optimal Spitzer confirmation poll count `k in 1..nmax` (None => stand aside)."""
    n_m = max(1, int(nmax))
    p1 = survive_probs(theta1, n_m - 1)
    p0 = survive_probs(theta0, n_m - 1)
    pt = min(1.0, max(0.0, float(prior_true)))
    vals = [
        pt * p1[k - 1] * (float(gain_pts) - float(drift_cost_per_poll) * float(k - 1))
        - (1.0 - pt) * p0[k - 1] * float(loss_pts)
        for k in range(1, n_m + 1)
    ]
    best_idx = max(range(n_m), key=vals.__getitem__)
    best_ev = float(vals[best_idx])
    return (best_idx + 1, round(best_ev, 4)) if best_ev > 0.0 else (None, 0.0)


def variance_ratio_midquote(
    midquote_prices: Sequence[float],
    q: int = 12,
    *,
    min_ticks: int = MIN_MIDQUOTE_VR_TICKS,
    outlier_ret_cap: float = 0.008,
) -> Dict[str, Any]:
    """Computes `VR(q) = Var(r_q) / (q * Var(r_1))` on underlying mid-quotes (>=30 ticks guard)."""
    q_i = max(2, int(q))
    px = [float(x) for x in midquote_prices if x is not None and math.isfinite(float(x)) and float(x) > 0.0]
    if len(px) < max(q_i + 2, int(min_ticks)):
        return {"status": "insufficient_ticks", "n_ticks": len(px), "min_ticks": int(min_ticks), "vr": None}

    cap1 = max(1e-4, float(outlier_ret_cap))
    capq = cap1 * math.sqrt(float(q_i)) * 1.5
    r1 = [math.log(px[i] / px[i - 1]) for i in range(1, len(px)) if abs(math.log(px[i] / px[i - 1])) <= cap1]
    rq = [math.log(px[i] / px[i - q_i]) for i in range(q_i, len(px)) if abs(math.log(px[i] / px[i - q_i])) <= capq]
    if len(r1) < max(10, int(min_ticks) - 1) or len(rq) < 5:
        return {"status": "insufficient_ticks", "n_ticks": len(r1), "min_ticks": int(min_ticks), "vr": None}

    m1 = sum(r1) / len(r1)
    mq = sum(rq) / len(rq)
    v1 = sum((x - m1) ** 2 for x in r1) / max(1, len(r1) - 1)
    vq = sum((x - mq) ** 2 for x in rq) / max(1, len(rq) - 1)
    if v1 <= 1e-18:
        return {"status": "flat_series", "n_ticks": len(r1), "min_ticks": int(min_ticks), "vr": 1.0}
    vr = vq / (float(q_i) * v1)
    return {
        "status": "ok",
        "q": q_i,
        "n_1": len(r1),
        "n_q": len(rq),
        "vr": round(vr, 4),
    }


def estimate_ou_kappa_pooled(
    series_list: Sequence[Sequence[float]],
    *,
    dt_minutes: float = 5.0,
    outlier_ret_cap: float = 0.012,
) -> Dict[str, Any]:
    """Pools first-order return autocorrelation & 2-horizon variance decay across multi-day series."""
    r1_all: List[float] = []
    r1_lag: List[float] = []
    r2_all: List[float] = []
    cap = max(1e-4, float(outlier_ret_cap))
    for seq in series_list:
        px = [float(x) for x in seq if x is not None and math.isfinite(float(x)) and float(x) > 0.0]
        if len(px) < 4:
            continue
        rets = [math.log(px[i] / px[i - 1]) for i in range(1, len(px))]
        clean = [r if abs(r) <= cap else None for r in rets]
        for i in range(1, len(clean)):
            if clean[i] is not None and clean[i - 1] is not None:
                r1_lag.append(float(clean[i - 1]))
                r1_all.append(float(clean[i]))
                r2 = float(clean[i - 1]) + float(clean[i])
                r2_all.append(r2)
    n = len(r1_all)
    if n < 20:
        return {"status": "insufficient_obs", "n_obs": n, "kappa_per_min": 0.0, "vr_2": 1.0, "ac1": 0.0}

    mx = sum(r1_lag) / n
    my = sum(r1_all) / n
    vx = sum((x - mx) ** 2 for x in r1_lag)
    vy = sum((y - my) ** 2 for y in r1_all)
    cov = sum((x - mx) * (y - my) for x, y in zip(r1_lag, r1_all))
    ac1 = cov / max(1e-18, math.sqrt(vx * vy))
    v1 = vy / max(1, n - 1)
    m2 = sum(r2_all) / len(r2_all)
    v2 = sum((z - m2) ** 2 for z in r2_all) / max(1, len(r2_all) - 1)
    vr2 = v2 / max(1e-18, 2.0 * v1)
    # Continuous-time OU discrete lag-1 return autocorrelation matches negative AR(1) when mean-reverting.
    dt = max(0.05, float(dt_minutes))
    kappa = max(0.0, -ac1) / dt if ac1 < 0.0 else 0.0
    half_life = (math.log(2.0) / kappa) if kappa > 1e-6 else None
    return {
        "status": "ok",
        "n_obs": n,
        "ac1": round(ac1, 4),
        "vr_2": round(vr2, 4),
        "kappa_per_min": round(kappa, 5),
        "half_life_min": round(half_life, 1) if half_life is not None else None,
    }


def evaluate_entry_timing_shadow(
    *,
    spot: float,
    prices_midquote: Optional[Sequence[float]] = None,
    atr_5m: float = 0.0,
    wait_minutes: float = 2.0,
    expected_move_pts: float = 0.0,
    cost_pts: float = 0.0,
    reclaim_jumps_j: int = DEFAULT_RECLAIM_J,
    pooled_vr_1m_4s: float = DEFAULT_POOLED_VR_1M_4S,
    pooled_vr_5m_1m: float = DEFAULT_POOLED_VR_5M_1M,
) -> Dict[str, Any]:
    """Computes shadow entry-timing & pullback diagnostics (`J=0` jump-free default)."""
    vr_res = variance_ratio_midquote(prices_midquote or [], q=12)
    sig_5m = max(1.0, float(atr_5m or 0.0) * 0.72) if atr_5m > 0 else max(1.0, float(spot or 0.0) * 0.0015)
    sig_wait = sig_5m * math.sqrt(max(0.05, float(wait_minutes)) / 5.0)
    g0 = float(expected_move_pts or 0.0) - float(cost_pts or 0.0)
    pb_depth = pullback_depth(g0, sig_wait)
    sp_opt, sp_ev = best_confirm_polls(
        prior_true=0.55,
        gain_pts=max(1.0, abs(float(expected_move_pts or 8.0))),
        loss_pts=max(1.0, sig_5m),
        theta1=0.12,
        theta0=-0.04,
        drift_cost_per_poll=0.10 * sig_wait / math.sqrt(max(1.0, float(wait_minutes) * 15.0)),
    )
    hint = "wait_pullback" if pb_depth > 0.25 * sig_wait else "enter_now"
    return {
        "shadow_only": True,
        "reclaim_jumps_j": int(reclaim_jumps_j),
        "vr_midquote": vr_res,
        "pooled_vr_1m_4s": round(float(pooled_vr_1m_4s), 4),
        "pooled_vr_5m_1m": round(float(pooled_vr_5m_1m), 4),
        "pullback_depth_pts": pb_depth,
        "spitzer_recommended_polls": sp_opt,
        "spitzer_shadow_ev_pts": sp_ev,
        "active_confirm_polls": 2,
        "timing_hint": hint,
    }


def calibrate_entry_timing_on_corpus(
    db_paths: Sequence[str],
    *,
    csv_path: Optional[str] = None,
    symbol: str = "NIFTY",
) -> Dict[str, Any]:
    """Benchmarks pooled VR(1m/4s), VR(5m/1m), wick decay, Spitzer confirm_polls=2..5, and csv kappa."""
    from execution.data.tape import load_ticks

    tape_series: List[List[float]] = []
    r4_clean: List[float] = []
    r60_clean: List[float] = []
    r300_clean: List[float] = []
    confirm_stats: Dict[int, List[float]] = {k: [] for k in (2, 3, 4, 5)}

    for p in db_paths:
        rows = load_ticks(p, symbol)
        s = rows.get("spot")
        ts = rows.get("ts")
        if s is None or ts is None or len(s) < 200:
            continue
        clean_px: List[float] = []
        for k in range(len(s)):
            v = float(s[k])
            if v <= 0.0:
                continue
            if clean_px and abs(math.log(v / clean_px[-1])) > 0.006:
                continue
            clean_px.append(v)
        if len(clean_px) >= 60:
            tape_series.append(clean_px)
        for k in range(1, len(s)):
            if s[k] > 0 and s[k - 1] > 0 and 2.0 <= ts[k] - ts[k - 1] <= 8.0:
                r = math.log(float(s[k]) / float(s[k - 1]))
                if abs(r) < 0.006:
                    r4_clean.append(r)
        for k in range(15, len(s)):
            if s[k] > 0 and s[k - 15] > 0 and 45.0 <= ts[k] - ts[k - 15] <= 75.0:
                r = math.log(float(s[k]) / float(s[k - 15]))
                if abs(r) < 0.012:
                    r60_clean.append(r)
        for k in range(75, len(s)):
            if s[k] > 0 and s[k - 75] > 0 and 250.0 <= ts[k] - ts[k - 75] <= 350.0:
                r = math.log(float(s[k]) / float(s[k - 75]))
                if abs(r) < 0.025:
                    r300_clean.append(r)
        for k in range(5, len(s) - 80, 15):
            d1 = float(s[k]) - float(s[k - 1])
            if abs(d1) < 2.0:
                continue
            sgn = 1.0 if d1 > 0 else -1.0
            for cp in (2, 3, 4, 5):
                if k + cp < len(s) - 75 and all((float(s[k + j]) - float(s[k + j - 1])) * sgn > 0 for j in range(1, cp)):
                    confirm_stats[cp].append((float(s[k + cp + 75]) - float(s[k + cp - 1])) * sgn)

    def _var(arr: List[float]) -> float:
        if len(arr) < 2:
            return 0.0
        mu = sum(arr) / len(arr)
        return sum((x - mu) ** 2 for x in arr) / (len(arr) - 1)

    v4, v60, v300 = _var(r4_clean), _var(r60_clean), _var(r300_clean)
    vr_1m_4s = round(v60 / (15.0 * v4), 4) if v4 > 1e-18 and len(r60_clean) >= 30 else None
    vr_5m_1m = round(v300 / (5.0 * v60), 4) if v60 > 1e-18 and len(r300_clean) >= 30 else None

    csv_ou: Optional[Dict[str, Any]] = None
    if csv_path:
        try:
            cls: List[float] = []
            with open(csv_path, encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    v = float(row.get("close") or 0.0)
                    if v > 0.0:
                        cls.append(v)
            if len(cls) >= 30:
                csv_ou = estimate_ou_kappa_pooled([cls], dt_minutes=5.0)
        except OSError:
            csv_ou = None

    spitzer_summary = {
        str(cp): {
            "n": len(vals),
            "mean_5m_pts": round(sum(vals) / len(vals), 3) if vals else 0.0,
            "win_rate": round(sum(1 for v in vals if v > 0.0) / len(vals), 3) if vals else 0.0,
        }
        for cp, vals in confirm_stats.items()
    }
    return {
        "vr_1m_4s": vr_1m_4s,
        "vr_5m_1m": vr_5m_1m,
        "n_1m_obs": len(r60_clean),
        "n_5m_obs": len(r300_clean),
        "csv_pooled_ou": csv_ou,
        "spitzer_confirm_counterfactuals": spitzer_summary,
        "reclaim_jumps_j": DEFAULT_RECLAIM_J,
    }
