#!/usr/bin/env python3
"""
Shadow-only dynamic exit diagnostics & multi-lot partial-booking hurdle (`P2`).

Design rules (per `ai-docs/` & Challenge 3 audit):
1. Pure math, zero I/O, zero broker/order calls — **SHADOW ONLY**.
2. Active static ladder (`15/22/30/40%` + `1.25x` ATR cushion) remains live until
   multi-day `tape_*.db` replay proves higher mean PnL across regimes AND preserves `p10`.
3. Partial booking is strictly impossible on `1 lot` (`N >= 2` only), and explicitly
   charges the extra ₹23.60 sell-order statutory fee when `0 < keep < N`.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

ATR_TO_SIGMA_MEASURED = 0.72
BGK_POLL_SHIFT = 0.582597
PARTIAL_BOOK_EXTRA_FEE_INR = 23.60


def spot_sigma_per_sqrt_min(
    atr_15m: float,
    spot: float,
    *,
    k_atr: float = ATR_TO_SIGMA_MEASURED,
) -> float:
    """Converts 15m ATR (pts) into fractional spot volatility per `sqrt(minute)`."""
    if atr_15m <= 0.0 or spot <= 0.0 or k_atr <= 0.0:
        return 0.0
    sigma_15m_pts = float(k_atr) * float(atr_15m)
    return (sigma_15m_pts / math.sqrt(15.0)) / float(spot)


def convexity_carry_ratio(
    *,
    gamma: float,
    theta_per_day: float,
    spot: float,
    spot_vol_per_sqrt_min: float,
) -> Dict[str, Any]:
    """Computes `chi = convexity_gain_per_min / theta_decay_per_min`.

    Uses `1440.0` calendar minutes per day to convert `theta_per_day` (from `dte/365` B76),
    matching the exact identity `sigma_daily^2 / 375 == iv_cal^2 / (365 * 1440)` so `chi == 1.0`
    when realized session variance equals option-implied session variance.
    """
    theta_min = abs(float(theta_per_day or 0.0)) / 1440.0
    if gamma <= 0.0 or spot <= 0.0 or spot_vol_per_sqrt_min <= 0.0 or theta_min <= 1e-12:
        return {
            "chi": 0.0 if gamma <= 0.0 else None,
            "convexity_gain_per_min": 0.0,
            "theta_decay_per_min": round(theta_min, 6),
            "net_carry_per_min": round(-theta_min, 6),
            "carry_regime": "UNAVAILABLE",
        }
    conv_min = 0.5 * float(gamma) * ((float(spot) * float(spot_vol_per_sqrt_min)) ** 2)
    chi = conv_min / theta_min
    net_carry = conv_min - theta_min
    if chi >= 1.15:
        regime = "gamma_carry_positive"
    elif chi >= 0.75:
        regime = "balanced_carry"
    else:
        regime = "theta_bleed_dominant"
    return {
        "chi": round(chi, 4),
        "convexity_gain_per_min": round(conv_min, 6),
        "theta_decay_per_min": round(theta_min, 6),
        "net_carry_per_min": round(net_carry, 6),
        "carry_regime": regime,
    }


def lots_to_hold(
    alpha_lot_inr_per_min: float,
    sd_lot_inr_per_sqrt_min: float,
    capital_inr: float,
    n_open_lots: int,
    horizon_min: float,
    partial_fee_inr: float = PARTIAL_BOOK_EXTRA_FEE_INR,
) -> Tuple[int, Dict[int, float]]:
    """Exact discrete log-utility optimizer over `j in {0..n_open_lots}` taking the ₹23.60 split fee into account.

    - `n_open_lots <= 0`: returns `(0, {0: 0.0})`.
    - `n_open_lots == 1`: partial exit is impossible on NSE, so evaluates `{0, 1}` with zero extra fee.
    - `n_open_lots >= 2`: any interior `0 < j < n_open_lots` explicitly incurs `-partial_fee_inr` for the extra sell order.
    """
    n_lots = max(0, int(n_open_lots))
    if n_lots == 0:
        return 0, {0: 0.0}
    cap = max(1.0, float(capital_inr or 1.0))
    hor = max(1.0, float(horizon_min or 1.0))
    alpha = float(alpha_lot_inr_per_min)
    u = (float(sd_lot_inr_per_sqrt_min) ** 2) / cap
    split_fee = max(0.0, float(partial_fee_inr))

    utilities: Dict[int, float] = {}
    for j in range(n_lots + 1):
        extra = split_fee if (0 < j < n_lots) else 0.0
        util = hor * (j * alpha - 0.5 * (j * j) * u) - extra
        utilities[j] = round(util, 4)

    # Tie-break deterministically: prefer fewer extra splits when utilities tie.
    best_j = max(range(n_lots + 1), key=lambda j: (utilities[j], 0 if j in (0, n_lots) else -1, j))
    return best_j, utilities


def cusum_h(mu: float, sd: float, t_false_alarm_min: float) -> float:
    """Solves Lorden's CUSUM threshold `exp(h) - h - 1 = 2 * mu^2 * T / sd^2`."""
    mu_v = abs(float(mu))
    sd_v = max(1e-9, float(sd))
    t_v = max(1e-3, float(t_false_alarm_min))
    if mu_v <= 1e-12:
        return 0.0
    rhs = min(1e12, 2.0 * (mu_v * mu_v) * t_v / (sd_v * sd_v))
    lo, hi = 0.0, 32.0
    while (math.exp(hi) - hi - 1.0) < rhs and hi < 60.0:
        hi += 8.0
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        if (math.exp(mid) - mid - 1.0) < rhs:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def trail_points(
    mu_p: float,
    sd_p: float,
    t_false_alarm_min: float,
    spread: float,
    poll_sec: float = 4.0,
) -> float:
    """Optimal CUSUM drawdown-from-peak points for a polled executor, floored at spread."""
    sp = max(0.05, float(spread or 0.05))
    mu_v = float(mu_p or 0.0)
    sd_v = max(1e-6, float(sd_p or 0.0))
    if mu_v <= 1e-6:
        return round(sp, 2)
    h_val = cusum_h(mu_v, sd_v, t_false_alarm_min)
    d_cont = h_val * (sd_v * sd_v) / (2.0 * mu_v)
    bgk_adj = 2.0 * BGK_POLL_SHIFT * sd_v * math.sqrt(max(0.0, float(poll_sec)) / 60.0)
    return round(max(d_cont - bgk_adj, sp), 2)


@dataclass
class SpoofPeakResult:
    confirmed_peak: float
    raw_peak: float
    spoof_suppressed: bool
    note: str = ""


class SpoofFilteredPeakTracker:
    """Rejects single-tick / wide-spread / pulled-bid spoof spikes from high-water peak tracking.

    A new high is confirmed immediately only when spread is tight, no bid-pull spoof
    signal is flagged, and jump <= `max_instant_jump_pct`. Larger or suspect prints enter
    a 1-poll pending buffer and promote `min(pending, current)` only if the next poll holds.
    """

    def __init__(
        self,
        initial_peak: float = 0.0,
        *,
        max_instant_jump_pct: float = 8.0,
        max_clean_spread_pct: float = 6.0,
        pulled_bid_threshold: float = 0.70,
    ) -> None:
        self.confirmed_peak: float = max(0.0, float(initial_peak or 0.0))
        self.raw_peak: float = self.confirmed_peak
        self._pending_peak: Optional[float] = None
        self.max_instant_jump_pct = max(1.0, float(max_instant_jump_pct))
        self.max_clean_spread_pct = max(0.5, float(max_clean_spread_pct))
        self.pulled_bid_threshold = min(1.0, max(0.1, float(pulled_bid_threshold)))

    def update(
        self,
        mark: float,
        *,
        spread_pct: float = 0.0,
        pulled_bid_ratio: Optional[float] = None,
    ) -> SpoofPeakResult:
        px = float(mark or 0.0)
        if px <= 0.0:
            return SpoofPeakResult(self.confirmed_peak, self.raw_peak, False, "non_positive_mark")

        self.raw_peak = max(self.raw_peak, px)
        if self.confirmed_peak <= 0.0:
            self.confirmed_peak = px
            self._pending_peak = None
            return SpoofPeakResult(self.confirmed_peak, self.raw_peak, False, "initialized")

        suspect_book = (
            float(spread_pct or 0.0) > self.max_clean_spread_pct
            or (pulled_bid_ratio is not None and float(pulled_bid_ratio) >= self.pulled_bid_threshold)
        )

        # Resolve any prior pending 1-tick spike first.
        if self._pending_peak is not None:
            cand = self._pending_peak
            self._pending_peak = None
            tol = max(0.01 * cand, 0.05)
            if (not suspect_book) and px >= (cand - tol):
                self.confirmed_peak = max(self.confirmed_peak, min(cand, px) if px < cand else px)
                return SpoofPeakResult(self.confirmed_peak, self.raw_peak, False, "pending_confirmed")
            if px <= self.confirmed_peak:
                return SpoofPeakResult(self.confirmed_peak, self.raw_peak, True, "single_tick_spoof_reverted")

        if px <= self.confirmed_peak:
            return SpoofPeakResult(self.confirmed_peak, self.raw_peak, False, "below_confirmed_peak")

        jump_pct = ((px - self.confirmed_peak) / self.confirmed_peak) * 100.0
        if suspect_book or jump_pct > self.max_instant_jump_pct:
            self._pending_peak = px
            why = "suspect_book" if suspect_book else f"large_1tick_jump_{jump_pct:.1f}pct"
            return SpoofPeakResult(self.confirmed_peak, self.raw_peak, True, f"pending:{why}")

        self.confirmed_peak = px
        return SpoofPeakResult(self.confirmed_peak, self.raw_peak, False, "new_clean_peak")


def evaluate_dynamic_exit_shadow(
    *,
    spot: float,
    mark: float,
    entry_price: float,
    gamma: float,
    delta: float,
    theta_per_day: float,
    atr_15m: float,
    lot_size: int,
    n_open_lots: int,
    horizon_min: float,
    capital_inr: float,
    spread_pts: float = 0.25,
    spot_mu_per_min: float = 0.0,
    poll_seconds: float = 4.0,
    t_false_alarm_min: float = 30.0,
    session_minutes: float = 375.0,
    confirmed_peak: Optional[float] = None,
) -> Dict[str, Any]:
    """Computes shadow dynamic-exit diagnostics without modifying live stops or placing orders."""
    sig_sqrt_min = spot_sigma_per_sqrt_min(atr_15m, spot)
    carry = convexity_carry_ratio(
        gamma=gamma,
        theta_per_day=theta_per_day,
        spot=spot,
        spot_vol_per_sqrt_min=sig_sqrt_min,
    )
    conv_pts_min = float(carry["convexity_gain_per_min"])
    theta_pts_min = float(carry["theta_decay_per_min"])
    drift_pts_min = float(delta) * float(spot) * float(spot_mu_per_min)
    mu_prem_min = conv_pts_min - theta_pts_min + drift_pts_min
    sd_prem_sqrt_min = abs(float(delta)) * float(spot) * sig_sqrt_min

    ls = max(1, int(lot_size or 1))
    alpha_lot = mu_prem_min * ls
    sd_lot = sd_prem_sqrt_min * ls
    keep_lots, util_map = lots_to_hold(
        alpha_lot_inr_per_min=alpha_lot,
        sd_lot_inr_per_sqrt_min=sd_lot,
        capital_inr=capital_inr,
        n_open_lots=n_open_lots,
        horizon_min=horizon_min,
    )

    pos_drift = max(0.0, mu_prem_min)
    cusum_trail_pts = trail_points(
        pos_drift if pos_drift > 1e-4 else max(0.05, sd_prem_sqrt_min * 0.15),
        max(0.05, sd_prem_sqrt_min),
        t_false_alarm_min=t_false_alarm_min,
        spread=spread_pts,
        poll_sec=poll_seconds,
    )
    peak_ref = max(float(mark or 0.0), float(confirmed_peak or 0.0))
    shadow_trail_sl = round(max(0.05, peak_ref - cusum_trail_pts), 2) if peak_ref > 0 else None

    if keep_lots == 0 and (carry.get("chi") or 0.0) < 0.75:
        shadow_hint = "theta_bleed_exit_candidate"
    elif 0 < keep_lots < max(1, int(n_open_lots or 1)):
        shadow_hint = "partial_trim_candidate"
    elif shadow_trail_sl is not None and mark > 0 and mark <= shadow_trail_sl and mark > entry_price:
        shadow_hint = "cusum_trail_hit"
    else:
        shadow_hint = "hold_carry"

    return {
        "shadow_only": True,
        "chi": carry["chi"],
        "carry_regime": carry["carry_regime"],
        "mu_prem_pts_per_min": round(mu_prem_min, 4),
        "sd_prem_pts_per_sqrt_min": round(sd_prem_sqrt_min, 4),
        "recommended_keep_lots": keep_lots,
        "n_open_lots": int(n_open_lots),
        "partial_fee_hurdle_inr": PARTIAL_BOOK_EXTRA_FEE_INR,
        "lot_utilities": util_map,
        "cusum_trail_pts": cusum_trail_pts,
        "shadow_trail_sl": shadow_trail_sl,
        "shadow_hint": shadow_hint,
    }


def _bsm_price_and_delta(spot: float, strike: float, t_years: float, iv: float, option_type: str) -> Tuple[float, float]:
    """Lightweight B76 proxy price & delta for deterministic offline tape exit replay."""
    if spot <= 0.0 or strike <= 0.0 or t_years <= 0.0 or iv <= 0.0:
        intr = max(0.05, spot - strike if option_type == "CE" else strike - spot)
        dlt = 1.0 if (option_type == "CE" and spot > strike) else (-1.0 if (option_type == "PE" and spot < strike) else 0.0)
        return intr, dlt
    sig_t = iv * math.sqrt(t_years)
    d1 = (math.log(spot / strike) + 0.5 * sig_t * sig_t) / sig_t
    d2 = d1 - sig_t
    n_d1 = 0.5 * math.erfc(-d1 / math.sqrt(2.0))
    n_d2 = 0.5 * math.erfc(-d2 / math.sqrt(2.0))
    if option_type == "CE":
        px = max(0.05, spot * n_d1 - strike * n_d2)
        return px, n_d1
    px = max(0.05, strike * (1.0 - n_d2) - spot * (1.0 - n_d1))
    return px, n_d1 - 1.0


def replay_dynamic_vs_static_on_tape(
    db_paths: Sequence[str],
    *,
    symbol: str = "NIFTY",
    lots: int = 2,
    lot_size: int = 65,
    hold_max_ticks: int = 450,  # ~30 min at 4s poll
    stop_loss_pct: float = 0.20,
    target_pct: float = 0.60,
    iv: float = 0.24,  # 0-DTE/1-DTE calendar-clock equivalent (~0.7% daily move)
) -> Dict[str, Any]:
    """Replays static laddered trail vs shadow CUSUM/chi/partial exit across stored `tape_*.db` files.

    Splits sessions by Kaufman Efficiency Ratio (ER) into ROTATING (<0.25), BALANCED,
    and TRENDING (>=0.50) regimes, reporting `mean_pnl`, `p10`, `p50`, `p90`, and trade count.
    """
    from execution.data.tape import load_ticks

    static_pnls: List[float] = []
    dyn_pnls: List[float] = []
    by_regime: Dict[str, Dict[str, List[float]]] = {
        "ROTATING": {"static": [], "dynamic": []},
        "BALANCED": {"static": [], "dynamic": []},
        "TRENDING": {"static": [], "dynamic": []},
    }
    qty = max(1, int(lots)) * max(1, int(lot_size))
    tiers = ((0.15, 0.04), (0.22, 0.10), (0.30, 0.18), (0.40, 0.28))

    for db_p in db_paths:
        rows = load_ticks(db_p, symbol)
        spots = rows.get("spot")
        vwaps = rows.get("vwap")
        ts_arr = rows.get("ts")
        if spots is None or len(spots) < 250:
            continue

        n = len(spots)
        step = 150  # 10-minute spacing between non-overlapping replay anchors
        for i in range(225, n - 45, step):
            s0 = float(spots[i])
            vw0 = float(vwaps[i]) if vwaps is not None and float(vwaps[i]) > 0 else s0
            if s0 <= 0.0:
                continue
            # Classify local 30m regime before entry causally via Kaufman ER
            win_s = spots[max(0, i - 180) : i + 1]
            net_mv = abs(float(win_s[-1]) - float(win_s[0]))
            # 1-minute subsampled path for non-microstructure noise ER and true 15m range ATR
            sub_1m = [float(spots[k]) for k in range(max(0, i - 225), i + 1, 15)]
            path_sum = sum(abs(sub_1m[k] - sub_1m[k - 1]) for k in range(1, len(sub_1m)))
            er = (net_mv / path_sum) if path_sum > 1e-9 else 0.0
            reg = "TRENDING" if er >= 0.50 else ("BALANCED" if er >= 0.25 else "ROTATING")

            opt = "CE" if s0 >= vw0 else "PE"
            strike = round(s0 / 50.0) * 50.0
            # Average 15m high-low range (last three 15m windows = 75 ticks each)
            ranges_15m = [
                max(spots[b : b + 75]) - min(spots[b : b + 75])
                for b in range(i - 225, i, 75)
            ]
            atr_pts = max(8.0, float(sum(ranges_15m)) / max(1, len(ranges_15m)))
            t0_years = (375.0 / 1440.0) / 365.0  # 1-session remaining calendar clock
            entry_px, d0 = _bsm_price_and_delta(s0, strike, t0_years, iv, opt)
            if entry_px < 20.0:
                continue
            init_sl = round(entry_px * (1.0 - stop_loss_pct), 2)
            tgt_px = round(entry_px * (1.0 + target_pct), 2)
            horizon = min(n - 1, i + hold_max_ticks)

            # A. Static ladder simulation (production guardian_auto_trail tiers + 1.25x ATR cushion)
            sl_stat = init_sl
            peak_stat = entry_px
            ex_stat = entry_px
            for k in range(i + 1, horizon + 1):
                dt_y = max(0.02 / 365.0, t0_years - (float(ts_arr[k] - ts_arr[i]) / (365.0 * 86400.0)))
                px_k, d_k = _bsm_price_and_delta(float(spots[k]), strike, dt_y, iv, opt)
                peak_stat = max(peak_stat, px_k)
                if px_k <= sl_stat or px_k >= tgt_px or k == horizon:
                    ex_stat = sl_stat if px_k <= sl_stat else (tgt_px if px_k >= tgt_px else px_k)
                    break
                gain = (px_k - entry_px) / entry_px
                if gain >= 0.15:
                    cushion = 1.25 * atr_pts * max(0.15, abs(d_k))
                    desired = entry_px * 1.0035
                    for trig, lck in tiers:
                        if gain >= trig:
                            desired = max(desired, entry_px * (1.0 + lck))
                    sl_stat = max(sl_stat, min(desired, px_k - cushion))
            pnl_stat = (ex_stat - entry_px) * qty - 65.0

            # B. Dynamic exit candidate (`chi` + `CUSUM` trail + `N >= 2` partial hurdle)
            tracker = SpoofFilteredPeakTracker(initial_peak=entry_px)
            sl_dyn = init_sl
            rem_qty = qty
            realized_dyn = 0.0
            extra_fees = 0.0
            partial_done = False
            for k in range(i + 1, horizon + 1):
                elapsed_s = max(4.0, float(ts_arr[k] - ts_arr[i]))
                dt_y = max(0.02 / 365.0, t0_years - (elapsed_s / (365.0 * 86400.0)))
                px_k, d_k = _bsm_price_and_delta(float(spots[k]), strike, dt_y, iv, opt)
                pk_res = tracker.update(px_k)
                if px_k <= sl_dyn or px_k >= tgt_px or k == horizon:
                    exit_k = sl_dyn if px_k <= sl_dyn else (tgt_px if px_k >= tgt_px else px_k)
                    realized_dyn += (exit_k - entry_px) * rem_qty
                    break
                sig_t = iv * math.sqrt(dt_y)
                d1_k = (math.log(float(spots[k]) / strike) + 0.5 * sig_t * sig_t) / max(1e-6, sig_t)
                pdf_k = math.exp(-0.5 * d1_k * d1_k) / math.sqrt(2.0 * math.pi)
                gam_k = pdf_k / max(1e-6, float(spots[k]) * sig_t)
                th_day = -(float(spots[k]) * pdf_k * iv) / (2.0 * math.sqrt(dt_y)) / 365.0
                rem_min = max(1.0, (horizon - k) * 4.0 / 60.0)
                dyn = evaluate_dynamic_exit_shadow(
                    spot=float(spots[k]),
                    mark=px_k,
                    entry_price=entry_px,
                    gamma=gam_k,
                    delta=d_k,
                    theta_per_day=th_day,
                    atr_15m=atr_pts,
                    lot_size=lot_size,
                    n_open_lots=max(1, rem_qty // max(1, lot_size)),
                    horizon_min=rem_min,
                    capital_inr=20000.0,
                    confirmed_peak=pk_res.confirmed_peak,
                )
                if (not partial_done) and lots >= 2 and dyn["recommended_keep_lots"] == 1 and px_k > entry_px * 1.12:
                    half_q = (lots // 2) * lot_size
                    realized_dyn += (px_k - entry_px) * half_q
                    rem_qty -= half_q
                    extra_fees += PARTIAL_BOOK_EXTRA_FEE_INR
                    partial_done = True
                if dyn["shadow_trail_sl"] is not None and px_k > entry_px * 1.12:
                    sl_dyn = max(sl_dyn, min(float(dyn["shadow_trail_sl"]), px_k * 0.99))
            pnl_dyn = realized_dyn - 65.0 - extra_fees

            static_pnls.append(pnl_stat)
            dyn_pnls.append(pnl_dyn)
            by_regime[reg]["static"].append(pnl_stat)
            by_regime[reg]["dynamic"].append(pnl_dyn)

    def _summary(arr: List[float]) -> Dict[str, Any]:
        if not arr:
            return {"n": 0, "mean": 0.0, "p10": 0.0, "p50": 0.0, "p90": 0.0}
        s = sorted(arr)
        m = len(s)
        return {
            "n": m,
            "mean": round(sum(s) / m, 2),
            "p10": round(s[max(0, int(0.10 * (m - 1)))], 2),
            "p50": round(s[m // 2], 2),
            "p90": round(s[min(m - 1, int(0.90 * (m - 1)))], 2),
        }

    st_sum = _summary(static_pnls)
    dy_sum = _summary(dyn_pnls)
    reg_out = {
        r: {"static": _summary(d["static"]), "dynamic": _summary(d["dynamic"])}
        for r, d in by_regime.items()
    }
    promote = bool(
        st_sum["n"] > 0
        and dy_sum["mean"] > st_sum["mean"]
        and dy_sum["p10"] >= st_sum["p10"]
        and all(
            (v["dynamic"]["n"] == 0 or (v["dynamic"]["mean"] >= v["static"]["mean"] and v["dynamic"]["p10"] >= v["static"]["p10"]))
            for v in reg_out.values()
        )
    )
    return {
        "static": st_sum,
        "dynamic": dy_sum,
        "by_regime": reg_out,
        "promote_dynamic_over_static": promote,
    }
