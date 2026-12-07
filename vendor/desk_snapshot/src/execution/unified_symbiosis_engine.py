"""
desk/src/execution/unified_symbiosis_engine.py

Production Autonomous Prop Symbiosis Coordinator coupling The Autonomous Trader
(Cognitive Portfolio & Risk Orchestrator) and The Desk (Microstructure Sniper).
Enforces 7-State FSM, Impulse-ID Hysteresis Anti-Churn Lock, and Capital-Safe Lot Scaling.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from enum import IntEnum
from typing import Optional

try:
    from src.math.stochastic_hjb_stop_engine import StochasticHJBStopEngine
    from src.microstructure.microstructure_toxicity_engine import (
        MicrostructureToxicityEngine,
        ToxicityTelemetry,
    )
except ImportError:
    from desk.src.math.stochastic_hjb_stop_engine import StochasticHJBStopEngine
    from desk.src.microstructure.microstructure_toxicity_engine import (
        MicrostructureToxicityEngine,
        ToxicityTelemetry,
    )


class SymbiosisState(IntEnum):
    IDLE_SCAN = 0
    THESIS_ARMED = 1
    ACTIVE_INITIAL_RISK = 2
    CONVICTION_SCALED = 3
    NET_BREAKEVEN_LOCKED = 4
    STRUCTURAL_RUNNER = 5
    IMPULSE_COOLDOWN_LOCK = 6


@dataclass
class TraderToDeskTensor:
    timestamp_ns: int
    impulse_id: int
    regime_id: int                   # 0=CHOP, 1=MARKUP, 2=MARKDOWN
    selected_contract_id: str
    direction_sign: int              # +1 (Call), -1 (Put)
    lot_size: int                    # 65 (NIFTY) or 30 (BANKNIFTY)
    bayesian_conviction: float       # C_Bay(t) in [0, 1]
    target_lots: int                 # 0, 2, 3, or 4 lots
    hjb_drift_mu: float              # pts/sec
    hjb_vol_sigma: float             # pts/sec^{1/2}
    impulse_hazard_lambda: float     # sec^{-1}
    hard_stop_pts: float             # S_0 (pts)
    runner_threshold_pts: float      # +6.50 pts on NIFTY
    daily_bullets_remaining: int
    halt_trading: bool


@dataclass
class DeskToTraderTensor:
    timestamp_ns: int
    state: SymbiosisState
    active_impulse_id: int
    filled_lots: int
    avg_entry_price: float
    current_mid_price: float
    current_bid_price: float
    running_mfe_pts: float
    active_stop_price: float
    mfe_crit_pts: float
    delta_star_pts: float
    s_toxic: float
    ofi_accel_z: float
    realized_net_pnl_rs: float
    unrealized_net_pnl_rs: float


class UnifiedDeskTraderSymbiosis:
    """
    Production Autonomous Prop Symbiosis Coordinator coupling The Autonomous Trader
    (Cognitive Portfolio & Risk Orchestrator) and The Desk (Microstructure Sniper).
    """
    def __init__(
        self,
        hjb_engine: StochasticHJBStopEngine,
        toxicity_engine: MicrostructureToxicityEngine,
        base_capital_rs: float = 50000.0,
        max_daily_bullets: int = 12,
        max_daily_loss_rs: float = -1500.0,
        cooldown_min_sec: float = 180.0,
    ):
        self.hjb_engine = hjb_engine
        self.toxicity_engine = toxicity_engine
        self.base_capital_rs = base_capital_rs
        self.max_daily_bullets = max_daily_bullets
        self.max_daily_loss_rs = max_daily_loss_rs
        self.cooldown_min_sec = cooldown_min_sec

        # Internal Portfolio & State Machine Registers
        self.state = SymbiosisState.IDLE_SCAN
        self.current_impulse_id = 1
        self.last_traded_impulse_id = 0
        self.impulse_neutral_since_ns: Optional[int] = None
        self.exit_timestamp_ns: int = 0

        self.bullets_used = 0
        self.cumulative_realized_net_rs = 0.0
        self.filled_lots = 0
        self.avg_entry_price = 0.0
        self.running_mfe_pts = 0.0
        self.active_stop_price = 0.0

    def update_impulse_wave_tracker(self, timestamp_ns: int, fut_ofi_z: float) -> int:
        """
        Increments the monotonic impulse_id ONLY after the underlying futures OFI
        z-score resets inside [-0.80, +0.80] for at least 15 seconds.
        """
        if abs(fut_ofi_z) <= 0.80:
            if self.impulse_neutral_since_ns is None:
                self.impulse_neutral_since_ns = timestamp_ns
            elif (timestamp_ns - self.impulse_neutral_since_ns) >= int(15.0 * 1e9):
                if self.last_traded_impulse_id == self.current_impulse_id:
                    self.current_impulse_id += 1
        else:
            self.impulse_neutral_since_ns = None
        return self.current_impulse_id

    def compute_affordable_target_lots(
        self,
        option_price: float,
        lot_size: int,
        bayesian_conviction: float,
        s_toxic: float,
        ofi_accel_positive: bool,
    ) -> int:
        available_capital = self.base_capital_rs + max(0.0, self.cumulative_realized_net_rs)
        max_affordable_lots = int(available_capital // (option_price * lot_size))
        if max_affordable_lots < 2:
            return 0

        # Scale from 2 lots up to 3 or 4 lots only on high Bayesian conviction + OFI acceleration
        if (
            self.state in (SymbiosisState.ACTIVE_INITIAL_RISK, SymbiosisState.CONVICTION_SCALED, SymbiosisState.NET_BREAKEVEN_LOCKED)
            and bayesian_conviction >= 0.82
            and s_toxic < 0.20
            and ofi_accel_positive
        ):
            desired_lots = 4 if bayesian_conviction >= 0.90 else 3
            return min(desired_lots, max_affordable_lots, 4)

        return 2

    def step_symbiosis_tick(
        self,
        timestamp_ns: int,
        trader_cmd: TraderToDeskTensor,
        mid_price: float,
        bid_price: float,
        spread_pts: float,
        ou_std_pts: float,
        ou_kappa_sec: float,
        bid_depletion_ratio: float,
        tox_telemetry: ToxicityTelemetry,
        fut_ofi_z: float,
    ) -> DeskToTraderTensor:
        self.update_impulse_wave_tracker(timestamp_ns, fut_ofi_z)

        # Daily Drawdown Circuit Breaker
        if self.cumulative_realized_net_rs <= self.max_daily_loss_rs or trader_cmd.halt_trading:
            if self.filled_lots > 0:
                self._execute_liquidation(timestamp_ns, bid_price, trader_cmd.lot_size)
            self.state = SymbiosisState.IMPULSE_COOLDOWN_LOCK

        # --- STATE 6: IMPULSE_COOLDOWN_LOCK ---
        if self.state == SymbiosisState.IMPULSE_COOLDOWN_LOCK:
            elapsed_sec = (timestamp_ns - self.exit_timestamp_ns) * 1e-9
            if (
                elapsed_sec >= self.cooldown_min_sec
                and self.current_impulse_id > self.last_traded_impulse_id
                and self.bullets_used < self.max_daily_bullets
                and self.cumulative_realized_net_rs > self.max_daily_loss_rs
            ):
                self.state = SymbiosisState.IDLE_SCAN

        # --- STATE 0: IDLE_SCAN ---
        elif self.state == SymbiosisState.IDLE_SCAN:
            if (
                trader_cmd.bayesian_conviction >= 0.70
                and trader_cmd.target_lots >= 2
                and self.current_impulse_id > self.last_traded_impulse_id
                and self.bullets_used < self.max_daily_bullets
                and not tox_telemetry.trigger_immediate_cut
                and tox_telemetry.s_toxic < 0.30
            ):
                self.state = SymbiosisState.THESIS_ARMED

        # --- STATE 1: THESIS_ARMED (Desk Passive Sniper Entry) ---
        elif self.state == SymbiosisState.THESIS_ARMED:
            if tox_telemetry.s_toxic >= 0.35 or trader_cmd.bayesian_conviction < 0.65:
                self.state = SymbiosisState.IDLE_SCAN
            else:
                # Execute initial 2-lot entry at passive bid / microprice trigger
                self.filled_lots = 2
                self.avg_entry_price = mid_price
                self.running_mfe_pts = 0.0
                self.active_stop_price = self.avg_entry_price - trader_cmd.hard_stop_pts
                self.bullets_used += 1
                self.last_traded_impulse_id = self.current_impulse_id
                self.state = SymbiosisState.ACTIVE_INITIAL_RISK

        # --- ACTIVE POSITION MANAGEMENT (STATES 2, 3, 4, 5) ---
        mfe_crit_val = 0.0
        delta_star_val = 0.0
        unrealized_net_rs = 0.0

        if self.filled_lots > 0:
            qty = self.filled_lots * trader_cmd.lot_size
            current_excursion = mid_price - self.avg_entry_price
            self.running_mfe_pts = max(self.running_mfe_pts, current_excursion)

            # Relax impulse decay hazard in Structural Runner mode to widen HJB trail
            lam_eff = (
                0.35 * trader_cmd.impulse_hazard_lambda
                if self.state == SymbiosisState.STRUCTURAL_RUNNER
                else trader_cmd.impulse_hazard_lambda
            )

            hjb_state = self.hjb_engine.compute_optimal_boundary(
                entry_price=self.avg_entry_price,
                quantity=qty,
                initial_hard_stop_pts=trader_cmd.hard_stop_pts,
                running_mfe_pts=self.running_mfe_pts,
                current_spread_pts=spread_pts,
                ou_std_pts=ou_std_pts,
                ou_kappa_sec=ou_kappa_sec,
                bid_depletion_ratio=bid_depletion_ratio,
                drift_mu_pts_sec=trader_cmd.hjb_drift_mu,
                vol_sigma_pts_sec=trader_cmd.hjb_vol_sigma,
                impulse_hazard_lambda=lam_eff,
                prev_stop_price=self.active_stop_price,
            )
            mfe_crit_val = hjb_state.mfe_crit_pts
            delta_star_val = hjb_state.delta_star_pts
            self.active_stop_price = hjb_state.active_stop_price

            # Zone II Toxicity Caution Tightening (ONLY if MFE >= MFE*_crit)
            if tox_telemetry.zone == "ZONE_II_CAUTION_TIGHTEN" and hjb_state.ratchet_armed:
                tighten_factor = 1.0 - 0.50 * ((tox_telemetry.s_toxic - 0.30) / 0.42)
                compressed_trail = delta_star_val * max(0.50, tighten_factor)
                tight_stop = self.avg_entry_price + self.running_mfe_pts - compressed_trail
                self.active_stop_price = max(self.active_stop_price, tight_stop)

            # State 5 Structural Runner Piecewise Profit Lock
            if self.running_mfe_pts >= trader_cmd.runner_threshold_pts:
                self.state = SymbiosisState.STRUCTURAL_RUNNER
                lock_frac = min(0.75, 0.55 + 0.20 * ((self.running_mfe_pts - 6.50) / 13.50))
                net_mfe = max(0.0, self.running_mfe_pts - hjb_state.dead_zone_upper_pts)
                runner_floor = self.avg_entry_price + hjb_state.dead_zone_upper_pts + lock_frac * net_mfe
                self.active_stop_price = max(self.active_stop_price, runner_floor)
            elif hjb_state.ratchet_armed:
                self.state = SymbiosisState.NET_BREAKEVEN_LOCKED

            # Dynamic Lot Scaling (State 2 -> State 3: Scale from 2 lots to 3 or 4 lots)
            ofi_accel_pos = (tox_telemetry.a_ofi_z < -0.30)
            target_scale_lots = self.compute_affordable_target_lots(
                option_price=mid_price,
                lot_size=trader_cmd.lot_size,
                bayesian_conviction=trader_cmd.bayesian_conviction,
                s_toxic=tox_telemetry.s_toxic,
                ofi_accel_positive=ofi_accel_pos,
            )
            if (
                target_scale_lots > self.filled_lots
                and self.running_mfe_pts >= 0.55 * mfe_crit_val
            ):
                add_lots = target_scale_lots - self.filled_lots
                new_total_lots = target_scale_lots
                self.avg_entry_price = (
                    (self.avg_entry_price * self.filled_lots) + (mid_price * add_lots)
                ) / float(new_total_lots)
                self.filled_lots = new_total_lots
                if self.state == SymbiosisState.ACTIVE_INITIAL_RISK:
                    self.state = SymbiosisState.CONVICTION_SCALED

            # Check Exit Triggers: Zone III Toxic Adverse Cut OR Stop-Loss Breach
            if tox_telemetry.trigger_immediate_cut or (bid_price <= self.active_stop_price):
                self._execute_liquidation(timestamp_ns, bid_price, trader_cmd.lot_size)
            else:
                gross_pts = bid_price - self.avg_entry_price
                unrealized_net_rs = (gross_pts - hjb_state.f_stat_pts) * (self.filled_lots * trader_cmd.lot_size)

        return DeskToTraderTensor(
            timestamp_ns=timestamp_ns,
            state=self.state,
            active_impulse_id=self.current_impulse_id,
            filled_lots=self.filled_lots,
            avg_entry_price=self.avg_entry_price,
            current_mid_price=mid_price,
            current_bid_price=bid_price,
            running_mfe_pts=self.running_mfe_pts,
            active_stop_price=self.active_stop_price,
            mfe_crit_pts=mfe_crit_val,
            delta_star_pts=delta_star_val,
            s_toxic=tox_telemetry.s_toxic,
            ofi_accel_z=tox_telemetry.a_ofi_z,
            realized_net_pnl_rs=self.cumulative_realized_net_rs,
            unrealized_net_pnl_rs=unrealized_net_rs,
        )

    def _execute_liquidation(self, timestamp_ns: int, exec_bid_price: float, lot_size: int) -> None:
        qty = self.filled_lots * lot_size
        f_stat_pts = self.hjb_engine.compute_statutory_friction_pts(self.avg_entry_price, qty)
        # Marketable limit liquidation incurs 1-tick aggressive buffer
        fill_price = exec_bid_price - self.hjb_engine.tick_size
        net_pts = (fill_price - self.avg_entry_price) - f_stat_pts
        self.cumulative_realized_net_rs += (net_pts * qty)

        self.filled_lots = 0
        self.avg_entry_price = 0.0
        self.running_mfe_pts = 0.0
        self.active_stop_price = 0.0
        self.exit_timestamp_ns = timestamp_ns
        self.state = SymbiosisState.IMPULSE_COOLDOWN_LOCK
