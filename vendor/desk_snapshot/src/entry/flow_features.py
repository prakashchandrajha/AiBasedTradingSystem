"""Strictly causal feature extraction for conflated Zerodha NIFTY futures & option snapshots."""
from __future__ import annotations

from collections import deque
from datetime import datetime
import math
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from src.entry.models import FlowFeaturesSnapshot
from src.math.trading_calcy import TradingCalcy
from src.microstructure.fast500_audit import sweep_book_levels

IST = ZoneInfo("Asia/Kolkata")


def classify_time_bucket(ts_epoch: float) -> str:
    """Map epoch timestamp to causal IST market regime window."""
    dt = datetime.fromtimestamp(float(ts_epoch), IST)
    mins = dt.hour * 60 + dt.minute
    if mins < 9 * 60 + 30:
        return "OPEN_0915_0930"
    if mins < 11 * 60 + 15:
        return "MORNING_0930_1115"
    if mins < 13 * 60 + 45:
        return "MIDDAY_1115_1345"
    if mins < 14 * 60 + 30:
        return "TRANSITION_1345_1430"
    if mins <= 15 * 60 + 15:
        return "CLOSE_SURGE_1430_1515"
    return "POST_1515"


def classify_dte_bucket(dte: int | None) -> str:
    """Pool sparse DTE buckets (e.g. DTE_1_2) into NON_0DTE unless 0DTE."""
    if dte is None:
        return "NON_0DTE"
    if int(dte) <= 0:
        return "DTE_0"
    return "NON_0DTE"


class OptionQuoteTracker:
    """Causal rolling history of per-option quote, L1-L5 sweep, volume, and OI."""

    def __init__(self, retention_sec: float = 180.0, qty: int = 65) -> None:
        self.retention_sec = float(retention_sec)
        self.qty = int(qty)
        self._series: dict[str, deque[tuple[float, float, float, float, float, float, float, float, float]]] = {}
        # tuple fields: (ts, bid_ex, ask_ex, b0, a0, l1_q, l5_q, vol_cum, oi)

    def reset(self) -> None:
        self._series.clear()

    def update(
        self,
        *,
        symbol: str,
        ts: float,
        depth: Mapping[str, Any] | None = None,
        volume_traded: float = 0.0,
        oi: float = 0.0,
        precomputed: tuple[float, float, float, float, float, float] | None = None,
    ) -> bool:
        if not symbol:
            return False
        if precomputed is not None:
            bid_ex, ask_ex, b0, a0, l1_q, l5_q = precomputed
        else:
            if not isinstance(depth, Mapping):
                return False
            buys = depth.get("buy") or []
            sells = depth.get("sell") or []
            if not buys or not sells:
                return False
            try:
                b0 = float(buys[0].get("price", 0.0) or 0.0)
                a0 = float(sells[0].get("price", 0.0) or 0.0)
            except (TypeError, ValueError, OverflowError):
                return False
            if not (math.isfinite(b0) and math.isfinite(a0)) or b0 <= 0.0 or a0 < b0:
                return False
            bid_ex, _, _, _ = sweep_book_levels(depth, "SELL", self.qty)
            ask_ex, l1_q, l5_q, _ = sweep_book_levels(depth, "BUY", self.qty)
            if bid_ex is None or ask_ex is None:
                return False

        ring = self._series.setdefault(symbol, deque())
        vol_f = float(volume_traded) if (math.isfinite(float(volume_traded)) and float(volume_traded) >= 0.0) else 0.0
        oi_f = float(oi) if (math.isfinite(float(oi)) and float(oi) >= 0.0) else 0.0
        if ring and abs(float(ts) - ring[-1][0]) < 1e-6 and ring[-1][1] == float(bid_ex) and ring[-1][2] == float(ask_ex):
            return False
        ring.append((float(ts), float(bid_ex), float(ask_ex), float(b0), float(a0), float(l1_q), float(l5_q), vol_f, oi_f))
        cutoff = float(ts) - self.retention_sec
        while ring and ring[0][0] < cutoff:
            ring.popleft()
        return True

    def latest(self, symbol: str) -> tuple[float, float, float, float, float, float, float, float, float] | None:
        ring = self._series.get(symbol)
        if not ring:
            return None
        return ring[-1]

    def metrics_at(self, symbol: str, now_ts: float) -> dict[str, Any] | None:
        """Compute strictly causal option quote state and 10s/30s/60s/120s mid expansions up to now_ts."""
        ring = self._series.get(symbol)
        if not ring:
            return None
        idx_cur = -1
        for i in range(len(ring) - 1, -1, -1):
            if ring[i][0] <= now_ts + 1e-9:
                idx_cur = i
                break
        if idx_cur < 0:
            return None

        cur = ring[idx_cur]
        ts_c, bid_ex, ask_ex, b0, a0, l1_q, l5_q, vol_c, oi_c = cur
        mid_c = 0.5 * (b0 + a0)

        t10, t30, t60, t120 = now_ts - 10.0, now_ts - 30.0, now_ts - 60.0, now_ts - 120.0
        r10 = r30 = r60 = r120 = cur
        for i in range(idx_cur, -1, -1):
            row = ring[i]
            tr = row[0]
            if tr >= t10:
                r10 = row
            elif r10 is cur or tr > r10[0]:
                # Keep closest tick <= target if just crossed
                pass
            if tr <= t10 and r10[0] > t10:
                r10 = row
            if tr <= t30 and r30[0] > t30:
                r30 = row
            elif tr > t30:
                r30 = row
            if tr <= t60 and r60[0] > t60:
                r60 = row
            elif tr > t60:
                r60 = row
            if tr <= t120:
                r120 = row
                break
            r120 = row

        m10 = 0.5 * (r10[3] + r10[4])
        m30 = 0.5 * (r30[3] + r30[4])
        m60 = 0.5 * (r60[3] + r60[4])
        m120 = 0.5 * (r120[3] + r120[4])
        v60 = r60[7]
        oi60 = r60[8]

        return {
            "ts": ts_c,
            "age_sec": max(0.0, float(now_ts) - ts_c),
            "bid_ex": bid_ex,
            "ask_ex": ask_ex,
            "b0": b0,
            "a0": a0,
            "mid": mid_c,
            "spread_pts": max(0.0, a0 - b0),
            "l1_qty": l1_q,
            "l5_qty": l5_q,
            "chg_10s": round(mid_c - m10, 4),
            "chg_30s": round(mid_c - m30, 4),
            "chg_60s": round(mid_c - m60, 4),
            "chg_120s": round(mid_c - m120, 4),
            "vol_delta_60s": max(0.0, vol_c - v60),
            "oi_delta_60s": oi_c - oi60,
        }


class CausalFeatureExtractor:
    """Extracts conflation-safe Families 1-4 features strictly from <= t futures & spot data."""

    def __init__(self, *, history_sec: float = 360.0, lot_size: float = 65.0) -> None:
        self.history_sec = float(history_sec)
        self.lot_size = float(lot_size)
        # (ts, ltp, abs_step_or_0_if_gap, signed_vol_tick, total_vol_tick, classified_vol_tick, bid0, ask0, l1_total_q, vwap)
        self._frames: deque[tuple[float, float, float, float, float, float, float, float, float, float]] = deque()
        self._vwap_hist: deque[tuple[float, float]] = deque()
        self._cum_pv: float = 0.0
        self._cum_v: float = 0.0
        self._prev_vol: float | None = None
        self._prev_ltp: float | None = None
        self._prev_bid0: float = 0.0
        self._prev_ask0: float = 0.0
        self._prev_l1_imb: float = 0.0
        self._basis_ema: float | None = None
        self._prev_vel_5s_hist: deque[tuple[float, float]] = deque()
        self._gap_pending: bool = False

    def reset(self) -> None:
        self._frames.clear()
        self._vwap_hist.clear()
        self._cum_pv = 0.0
        self._cum_v = 0.0
        self._prev_vol = None
        self._prev_ltp = None
        self._prev_bid0 = 0.0
        self._prev_ask0 = 0.0
        self._prev_l1_imb = 0.0
        self._basis_ema = None
        self._prev_vel_5s_hist.clear()
        self._gap_pending = False

    def mark_gap(self, *, full_reset: bool = False) -> None:
        """Invalidate cross-gap first differences on reconnect or data outage."""
        if full_reset:
            self.reset()
            return
        self._gap_pending = True
        self._prev_bid0 = 0.0
        self._prev_ask0 = 0.0
        self._prev_vol = None
        self._prev_ltp = None

    @staticmethod
    def _classify_volume_tick(
        *,
        ltp: float,
        dv: float,
        prev_bid0: float,
        prev_ask0: float,
        cross_gap: bool,
    ) -> tuple[float, float, float]:
        """Classify snapshot volume delta conservatively against prior bid/ask.

        Returns ``(signed_vol, total_vol, classified_vol)``. Ambiguous middle fills
        within ±25% of spread around midpoint are left UNCLASSIFIED rather than forced.
        """
        if cross_gap or dv <= 0.0 or prev_bid0 <= 0.0 or prev_ask0 < prev_bid0:
            return 0.0, max(0.0, dv) if not cross_gap else 0.0, 0.0
        if ltp >= prev_ask0:
            return dv, dv, dv
        if ltp <= prev_bid0:
            return -dv, dv, dv
        spread = prev_ask0 - prev_bid0
        if spread <= 1e-9:
            return 0.0, dv, 0.0
        mid = 0.5 * (prev_bid0 + prev_ask0)
        offset = ltp - mid
        if abs(offset) <= 0.25 * spread:
            return 0.0, dv, 0.0
        frac = max(-1.0, min(1.0, offset / (0.5 * spread)))
        return frac * dv, dv, dv

    def _extract_window_aggregates(self, now_ts: float) -> tuple[
        float, float, float, float, float, float, float, float, float, float,
        float, float, float, float, float, float, float, float, float, float,
        float, float, float, float, float, bool, bool, bool, bool,
    ]:
        """Single O(W) backward pass over 360s ring buffer extracting all Families 1, 2, 4 windows."""
        frames = self._frames
        n = len(frames)
        cur = frames[-1]
        ltp_cur = cur[1]

        cut_2, cut_5, cut_10, cut_15, cut_30, cut_60, cut_180 = (
            now_ts - 2.0,
            now_ts - 5.0,
            now_ts - 10.0,
            now_ts - 15.0,
            now_ts - 30.0,
            now_ts - 60.0,
            now_ts - 180.0,
        )
        p2 = p5 = p10 = p15 = p30 = p60 = ltp_cur
        t2 = t5 = t10 = t30 = t60 = cur[0]
        path10 = path30 = path60 = 0.0
        sv5 = tv5 = cv5 = 0.0
        sv15 = tv15 = cv15 = 0.0
        sv30 = tv30 = cv30 = 0.0

        hi60 = lo60 = ltp_cur
        hi180 = lo180 = ltp_cur
        hi300 = lo300 = ltp_cur
        hi180_pre5 = -1e18
        lo180_pre5 = 1e18
        pre5_cnt = 0

        # Track [now - 18s, now - 4s] pullback velocity endpoints
        pb_start_px = None
        pb_end_px = None
        pb_cnt = 0

        for i in range(n - 1, -1, -1):
            t_r, px_r, abs_r, sv_r, tv_r, cv_r, *_ = frames[i]
            if px_r > hi300:
                hi300 = px_r
            if px_r < lo300:
                lo300 = px_r
            if t_r >= cut_180:
                if px_r > hi180:
                    hi180 = px_r
                if px_r < lo180:
                    lo180 = px_r
                if t_r <= cut_5:
                    if px_r > hi180_pre5:
                        hi180_pre5 = px_r
                    if px_r < lo180_pre5:
                        lo180_pre5 = px_r
                    pre5_cnt += 1

            if (now_ts - 18.0) <= t_r <= (now_ts - 4.0):
                if pb_end_px is None:
                    pb_end_px = px_r
                pb_start_px = px_r
                pb_cnt += 1

            if t_r > cut_2:
                p2 = px_r
                t2 = t_r
            elif t2 > cut_2:
                p2, t2 = px_r, t_r

            if t_r > cut_5:
                sv5 += sv_r
                tv5 += tv_r
                cv5 += cv_r
                p5, t5 = px_r, t_r
            elif t5 > cut_5:
                p5, t5 = px_r, t_r

            if t_r > cut_10:
                path10 += abs_r
                p10, t10 = px_r, t_r
            elif t10 > cut_10:
                p10, t10 = px_r, t_r

            if t_r > cut_15:
                sv15 += sv_r
                tv15 += tv_r
                cv15 += cv_r
                p15 = px_r
            elif p15 == ltp_cur and t_r <= cut_15:
                p15 = px_r

            if t_r > cut_30:
                path30 += abs_r
                sv30 += sv_r
                tv30 += tv_r
                cv30 += cv_r
                p30, t30 = px_r, t_r
            elif t30 > cut_30:
                p30, t30 = px_r, t_r

            if t_r > cut_60:
                path60 += abs_r
                if px_r > hi60:
                    hi60 = px_r
                if px_r < lo60:
                    lo60 = px_r
                p60, t60 = px_r, t_r
            elif t60 > cut_60:
                p60, t60 = px_r, t_r

        vel_5 = (ltp_cur - p5) / max(1.0, now_ts - t5)
        pb_hi = max(0.0, hi180 - ltp_cur)
        pb_lo = max(0.0, ltp_cur - lo180)
        rng180 = hi180 - lo180
        pb_decel_bull = False
        pb_decel_bear = False
        if pb_cnt >= 3 and rng180 >= 6.0 and pb_start_px is not None and pb_end_px is not None:
            v_prior_pull = (pb_end_px - pb_start_px) / max(1.0, pb_cnt)
            pb_decel_bull = (pb_hi >= 3.5) and (v_prior_pull <= 0.15) and (vel_5 > 0.0)
            pb_decel_bear = (pb_lo >= 3.5) and (v_prior_pull >= -0.15) and (vel_5 < 0.0)

        brk_180_bull = bool(pre5_cnt >= 3 and ltp_cur > (hi180_pre5 + 1.0))
        brk_180_bear = bool(pre5_cnt >= 3 and ltp_cur < (lo180_pre5 - 1.0))

        return (
            p2, p5, max(1.0, now_ts - t5), p10, max(1.0, now_ts - t10), p15, p30, max(1.0, now_ts - t30), p60,
            path10, path30, path60, sv5, tv5, cv5, sv15, tv15, cv15, sv30, tv30, cv30,
            hi60 - lo60, hi180, lo180, hi300, lo300, pb_decel_bull, pb_decel_bear, brk_180_bull, brk_180_bear,
        )

    def update(
        self,
        *,
        ts: float,
        fut_ltp: float,
        depth: Mapping[str, Any] | None,
        volume_traded: float = 0.0,
        vwap_official: float = 0.0,
        spot_ltp: float = 0.0,
        atr_fut: float = 15.0,
        ofi_z: float = 0.0,
        kobp_fut: float = 0.0,
        dte: int | None = None,
        fut_health_score: float = 1.0,
        cross_gap: bool = False,
    ) -> FlowFeaturesSnapshot:
        """Update causal state with one NIFTY futures snapshot and return Families 1-4."""
        ts_f = float(ts)
        ltp = float(fut_ltp)
        gap_now = bool(cross_gap or self._gap_pending)
        self._gap_pending = False

        buys = (depth.get("buy") or []) if isinstance(depth, Mapping) else []
        sells = (depth.get("sell") or []) if isinstance(depth, Mapping) else []
        b0 = float(buys[0].get("price", 0.0) or 0.0) if buys else 0.0
        bq0 = float(buys[0].get("quantity", 0.0) or 0.0) if buys else 0.0
        a0 = float(sells[0].get("price", 0.0) or 0.0) if sells else 0.0
        aq0 = float(sells[0].get("quantity", 0.0) or 0.0) if sells else 0.0
        l1_imb = ((bq0 - aq0) / (bq0 + aq0)) if (bq0 + aq0) > 0.0 else 0.0
        pull_stack = l1_imb - self._prev_l1_imb if not gap_now else 0.0
        self._prev_l1_imb = l1_imb

        vol_cum = float(volume_traded) if (math.isfinite(float(volume_traded)) and float(volume_traded) >= 0.0) else 0.0
        if gap_now or self._prev_vol is None or vol_cum < self._prev_vol:
            dv = 0.0
        else:
            dv = vol_cum - self._prev_vol
        self._prev_vol = vol_cum if vol_cum > 0.0 else self._prev_vol

        abs_step = 0.0 if (gap_now or self._prev_ltp is None) else abs(ltp - self._prev_ltp)
        sv_tick, tv_tick, cv_tick = self._classify_volume_tick(
            ltp=ltp,
            dv=dv,
            prev_bid0=self._prev_bid0,
            prev_ask0=self._prev_ask0,
            cross_gap=gap_now,
        )
        self._prev_ltp = ltp
        if b0 > 0.0 and a0 >= b0:
            self._prev_bid0 = b0
            self._prev_ask0 = a0

        if dv > 0.0:
            self._cum_pv += ltp * dv
            self._cum_v += dv
        vwap_calc = (self._cum_pv / self._cum_v) if self._cum_v > 0.0 else ltp
        vwap_fut = float(vwap_official) if (vwap_official and math.isfinite(vwap_official) and vwap_official > 0.0) else vwap_calc

        self._frames.append((ts_f, ltp, abs_step, sv_tick, tv_tick, cv_tick, b0, a0, bq0 + aq0, vwap_fut))
        self._vwap_hist.append((ts_f, vwap_fut))
        cutoff = ts_f - self.history_sec
        while self._frames and self._frames[0][0] < cutoff:
            self._frames.popleft()
        while self._vwap_hist and self._vwap_hist[0][0] < cutoff:
            self._vwap_hist.popleft()

        (
            p2, p5, dt5, p10, dt10, p15, p30, dt30, p60,
            path10, path30, path60, sv5, tv5, cv5, sv15, tv15, cv15, sv30, tv30, cv30,
            range_60s, hi180, lo180, hi300, lo300, pb_decel_bull, pb_decel_bear, brk_180_bull, brk_180_bear,
        ) = self._extract_window_aggregates(ts_f)

        disp_2s = ltp - p2
        disp_5s = ltp - p5
        disp_10s = ltp - p10
        disp_15s = ltp - p15
        disp_30s = ltp - p30
        disp_60s = ltp - p60

        def _ev_disp(n_ticks: int) -> float:
            if len(self._frames) <= n_ticks:
                return ltp - self._frames[0][1]
            return ltp - self._frames[-1 - n_ticks][1]

        disp_3t = _ev_disp(3)
        disp_5t = _ev_disp(5)
        disp_10t = _ev_disp(10)

        vel_5s = disp_5s / dt5
        vel_10s = disp_10s / dt10
        vel_30s = disp_30s / dt30

        self._prev_vel_5s_hist.append((ts_f, vel_5s))
        while self._prev_vel_5s_hist and self._prev_vel_5s_hist[0][0] < ts_f - 15.0:
            self._prev_vel_5s_hist.popleft()
        prior_v5 = vel_5s
        for vt, vv in self._prev_vel_5s_hist:
            if vt <= ts_f - 4.0:
                prior_v5 = vv
        accel_5s = (vel_5s - prior_v5) if len(self._prev_vel_5s_hist) >= 3 else 0.0

        eff_10s = min(1.0, abs(disp_10s) / max(1e-6, path10)) if path10 > 0.0 else 0.0
        eff_30s = min(1.0, abs(disp_30s) / max(1e-6, path30)) if path30 > 0.0 else 0.0
        eff_60s = min(1.0, abs(disp_60s) / max(1e-6, path60)) if path60 > 0.0 else 0.0

        # Family 2: Volume pressure & reliability discounting
        cr5 = (cv5 / tv5) if tv5 > 0.0 else 0.0
        cr15 = (cv15 / tv15) if tv15 > 0.0 else 0.0
        cr30 = (cv30 / tv30) if tv30 > 0.0 else 0.0
        vp5 = (sv5 / tv5) if tv5 > 0.0 else 0.0
        vp15 = (sv15 / tv15) if tv15 > 0.0 else 0.0
        vp30 = (sv30 / tv30) if tv30 > 0.0 else 0.0
        unclass_15 = max(0.0, 1.0 - cr15) if tv15 > 0.0 else 1.0
        rel_vp15 = vp15 * cr15
        prior_tv = max(1e-6, tv15 - tv5)
        prior_vp10 = ((sv15 - sv5) / prior_tv) if (tv15 - tv5) > 0.0 else 0.0
        pressure_accel_15s = vp5 - prior_vp10
        price_per_sv = disp_15s / max(self.lot_size, abs(sv15))

        # Family 4: VWAP slope, structural 180s/300s high/low & pullback geometry
        vw_anchor_t, vw_anchor_p = self._vwap_hist[0]
        for wt, wp in self._vwap_hist:
            if wt <= ts_f - 60.0:
                vw_anchor_t, vw_anchor_p = wt, wp
            else:
                break
        vwap_slope_60s = (vwap_fut - vw_anchor_p) / max(1.0, ts_f - vw_anchor_t) if ts_f > vw_anchor_t else 0.0
        safe_atr = max(float(atr_fut), 12.0)
        vwap_dist = ltp - vwap_fut
        vwap_z = vwap_dist / safe_atr

        rng180 = max(1e-6, hi180 - lo180)
        pb_hi = max(0.0, hi180 - ltp)
        pb_lo = max(0.0, ltp - lo180)
        pb_ratio_bull = pb_hi / rng180
        pb_ratio_bear = pb_lo / rng180

        spot_val = float(spot_ltp) if (spot_ltp and math.isfinite(spot_ltp) and spot_ltp > 0.0) else ltp
        basis = ltp - spot_val
        if self._basis_ema is None:
            self._basis_ema = basis
        else:
            self._basis_ema = 0.95 * self._basis_ema + 0.05 * basis
        spot_consistent = abs(basis - self._basis_ema) <= max(20.0, 1.5 * safe_atr)

        return FlowFeaturesSnapshot(
            ts=ts_f,
            fut_ltp=round(ltp, 4),
            spot_ltp=round(spot_val, 4),
            vwap_fut=round(vwap_fut, 4),
            atr_fut=round(safe_atr, 4),
            time_bucket=classify_time_bucket(ts_f),
            dte=dte,
            dte_bucket=classify_dte_bucket(dte),
            cross_gap=gap_now,
            fut_health_score=round(float(fut_health_score), 4),
            disp_2s=round(disp_2s, 4),
            disp_5s=round(disp_5s, 4),
            disp_10s=round(disp_10s, 4),
            disp_30s=round(disp_30s, 4),
            disp_60s=round(disp_60s, 4),
            disp_3_ticks=round(disp_3t, 4),
            disp_5_ticks=round(disp_5t, 4),
            disp_10_ticks=round(disp_10t, 4),
            vel_5s=round(vel_5s, 4),
            vel_10s=round(vel_10s, 4),
            vel_30s=round(vel_30s, 4),
            accel_5s=round(accel_5s, 4),
            eff_10s=round(eff_10s, 4),
            eff_30s=round(eff_30s, 4),
            eff_60s=round(eff_60s, 4),
            realized_range_60s=round(range_60s, 4),
            signed_vol_5s=round(sv5, 2),
            signed_vol_15s=round(sv15, 2),
            signed_vol_30s=round(sv30, 2),
            classified_ratio_5s=round(cr5, 4),
            classified_ratio_15s=round(cr15, 4),
            classified_ratio_30s=round(cr30, 4),
            unclassified_ratio_15s=round(unclass_15, 4),
            vol_pressure_5s=round(vp5, 4),
            vol_pressure_15s=round(vp15, 4),
            vol_pressure_30s=round(vp30, 4),
            reliable_vol_pressure_15s=round(rel_vp15, 4),
            pressure_accel_15s=round(pressure_accel_15s, 4),
            price_per_signed_vol_15s=round(price_per_sv, 6),
            ofi_z=round(float(ofi_z), 4) if not gap_now else 0.0,
            kobp_fut=round(float(kobp_fut), 4),
            fut_l1_imb=round(l1_imb, 4),
            pull_stack_ratio=round(pull_stack, 4),
            vwap_slope_60s=round(vwap_slope_60s, 5),
            vwap_dist_pts=round(vwap_dist, 4),
            vwap_z=round(vwap_z, 4),
            recent_high_180s=round(hi180, 4),
            recent_low_180s=round(lo180, 4),
            recent_high_300s=round(hi300, 4),
            recent_low_300s=round(lo300, 4),
            pullback_from_high_pts=round(pb_hi, 4),
            pullback_from_low_pts=round(pb_lo, 4),
            pullback_depth_ratio_bull=round(pb_ratio_bull, 4),
            pullback_depth_ratio_bear=round(pb_ratio_bear, 4),
            pullback_decel_bull=pb_decel_bull,
            pullback_decel_bear=pb_decel_bear,
            spot_consistent=spot_consistent,
            trend_efficiency_ratio=round(eff_60s, 4),
            brk_180s_bull=brk_180_bull,
            brk_180s_bear=brk_180_bear,
        )
