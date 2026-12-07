"""Persistent directional permission and anti-logic-inversion regret guard."""
from __future__ import annotations

from src.entry.models import (
    CandidateType,
    DirectionalPermission,
    EvidenceSnapshot,
    FlowFeaturesSnapshot,
    FlowState,
)


class DirectionalPermissionTracker:
    """Prevents trend extension/depth vetoes from flipping into opposite fades.

    Enforces:
      - CE_DOMINANT / PE_DOMINANT persistence while underlying trend structure holds.
      - Transition to opposite permission requires passing REVERSAL_PENDING and
        sustaining structural break (VWAP loss or pullback swing break), persistent
        opposite traded-volume pressure, efficient displacement, and time hold.
    """

    def __init__(
        self,
        *,
        reversal_hold_sec: float = 12.0,
        reversal_vol_pressure: float = 0.16,
        reversal_vel_pts_s: float = 0.22,
        reversal_eff: float = 0.18,
        sideways_release_sec: float = 120.0,
        vwap_break_margin_pts: float = 4.0,
        degraded_health_floor: float = 0.70,
        prevent_counter_vwap_latch: bool = False,
    ) -> None:
        self.reversal_hold_sec = float(reversal_hold_sec)
        self.reversal_vol_pressure = float(reversal_vol_pressure)
        self.reversal_vel_pts_s = float(reversal_vel_pts_s)
        self.reversal_eff = float(reversal_eff)
        self.sideways_release_sec = float(sideways_release_sec)
        self.vwap_break_margin_pts = float(vwap_break_margin_pts)
        self.degraded_health_floor = float(degraded_health_floor)
        self.prevent_counter_vwap_latch = bool(prevent_counter_vwap_latch)

        self.permission: DirectionalPermission = DirectionalPermission.ALLOW_BOTH
        self._dominant_side: str | None = None
        self._last_pullback_low_ce: float | None = None
        self._last_pullback_high_pe: float | None = None
        self._reversal_started_ts: float | None = None
        self._sideways_started_ts: float | None = None

    def reset(self) -> None:
        self.permission = DirectionalPermission.ALLOW_BOTH
        self._dominant_side = None
        self._last_pullback_low_ce = None
        self._last_pullback_high_pe = None
        self._reversal_started_ts = None
        self._sideways_started_ts = None

    def latch_dominant_candidate(self, side: str, f: FlowFeaturesSnapshot) -> None:
        """Record dominance when a trend-aligned candidate is generated or blocked for extension/depth."""
        if self.prevent_counter_vwap_latch and self._dominant_side != side:
            d_sign = 1.0 if side == "CE" else -1.0
            if (d_sign * float(f.vwap_z)) < -0.25 and self.permission not in (
                DirectionalPermission.ALLOW_CE,
                DirectionalPermission.ALLOW_PE,
            ):
                return
        self._dominant_side = side
        self.permission = DirectionalPermission.CE_DOMINANT if side == "CE" else DirectionalPermission.PE_DOMINANT
        self._reversal_started_ts = None
        self._sideways_started_ts = None
        if side == "CE":
            anchor = f.recent_low_180s if f.recent_low_180s > 0.0 else f.fut_ltp - 15.0
            self._last_pullback_low_ce = (
                anchor if self._last_pullback_low_ce is None else max(self._last_pullback_low_ce, anchor)
            )
        else:
            anchor = f.recent_high_180s if f.recent_high_180s > 0.0 else f.fut_ltp + 15.0
            self._last_pullback_high_pe = (
                anchor if self._last_pullback_high_pe is None else min(self._last_pullback_high_pe, anchor)
            )

    def _structural_reversal_tick_ok(
        self,
        f: FlowFeaturesSnapshot,
        *,
        incumbent_side: str,
        incumbent_opt_failed: bool,
    ) -> bool:
        """Symmetric structural break check against incumbent_side (+1 CE / -1 PE)."""
        opp_sign = -1.0 if incumbent_side == "CE" else 1.0
        # 1. Held VWAP break OR break of causal pullback anchor
        vwap_broken = (opp_sign * (f.fut_ltp - f.vwap_fut)) >= self.vwap_break_margin_pts
        swing_broken = False
        if incumbent_side == "CE" and self._last_pullback_low_ce is not None:
            swing_broken = f.fut_ltp < (self._last_pullback_low_ce - self.vwap_break_margin_pts)
        elif incumbent_side == "PE" and self._last_pullback_high_pe is not None:
            swing_broken = f.fut_ltp > (self._last_pullback_high_pe + self.vwap_break_margin_pts)

        if not (vwap_broken or swing_broken):
            return False
        # 2. Persistent traded-volume pressure + efficient opposite displacement
        vol_ok = (opp_sign * f.reliable_vol_pressure_15s) >= self.reversal_vol_pressure
        vel_ok = (opp_sign * f.vel_10s >= self.reversal_vel_pts_s) or (opp_sign * f.vel_5s >= self.reversal_vel_pts_s)
        eff_ok = max(f.eff_10s, f.eff_30s) >= self.reversal_eff
        return bool(vol_ok and vel_ok and eff_ok and (incumbent_opt_failed or vwap_broken))

    def step(
        self,
        f: FlowFeaturesSnapshot,
        ev: EvidenceSnapshot,
        state: FlowState,
        *,
        degraded: bool = False,
        incumbent_opt_failed: bool = True,
    ) -> DirectionalPermission:
        """Update directional permission cleanly from causal features, state, and hold timers."""
        ts = float(f.ts)
        if degraded or state == FlowState.DATA_DEGRADED or f.fut_health_score < self.degraded_health_floor:
            self.permission = DirectionalPermission.NO_ENTRY_DATA_RISK
            return self.permission

        # Recover data risk permission back to dominant bias or neutral cleanly
        if self.permission == DirectionalPermission.NO_ENTRY_DATA_RISK:
            if self._dominant_side == "CE":
                self.permission = DirectionalPermission.CE_DOMINANT
            elif self._dominant_side == "PE":
                self.permission = DirectionalPermission.PE_DOMINANT
            else:
                self.permission = DirectionalPermission.ALLOW_BOTH

        # Latch dominant side when strong flow emerges or holds
        if state in (
            FlowState.FLOW_BIRTH_CE,
            FlowState.CONFIRMED_CE,
            FlowState.MATURE_CE,
            FlowState.EXHAUSTION_RISK_CE,
        ):
            self.latch_dominant_candidate("CE", f)
        elif state in (
            FlowState.FLOW_BIRTH_PE,
            FlowState.CONFIRMED_PE,
            FlowState.MATURE_PE,
            FlowState.EXHAUSTION_RISK_PE,
        ):
            self.latch_dominant_candidate("PE", f)

        if self._dominant_side is None:
            # VWAP drift check even before dominance latched: bias side cleanly
            if f.vwap_z > 0.35 and ev.ce_evidence >= ev.pe_evidence:
                self.permission = DirectionalPermission.ALLOW_CE
            elif f.vwap_z < -0.35 and ev.pe_evidence >= ev.ce_evidence:
                self.permission = DirectionalPermission.ALLOW_PE
            else:
                self.permission = DirectionalPermission.ALLOW_BOTH
            return self.permission

        incumbent = self._dominant_side
        opp_side = "PE" if incumbent == "CE" else "CE"

        # Update pullback anchor causally while trend stays healthy
        if incumbent == "CE" and f.fut_ltp >= f.vwap_fut:
            self._reversal_started_ts = None
            if f.recent_low_180s > 0.0 and self._last_pullback_low_ce is not None:
                self._last_pullback_low_ce = max(self._last_pullback_low_ce, f.recent_low_180s)
        elif incumbent == "PE" and f.fut_ltp <= f.vwap_fut:
            self._reversal_started_ts = None
            if f.recent_high_180s > 0.0 and self._last_pullback_high_pe is not None:
                self._last_pullback_high_pe = min(self._last_pullback_high_pe, f.recent_high_180s)

        # Evaluate sideways consolidation neutralization so old dominant latch expires after flat chop
        if abs(f.vwap_z) < 0.30 and ev.ce_evidence < 1.2 and ev.pe_evidence < 1.2:
            if self._sideways_started_ts is None:
                self._sideways_started_ts = ts
            elif (ts - self._sideways_started_ts) >= self.sideways_release_sec:
                self.reset()
                return self.permission
        else:
            self._sideways_started_ts = None

        # Structural reversal test before leaving dominant permission
        rev_tick = self._structural_reversal_tick_ok(
            f,
            incumbent_side=incumbent,
            incumbent_opt_failed=incumbent_opt_failed,
        )
        if rev_tick:
            if self._reversal_started_ts is None:
                self._reversal_started_ts = ts
            held_sec = ts - self._reversal_started_ts
            if held_sec >= self.reversal_hold_sec:
                self._dominant_side = opp_side
                self._reversal_started_ts = None
                self.permission = DirectionalPermission.ALLOW_PE if opp_side == "PE" else DirectionalPermission.ALLOW_CE
                return self.permission
            self.permission = DirectionalPermission.REVERSAL_PENDING
            return self.permission

        # Trend dominance holds unless reversal condition held continuously
        if state in (FlowState.REVERSAL_CANDIDATE_CE, FlowState.REVERSAL_CANDIDATE_PE):
            self.permission = DirectionalPermission.REVERSAL_PENDING
        else:
            self._reversal_started_ts = None
            self.permission = DirectionalPermission.CE_DOMINANT if incumbent == "CE" else DirectionalPermission.PE_DOMINANT
        return self.permission

    def allows(self, side: str, candidate_type: CandidateType) -> tuple[bool, str | None]:
        """Return (allowed, rejection_reason) enforcing the anti-fade regret invariant."""
        if self.permission == DirectionalPermission.NO_ENTRY_DATA_RISK:
            return False, "REJECTED_NO_ENTRY_DATA_RISK"
        if candidate_type == CandidateType.FADE:
            return False, f"REJECTED_COUNTER_TREND_FADE_{self.permission.value}"

        if self.permission == DirectionalPermission.CE_DOMINANT and side == "PE":
            return False, "REJECTED_REGRET_GUARD_CE_DOMINANT"
        if self.permission == DirectionalPermission.PE_DOMINANT and side == "CE":
            return False, "REJECTED_REGRET_GUARD_PE_DOMINANT"
        if self.permission == DirectionalPermission.ALLOW_CE and side == "PE":
            if candidate_type == CandidateType.REVERSAL:
                return True, None
            return False, "REJECTED_PERMISSION_ALLOW_CE_ONLY"
        if self.permission == DirectionalPermission.ALLOW_PE and side == "CE":
            if candidate_type == CandidateType.REVERSAL:
                return True, None
            return False, "REJECTED_PERMISSION_ALLOW_PE_ONLY"
        if self.permission == DirectionalPermission.REVERSAL_PENDING:
            # While structural reversal is still proving its hold window, do not fire opposite fade
            if self._dominant_side is not None and side != self._dominant_side:
                return False, "REJECTED_REVERSAL_PENDING_UNCONFIRMED"
        return True, None
