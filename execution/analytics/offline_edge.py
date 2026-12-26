#!/usr/bin/env python3
"""Offline calibration, walk-forward CV, RemainingEdge shadow, and multi-strike J(K) scorer (Step 3).

Pure math / numpy only — zero I/O, zero live drift overrides (default drift stays 0.0
until >= 20 trading days pass day-clustered paired Brier t-test, unclipped calibration
slope > 0, and ECE guard).
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np


def _betacf(a: float, b: float, x: float) -> float:
    """Lentz continued fraction for regularized incomplete beta I_x(a, b)."""
    max_iter = 200
    eps = 3.0e-12
    fpmin = 1.0e-30
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, max_iter + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def _reg_inc_beta(a: float, b: float, x: float) -> float:
    """Regularized incomplete beta function I_x(a, b) on [0, 1]."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    bt = math.exp(
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
        + a * math.log(x) + b * math.log(1.0 - x)
    )
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def student_t_crit_upper(df: int, *, alpha: float = 0.05) -> float:
    """One-sided upper-tail Student-t critical value t_{1-alpha, df} (exact in pure math)."""
    if df < 1:
        raise ValueError("df must be >= 1")
    target_two_tail = max(1e-9, min(0.999999, 2.0 * float(alpha)))
    lo, hi = 0.0, 20.0
    while _reg_inc_beta(0.5 * df, 0.5, df / (df + hi * hi)) > target_two_tail and hi < 1e6:
        hi *= 2.0
    for _ in range(56):
        mid = 0.5 * (lo + hi)
        val = _reg_inc_beta(0.5 * df, 0.5, df / (df + mid * mid))
        if val > target_two_tail:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def clip_drift_alpha(alpha_raw: float, *, max_abs_alpha: float = 0.045) -> float:
    """Clip drift shift alpha ONLY at MC injection time (never before calibration/ECE eval)."""
    cap = abs(float(max_abs_alpha))
    return max(-cap, min(cap, float(alpha_raw)))


def calibration_slope(y_true: Sequence[float], p_unclipped: Sequence[float]) -> float:
    """Cox logistic calibration slope on unclipped p_up: logit(P(y=1)) = a + b * logit(p_up).

    Ideally b ~ 1.0; b <= 0 indicates zero or inverted monotonic ordering.
    Evaluated on unclipped p_up so MC alpha-capping does not inflate slope/ECE.
    """
    y = np.asarray(y_true, dtype=float)
    p = np.clip(np.asarray(p_unclipped, dtype=float), 1e-6, 1.0 - 1e-6)
    if len(y) < 3 or len(y) != len(p) or np.std(p) < 1e-9 or np.std(y) < 1e-9:
        return 0.0
    x = np.log(p / (1.0 - p))
    if np.std(x) < 1e-9:
        return 0.0

    # Fast 2-param Newton-Raphson with tiny ridge regularization on slope for small-n stability.
    a = math.log(max(1e-6, float(np.mean(y))) / max(1e-6, 1.0 - float(np.mean(y))))
    b = 1.0
    reg = 1e-5
    for _ in range(25):
        eta = np.clip(a + b * x, -20.0, 20.0)
        q = 1.0 / (1.0 + np.exp(-eta))
        w = np.maximum(1e-9, q * (1.0 - q))
        g0 = float(np.sum(q - y))
        g1 = float(np.sum((q - y) * x)) + reg * b
        h00 = float(np.sum(w)) + 1e-9
        h01 = float(np.sum(w * x))
        h11 = float(np.sum(w * x * x)) + reg
        det = h00 * h11 - h01 * h01
        if abs(det) < 1e-12:
            break
        da = -(h11 * g0 - h01 * g1) / det
        db = -(-h01 * g0 + h00 * g1) / det
        a += da
        b = max(-20.0, min(20.0, b + db))
        if abs(da) < 1e-7 and abs(db) < 1e-7:
            break
    return float(b)


def day_clustered_brier_t_stat(
    y_true: Sequence[float],
    p_model: Sequence[float],
    p_zero_drift: Sequence[float],
    days: Optional[Sequence[str]],
    *,
    alpha: float = 0.05,
) -> Dict[str, Any]:
    """Day-clustered paired Brier improvement test across independent trading days."""
    y = np.asarray(y_true, dtype=float)
    pm = np.clip(np.asarray(p_model, dtype=float), 0.0, 1.0)
    pz = np.clip(np.asarray(p_zero_drift, dtype=float), 0.0, 1.0)
    if len(y) == 0 or len(y) != len(pm) or len(y) != len(pz):
        raise ValueError("y_true, p_model, and p_zero_drift must be non-empty and equal length")
    if days is None:
        return {"n_days": 0, "mean_day_diff": 0.0, "t_stat": 0.0, "t_crit": None}
    if len(days) != len(y):
        raise ValueError("days must have same length as y_true")

    diff_i = (pz - y) ** 2 - (pm - y) ** 2  # >0 means model beats zero-drift
    buckets: Dict[str, List[float]] = {}
    for d, val in zip(days, diff_i):
        buckets.setdefault(str(d), []).append(float(val))
    day_means = np.array([sum(vals) / len(vals) for vals in buckets.values()], dtype=float)
    n_days = len(day_means)
    mean_diff = float(np.mean(day_means)) if n_days > 0 else 0.0
    if n_days < 2:
        return {"n_days": n_days, "mean_day_diff": mean_diff, "t_stat": 0.0, "t_crit": None}

    sd = float(np.std(day_means, ddof=1))
    se = sd / math.sqrt(float(n_days))
    if se <= 1e-12:
        t_stat = 1e6 if mean_diff > 1e-12 else (-1e6 if mean_diff < -1e-12 else 0.0)
    else:
        t_stat = mean_diff / se
    t_crit = student_t_crit_upper(n_days - 1, alpha=alpha)
    return {
        "n_days": n_days,
        "mean_day_diff": mean_diff,
        "t_stat": float(t_stat),
        "t_crit": float(t_crit),
    }


def purged_embargoed_day_splits(
    days: Sequence[str],
    *,
    n_folds: int = 5,
    embargo_days: int = 1,
) -> List[Tuple[np.ndarray, np.ndarray]]:
    """
    Day-grouped purged & embargoed CV splitter (prevents intraday leakage across folds).
    Each fold holds out a contiguous block of unique sorted dates and removes `embargo_days`
    before and after the validation block from the training set.
    """
    unique_days = sorted(set(str(d) for d in days))
    if len(unique_days) < 2:
        return []
    k = max(2, min(int(n_folds), len(unique_days)))
    emb = max(0, int(embargo_days))
    day_arr = np.array([str(d) for d in days])
    blocks = [b for b in np.array_split(np.array(unique_days, dtype=object), k) if len(b) > 0]
    day_to_idx = {d: i for i, d in enumerate(unique_days)}

    splits: List[Tuple[np.ndarray, np.ndarray]] = []
    for blk in blocks:
        val_set = set(str(x) for x in blk)
        lo_i = min(day_to_idx[d] for d in val_set)
        hi_i = max(day_to_idx[d] for d in val_set)
        purge_set = {
            unique_days[i]
            for i in range(max(0, lo_i - emb), min(len(unique_days), hi_i + emb + 1))
        }
        val_mask = np.isin(day_arr, list(val_set))
        tr_mask = ~np.isin(day_arr, list(purge_set))
        tr_idx = np.flatnonzero(tr_mask)
        va_idx = np.flatnonzero(val_mask)
        if len(tr_idx) > 0 and len(va_idx) > 0:
            splits.append((tr_idx, va_idx))
    return splits


def brier_score(y_true: Sequence[float], p_pred: Sequence[float]) -> float:
    """Mean squared probability error (lower is better; constant 0.5 yields 0.25)."""
    y = np.asarray(y_true, dtype=float)
    p = np.clip(np.asarray(p_pred, dtype=float), 0.0, 1.0)
    if len(y) == 0 or len(y) != len(p):
        raise ValueError("y_true and p_pred must be non-empty and equal length")
    return round(float(np.mean((p - y) ** 2)), 6)


def expected_calibration_error(y_true: Sequence[float], p_pred: Sequence[float], n_bins: int = 10) -> float:
    """Weighted average |accuracy - confidence| across equal-width probability bins."""
    y = np.asarray(y_true, dtype=float)
    p = np.clip(np.asarray(p_pred, dtype=float), 0.0, 1.0)
    if len(y) == 0 or len(y) != len(p):
        raise ValueError("y_true and p_pred must be non-empty and equal length")
    edges = np.linspace(0.0, 1.0, max(2, int(n_bins)) + 1)
    ece = 0.0
    n = float(len(y))
    for i in range(len(edges) - 1):
        lo, hi = edges[i], edges[i + 1]
        mask = (p >= lo) & (p <= hi if i == len(edges) - 2 else p < hi)
        if not np.any(mask):
            continue
        ece += (float(np.sum(mask)) / n) * abs(float(np.mean(y[mask])) - float(np.mean(p[mask])))
    return round(ece, 6)


def roc_auc(y_true: Sequence[float], scores: Sequence[float]) -> Optional[float]:
    """Rank-based Mann-Whitney U ROC AUC (returns None when only one class exists)."""
    y = np.asarray(y_true, dtype=float)
    s = np.asarray(scores, dtype=float)
    if len(y) == 0 or len(y) != len(s):
        return None
    pos = y > 0.5
    n_pos = int(np.sum(pos))
    n_neg = len(y) - n_pos
    if n_pos == 0 or n_neg == 0:
        return None
    order = np.argsort(s, kind="mergesort")
    sorted_s = s[order]
    ranks = np.empty(len(s), dtype=float)
    i = 0
    while i < len(sorted_s):
        j = i
        while j + 1 < len(sorted_s) and sorted_s[j + 1] == sorted_s[i]:
            j += 1
        avg_rank = 0.5 * (i + j) + 1.0
        ranks[order[i : j + 1]] = avg_rank
        i = j + 1
    u = float(np.sum(ranks[pos])) - (n_pos * (n_pos + 1.0) / 2.0)
    return round(u / (n_pos * n_neg), 6)


def drift_gate_passes_oos(
    y_true: Sequence[float],
    p_model: Sequence[float],
    p_zero_drift: Sequence[float],
    *,
    days: Optional[Sequence[str]] = None,
    min_days: int = 20,
    alpha_level: float = 0.05,
    max_ece: float = 0.10,
    min_cal_slope: float = 0.0,
) -> Dict[str, Any]:
    """Day-clustered OOS drift activation gate (evaluates UNCLIPPED p_up; default alpha_drift=0.0).

    Replaces weak AUC>=0.55 and point-Brier bm<bz with:
      1. Minimum independent trading days (default n_days >= 20, df >= 19).
      2. Day-clustered paired Brier improvement t-test: t > t_{1-alpha, n_days-1}.
      3. Positive logistic calibration slope (> min_cal_slope) on unclipped p_model.
      4. Calibration ECE <= max(max_ece, ece_zero_drift + 0.01).
    """
    bm = brier_score(y_true, p_model)
    bz = brier_score(y_true, p_zero_drift)
    em = expected_calibration_error(y_true, p_model)
    ez = expected_calibration_error(y_true, p_zero_drift)
    auc = roc_auc(y_true, p_model)
    slope = calibration_slope(y_true, p_model)
    t_res = day_clustered_brier_t_stat(y_true, p_model, p_zero_drift, days, alpha=alpha_level)

    n_days = int(t_res["n_days"])
    t_stat = float(t_res["t_stat"])
    t_crit = t_res["t_crit"]
    sufficient_days = n_days >= max(2, int(min_days))
    t_passed = bool(t_crit is not None and t_stat > float(t_crit))
    slope_passed = slope > float(min_cal_slope)
    ece_passed = em <= max(float(max_ece), ez + 0.01)
    passed = sufficient_days and t_passed and slope_passed and ece_passed

    return {
        "enable_nonzero_drift": bool(passed),
        "n_days": n_days,
        "min_days": int(min_days),
        "brier_model": bm,
        "brier_zero_drift": bz,
        "brier_diff_mean_day": round(float(t_res["mean_day_diff"]), 8),
        "brier_t_stat": round(t_stat, 4),
        "brier_t_crit": round(float(t_crit), 4) if t_crit is not None else None,
        "cal_slope": round(slope, 4),
        "ece_model": em,
        "ece_zero_drift": ez,
        "auc_model": auc,
        "checks": {
            "sufficient_days": sufficient_days,
            "brier_t_passed": t_passed,
            "cal_slope_passed": slope_passed,
            "ece_passed": ece_passed,
        },
    }


def remaining_edge_shadow(
    *,
    expected_move_pts: float,
    wall_room_pts: float,
    dt_exec_s: float,
    tau_s: float,
    delta: float,
    gamma: float,
    theta_day: float,
    hold_minutes: float,
    overpay_pts: float,
    quantity: int,
    rt_friction_inr: float,
    session_minutes: float = 375.0,
) -> Dict[str, Any]:
    """
    Shadow-only RemainingEdge estimator (master plan v9 §6):
      m  = min(M * exp(-dt_exec / tau), wall_room)
      RE = q * (|delta|*m + 0.5*gamma*m^2 - |theta|*H_frac - overpay) - RT_friction
    Always tagged `shadow_only=True, fitted_oos=False` until fitted OOS on tape.
    """
    m_raw = max(0.0, float(expected_move_pts)) * math.exp(-max(0.0, float(dt_exec_s)) / max(1e-6, float(tau_s)))
    m_eff = min(m_raw, max(0.0, float(wall_room_pts)))
    h_frac = max(0.0, float(hold_minutes)) / max(1.0, float(session_minutes))
    per_share = (
        abs(float(delta)) * m_eff
        + 0.5 * float(gamma) * m_eff * m_eff
        - abs(float(theta_day)) * h_frac
        - max(0.0, float(overpay_pts))
    )
    re_inr = per_share * max(0, int(quantity)) - max(0.0, float(rt_friction_inr))
    return {
        "shadow_only": True,
        "fitted_oos": False,
        "m_eff_pts": round(m_eff, 3),
        "per_share_edge_pts": round(per_share, 3),
        "remaining_edge_inr": round(re_inr, 2),
    }


def score_strike_grid(
    strikes: Sequence[Dict[str, Any]],
    *,
    expected_move_pts: float,
    wall_room_pts: float,
    dt_exec_s: float = 10.0,
    tau_s: float = 180.0,
    hold_minutes: float = 20.0,
    lot_size: int = 65,
    max_budget_inr: float = 20000.0,
    rt_friction_per_lot_inr: float = 70.0,
    session_minutes: float = 375.0,
) -> List[Dict[str, Any]]:
    """
    Vectorized multi-strike J(K) ranking across candidate strikes inside `max_budget_inr`.
    Expects dicts with keys: tradingsymbol, ask, bid, delta, gamma, theta_day.
    """
    if not strikes or lot_size <= 0:
        return []
    asks = np.array([max(0.0, float(r.get("ask") or 0.0)) for r in strikes], dtype=float)
    bids = np.array([max(0.0, float(r.get("bid") or 0.0)) for r in strikes], dtype=float)
    deltas = np.abs(np.array([float(r.get("delta") or 0.0) for r in strikes], dtype=float))
    gammas = np.array([float(r.get("gamma") or 0.0) for r in strikes], dtype=float)
    thetas = np.abs(np.array([float(r.get("theta_day") or 0.0) for r in strikes], dtype=float))

    m_eff = min(max(0.0, float(expected_move_pts)) * math.exp(-max(0.0, dt_exec_s) / max(1e-6, tau_s)), max(0.0, float(wall_room_pts)))
    h_frac = max(0.0, float(hold_minutes)) / max(1.0, float(session_minutes))
    spreads = np.where((asks > 0) & (bids > 0), np.maximum(0.0, asks - bids), 0.0)
    lots_arr = np.where(asks > 0, np.floor(max_budget_inr / np.maximum(1e-6, asks * lot_size)), 0.0).astype(int)
    qty_arr = lots_arr * int(lot_size)
    gain_ps = deltas * m_eff + 0.5 * gammas * m_eff * m_eff - thetas * h_frac - spreads
    jk = np.where(qty_arr > 0, gain_ps * qty_arr - (lots_arr * float(rt_friction_per_lot_inr)), -1e12)

    ranked: List[Dict[str, Any]] = []
    for i, r in enumerate(strikes):
        if qty_arr[i] <= 0:
            continue
        ranked.append(
            {
                "tradingsymbol": r.get("tradingsymbol"),
                "ask": round(float(asks[i]), 2),
                "spread_pts": round(float(spreads[i]), 2),
                "affordable_lots": int(lots_arr[i]),
                "ticket_inr": round(float(asks[i] * qty_arr[i]), 2),
                "j_score_inr": round(float(jk[i]), 2),
                "shadow_only": True,
            }
        )
    ranked.sort(key=lambda x: x["j_score_inr"], reverse=True)
    return ranked
