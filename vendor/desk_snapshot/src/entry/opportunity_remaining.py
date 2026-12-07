"""Opportunity Remaining Score, DEV move feasibility, and causal candidate classification."""
from __future__ import annotations

import math

from src.entry.models import (
    CandidateType,
    DirectionalPermission,
    FlowFeaturesSnapshot,
    FlowState,
    OpportunityScore,
    StrikeCandidateEval,
)

# EMPIRICALLY ESTIMATED from the 12 frozen DEV sessions (2026-11-05 .. 2026-11-23),
# pooling DTE_1_2 (1 session) with DTE_3P into NON_0DTE to avoid small-sample overfitting.
# Tuple format: (fut_300s_p50, fut_300s_p75, fut_300s_p90, ref_med_60s_range)
DEV_MOVE_CAPACITY_300S: dict[tuple[str, str], tuple[float, float, float, float]] = {
    ("DTE_0", "OPEN_0915_0930"): (21.0, 30.0, 44.9, 16.0),
    ("DTE_0", "MORNING_0930_1115"): (18.3, 29.6, 45.1, 13.5),
    ("DTE_0", "MIDDAY_1115_1345"): (20.0, 29.4, 43.1, 12.5),
    ("DTE_0", "TRANSITION_1345_1430"): (21.8, 29.3, 35.9, 14.0),
    ("DTE_0", "CLOSE_SURGE_1430_1515"): (18.4, 24.4, 31.1, 13.5),
    ("DTE_0", "POST_1515"): (15.0, 29.1, 39.1, 12.0),
    ("NON_0DTE", "OPEN_0915_0930"): (39.5, 55.0, 78.0, 18.0),
    ("NON_0DTE", "MORNING_0930_1115"): (24.3, 32.4, 42.8, 14.5),
    ("NON_0DTE", "MIDDAY_1115_1345"): (19.4, 26.6, 34.5, 12.5),
    ("NON_0DTE", "TRANSITION_1345_1430"): (21.9, 30.0, 40.5, 13.5),
    ("NON_0DTE", "CLOSE_SURGE_1430_1515"): (17.8, 24.2, 31.4, 13.0),
    ("NON_0DTE", "POST_1515"): (11.1, 15.9, 21.8, 11.0),
}
_DEFAULT_CAPACITY = (19.5, 28.0, 38.0, 13.5)


class OpportunityRemainingScorer:
    """Computes economic feasibility, premium consumption, continuation strength, and candidate type."""

    def __init__(
        self,
        *,
        chase_cons_60s: float = 0.85,
        chase_cons_120s: float = 1.15,
        mature_cons_120s: float = 0.90,
        cont_min_strength: float = 0.55,
        pb_min_depth_pts: float = 3.5,
        pb_max_depth_ratio: float = 0.65,
        min_opp_score_default: float = 0.45,
        min_opp_score_midday: float = 0.55,
        min_opp_score_close_surge: float = 0.40,
    ) -> None:
        self.chase_cons_60s = float(chase_cons_60s)
        self.chase_cons_120s = float(chase_cons_120s)
        self.mature_cons_120s = float(mature_cons_120s)
        self.cont_min_strength = float(cont_min_strength)
        self.pb_min_depth_pts = float(pb_min_depth_pts)
        self.pb_max_depth_ratio = float(pb_max_depth_ratio)
        self.min_opp_score_default = float(min_opp_score_default)
        self.min_opp_score_midday = float(min_opp_score_midday)
        self.min_opp_score_close_surge = float(min_opp_score_close_surge)

    @staticmethod
    def estimate_move_feasibility(
        *,
        required_futures_move_pts: float,
        dte_bucket: str,
        time_bucket: str,
        realized_range_60s: float,
    ) -> float:
        """Compare required futures points against causal DEV regime quantiles (0.0-1.0)."""
        if not math.isfinite(required_futures_move_pts) or required_futures_move_pts <= 0.0:
            return 0.0
        p50, p75, p90, ref_rng = DEV_MOVE_CAPACITY_300S.get((dte_bucket, time_bucket), _DEFAULT_CAPACITY)
        vol_scale = 1.0
        if realized_range_60s > 0.0 and ref_rng > 0.0:
            vol_scale = max(0.75, min(1.35, 0.60 + 0.40 * (realized_range_60s / ref_rng)))
        p50_a = p50 * vol_scale
        p75_a = p75 * vol_scale
        p90_a = p90 * vol_scale

        req = float(required_futures_move_pts)
        if req <= 0.5 * p50_a:
            return 1.0
        if req <= p50_a:
            return round(1.0 - 0.25 * ((req - 0.5 * p50_a) / max(1e-6, 0.5 * p50_a)), 4)
        if req <= p75_a:
            return round(0.75 - 0.30 * ((req - p50_a) / max(1e-6, p75_a - p50_a)), 4)
        if req <= p90_a:
            return round(0.45 - 0.30 * ((req - p75_a) / max(1e-6, p90_a - p75_a)), 4)
        excess = (req - p90_a) / max(1.0, p90_a)
        return round(max(0.0, 0.15 * (1.0 - min(1.0, excess * 2.0))), 4)

    @staticmethod
    def compute_continuation_strength(f: FlowFeaturesSnapshot, *, side: str) -> float:
        """Blend directional acceleration, efficiency, volume persistence, shallow pullbacks & regime."""
        sign = 1.0 if side == "CE" else -1.0
        vel_pos = 1.0 if sign * f.vel_5s >= 0.22 else (max(0.0, sign * f.vel_5s) / 0.22)
        acc_score = 1.0 if sign * f.accel_5s > 0.04 else (0.55 if sign * f.accel_5s >= -0.02 else 0.10)
        eff_blend = max(f.eff_10s, 0.6 * f.eff_10s + 0.4 * f.eff_30s)
        eff_score = min(1.0, eff_blend / 0.30)
        vp_dir = max(0.0, sign * f.reliable_vol_pressure_15s)
        vol_score = min(1.0, vp_dir / 0.22)
        pb_ratio = f.pullback_depth_ratio_bull if side == "CE" else f.pullback_depth_ratio_bear
        shallow_score = 1.0 if pb_ratio <= 0.35 else max(0.0, 1.0 - (pb_ratio - 0.35) / 0.45)

        strength = 0.24 * vel_pos + 0.22 * acc_score + 0.24 * eff_score + 0.20 * vol_score + 0.10 * shallow_score
        if f.time_bucket == "CLOSE_SURGE_1430_1515" and vel_pos >= 0.8 and eff_score >= 0.65 and vol_score >= 0.50:
            strength = min(1.0, strength + 0.12)
        return round(max(0.0, min(1.0, strength)), 4)

    def min_score_for_bucket(self, time_bucket: str) -> float:
        if time_bucket == "MIDDAY_1115_1345":
            return self.min_opp_score_midday
        if time_bucket == "CLOSE_SURGE_1430_1515":
            return self.min_opp_score_close_surge
        return self.min_opp_score_default

    def classify_candidate(
        self,
        *,
        f: FlowFeaturesSnapshot,
        side: str,
        flow_state: FlowState,
        permission: DirectionalPermission,
        cons_30s: float,
        cons_60s: float,
        cons_120s: float,
        continuation_strength: float,
        move_feasibility: float,
    ) -> CandidateType:
        """Assign mutually exclusive causal label: BIRTH, PULLBACK_IGNITION, CONTINUATION, CHASE, FADE, REVERSAL."""
        sign = 1.0 if side == "CE" else -1.0
        vwap_aligned = (sign * f.vwap_z) >= -0.05
        slope_ok = (sign * f.vwap_slope_60s) >= -0.02

        # 1. Counter-trend / reversal distinction
        if not vwap_aligned:
            opp_perm = permission in (DirectionalPermission.ALLOW_PE,) if side == "PE" else permission in (DirectionalPermission.ALLOW_CE,)
            rev_state = flow_state in (FlowState.FLOW_BIRTH_CE, FlowState.FLOW_BIRTH_PE) and flow_state.side == side
            if opp_perm or (rev_state and sign * f.vwap_dist_pts >= -6.0 and sign * f.reliable_vol_pressure_15s >= 0.18):
                return CandidateType.REVERSAL
            return CandidateType.FADE

        # 2. Check trend-aligned pullback ignition (09:44 archetype)
        pb_pts = f.pullback_from_high_pts if side == "CE" else f.pullback_from_low_pts
        pb_ratio = f.pullback_depth_ratio_bull if side == "CE" else f.pullback_depth_ratio_bear
        pb_decel = f.pullback_decel_bull if side == "CE" else f.pullback_decel_bear
        no_breakdown = (sign * (f.fut_ltp - f.vwap_fut)) >= 0.0
        if (
            vwap_aligned
            and slope_ok
            and no_breakdown
            and pb_pts >= self.pb_min_depth_pts
            and pb_ratio <= self.pb_max_depth_ratio
            and (pb_decel or (sign * f.vel_5s >= 0.20 and sign * f.accel_5s > 0.0))
            and sign * f.reliable_vol_pressure_15s >= 0.06
            and cons_30s < 0.75
            and cons_60s < self.chase_cons_60s
        ):
            return CandidateType.PULLBACK_IGNITION

        # 3. High consumption checks: separate CHASE vs valid CONTINUATION
        high_consumed = (cons_60s >= self.chase_cons_60s) or (cons_120s >= self.chase_cons_120s)
        if high_consumed or flow_state in (FlowState.EXHAUSTION_RISK_CE, FlowState.EXHAUSTION_RISK_PE):
            if (
                continuation_strength >= self.cont_min_strength
                and move_feasibility >= 0.40
                and sign * f.accel_5s > -0.01
                and flow_state not in (FlowState.EXHAUSTION_RISK_CE, FlowState.EXHAUSTION_RISK_PE)
            ):
                return CandidateType.CONTINUATION
            return CandidateType.CHASE

        if flow_state in (FlowState.FLOW_BIRTH_CE, FlowState.FLOW_BIRTH_PE) and flow_state.side == side:
            return CandidateType.BIRTH

        if flow_state in (FlowState.CONFIRMED_CE, FlowState.CONFIRMED_PE, FlowState.MATURE_CE, FlowState.MATURE_PE) and flow_state.side == side:
            if continuation_strength >= 0.45 and move_feasibility >= 0.35:
                return CandidateType.CONTINUATION
            return CandidateType.CHASE

        if sign * f.vel_5s >= 0.22 and max(f.eff_10s, f.eff_30s) >= 0.16 and move_feasibility >= 0.40:
            return CandidateType.BIRTH
        return CandidateType.UNCLASSIFIED

    def evaluate(
        self,
        *,
        f: FlowFeaturesSnapshot,
        strike_eval: StrikeCandidateEval | None,
        side: str,
        flow_state: FlowState,
        permission: DirectionalPermission,
    ) -> OpportunityScore:
        """Compute Opportunity Remaining Score without peeking at future prices."""
        cont = self.compute_continuation_strength(f, side=side)
        if strike_eval is None or not strike_eval.available:
            return OpportunityScore(
                target_premium_move_pts=0.0,
                required_futures_move_pts=0.0,
                move_feasibility=0.0,
                premium_consumption_30s=1.0,
                premium_consumption_60s=1.0,
                premium_consumption_120s=1.0,
                continuation_strength=cont,
                opportunity_remaining_score=0.0,
                candidate_type=CandidateType.UNCLASSIFIED.value,
            )

        tgt = max(1.0, float(strike_eval.target_premium_move_pts))
        cons_30 = max(0.0, float(strike_eval.opt_change_30s) / tgt)
        cons_60 = max(0.0, float(strike_eval.opt_change_60s) / tgt)
        cons_120 = max(0.0, float(strike_eval.opt_change_120s) / tgt)
        feas = float(strike_eval.move_feasibility)

        # High prior expansion is discounted when continuation evidence remains strong,
        # especially during CLOSE_SURGE_1430_1515; weak flow leaves consumption unmitigated.
        eff_cons = max(cons_30, 0.85 * cons_60, 0.70 * cons_120)
        if f.time_bucket == "CLOSE_SURGE_1430_1515" and cont >= self.cont_min_strength:
            cons_penalty = 0.25 * max(0.0, eff_cons - 0.50)
        else:
            mitigation = 0.55 * cont if cont >= self.cont_min_strength else 0.10 * cont
            cons_penalty = max(0.0, min(0.85, (0.60 - mitigation) * max(0.0, eff_cons - 0.25)))

        resp_bonus = 0.08 if strike_eval.option_response_ratio >= 0.45 else (-0.12 if strike_eval.option_response_ratio < 0.20 else 0.0)
        opp_raw = (0.52 * feas) + (0.48 * cont) - cons_penalty + resp_bonus
        opp_score = round(max(0.0, min(1.0, opp_raw)), 4)

        ctype = self.classify_candidate(
            f=f,
            side=side,
            flow_state=flow_state,
            permission=permission,
            cons_30s=round(cons_30, 4),
            cons_60s=round(cons_60, 4),
            cons_120s=round(cons_120, 4),
            continuation_strength=cont,
            move_feasibility=feas,
        )
        return OpportunityScore(
            target_premium_move_pts=round(tgt, 4),
            required_futures_move_pts=round(strike_eval.required_futures_move_pts, 4),
            move_feasibility=round(feas, 4),
            premium_consumption_30s=round(cons_30, 4),
            premium_consumption_60s=round(cons_60, 4),
            premium_consumption_120s=round(cons_120, 4),
            continuation_strength=cont,
            opportunity_remaining_score=opp_score,
            candidate_type=ctype.value,
        )
