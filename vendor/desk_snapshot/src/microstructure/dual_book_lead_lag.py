"""
dual_book_lead_lag.py
Deterministic, zero-heap O(1) cross-asset lead-lag transmission engine coupling
NSE Index Futures L2 MLOFI/KOBP to Option L2 Quote Replenishment (Question 4).

Eliminates:
1. Single-tick futures spoofs via millisecond persistence horizon tau_persist >= tau_req (350-400ms).
2. Option passive ask stacking traps (iceberg walls) via option replenishment confirmation C_opt >= 0.15.
"""
from __future__ import annotations

import math
from typing import Sequence, Tuple


class DualBookLeadLagGuardQ4:
    """
    O(1) Zero-Allocation Cross-Asset Lead-Lag Transmission Engine
    coupling NSE Index Futures L2 OFI/KOBP to Option L2 Quote Replenishment.
    """
    __slots__ = (
        "tick_size", "fut_lot_size", "opt_lot_size", "is_banknifty",
        "z_min", "kobp_min", "tau_req_ms", "psi_thresh", "c_opt_min",
        "initialized", "t_prev", "tau_persist_ms", "post_gap_ticks",
        "fb_p_prev", "fb_q_prev", "fa_p_prev", "fa_q_prev", "fv_cum_prev", "fltp_prev",
        "ob_p_prev", "ob_q_prev", "oa_p_prev", "oa_q_prev", "ov_cum_prev", "oltp_prev",
        "ofi_mean", "ofi_var", "z_ofi", "kobp_fut", "c_opt", "psi_entry"
    )

    def __init__(self, is_banknifty: bool = False, tick_size: float = 0.05) -> None:
        self.tick_size: float = tick_size if tick_size > 0.0 else 0.05
        self.is_banknifty: bool = is_banknifty
        self.fut_lot_size: float = 30.0 if is_banknifty else 65.0
        self.opt_lot_size: float = 30.0 if is_banknifty else 65.0
        self.z_min: float = 2.00 if is_banknifty else 1.85
        self.kobp_min: float = 0.22 if is_banknifty else 0.18
        self.tau_req_ms: float = 400.0 if is_banknifty else 350.0
        self.psi_thresh: float = 0.38 if is_banknifty else 0.35
        self.c_opt_min: float = 0.15

        self.initialized: bool = False
        self.t_prev: float = 0.0
        self.tau_persist_ms: float = 0.0
        self.post_gap_ticks: int = 0

        self.fb_p_prev: list[float] = [0.0] * 5
        self.fb_q_prev: list[float] = [0.0] * 5
        self.fa_p_prev: list[float] = [0.0] * 5
        self.fa_q_prev: list[float] = [0.0] * 5
        self.fv_cum_prev: float = 0.0
        self.fltp_prev: float = 0.0

        self.ob_p_prev: list[float] = [0.0] * 5
        self.ob_q_prev: list[float] = [0.0] * 5
        self.oa_p_prev: list[float] = [0.0] * 5
        self.oa_q_prev: list[float] = [0.0] * 5
        self.ov_cum_prev: float = 0.0
        self.oltp_prev: float = 0.0

        self.ofi_mean: float = 0.0
        self.ofi_var: float = (15.0 * self.fut_lot_size) ** 2
        self.z_ofi: float = 0.0
        self.kobp_fut: float = 0.0
        self.c_opt: float = 0.0
        self.psi_entry: float = 0.0

    def reset(self) -> None:
        """Reset historical memory and persistence state."""
        self.initialized = False
        self.t_prev = 0.0
        self.tau_persist_ms = 0.0
        self.post_gap_ticks = 0
        for k in range(5):
            self.fb_p_prev[k] = 0.0
            self.fb_q_prev[k] = 0.0
            self.fa_p_prev[k] = 0.0
            self.fa_q_prev[k] = 0.0
            self.ob_p_prev[k] = 0.0
            self.ob_q_prev[k] = 0.0
            self.oa_p_prev[k] = 0.0
            self.oa_q_prev[k] = 0.0
        self.fv_cum_prev = 0.0
        self.fltp_prev = 0.0
        self.ov_cum_prev = 0.0
        self.oltp_prev = 0.0
        self.ofi_mean = 0.0
        self.ofi_var = (15.0 * self.fut_lot_size) ** 2
        self.z_ofi = 0.0
        self.kobp_fut = 0.0
        self.c_opt = 0.0
        self.psi_entry = 0.0

    def on_dual_tick(
        self,
        t: float,
        fb_p: Sequence[float], fb_q: Sequence[float],
        fa_p: Sequence[float], fa_q: Sequence[float],
        fv_cum: float, fltp: float,
        ob_p: Sequence[float], ob_q: Sequence[float],
        oa_p: Sequence[float], oa_q: Sequence[float],
        ov_cum: float, oltp: float,
        delta_opt: float
    ) -> Tuple[bool, float, float, float, float]:
        """
        Evaluates Futures MLOFI/KOBP impulse and Option L2 replenishment in O(1) time.
        Returns: (can_fire, psi_entry, z_ofi, tau_persist_ms, c_opt)
        """
        if (
            len(fb_p) < 5 or len(fb_q) < 5 or len(fa_p) < 5 or len(fa_q) < 5
            or len(ob_p) < 5 or len(ob_q) < 5 or len(oa_p) < 5 or len(oa_q) < 5
        ):
            return False, 0.0, 0.0, 0.0, 0.0

        inv_tick: float = 1.0 / self.tick_size
        s_dir: float = 1.0 if delta_opt >= 0.0 else -1.0

        # 1. Futures & Option Instantaneous Order Book Pressure
        f_mid: float = 0.5 * (fb_p[0] + fa_p[0])
        wb_sum: float = 0.0
        wa_sum: float = 0.0
        for k in range(5):
            db: float = max(0.0, (f_mid - fb_p[k]) * inv_tick)
            da: float = max(0.0, (fa_p[k] - f_mid) * inv_tick)
            wb_sum += fb_q[k] / ((1.0 + db) * (1.0 + db))
            wa_sum += fa_q[k] / ((1.0 + da) * (1.0 + da))
        kobp_fut_dir: float = s_dir * ((wb_sum - wa_sum) / (wb_sum + wa_sum + 1e-6))

        o_mid: float = 0.5 * (ob_p[0] + oa_p[0])
        owb: float = 0.0
        owa: float = 0.0
        for k in range(5):
            db_o: float = max(0.0, (o_mid - ob_p[k]) * inv_tick)
            da_o: float = max(0.0, (oa_p[k] - o_mid) * inv_tick)
            owb += ob_q[k] / ((1.0 + db_o) * (1.0 + db_o))
            owa += oa_q[k] / ((1.0 + da_o) * (1.0 + da_o))
        kobp_opt: float = (owb - owa) / (owb + owa + 1e-6)

        if not self.initialized:
            for k in range(5):
                self.fb_p_prev[k] = float(fb_p[k])
                self.fb_q_prev[k] = float(fb_q[k])
                self.fa_p_prev[k] = float(fa_p[k])
                self.fa_q_prev[k] = float(fa_q[k])
                self.ob_p_prev[k] = float(ob_p[k])
                self.ob_q_prev[k] = float(ob_q[k])
                self.oa_p_prev[k] = float(oa_p[k])
                self.oa_q_prev[k] = float(oa_q[k])
            self.fv_cum_prev = float(fv_cum)
            self.fltp_prev = float(fltp)
            self.ov_cum_prev = float(ov_cum)
            self.oltp_prev = float(oltp)
            self.t_prev = float(t)
            tot_fq = fb_q[0] + fb_q[1] + fb_q[2] + fa_q[0] + fa_q[1] + fa_q[2]
            self.ofi_var = max((4.0 * self.fut_lot_size) ** 2, (0.35 * tot_fq) ** 2)
            self.initialized = True
            self.post_gap_ticks = 0
            return False, 0.0, 0.0, 0.0, 0.0

        is_continuous_stream: bool = (0.001 <= (t - self.t_prev) < 1.5)

        if not is_continuous_stream:
            # A gap breaks the evidence chain; this snapshot only seeds the next baseline.
            tot_fq = fb_q[0] + fb_q[1] + fb_q[2] + fa_q[0] + fa_q[1] + fa_q[2]
            self.ofi_var = max((4.0 * self.fut_lot_size) ** 2, (0.35 * tot_fq) ** 2)
            z_ofi = 0.0
            self.tau_persist_ms = 0.0
            self.post_gap_ticks = 0

            if kobp_opt >= -0.15:
                c_opt = min(1.0, max(0.15, 0.50 + 0.50 * kobp_opt))
            else:
                c_opt = min(0.10, max(-1.0, 0.50 + 0.50 * kobp_opt))
        else:
            self.post_gap_ticks += 1
            dt_s: float = max(0.01, min(1.5, t - self.t_prev))
            dt_ms: float = dt_s * 1000.0

            df_b_w: float = 0.0
            df_a_w: float = 0.0
            df_b_raw: float = 0.0
            df_a_raw: float = 0.0

            for k in range(5):
                w_lvl: float = 1.0 / (1.0 + 0.5 * k)
                if fb_p[k] > self.fb_p_prev[k] + 1e-5:
                    dq_b = float(fb_q[k])
                elif abs(fb_p[k] - self.fb_p_prev[k]) <= 1e-5:
                    dq_b = float(fb_q[k]) - self.fb_q_prev[k]
                else:
                    dq_b = -self.fb_q_prev[k]
                df_b_raw += dq_b
                df_b_w += w_lvl * dq_b

                if fa_p[k] < self.fa_p_prev[k] - 1e-5:
                    dq_a = float(fa_q[k])
                elif abs(fa_p[k] - self.fa_p_prev[k]) <= 1e-5:
                    dq_a = float(fa_q[k]) - self.fa_q_prev[k]
                else:
                    dq_a = -self.fa_q_prev[k]
                df_a_raw += dq_a
                df_a_w += w_lvl * dq_a

            dv_fut: float = max(0.0, fv_cum - self.fv_cum_prev)
            if dv_fut > 0.0:
                f_sp_prev: float = max(self.tick_size, self.fa_p_prev[0] - self.fb_p_prev[0])
                loc_f: float = min(1.0, max(0.0, (fltp - self.fb_p_prev[0]) / f_sp_prev))
                ad_f: float = max(0.0, -df_a_raw)
                bd_f: float = max(0.0, -df_b_raw)
                w_bf: float = (0.65 * (ad_f / (ad_f + bd_f)) + 0.35 * loc_f) if (ad_f + bd_f) > 0.0 else loc_f
                t_buy_f: float = dv_fut * w_bf
                t_sell_f: float = dv_fut * (1.0 - w_bf)
            else:
                t_buy_f = 0.0
                t_sell_f = 0.0

            ofi_fut_dir: float = s_dir * ((df_b_w + t_buy_f) - (df_a_w + t_sell_f))
            sigma_ofi: float = math.sqrt(max(self.ofi_var, (2.0 * self.fut_lot_size) ** 2))
            z_ofi = (ofi_fut_dir - self.ofi_mean) / sigma_ofi

            diff_ofi: float = ofi_fut_dir - self.ofi_mean
            self.ofi_mean += 0.05 * diff_ofi
            self.ofi_var = 0.95 * (self.ofi_var + 0.05 * diff_ofi * diff_ofi)

            # 2. Persistence Horizon Accumulator
            if z_ofi >= self.z_min and kobp_fut_dir >= self.kobp_min:
                if self.z_ofi >= self.z_min and self.kobp_fut >= self.kobp_min:
                    self.tau_persist_ms += dt_ms
                else:
                    self.tau_persist_ms = 0.0
            elif z_ofi >= 0.50 * self.z_min and kobp_fut_dir >= 0.05:
                pass  # Retain accumulated persistence across mild pause
            else:
                self.tau_persist_ms = 0.0

            # 3. Option L2 Replenishment Confirmation C_opt
            do_b_w: float = 0.0
            do_a_raw: float = 0.0
            v_step_b_opt: float = 0.0
            for k in range(5):
                w_lvl = 1.0 / (1.0 + 0.5 * k)
                if ob_p[k] > self.ob_p_prev[k] + 1e-5:
                    dq_ob = float(ob_q[k])
                    if k == 0:
                        v_step_b_opt = float(ob_q[0])
                elif abs(ob_p[k] - self.ob_p_prev[k]) <= 1e-5:
                    dq_ob = float(ob_q[k]) - self.ob_q_prev[k]
                else:
                    dq_ob = -self.ob_q_prev[k]
                do_b_w += w_lvl * dq_ob

                if oa_p[k] < self.oa_p_prev[k] - 1e-5:
                    dq_oa = float(oa_q[k])
                elif abs(oa_p[k] - self.oa_p_prev[k]) <= 1e-5:
                    dq_oa = float(oa_q[k]) - self.oa_q_prev[k]
                else:
                    dq_oa = -self.oa_q_prev[k]
                do_a_raw += dq_oa

            dv_opt: float = max(0.0, ov_cum - self.ov_cum_prev)
            if dv_opt > 0.0:
                o_sp_prev: float = max(self.tick_size, self.oa_p_prev[0] - self.ob_p_prev[0])
                loc_o: float = min(1.0, max(0.0, (oltp - self.ob_p_prev[0]) / o_sp_prev))
                ad_o: float = max(0.0, -do_a_raw)
                bd_o: float = max(0.0, -do_b_w)
                w_bo: float = (0.65 * (ad_o / (ad_o + bd_o)) + 0.35 * loc_o) if (ad_o + bd_o) > 0.0 else loc_o
                t_buy_o: float = dv_opt * w_bo
                t_sell_o: float = dv_opt * (1.0 - w_bo)
            else:
                t_buy_o = 0.0
                t_sell_o = 0.0

            r_bid_opt: float = do_b_w + t_sell_o
            r_ask_opt: float = do_a_raw + t_buy_o
            ask_not_adv: float = 1.0 if oa_p[0] <= self.oa_p_prev[0] + 1e-5 else 0.0
            cleared_ask_opt: float = self.oa_q_prev[0] if oa_p[0] > self.oa_p_prev[0] + 1e-5 else 0.0

            denom_opt: float = ob_q[0] + oa_q[0] + self.opt_lot_size
            eta_rep: float = (
                r_bid_opt + 0.75 * v_step_b_opt + t_buy_o + cleared_ask_opt
                - max(0.0, r_ask_opt) * ask_not_adv
            ) / max(denom_opt, 1.0)
            c_opt = min(1.0, max(-1.0, (eta_rep + 0.50 * kobp_opt) / 0.60))

        if (
            self.post_gap_ticks >= 3
            and self.tau_persist_ms >= self.tau_req_ms
            and abs(delta_opt) >= 0.30
            and c_opt >= self.c_opt_min
        ):
            psi_entry: float = math.tanh(0.45 * z_ofi + 0.85 * kobp_fut_dir) * c_opt
        else:
            psi_entry = 0.0

        # Save previous snapshot state
        for k in range(5):
            self.fb_p_prev[k] = float(fb_p[k])
            self.fb_q_prev[k] = float(fb_q[k])
            self.fa_p_prev[k] = float(fa_p[k])
            self.fa_q_prev[k] = float(fa_q[k])
            self.ob_p_prev[k] = float(ob_p[k])
            self.ob_q_prev[k] = float(ob_q[k])
            self.oa_p_prev[k] = float(oa_p[k])
            self.oa_q_prev[k] = float(oa_q[k])
        self.fv_cum_prev = float(fv_cum)
        self.fltp_prev = float(fltp)
        self.ov_cum_prev = float(ov_cum)
        self.oltp_prev = float(oltp)
        self.t_prev = float(t)

        self.z_ofi = z_ofi
        self.kobp_fut = kobp_fut_dir
        self.c_opt = c_opt
        self.psi_entry = psi_entry

        can_fire: bool = (psi_entry >= self.psi_thresh)
        return can_fire, psi_entry, z_ofi, self.tau_persist_ms, c_opt
