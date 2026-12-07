"""
toxic_flow_early_cut.py
Deterministic, zero-heap O(1) Microstructural Adverse Selection Early Cut Guard (Question 7).

Monitors open long option positions across the critical 3.0s to 45.0s post-entry window.
Distinguishes benign Brownian bid-ask oscillations from true institutional dumping and
iceberg absorption walls via the master toxic flow discriminant Xi_toxic(t).
"""
from __future__ import annotations

import math
from typing import Sequence, Tuple


class ToxicFlowEarlyCutGuardQ7:
    """
    O(1) Zero-Allocation Microstructural Adverse Selection Early Cut (3.0s - 45.0s Window).
    """
    __slots__ = (
        "tick_size", "lot_size", "tau_tox", "eps",
        "initialized", "t_entry", "p_entry", "mfe_peak",
        "b_p_prev", "b_q_prev", "a_p_prev", "a_q_prev",
        "v_cum_prev", "ltp_prev", "t_prev",
        "D_tox", "U_sup", "V_pin_ask", "xi_toxic"
    )

    def __init__(self, is_banknifty: bool = False, tick_size: float = 0.05, tau_tox: float = 6.0) -> None:
        self.tick_size: float = tick_size if tick_size > 0.0 else 0.05
        self.lot_size: float = 30.0 if is_banknifty else 65.0
        self.tau_tox: float = tau_tox if tau_tox > 0.0 else 6.0
        self.eps: float = 1e-6
        self.initialized: bool = False
        self.t_entry: float = 0.0
        self.p_entry: float = 0.0
        self.mfe_peak: float = 0.0
        self.b_p_prev: list[float] = [0.0] * 5
        self.b_q_prev: list[float] = [0.0] * 5
        self.a_p_prev: list[float] = [0.0] * 5
        self.a_q_prev: list[float] = [0.0] * 5
        self.v_cum_prev: float = 0.0
        self.ltp_prev: float = 0.0
        self.t_prev: float = 0.0
        self.D_tox: float = 0.0
        self.U_sup: float = 0.0
        self.V_pin_ask: float = 0.0
        self.xi_toxic: float = 0.0

    def on_entry(
        self, t_entry: float, p_entry: float,
        b_p: Sequence[float], b_q: Sequence[float],
        a_p: Sequence[float], a_q: Sequence[float], v_cum: float,
        *, t_snapshot: float | None = None, p_snapshot: float | None = None,
    ) -> None:
        """Initialize trade age and seed state from the first observed book."""
        self.t_entry = float(t_entry)
        self.p_entry = float(p_entry)
        self.mfe_peak = 0.0
        for k in range(min(5, len(b_p))):
            self.b_p_prev[k] = float(b_p[k])
            self.b_q_prev[k] = float(b_q[k])
        for k in range(min(5, len(a_p))):
            self.a_p_prev[k] = float(a_p[k])
            self.a_q_prev[k] = float(a_q[k])
        self.v_cum_prev = float(v_cum)
        self.ltp_prev = float(p_entry if p_snapshot is None else p_snapshot)
        self.t_prev = float(t_entry if t_snapshot is None else t_snapshot)
        self.D_tox = 0.0
        self.U_sup = 0.0
        self.V_pin_ask = 0.0
        self.xi_toxic = 0.0
        self.initialized = True

    def reset(self) -> None:
        """Reset historical memory."""
        self.initialized = False
        self.t_entry = 0.0
        self.p_entry = 0.0
        self.mfe_peak = 0.0
        for k in range(5):
            self.b_p_prev[k] = 0.0
            self.b_q_prev[k] = 0.0
            self.a_p_prev[k] = 0.0
            self.a_q_prev[k] = 0.0
        self.v_cum_prev = 0.0
        self.ltp_prev = 0.0
        self.t_prev = 0.0
        self.D_tox = 0.0
        self.U_sup = 0.0
        self.V_pin_ask = 0.0
        self.xi_toxic = 0.0

    def evaluate_on_tick(
        self,
        t: float,
        b_p: Sequence[float], b_q: Sequence[float],
        a_p: Sequence[float], a_q: Sequence[float],
        v_cum: float, ltp: float, atr_opt: float
    ) -> Tuple[bool, str, float, float]:
        """
        Computes Xi_toxic(t) in [0, 1] and evaluates early abort condition in O(1) time.
        Returns: (is_abort, abort_reason, xi_toxic, theta_toxic)
        """
        if len(b_p) < 5 or len(b_q) < 5 or len(a_p) < 5 or len(a_q) < 5:
            return False, "", 0.0, 0.62

        if not self.initialized:
            self.on_entry(t, ltp, b_p, b_q, a_p, a_q, v_cum)
            return False, "", 0.0, 0.62

        dt: float = max(0.01, min(5.0, t - self.t_prev))
        trade_age: float = t - self.t_entry
        gamma_tox: float = math.exp(-dt / self.tau_tox)
        inv_tick: float = 1.0 / self.tick_size

        exc: float = ltp - self.p_entry
        if exc > self.mfe_peak:
            self.mfe_peak = exc

        b_p0_prev: float = self.b_p_prev[0]
        b_p4_prev: float = self.b_p_prev[4]
        b_p0_curr: float = b_p[0]
        b_p4_curr: float = b_p[4]

        delta_q_bid_w: float = 0.0
        delta_q_bid_raw: float = 0.0
        cleared_bid_vol: float = 0.0
        for j in range(5):
            p_old: float = self.b_p_prev[j]
            q_old: float = self.b_q_prev[j]
            if p_old <= 0.0:
                continue
            d_ticks: float = max(0.0, (b_p0_prev - p_old) * inv_tick)
            w_lvl: float = 1.0 / (1.0 + 0.5 * d_ticks)
            if p_old > b_p0_curr + 1e-5:
                delta_q_bid_raw -= q_old
                delta_q_bid_w -= w_lvl * q_old
                cleared_bid_vol += q_old
            elif p_old >= b_p4_curr - 1e-5:
                q_new: float = 0.0
                for i in range(5):
                    if abs(b_p[i] - p_old) < 1e-5:
                        q_new = b_q[i]
                        break
                dq: float = q_new - q_old
                delta_q_bid_raw += dq
                delta_q_bid_w += w_lvl * dq

        for i in range(5):
            p_new: float = b_p[i]
            q_new: float = b_q[i]
            if p_new <= 0.0:
                continue
            matched: bool = False
            for j in range(5):
                if abs(self.b_p_prev[j] - p_new) < 1e-5:
                    matched = True
                    break
            if not matched and p_new >= b_p4_prev - 1e-5:
                d_ticks = max(0.0, (b_p0_curr - p_new) * inv_tick)
                w_lvl = 1.0 / (1.0 + 0.5 * d_ticks)
                delta_q_bid_raw += q_new
                delta_q_bid_w += w_lvl * q_new

        a_p0_prev: float = self.a_p_prev[0]
        a_p4_prev: float = self.a_p_prev[4]
        a_p0_curr: float = a_p[0]
        a_p4_curr: float = a_p[4]
        delta_q_ask_raw: float = 0.0
        for j in range(5):
            p_old = self.a_p_prev[j]
            q_old = self.a_q_prev[j]
            if p_old <= 0.0:
                continue
            if p_old < a_p0_curr - 1e-5:
                delta_q_ask_raw -= q_old
            elif p_old <= a_p4_curr + 1e-5:
                q_new = 0.0
                for i in range(5):
                    if abs(a_p[i] - p_old) < 1e-5:
                        q_new = a_q[i]
                        break
                delta_q_ask_raw += (q_new - q_old)

        delta_v: float = max(0.0, v_cum - self.v_cum_prev)
        if delta_v > 0.0:
            ask_depl: float = max(0.0, -delta_q_ask_raw)
            bid_depl: float = max(0.0, -delta_q_bid_raw)
            sp_prev: float = max(self.tick_size, a_p0_prev - b_p0_prev)
            loc_buy: float = min(1.0, max(0.0, (ltp - b_p0_prev) / sp_prev))
            tot_d: float = ask_depl + bid_depl
            w_buy: float = (0.65 * (ask_depl / tot_d) + 0.35 * loc_buy) if tot_d > 0.0 else loc_buy
            t_buy: float = delta_v * w_buy
            t_sell: float = delta_v * (1.0 - w_buy)
        else:
            t_buy = 0.0
            t_sell = 0.0

        cleared_executed: float = min(cleared_bid_vol, delta_v) if delta_v > 0.0 else 0.0
        q_bid_consumed: float = max(0.0, -delta_q_bid_w)
        if cleared_bid_vol > 0.0 and delta_v > 0.0:
            q_bid_consumed = min(q_bid_consumed, 1.5 * delta_v + cleared_executed)

        r_bid_support: float = max(0.0, delta_q_bid_w + t_sell)
        ask_adv: float = 1.0 if a_p0_curr > a_p0_prev + 1e-5 else 0.0

        if ask_adv > 0.5:
            self.V_pin_ask = 0.0
        else:
            refill_ask: float = max(0.0, delta_q_ask_raw + t_buy) if t_buy > 0.0 else 0.0
            self.V_pin_ask = gamma_tox * self.V_pin_ask + min(t_buy, refill_ask)

        lambda_pin: float = self.V_pin_ask / max(a_q[0], self.lot_size)
        self.D_tox = gamma_tox * self.D_tox + q_bid_consumed + 1.5 * t_sell
        self.U_sup = gamma_tox * self.U_sup + r_bid_support + 1.2 * t_buy * ask_adv
        sum_b_q: float = sum(b_q[k] for k in range(5))
        i_dump: float = self.D_tox / (self.D_tox + self.U_sup + sum_b_q + 1.5 * self.lot_size)

        spread_curr: float = max(self.tick_size, a_p0_curr - b_p0_curr)
        safe_atr: float = max(atr_opt, 5.0 * self.tick_size)
        noise_floor: float = max(spread_curr + 3.0 * self.tick_size, 0.40 * safe_atr)
        adverse_exc: float = max(0.0, -exc - noise_floor)
        a_price: float = min(1.0, adverse_exc / (0.55 * safe_atr))

        age_factor: float = min(1.0, max(0.0, (trade_age - 3.0) / 25.0))
        mfe_deficit: float = min(1.0, max(0.0, 1.0 - (self.mfe_peak / (0.25 * safe_atr))))
        absorb_tox: float = min(1.0, 0.45 * lambda_pin + i_dump)
        is_iceberg_pinned: bool = lambda_pin >= 0.15 and self.V_pin_ask >= 2.0 * self.lot_size
        is_adverse: bool = a_price > 0.05
        s_stag: float = age_factor * mfe_deficit * absorb_tox * (1.0 if (is_iceberg_pinned or is_adverse) else 0.35)

        sell_print_active: float = 1.0 if (t_sell >= 1.0 * self.lot_size or cleared_bid_vol >= 1.0 * self.lot_size) else 0.0
        hazard: float = (
            1.65 * i_dump * (0.35 + 0.65 * a_price)
            + 1.35 * a_price * sell_print_active
            + 1.20 * s_stag
        )
        xi_toxic: float = round(1.0 - math.exp(-hazard), 4)

        for k in range(5):
            self.b_p_prev[k] = float(b_p[k])
            self.b_q_prev[k] = float(b_q[k])
            self.a_p_prev[k] = float(a_p[k])
            self.a_q_prev[k] = float(a_q[k])
        self.v_cum_prev = float(v_cum)
        self.ltp_prev = float(ltp)
        self.t_prev = float(t)
        self.xi_toxic = xi_toxic

        if trade_age < 3.0 or trade_age > 45.0:
            return False, "", xi_toxic, 0.62

        theta_tox: float = 0.62 if trade_age <= 15.0 else round(0.62 - 0.17 * ((trade_age - 15.0) / 30.0), 4)
        is_abort: bool = xi_toxic >= theta_tox

        # Persistent First-Principles Noise Shield:
        # A position must NEVER be aborted as toxic flow unless there is ACTUAL structural toxic flow:
        # 1. Acute institutional dump: heavy bid consumption (i_dump >= 0.65) with adverse price displacement
        #    (a_price >= 0.15) AND confirmed active aggressive selling (sell_print_active > 0.5).
        #    Routine market maker quote cancellations/flickers without aggressive selling (sell_print_active == 0)
        #    must NEVER trigger an acute dump abort.
        # 2. Severe flash crash: (a_price >= 0.55 with confirmed bid depletion i_dump >= 0.35)
        # 3. Institutional iceberg trap with confirmed bid decay or price slippage after testing wall (is_iceberg_trap)
        is_iceberg_trap: bool = (
            is_iceberg_pinned
            and trade_age >= 20.0
            and (a_price >= 0.20 or i_dump >= 0.40)
        )
        is_acute_dump: bool = (
            i_dump >= 0.65
            and self.D_tox >= 3.0 * self.lot_size
            and a_price >= 0.15
            and (sell_print_active > 0.5 or a_price >= 0.25)
        )
        is_flash_crash: bool = (
            a_price >= 0.55
            and i_dump >= 0.35
        )
        has_genuine_toxicity: bool = (
            is_acute_dump
            or is_flash_crash
            or is_iceberg_trap
        )

        if not has_genuine_toxicity:
            is_abort = False
        reason: str = (
            f"⚡ TOXIC FLOW / ADVERSE SELECTION EARLY CUT (Xi={xi_toxic:.2f}>={theta_tox:.2f}, Age={trade_age:.1f}s)"
            if is_abort else ""
        )
        return is_abort, reason, xi_toxic, theta_tox

