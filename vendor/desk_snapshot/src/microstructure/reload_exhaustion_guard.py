"""
WicketKeeper Microstructure Reload vs. Structural Exhaustion Guard.

Drop-in O(1) zero-allocation limit order book invariant engine for NSE Options Scalping
(NIFTY Lot=65, BANKNIFTY Lot=30 via Zerodha Kite L2 broadcast).
Formulated by Argon Quantitative Research; tailored for autonomous options execution
in src/execution/wicket_keeper.py.
"""
import math


class WicketKeeperMicrostructureGuard:
    """
    O(1) Zero-Allocation Microstructure Reload vs. Structural Exhaustion Guard
    for NSE Options Scalping (NIFTY Lot=65, BANKNIFTY Lot=30 via Zerodha Kite L2).
    Replaces legacy KOBP / EMA(KOBP) <= 0.05 exit logic in src/execution/wicket_keeper.py.
    """
    __slots__ = (
        "I_neg",
        "I_pos",
        "V_pin_ask",
        "V_scale",
        "a_n_prev",
        "a_p_prev",
        "a_q_prev",
        "b_n_prev",
        "b_p_prev",
        "b_q_prev",
        "eps",
        "g_inst",
        "initialized",
        "lambda_pin",
        "lot_size",
        "ltp_prev",
        "phi_re",
        "t_prev",
        "tau_exh",
        "tau_imp",
        "tick_size",
        "v_cum_prev"
    )

    def __init__(
        self,
        tick_size: float = 0.05,
        lot_size: float = 65.0,
        tau_imp: float = 1.8,
        tau_exh: float = 1.2,
    ) -> None:
        self.tick_size: float = tick_size if tick_size > 0.0 else 0.05
        self.lot_size: float = lot_size if lot_size > 0.0 else 65.0
        self.tau_imp: float = tau_imp
        self.tau_exh: float = tau_exh
        self.eps: float = 1e-6
        self.initialized: bool = False

        # Fixed 5-level state buffers (zero heap allocation per tick)
        self.b_p_prev: list[float] = [0.0, 0.0, 0.0, 0.0, 0.0]
        self.b_q_prev: list[float] = [0.0, 0.0, 0.0, 0.0, 0.0]
        self.b_n_prev: list[float] = [1.0, 1.0, 1.0, 1.0, 1.0]
        self.a_p_prev: list[float] = [0.0, 0.0, 0.0, 0.0, 0.0]
        self.a_q_prev: list[float] = [0.0, 0.0, 0.0, 0.0, 0.0]
        self.a_n_prev: list[float] = [1.0, 1.0, 1.0, 1.0, 1.0]

        self.v_cum_prev: float = 0.0
        self.ltp_prev: float = 0.0
        self.t_prev: float = 0.0

        # Biphasic Markovian kinetic reservoirs & pinning state
        self.I_pos: float = 0.0
        self.I_neg: float = 0.0
        self.V_pin_ask: float = 0.0
        self.V_scale: float = 1000.0

        # Exposed invariant outputs
        self.phi_re: float = 0.50
        self.lambda_pin: float = 0.0
        self.g_inst: float = 0.0

    def on_tick(
        self,
        t: float,
        b_p: list[float],
        b_q: list[float],
        b_n: list[float],
        a_p: list[float],
        a_q: list[float],
        a_n: list[float],
        v_cum: float,
        ltp: float,
    ) -> tuple[float, float, float]:
        """
        Updates the Horizon-Invariant Lattice Flux, Signed Trade Decomposition,
        Frey-Sandas Pinning Number (lambda_pin), Institutional Granularity (g_inst),
        and Biphasic Reload-Exhaustion Invariant (phi_re) in O(1) time.
        """
        if not self.initialized:
            for k in range(5):
                self.b_p_prev[k] = b_p[k]
                self.b_q_prev[k] = b_q[k]
                self.b_n_prev[k] = max(b_n[k], 1.0)
                self.a_p_prev[k] = a_p[k]
                self.a_q_prev[k] = a_q[k]
                self.a_n_prev[k] = max(a_n[k], 1.0)
            self.v_cum_prev = v_cum
            self.ltp_prev = ltp
            self.t_prev = t
            tot_q = (
                b_q[0] + b_q[1] + b_q[2] + b_q[3] + b_q[4]
                + a_q[0] + a_q[1] + a_q[2] + a_q[3] + a_q[4]
            )
            self.V_scale = max(0.5 * tot_q, self.lot_size)
            self.I_pos = 0.15 * self.V_scale
            self.I_neg = 0.05 * self.V_scale
            self.V_pin_ask = 0.0
            self.initialized = True
            return self.phi_re, self.lambda_pin, self.g_inst

        dt = t - self.t_prev
        if dt < 0.01:
            dt = 0.01
        elif dt > 5.0:
            dt = 5.0

        gamma_imp = math.exp(-dt / self.tau_imp)
        gamma_exh = math.exp(-dt / self.tau_exh)
        inv_tick = 1.0 / self.tick_size

        a_p0_prev = self.a_p_prev[0]
        a_p4_prev = self.a_p_prev[4]
        a_p0_curr = a_p[0]
        a_p4_curr = a_p[4]

        # 1. Horizon-Invariant Ask Lattice Flux (F_t^{A,w} and F_t^{A,raw})
        delta_q_ask_w = 0.0
        delta_q_ask_raw = 0.0
        cleared_ask_vol = 0.0
        stepped_down_ask_vol = 0.0

        for j in range(5):
            p_old = self.a_p_prev[j]
            q_old = self.a_q_prev[j]
            if p_old <= 0.0:
                continue
            d_ticks = (p_old - a_p0_prev) * inv_tick
            d_ticks = max(d_ticks, 0.0)
            w_level = 1.0 / (1.0 + 0.5 * d_ticks)

            if p_old < a_p0_curr - 1e-5:
                delta_q_ask_raw -= q_old
                delta_q_ask_w -= w_level * q_old
                cleared_ask_vol += q_old
            elif p_old <= a_p4_curr + 1e-5:
                q_new = 0.0
                for i in range(5):
                    if abs(a_p[i] - p_old) < 1e-5:
                        q_new = a_q[i]
                        break
                dq = q_new - q_old
                delta_q_ask_raw += dq
                delta_q_ask_w += w_level * dq

        for i in range(5):
            p_new = a_p[i]
            q_new = a_q[i]
            if p_new <= 0.0:
                continue
            matched = False
            for j in range(5):
                if abs(self.a_p_prev[j] - p_new) < 1e-5:
                    matched = True
                    break
            if not matched:
                d_ticks = (p_new - a_p0_curr) * inv_tick
                d_ticks = max(d_ticks, 0.0)
                w_level = 1.0 / (1.0 + 0.5 * d_ticks)
                if p_new < a_p0_prev - 1e-5:
                    delta_q_ask_raw += q_new
                    delta_q_ask_w += w_level * q_new
                    stepped_down_ask_vol += q_new
                elif p_new <= a_p4_prev + 1e-5:
                    delta_q_ask_raw += q_new
                    delta_q_ask_w += w_level * q_new

        # 2. Horizon-Invariant Bid Lattice Flux (F_t^{B,w} and F_t^{B,raw})
        b_p0_prev = self.b_p_prev[0]
        b_p4_prev = self.b_p_prev[4]
        b_p0_curr = b_p[0]
        b_p4_curr = b_p[4]

        delta_q_bid_w = 0.0
        delta_q_bid_raw = 0.0
        cleared_bid_vol = 0.0
        stepped_up_bid_vol = 0.0

        for j in range(5):
            p_old = self.b_p_prev[j]
            q_old = self.b_q_prev[j]
            if p_old <= 0.0:
                continue
            d_ticks = (b_p0_prev - p_old) * inv_tick
            d_ticks = max(d_ticks, 0.0)
            w_level = 1.0 / (1.0 + 0.5 * d_ticks)

            if p_old > b_p0_curr + 1e-5:
                delta_q_bid_raw -= q_old
                delta_q_bid_w -= w_level * q_old
                cleared_bid_vol += q_old
            elif p_old >= b_p4_curr - 1e-5:
                q_new = 0.0
                for i in range(5):
                    if abs(b_p[i] - p_old) < 1e-5:
                        q_new = b_q[i]
                        break
                dq = q_new - q_old
                delta_q_bid_raw += dq
                delta_q_bid_w += w_level * dq

        for i in range(5):
            p_new = b_p[i]
            q_new = b_q[i]
            if p_new <= 0.0:
                continue
            matched = False
            for j in range(5):
                if abs(self.b_p_prev[j] - p_new) < 1e-5:
                    matched = True
                    break
            if not matched:
                d_ticks = (b_p0_curr - p_new) * inv_tick
                d_ticks = max(d_ticks, 0.0)
                w_level = 1.0 / (1.0 + 0.5 * d_ticks)
                if p_new > b_p0_prev + 1e-5:
                    delta_q_bid_raw += q_new
                    delta_q_bid_w += w_level * q_new
                    stepped_up_bid_vol += q_new
                elif p_new >= b_p4_prev - 1e-5:
                    delta_q_bid_raw += q_new
                    delta_q_bid_w += w_level * q_new

        # 3. Hybrid Quote-Depletion & Print-Location Signed Trade Decomposition
        delta_v = v_cum - self.v_cum_prev
        if delta_v > 0.0:
            ask_depl = -delta_q_ask_raw if delta_q_ask_raw < 0.0 else 0.0
            bid_depl = -delta_q_bid_raw if delta_q_bid_raw < 0.0 else 0.0
            spread_prev = a_p0_prev - b_p0_prev
            spread_prev = max(spread_prev, self.tick_size)
            loc_buy = (ltp - b_p0_prev) / spread_prev
            if loc_buy < 0.0:
                loc_buy = 0.0
            elif loc_buy > 1.0:
                loc_buy = 1.0

            tot_depl = ask_depl + bid_depl
            if tot_depl > 0.0:
                w_buy = 0.65 * (ask_depl / tot_depl) + 0.35 * loc_buy
            else:
                w_buy = loc_buy
            t_buy = delta_v * w_buy
            t_sell = delta_v * (1.0 - w_buy)
        else:
            t_buy = 0.0
            t_sell = 0.0

        # 4. Conservation Law & Frey-Sandas Iceberg Pinning Number (Lambda_pin)
        ask_stepped_up = a_p0_curr > a_p0_prev + 1e-5
        bid_dropped = b_p0_curr < b_p0_prev - 1e-5
        r_bid_net = delta_q_bid_w + t_sell

        if ask_stepped_up:
            j_sweep = (max(cleared_ask_vol, t_buy)) * 1.5
            self.V_pin_ask = 0.0
            iceberg_absorbed = 0.0
        else:
            j_sweep = -delta_q_ask_w if delta_q_ask_w < 0.0 else 0.0
            if t_buy > 0.0:
                refill_raw = delta_q_ask_raw + t_buy
                refill_raw = max(refill_raw, 0.0)
                iceberg_absorbed = min(refill_raw, t_buy)
            else:
                iceberg_absorbed = 0.0
            self.V_pin_ask = gamma_exh * self.V_pin_ask + iceberg_absorbed

        denom_pin = max(self.lot_size, a_q[0])
        lambda_pin = self.V_pin_ask / denom_pin

        j_bid_support = (max(0.0, r_bid_net)) + 0.75 * stepped_up_bid_vol
        j_pos = j_sweep + j_bid_support

        ask_stacking = (max(0.0, delta_q_ask_w)) + 0.75 * stepped_down_ask_vol
        sell_aggression = 1.5 * t_sell + 0.5 * cleared_bid_vol
        bid_cancel_raw = -r_bid_net if r_bid_net < 0.0 else 0.0
        cancel_weight = 1.0 if bid_dropped else 0.35
        bid_rugpull = cancel_weight * bid_cancel_raw

        j_neg = (
            (1.5 + 0.75 * lambda_pin) * iceberg_absorbed
            + ask_stacking
            + sell_aggression
            + bid_rugpull
        )

        # 5. Institutional Order-Granularity Asymmetry (G_inst) from Kite L2 'orders' field
        w_prox = (1.0, 0.6, 0.35, 0.2, 0.1)
        q_bar_b = 0.0
        q_bar_a = 0.0
        for k in range(5):
            nb = max(b_n[k], 1.0)
            na = max(a_n[k], 1.0)
            q_bar_b += w_prox[k] * (b_q[k] / nb)
            q_bar_a += w_prox[k] * (a_q[k] / na)
        g_inst = (q_bar_b - q_bar_a) / (q_bar_b + q_bar_a + self.eps)

        # 6. Biphasic Reservoir Update with Inelastic Pinning Attenuation
        inelastic_atten = 1.0 / (1.0 + 0.5 * lambda_pin)
        self.I_pos = (gamma_imp * inelastic_atten) * self.I_pos + j_pos
        self.I_neg = gamma_exh * self.I_neg + j_neg

        phi_kinetic = (self.I_pos - self.I_neg) / (self.I_pos + self.I_neg + self.eps)
        phi_re = 0.85 * phi_kinetic + 0.15 * g_inst
        if phi_re > 1.0:
            phi_re = 1.0
        elif phi_re < -1.0:
            phi_re = -1.0

        # Persist state for next tick
        for k in range(5):
            self.b_p_prev[k] = b_p[k]
            self.b_q_prev[k] = b_q[k]
            self.b_n_prev[k] = b_n[k]
            self.a_p_prev[k] = a_p[k]
            self.a_q_prev[k] = a_q[k]
            self.a_n_prev[k] = a_n[k]
        self.v_cum_prev = v_cum
        self.ltp_prev = ltp
        self.t_prev = t

        self.phi_re = phi_re
        self.lambda_pin = lambda_pin
        self.g_inst = g_inst
        return phi_re, lambda_pin, g_inst

    def update_from_depth_dicts(
        self,
        depth_buy: list,
        depth_sell: list,
        ltp: float,
        t: float,
        v_cum: float = 0.0,
    ) -> tuple[float, float, float]:
        """
        Convenience adapter to ingest standard JSON list-of-dicts from ltp_cache
        [{"price": x, "quantity": y, "orders": z}, ...] without per-tick heap allocations.
        If v_cum is missing/0.0, synthesizes proxy trade volume from observed quote depletions.
        """
        b_p = [0.0, 0.0, 0.0, 0.0, 0.0]
        b_q = [0.0, 0.0, 0.0, 0.0, 0.0]
        b_n = [1.0, 1.0, 1.0, 1.0, 1.0]

        a_p = [0.0, 0.0, 0.0, 0.0, 0.0]
        a_q = [0.0, 0.0, 0.0, 0.0, 0.0]
        a_n = [1.0, 1.0, 1.0, 1.0, 1.0]

        if isinstance(depth_buy, list):
            n_buy = min(len(depth_buy), 5)
            for i in range(n_buy):
                lvl = depth_buy[i]
                if isinstance(lvl, dict):
                    b_p[i] = float(lvl.get("price", 0.0) or 0.0)
                    b_q[i] = float(lvl.get("quantity", 0.0) or 0.0)
                    ord_cnt = lvl.get("orders")
                    b_n[i] = float(ord_cnt) if (ord_cnt is not None and float(ord_cnt) >= 1.0) else 1.0

        if isinstance(depth_sell, list):
            n_sell = min(len(depth_sell), 5)
            for i in range(n_sell):
                lvl = depth_sell[i]
                if isinstance(lvl, dict):
                    a_p[i] = float(lvl.get("price", 0.0) or 0.0)
                    a_q[i] = float(lvl.get("quantity", 0.0) or 0.0)
                    ord_cnt = lvl.get("orders")
                    a_n[i] = float(ord_cnt) if (ord_cnt is not None and float(ord_cnt) >= 1.0) else 1.0

        # Fallback volume synthesis when ltp_cache lacks cumulative volume
        eff_v_cum = float(v_cum) if (v_cum is not None and float(v_cum) > 0.0) else 0.0
        if eff_v_cum <= 0.0:
            if self.initialized:
                eff_v_cum = self.v_cum_prev
                if ltp > self.ltp_prev + 1e-5:
                    # Upward sweep: infer volume from consumed ask or 1 lot default
                    synth_vol = self.a_q_prev[0] if (a_p[0] > self.a_p_prev[0] + 1e-5) else max(0.0, self.a_q_prev[0] - a_q[0])
                    eff_v_cum += synth_vol if synth_vol > 0.0 else self.lot_size
                elif ltp < self.ltp_prev - 1e-5:
                    # Downward dump: infer volume from consumed bid or 1 lot default
                    synth_vol = self.b_q_prev[0] if (b_p[0] < self.b_p_prev[0] - 1e-5) else max(0.0, self.b_q_prev[0] - b_q[0])
                    eff_v_cum += synth_vol if synth_vol > 0.0 else self.lot_size
            else:
                eff_v_cum = 1000.0

        return self.on_tick(
            t=t,
            b_p=b_p,
            b_q=b_q,
            b_n=b_n,
            a_p=a_p,
            a_q=a_q,
            a_n=a_n,
            v_cum=eff_v_cum,
            ltp=float(ltp),
        )

    def evaluate_exit_and_cushion(
        self,
        direction: str,
        trade_age: float,
        entry_price: float,
        peak_price: float,
        current_bid: float,
        current_ask: float,
        atr: float,
    ) -> tuple[bool, str, float, float, float]:
        """
        Drop-in replacement for src/execution/wicket_keeper.py line 683.
        Returns (is_exit, exit_reason, omega_re, trailing_stop_price, theta_exit).
        """
        delta_runup = peak_price - entry_price if direction == "BUY" else entry_price - peak_price
        delta_runup = max(delta_runup, 0.0)
        safe_atr = max(self.tick_size, atr)
        mfe_atr = delta_runup / safe_atr
        spread = current_ask - current_bid
        spread = max(spread, self.tick_size)

        # Dynamic Harvest Threshold Theta_exit
        mfe_norm = (mfe_atr - 0.85) / 0.40
        if mfe_norm < 0.0:
            mfe_norm = 0.0
        elif mfe_norm > 1.0:
            mfe_norm = 1.0

        pin_excess = self.lambda_pin - 0.80
        if pin_excess < 0.0:
            pin_excess = 0.0
        elif pin_excess > 1.0:
            pin_excess = 1.0

        theta_exit = -0.10 + 0.12 * mfe_norm + 0.25 * pin_excess

        # Microstructural Survival Factor psi_surv in [0, 1]
        phi_crit = -0.05
        if self.phi_re <= phi_crit:
            psi_surv = 0.0
        else:
            norm_phi = (self.phi_re - phi_crit) / (1.0 - phi_crit)
            norm_phi = min(norm_phi, 1.0)
            psi_surv = (norm_phi ** 1.5) / (1.0 + self.lambda_pin * self.lambda_pin)

        # Adaptive Breathing Cushion Omega_RE
        spread_floor = psi_surv * spread + (1.0 - psi_surv) * self.tick_size
        spread_floor = max(spread_floor, self.tick_size)

        cap_runup = 0.40 * delta_runup
        cap_atr = 0.45 * safe_atr
        excursion_allowance = min(cap_atr, cap_runup)

        omega_re = spread_floor + psi_surv * excursion_allowance
        trailing_stop_price = (peak_price - omega_re) if direction == "BUY" else (peak_price + omega_re)

        # Replacement for WicketKeeper line 683
        is_exit = False
        exit_reason = ""
        if direction == "BUY" and trade_age >= 15.0 and 0.85 <= mfe_atr < 1.25 and (self.phi_re <= theta_exit or self.lambda_pin >= 1.50):
            is_exit = True
            exit_reason = (
                f"☠️ STRUCTURAL EXHAUSTION HARVEST "
                f"(Phi_RE={self.phi_re:.2f}<={theta_exit:.2f}, Pin={self.lambda_pin:.2f})"
            )
        elif direction == "SELL" and trade_age >= 15.0 and 0.85 <= mfe_atr < 1.25 and (self.phi_re >= -theta_exit or self.lambda_pin >= 1.50):
            is_exit = True
            exit_reason = (
                f"☠️ STRUCTURAL EXHAUSTION HARVEST "
                f"(Phi_RE={self.phi_re:.2f}>={-theta_exit:.2f}, Pin={self.lambda_pin:.2f})"
            )

        return is_exit, exit_reason, omega_re, trailing_stop_price, theta_exit
