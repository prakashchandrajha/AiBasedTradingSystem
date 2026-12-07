"""8-family latent flow state machine with asymmetric hysteresis and persistent audit trail."""
from __future__ import annotations

from collections import deque
from src.entry.models import EvidenceSnapshot, FlowFeaturesSnapshot, FlowState, StateTransitionEvent


class FlowStateMachine:
    """Causal directional flow-onset state machine preventing 1-snapshot whipsaws."""

    def __init__(
        self,
        *,
        enter_building: float = 1.4,
        exit_building: float = 0.6,
        enter_birth: float = 2.4,
        enter_confirmed: float = 4.2,
        enter_reversal_cand: float = 2.2,
        min_birth_vel: float = 0.10,
        min_birth_eff: float = 0.12,
        transition_history_size: int = 200,
        degraded_health_floor: float = 0.70,
    ) -> None:
        self.degraded_health_floor = float(degraded_health_floor)
        self.enter_building = float(enter_building)
        self.exit_building = float(exit_building)
        self.enter_birth = float(enter_birth)
        self.enter_confirmed = float(enter_confirmed)
        self.enter_reversal_cand = float(enter_reversal_cand)
        self.min_birth_vel = float(min_birth_vel)
        self.min_birth_eff = float(min_birth_eff)

        self.state: FlowState = FlowState.NEUTRAL
        self.prev_state: FlowState = FlowState.NEUTRAL
        self.state_entered_ts: float = 0.0
        self.confidence: float = 0.0
        self.transitions: deque[StateTransitionEvent] = deque(maxlen=int(transition_history_size))
        self._last_non_degraded_state: FlowState = FlowState.NEUTRAL

    def reset(self) -> None:
        self.state = FlowState.NEUTRAL
        self.prev_state = FlowState.NEUTRAL
        self.state_entered_ts = 0.0
        self.confidence = 0.0
        self.transitions.clear()
        self._last_non_degraded_state = FlowState.NEUTRAL

    def _transition(
        self,
        new_state: FlowState,
        *,
        ts: float,
        reason: str,
        confidence: float,
        ev: EvidenceSnapshot,
    ) -> None:
        if new_state == self.state:
            self.confidence = round(confidence, 4)
            return
        self.prev_state = self.state
        self.state = new_state
        self.state_entered_ts = float(ts)
        self.confidence = round(confidence, 4)
        if new_state != FlowState.DATA_DEGRADED:
            self._last_non_degraded_state = new_state
        self.transitions.append(
            StateTransitionEvent(
                ts=float(ts),
                prev_state=self.prev_state.value,
                new_state=self.state.value,
                reason=reason,
                confidence=self.confidence,
                ce_evidence=ev.ce_evidence,
                pe_evidence=ev.pe_evidence,
            )
        )

    @staticmethod
    def _signed_state(prefix: str, side: str) -> FlowState:
        return FlowState(f"{prefix}_{side}")

    def _has_ignition(self, f: FlowFeaturesSnapshot, side: str) -> bool:
        sign = 1.0 if side == "CE" else -1.0
        brk_dir = f.brk_180s_bull if side == "CE" else f.brk_180s_bear
        pb_decel = f.pullback_decel_bull if side == "CE" else f.pullback_decel_bear
        vel_ok = (sign * f.vel_5s >= self.min_birth_vel) or (sign * f.vel_10s >= self.min_birth_vel)
        struct_ok = (sign * f.disp_5s >= 0.45) or brk_dir or pb_decel
        eff_ok = (max(f.eff_10s, f.eff_30s) >= self.min_birth_eff) or brk_dir
        return bool(vel_ok and struct_ok and eff_ok)

    def step(
        self,
        f: FlowFeaturesSnapshot,
        ev: EvidenceSnapshot,
        *,
        degraded: bool = False,
        prem_consumed_mature: bool = False,
        exhaustion_warning: bool = False,
    ) -> FlowState:
        """Advance state machine causally using hysteresis entry/exit rules."""
        ts = float(f.ts)
        if degraded or f.fut_health_score < self.degraded_health_floor:
            conf = max(0.0, min(1.0, f.fut_health_score))
            self._transition(FlowState.DATA_DEGRADED, ts=ts, reason="DATA_HEALTH_OR_GAP_DEGRADED", confidence=conf, ev=ev)
            return self.state

        ce, pe = ev.ce_evidence, ev.pe_evidence
        lead_side = "CE" if ce >= pe else "PE"
        lead_val = max(ce, pe)
        opp_val = min(ce, pe)
        lead_margin = lead_val - opp_val
        conf = max(0.0, min(1.0, lead_val / 6.0))

        # Recover safely from DATA_DEGRADED back through NEUTRAL unless strong decayed evidence remains
        if self.state == FlowState.DATA_DEGRADED:
            target = self._signed_state("PRESSURE_BUILDING", lead_side) if (lead_val >= self.enter_building and lead_margin >= 0.5) else FlowState.NEUTRAL
            self._transition(target, ts=ts, reason="DATA_RECOVERED", confidence=conf, ev=ev)
            return self.state

        if self.state == FlowState.NEUTRAL:
            if lead_val >= self.enter_building and lead_margin >= 0.45:
                self._transition(
                    self._signed_state("PRESSURE_BUILDING", lead_side),
                    ts=ts,
                    reason="EVIDENCE_ACCUMULATING",
                    confidence=conf,
                    ev=ev,
                )
            return self.state

        cur_side = self.state.side
        assert cur_side is not None
        opp_side = "PE" if cur_side == "CE" else "CE"
        cur_ev = ce if cur_side == "CE" else pe
        opp_ev = pe if cur_side == "CE" else ce

        # Any active side can fall back to NEUTRAL when decayed below exit hysteresis floor
        if cur_ev < self.exit_building and opp_ev < self.exit_building:
            self._transition(FlowState.NEUTRAL, ts=ts, reason="EVIDENCE_DECAYED_BELOW_EXIT", confidence=conf, ev=ev)
            return self.state

        if self.state in (FlowState.PRESSURE_BUILDING_CE, FlowState.PRESSURE_BUILDING_PE):
            if opp_ev >= self.enter_building and opp_ev > cur_ev + 0.65:
                self._transition(
                    self._signed_state("PRESSURE_BUILDING", opp_side),
                    ts=ts,
                    reason="OPPOSITE_PRESSURE_DOMINATED_PRE_BIRTH",
                    confidence=conf,
                    ev=ev,
                )
            elif cur_ev >= self.enter_birth and self._has_ignition(f, cur_side):
                self._transition(
                    self._signed_state("FLOW_BIRTH", cur_side),
                    ts=ts,
                    reason="DISPLACEMENT_AND_EFFICIENCY_IGNITION",
                    confidence=conf,
                    ev=ev,
                )
            return self.state

        # In confirmed / birth / mature / exhaustion states: NEVER jump straight to opposite trade!
        if self.state in (FlowState.FLOW_BIRTH_CE, FlowState.FLOW_BIRTH_PE):
            if opp_ev >= self.enter_reversal_cand and opp_ev > cur_ev + 0.6:
                self._transition(
                    self._signed_state("REVERSAL_CANDIDATE", opp_side),
                    ts=ts,
                    reason="COUNTER_FLOW_CHALLENGING_BIRTH",
                    confidence=conf,
                    ev=ev,
                )
            elif exhaustion_warning:
                self._transition(
                    self._signed_state("EXHAUSTION_RISK", cur_side),
                    ts=ts,
                    reason="EARLY_EXHAUSTION_DIVERGENCE",
                    confidence=conf,
                    ev=ev,
                )
            elif cur_ev >= self.enter_confirmed:
                self._transition(
                    self._signed_state("CONFIRMED", cur_side),
                    ts=ts,
                    reason="FLOW_CONFIRMED",
                    confidence=conf,
                    ev=ev,
                )
            return self.state

        if self.state in (FlowState.CONFIRMED_CE, FlowState.CONFIRMED_PE):
            if opp_ev >= self.enter_reversal_cand and opp_ev > cur_ev + 0.6:
                self._transition(
                    self._signed_state("REVERSAL_CANDIDATE", opp_side),
                    ts=ts,
                    reason="OPPOSITE_PRESSURE_CHALLENGE",
                    confidence=conf,
                    ev=ev,
                )
            elif exhaustion_warning:
                self._transition(
                    self._signed_state("EXHAUSTION_RISK", cur_side),
                    ts=ts,
                    reason="STRETCH_PLUS_FLOW_DECAY",
                    confidence=conf,
                    ev=ev,
                )
            elif prem_consumed_mature:
                self._transition(
                    self._signed_state("MATURE", cur_side),
                    ts=ts,
                    reason="HIGH_PREMIUM_BUDGET_CONSUMED",
                    confidence=conf,
                    ev=ev,
                )
            return self.state

        if self.state in (FlowState.MATURE_CE, FlowState.MATURE_PE):
            if opp_ev >= self.enter_reversal_cand and opp_ev > cur_ev + 0.5:
                self._transition(
                    self._signed_state("REVERSAL_CANDIDATE", opp_side),
                    ts=ts,
                    reason="OPPOSITE_CHALLENGE_FROM_MATURE",
                    confidence=conf,
                    ev=ev,
                )
            elif exhaustion_warning:
                self._transition(
                    self._signed_state("EXHAUSTION_RISK", cur_side),
                    ts=ts,
                    reason="MATURE_STALLED_TO_EXHAUSTION",
                    confidence=conf,
                    ev=ev,
                )
            elif not prem_consumed_mature and cur_ev >= self.enter_birth and self._has_ignition(f, cur_side):
                self._transition(
                    self._signed_state("CONFIRMED", cur_side),
                    ts=ts,
                    reason="PULLBACK_REIGNITED_CONFIRMED",
                    confidence=conf,
                    ev=ev,
                )
            return self.state

        if self.state in (FlowState.EXHAUSTION_RISK_CE, FlowState.EXHAUSTION_RISK_PE):
            if opp_ev >= self.enter_reversal_cand and opp_ev > cur_ev + 0.5:
                self._transition(
                    self._signed_state("REVERSAL_CANDIDATE", opp_side),
                    ts=ts,
                    reason="EXHAUSTION_TO_REVERSAL_CANDIDATE",
                    confidence=conf,
                    ev=ev,
                )
            elif not exhaustion_warning and not prem_consumed_mature and cur_ev >= self.enter_birth and self._has_ignition(f, cur_side):
                self._transition(
                    self._signed_state("CONFIRMED", cur_side),
                    ts=ts,
                    reason="REACCELERATION_CLEARED_EXHAUSTION",
                    confidence=conf,
                    ev=ev,
                )
            return self.state

        if self.state in (FlowState.REVERSAL_CANDIDATE_CE, FlowState.REVERSAL_CANDIDATE_PE):
            # Note: state symbol ends with the CHALLENGING side (cur_side), opp_side is incumbent.
            if cur_ev >= self.enter_birth and self._has_ignition(f, cur_side) and cur_ev > opp_ev + 0.9:
                self._transition(
                    self._signed_state("FLOW_BIRTH", cur_side),
                    ts=ts,
                    reason="CHALLENGER_PROVED_FLOW_BIRTH",
                    confidence=conf,
                    ev=ev,
                )
            elif opp_ev > cur_ev + 0.65:
                self._transition(
                    self._signed_state("CONFIRMED", opp_side),
                    ts=ts,
                    reason="INCUMBENT_TREND_REASSERTED",
                    confidence=conf,
                    ev=ev,
                )
            return self.state

        return self.state
