#!/usr/bin/env python3
"""
Bayesian Sub-Minute Flow Predictor (`P3` — `alpha_drift=0.0` until `n_days >= 20` passes `P0.4`).

Reuses `execution/analytics/microstructure.py` and `execution/analytics/offline_edge.py`
instead of duplicating OFI/coherence or OOS gating logic:
1. Pooled diurnal RVOL normalization + open-anchored intraday returns (zero overnight gap leak).
2. Leave-sector-out Vasicek-shrunk idiosyncratic return (`r_idio`).
3. 8-General weighted directional coherence * normalized Shannon participation entropy (`R * H`).
4. Futures CKS OFI (`dhan_depth_stream.json` / `compute_cks_ofi`) + continuous `absorption_efficiency`.
5. Empirical-Bayes Ridge (without un-derived `0.15 * s_conf2` magic penalties) vs Claude `combine_alpha`
   (Positive-Part James-Stein + DerSimonian-Laird) benchmark across purged/embargoed CV folds on `tape_*.db`.
6. Halt / EOD ramp-to-0 and strict `effective_alpha_drift = 0.0` unless `gate_passed=True`.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from execution.analytics.microstructure import compute_breadth_coherence, compute_cks_ofi, normalize_levels
from execution.analytics.offline_edge import (
    clip_drift_alpha,
    drift_gate_passes_oos,
    purged_embargoed_day_splits,
)


def _norm_cdf(x: float) -> float:
    return 0.5 * math.erfc(-float(x) / math.sqrt(2.0))


def open_anchored_return(
    spot: float,
    session_open: Optional[float],
    *,
    prev_spot: Optional[float] = None,
) -> float:
    """Computes log intraday return anchored strictly to today's `session_open` (no overnight gap).

    Falls back to bar-to-bar intraday return only if `prev_spot > 0` and `session_open` is absent;
    otherwise returns `0.0` cleanly rather than using yesterday's close.
    """
    cur = float(spot or 0.0)
    if cur <= 0.0:
        return 0.0
    opn = float(session_open or 0.0)
    if opn > 0.0:
        return math.log(cur / opn)
    prv = float(prev_spot or 0.0)
    if prv > 0.0:
        return math.log(cur / prv)
    return 0.0


def pooled_diurnal_rvol(
    observed_volume: float,
    expected_bar_volume: float,
    elapsed_bar_frac: float = 1.0,
    *,
    prior_strength: float = 0.25,
) -> float:
    """Empirical-Bayes diurnal relative volume scaled by intra-bar elapsed fraction."""
    vol = max(0.0, float(observed_volume or 0.0))
    exp_v = max(0.0, float(expected_bar_volume or 0.0))
    frac = min(1.0, max(0.05, float(elapsed_bar_frac or 1.0)))
    if exp_v <= 0.0:
        return 1.0
    expected_so_far = max(1e-6, exp_v * frac)
    w = min(1.0, max(0.0, float(prior_strength)))
    rvol = (vol + w * expected_so_far) / ((1.0 + w) * expected_so_far)
    return round(max(0.05, min(10.0, rvol)), 4)


def leave_sector_out_vasicek_excess(
    target_return: float,
    peer_returns: Sequence[float],
    benchmark_return: float = 0.0,
    *,
    within_var: float = 1e-4,
    between_var: float = 1e-4,
) -> Dict[str, float]:
    """Leave-target-out sector baseline shrunk toward benchmark via Vasicek empirical Bayes."""
    r_i = float(target_return or 0.0)
    r_b = float(benchmark_return or 0.0)
    peers = [float(x) for x in peer_returns if x is not None and math.isfinite(float(x))]
    r_sec_loo = (sum(peers) / len(peers)) if peers else r_b
    sw = max(1e-9, float(within_var))
    sb = max(0.0, float(between_var))
    # Vasicek shrinkage toward sector LOO when cross-sector variance dominates within-sector variance.
    b_vas = (sb / (sb + sw / max(1, len(peers)))) if peers else 0.0
    sector_factor = b_vas * r_sec_loo + (1.0 - b_vas) * r_b
    r_idio = r_i - sector_factor
    return {
        "r_idio": round(r_idio, 6),
        "r_sector_loo": round(r_sec_loo, 6),
        "vasicek_b": round(b_vas, 4),
    }


def generals_coherence_entropy(
    changes_pct: Sequence[float],
    weights: Optional[Sequence[float]] = None,
) -> Dict[str, float]:
    """Computes `R_k * H_k` across the market generals using `microstructure.compute_breadth_coherence`.

    Multiplies turnover/index-weighted directional coherence `R_w in [-1, 1]` by normalized
    Shannon participation entropy `H_norm in [0, 1]` of active weighted moves (`w_i * |r_i|`).
    Broad rallies preserve ~100% strength while single-stock outliers or 4-up/4-down clashes
    collapse smoothly near zero.
    """
    if not changes_pct:
        return {"weighted_return": 0.0, "coherence": 0.0, "entropy_norm": 0.0, "rh_signal": 0.0}
    coh = compute_breadth_coherence(changes_pct, weights=weights)
    m = len(changes_pct)
    ws = list(weights) if (weights and len(weights) == m) else [1.0] * m
    ws = [max(0.0, float(w)) for w in ws]
    w_tot = sum(ws)
    if w_tot <= 1e-12:
        ws = [1.0] * m
        w_tot = float(m)
    w_norm = [w / w_tot for w in ws]
    weighted_ret = sum(w * float(r) for w, r in zip(w_norm, changes_pct))

    act = [max(0.0, w * abs(float(r))) for w, r in zip(w_norm, changes_pct)]
    act_sum = sum(act)
    if act_sum <= 1e-12 or m <= 1:
        h_norm = 0.0
    else:
        ent = 0.0
        for a in act:
            p = a / act_sum
            if p > 1e-12:
                ent -= p * math.log(p)
        h_norm = max(0.0, min(1.0, ent / math.log(float(m))))

    r_w = float(coh["weight_coherence"])
    weighted_mag = sum(act)
    rh_val = r_w * h_norm * weighted_mag
    return {
        "weighted_return": round(weighted_ret, 4),
        "coherence": round(r_w, 4),
        "entropy_norm": round(h_norm, 4),
        "rh_signal": round(rh_val, 4),
        "narrow_squeeze_flag": float(coh["narrow_squeeze_flag"]),
    }


def absorption_efficiency(
    spot_delta_pts: float,
    ofi_weighted: float,
) -> float:
    """Continuous price impact per unit weighted OFI (logged cleanly; never hard-zeroed at arbitrary 0.15)."""
    denom = max(1.0, abs(float(ofi_weighted or 0.0)))
    return round(abs(float(spot_delta_pts or 0.0)) / denom, 6)


def read_dhan_stream_flow_features(
    stream_entry: Optional[Dict[str, Any]],
    *,
    spot_delta_pts: float = 0.0,
    prev_bids: Optional[Sequence[Dict[str, object]]] = None,
    prev_asks: Optional[Sequence[Dict[str, object]]] = None,
    cur_bids: Optional[Sequence[Dict[str, object]]] = None,
    cur_asks: Optional[Sequence[Dict[str, object]]] = None,
) -> Dict[str, Optional[float]]:
    """Extracts CKS OFI & spoof/absorption diagnostics reusing `microstructure.compute_cks_ofi` or stream frame."""
    cks_norm: Optional[float] = None
    cks_w: Optional[float] = None
    fut_imb: Optional[float] = None
    pulled_bid: Optional[float] = None
    pulled_ask: Optional[float] = None
    iceberg: Optional[float] = None

    if isinstance(stream_entry, dict):
        if stream_entry.get("cks_ofi_norm") is not None:
            cks_norm = float(stream_entry["cks_ofi_norm"])
        if stream_entry.get("cks_ofi_weighted") is not None:
            cks_w = float(stream_entry["cks_ofi_weighted"])
        if stream_entry.get("dhan_fut_depth_imb") is not None:
            fut_imb = float(stream_entry["dhan_fut_depth_imb"])
        elif stream_entry.get("l2_imb_20") is not None:
            fut_imb = float(stream_entry["l2_imb_20"])
        if stream_entry.get("pulled_bid_ratio") is not None:
            pulled_bid = float(stream_entry["pulled_bid_ratio"])
        if stream_entry.get("pulled_ask_ratio") is not None:
            pulled_ask = float(stream_entry["pulled_ask_ratio"])
        if stream_entry.get("iceberg_reload_score") is not None:
            iceberg = float(stream_entry["iceberg_reload_score"])

    if cks_norm is None and prev_bids and prev_asks and cur_bids and cur_asks:
        pb = normalize_levels(prev_bids, max_levels=5)
        pa = normalize_levels(prev_asks, max_levels=5)
        cb = normalize_levels(cur_bids, max_levels=5)
        ca = normalize_levels(cur_asks, max_levels=5)
        if pb and pa and cb and ca:
            ofi = compute_cks_ofi(pb, pa, cb, ca)
            cks_norm = float(ofi["ofi_norm"])
            cks_w = float(ofi["ofi_weighted"])

    eff = absorption_efficiency(spot_delta_pts, cks_w or 0.0) if cks_w is not None else None
    return {
        "cks_ofi_norm": cks_norm,
        "cks_ofi_weighted": cks_w,
        "dhan_fut_depth_imb": fut_imb,
        "absorption_efficiency": eff,
        "pulled_bid_ratio": pulled_bid,
        "pulled_ask_ratio": pulled_ask,
        "iceberg_reload_score": iceberg,
    }


def eod_halt_taper(
    minutes_to_flat: Optional[float],
    *,
    is_halted: bool = False,
    taper_minutes: float = 15.0,
) -> float:
    """Smooth linear ramp to 0.0 approaching forced flat or immediately 0.0 on halt."""
    if is_halted:
        return 0.0
    if minutes_to_flat is None:
        return 1.0
    rem = float(minutes_to_flat)
    if rem <= 0.0:
        return 0.0
    win = max(1.0, float(taper_minutes))
    return min(1.0, max(0.0, rem / win))


def combine_alpha_eb(
    w_hat: Sequence[float],
    var_w: Sequence[float],
    z_live: Sequence[float],
    *,
    prior_scale: float = 0.02,
    cap: float = 0.045,
) -> float:
    """Claude Positive-Part James-Stein + DerSimonian-Laird random-effects family combiner."""
    j_len = min(len(w_hat), len(var_w), len(z_live))
    if j_len == 0:
        return 0.0
    w = [float(w_hat[i]) for i in range(j_len)]
    v = [max(1e-9, float(var_w[i])) for i in range(j_len)]
    z = [float(z_live[i]) for i in range(j_len)]

    stat = sum((wi * wi) / vi for wi, vi in zip(w, v))
    js_shrink = max(0.0, 1.0 - max(0, j_len - 2) / stat) if (stat > 0.0 and j_len >= 3) else (1.0 if j_len < 3 else 0.0)
    m = [js_shrink * wi * zi for wi, zi in zip(w, z)]
    inv_v = [1.0 / vi for vi in v]
    inv_sum = sum(inv_v)
    mbar = sum(iv * mi for iv, mi in zip(inv_v, m)) / max(1e-12, inv_sum)

    if j_len > 1:
        q_stat = sum(iv * ((mi - mbar) ** 2) for iv, mi in zip(inv_v, m))
        den = inv_sum - sum(iv * iv for iv in inv_v) / max(1e-12, inv_sum)
        tau2 = max(0.0, (q_stat - float(j_len - 1)) / den) if den > 1e-12 else 0.0
    else:
        tau2 = 0.0
    v_re = 1.0 / max(1e-12, sum(1.0 / (vi + tau2) for vi in v))
    s0_sq = float(prior_scale) ** 2
    alpha_raw = mbar * s0_sq / max(1e-12, s0_sq + v_re)
    return clip_drift_alpha(alpha_raw, max_abs_alpha=cap)


def fit_eb_ridge(
    X_tr: np.ndarray,
    y_tr: np.ndarray,
    *,
    prior_r2_cap: float = 0.015,
) -> Dict[str, Any]:
    """Closed-form Empirical-Bayes Ridge fit (NO un-derived `0.15 * s_conf2` magic penalty)."""
    X = np.asarray(X_tr, dtype=float)
    y = np.asarray(y_tr, dtype=float)
    if X.ndim != 2 or X.shape[0] < 3 or X.shape[1] == 0:
        p = X.shape[1] if X.ndim == 2 else 1
        return {"w_post": np.zeros(p), "Sigma_post": np.eye(p) * 1e-4, "s2_e": 1.0, "tau2": 1e-4}
    n, p = X.shape
    xtx = X.T @ X
    xty = X.T @ y
    w_ols = np.linalg.solve(xtx + 1e-6 * np.eye(p), xty)
    resid = y - (X @ w_ols)
    s2_e = max(1e-8, float(np.sum(resid * resid) / max(1, n - p)))
    quad = float(w_ols @ xtx @ w_ols)
    tr_xtx = max(float(np.trace(xtx)), 1e-9)
    tau2 = min(float(prior_r2_cap) / p, max(1e-6, (quad - max(1, p - 2) * s2_e) / tr_xtx))
    sigma_post = np.linalg.inv((xtx / s2_e) + (1.0 / tau2) * np.eye(p))
    w_post = sigma_post @ (xty / s2_e)
    return {"w_post": w_post, "Sigma_post": sigma_post, "s2_e": s2_e, "tau2": tau2}


def predict_eb_ridge(
    x_live: Sequence[float],
    model: Dict[str, Any],
    *,
    cap: float = 0.045,
) -> Dict[str, float]:
    """Predicts unclipped `p_up` & raw Sharpe tilt `z_eb` using exact posterior variance (no `0.15*s_conf2`)."""
    x = np.asarray(x_live, dtype=float)
    w = np.asarray(model["w_post"], dtype=float)
    sig = np.asarray(model["Sigma_post"], dtype=float)
    s2_e = max(1e-8, float(model["s2_e"]))
    mu_pred = float(x @ w)
    var_epist = max(0.0, float(x @ sig @ x))
    z_eb = mu_pred / math.sqrt(s2_e + var_epist)
    p_up_unclipped = _norm_cdf(z_eb)
    raw_alpha = clip_drift_alpha(z_eb, max_abs_alpha=cap)
    return {
        "mu_pred": round(mu_pred, 6),
        "z_eb": round(z_eb, 4),
        "p_up_unclipped": round(p_up_unclipped, 6),
        "shadow_alpha_drift": raw_alpha,
    }


def predict_flow_alpha(
    *,
    direction: str,
    spot: float,
    session_open: Optional[float] = None,
    generals_changes_pct: Optional[Sequence[float]] = None,
    generals_weights: Optional[Sequence[float]] = None,
    target_return: Optional[float] = None,
    sector_peer_returns: Optional[Sequence[float]] = None,
    benchmark_return: float = 0.0,
    stream_entry: Optional[Dict[str, Any]] = None,
    spot_delta_pts: float = 0.0,
    l1_imb: float = 0.0,
    observed_volume: float = 0.0,
    expected_bar_volume: float = 0.0,
    minutes_to_flat: Optional[float] = None,
    is_halted: bool = False,
    gate_passed: bool = False,
    eb_model: Optional[Dict[str, Any]] = None,
    cap: float = 0.045,
) -> Dict[str, Any]:
    """Unified Bayesian flow state vector & drift predictor.

    Keeps `effective_alpha_drift = 0.0` strictly until `gate_passed=True` (proven on
    `n_days >= 20` via `offline_edge.drift_gate_passes_oos`), while surfacing all shadow diagnostics.
    """
    r_open = open_anchored_return(spot, session_open)
    rvol = pooled_diurnal_rvol(observed_volume, expected_bar_volume) if expected_bar_volume > 0 else 1.0
    rh = generals_coherence_entropy(generals_changes_pct or [], weights=generals_weights)
    idio = leave_sector_out_vasicek_excess(
        r_open if target_return is None else float(target_return),
        sector_peer_returns or [],
        benchmark_return=benchmark_return,
    )
    stream_feats = read_dhan_stream_flow_features(stream_entry, spot_delta_pts=spot_delta_pts)
    taper = eod_halt_taper(minutes_to_flat, is_halted=is_halted)

    fut_sig = float(
        stream_feats["cks_ofi_norm"]
        if stream_feats["cks_ofi_norm"] is not None
        else (stream_feats["dhan_fut_depth_imb"] or 0.0)
    )
    z_vec = [
        max(-3.0, min(3.0, fut_sig * 2.0)),
        max(-3.0, min(3.0, float(rh["rh_signal"]) * 1.5)),
        max(-3.0, min(3.0, float(l1_imb or 0.0) * 2.0)),
    ]

    if eb_model is not None:
        pred = predict_eb_ridge([z_vec[0], z_vec[1], z_vec[2], float(idio["r_idio"]) * 100.0], eb_model, cap=cap)
        p_up_unclipped = pred["p_up_unclipped"]
        shadow_alpha = pred["shadow_alpha_drift"] * taper
        combiner = "eb_ridge"
    else:
        # Untrained fallback shadow score via Claude James-Stein + DL over the 3 equal-prior families.
        shadow_alpha = combine_alpha_eb([0.012, 0.012, 0.010], [1e-4, 1e-4, 1e-4], z_vec, cap=cap) * taper
        p_up_unclipped = round(_norm_cdf(shadow_alpha / 0.025), 6) if shadow_alpha != 0.0 else 0.5
        combiner = "combine_alpha_eb"

    shadow_alpha = round(clip_drift_alpha(shadow_alpha, max_abs_alpha=cap), 4)
    effective_alpha = shadow_alpha if bool(gate_passed and not is_halted) else 0.0
    is_ce = "PE" not in str(direction or "CE").upper()
    aligned_with_dir = (effective_alpha >= 0.0) if is_ce else (effective_alpha <= 0.0)

    return {
        "shadow_only": not bool(gate_passed),
        "gate_passed": bool(gate_passed),
        "combiner": combiner,
        "effective_alpha_drift": round(effective_alpha, 4),
        "shadow_alpha_drift": shadow_alpha,
        "p_up_unclipped": p_up_unclipped,
        "taper": round(taper, 4),
        "open_anchored_ret": round(r_open, 6),
        "rvol_diurnal": rvol,
        "generals_rh": rh,
        "r_idio": idio["r_idio"],
        "fut_cks_ofi": stream_feats["cks_ofi_norm"],
        "absorption_efficiency": stream_feats["absorption_efficiency"],
        "aligned_with_direction": aligned_with_dir,
    }


def benchmark_combiners_on_tape(
    db_paths: Sequence[str],
    *,
    symbol: str = "NIFTY",
    horizon_steps: Tuple[int, ...] = (1, 3),
    step_seconds: float = 300.0,
) -> Dict[str, Any]:
    """Benchmarks EB Ridge vs `combine_alpha_eb` and unsigned vs ret-signed OI across purged `tape_*.db` folds.

    Evaluates `offline_edge.drift_gate_passes_oos(min_days=20)` strictly on unclipped `p_up`.
    """
    from execution.data.tape import load_ticks

    records_by_h: Dict[int, List[Tuple[str, float, float, float, float, float, float]]] = {int(h): [] for h in horizon_steps}
    # Features per bar: [l1_imb, ret_1bar, doi_unsigned, doi_signed] -> target y_dir (0/1) & std ret y_z

    for db_p in db_paths:
        rows = load_ticks(db_p, symbol)
        ts = rows.get("ts")
        spot = rows.get("spot")
        l1 = rows.get("l1_imb")
        oi = rows.get("oi")
        if ts is None or spot is None or len(ts) < 60:
            continue

        # Bucket into fixed 5-minute (`step_seconds`) non-overlapping grid per session date
        day_lbl = str(db_p).split("tape_")[-1].replace(".db", "")
        bars: List[Tuple[float, float, float, float]] = []
        last_t = -1e18
        for k in range(len(ts)):
            if float(spot[k]) <= 0.0:
                continue
            if float(ts[k]) - last_t >= step_seconds - 5.0:
                l1_v = float(l1[k]) if (l1 is not None and math.isfinite(float(l1[k]))) else 0.0
                oi_v = float(oi[k]) if (oi is not None and math.isfinite(float(oi[k]))) else 0.0
                bars.append((float(ts[k]), float(spot[k]), l1_v, oi_v))
                last_t = float(ts[k])

        if len(bars) < 8:
            continue
        bar_rets = [0.0] + [math.log(bars[k][1] / bars[k - 1][1]) for k in range(1, len(bars))]
        sd_ret = max(1e-5, float(np.std(bar_rets[1:], ddof=1)) if len(bar_rets) > 2 else 1e-3)

        for h in horizon_steps:
            h_i = int(h)
            for k in range(1, len(bars) - h_i, h_i):  # strictly non-overlapping `H` bars!
                s_k = bars[k][1]
                s_fut = bars[k + h_i][1]
                y_ret = math.log(s_fut / s_k)
                if abs(y_ret) < 1e-9:
                    continue
                y_bin = 1.0 if y_ret > 0.0 else 0.0
                y_z = y_ret / (sd_ret * math.sqrt(float(h_i)))
                doi_u = (bars[k][3] - bars[k - 1][3]) / max(1.0, abs(bars[k - 1][3])) if bars[k - 1][3] > 0 else 0.0
                ret_sgn = 1.0 if bar_rets[k] > 0 else (-1.0 if bar_rets[k] < 0 else 0.0)
                doi_s = abs(doi_u) * ret_sgn
                records_by_h[h_i].append(
                    (day_lbl, bars[k][2], bar_rets[k] / sd_ret, doi_u, doi_s, y_bin, y_z)
                )

    out: Dict[str, Any] = {}
    for h_i, recs in records_by_h.items():
        if len(recs) < 15:
            out[f"H={h_i}"] = {"n_obs": len(recs), "n_days": len({r[0] for r in recs}), "gate_passed": False}
            continue
        days_arr = [r[0] for r in recs]
        X_u = np.array([[r[1], r[2], r[3]] for r in recs], dtype=float)
        X_s = np.array([[r[1], r[2], r[4]] for r in recs], dtype=float)
        y_bin = np.array([r[5] for r in recs], dtype=float)
        y_z = np.array([r[6] for r in recs], dtype=float)
        splits = purged_embargoed_day_splits(days_arr, n_folds=5, embargo_days=1)

        def _cv_eval(X_mat: np.ndarray, use_ca: bool = False) -> Dict[str, Any]:
            preds = np.full(len(recs), 0.5, dtype=float)
            filled = np.zeros(len(recs), dtype=bool)
            for tr, va in splits:
                m = fit_eb_ridge(X_mat[tr], y_z[tr])
                w = np.asarray(m["w_post"], dtype=float)
                vw = np.diag(np.asarray(m["Sigma_post"], dtype=float))
                for idx in va:
                    if use_ca:
                        a = combine_alpha_eb(w, vw, X_mat[idx], cap=0.5)
                        preds[idx] = _norm_cdf(a * 5.0)
                    else:
                        preds[idx] = predict_eb_ridge(X_mat[idx], m)["p_up_unclipped"]
                    filled[idx] = True
            if not np.any(filled):
                return {"enable_nonzero_drift": False, "n_obs": len(recs)}
            gate = drift_gate_passes_oos(
                y_bin[filled],
                preds[filled],
                np.full(int(np.sum(filled)), 0.5),
                days=[days_arr[idx] for idx in np.flatnonzero(filled)],
                min_days=20,
            )
            return gate

        ev_eb_uns = _cv_eval(X_u, use_ca=False)
        ev_eb_sgn = _cv_eval(X_s, use_ca=False)
        ev_ca_sgn = _cv_eval(X_s, use_ca=True)
        out[f"H={h_i}"] = {
            "n_obs": len(recs),
            "n_days": len(set(days_arr)),
            "eb_ridge_unsigned_oi": ev_eb_uns,
            "eb_ridge_signed_oi": ev_eb_sgn,
            "combine_alpha_signed_oi": ev_ca_sgn,
            "gate_passed": bool(
                ev_eb_uns.get("enable_nonzero_drift")
                or ev_eb_sgn.get("enable_nonzero_drift")
                or ev_ca_sgn.get("enable_nonzero_drift")
            ),
        }
    return out
