#!/usr/bin/env python3
"""Offline calibration, walk-forward CV, RemainingEdge shadow, and multi-strike J(K) scorer (Step 3).

Pure math / numpy only — zero I/O, zero live drift overrides (default drift stays 0.0
until purged/embargoed day-grouped OOS Brier/ECE/AUC beats zero-drift).
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np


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
    min_auc: float = 0.55,
    max_ece: float = 0.10,
) -> Dict[str, Any]:
    """Decides whether a fitted drift model beats the zero-drift null OOS (default drift stays 0.0)."""
    bm = brier_score(y_true, p_model)
    bz = brier_score(y_true, p_zero_drift)
    em = expected_calibration_error(y_true, p_model)
    ez = expected_calibration_error(y_true, p_zero_drift)
    auc = roc_auc(y_true, p_model)
    passed = (bm < bz) and (em <= max(float(max_ece), ez + 0.01)) and (auc is not None and auc >= float(min_auc))
    return {
        "enable_nonzero_drift": bool(passed),
        "brier_model": bm,
        "brier_zero_drift": bz,
        "ece_model": em,
        "ece_zero_drift": ez,
        "auc_model": auc,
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
