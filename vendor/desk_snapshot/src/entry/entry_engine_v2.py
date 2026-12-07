"""Phase 2 Causal Flow-Onset Entry Engine V2 (controlled via SMART_TRADING_ENTRY_ENGINE=old|new|shadow)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
import logging
import os
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo

from src.entry.directional_permission import DirectionalPermissionTracker
from src.entry.evidence_accumulator import EvidenceAccumulator
from src.entry.flow_features import CausalFeatureExtractor, OptionQuoteTracker
from src.entry.flow_state import FlowStateMachine
from src.entry.models import (
    CandidateType,
    DirectionalPermission,
    EntryDecisionRecord,
    EntryMode,
    EvidenceSnapshot,
    FlowFeaturesSnapshot,
    FlowState,
    OpportunityScore,
    StateTransitionEvent,
    StrikeCandidateEval,
)
from src.entry.opportunity_remaining import OpportunityRemainingScorer
from src.entry.strike_selector import ComparativeStrikeSelector

logger = logging.getLogger("src.entry.entry_engine_v2")
IST = ZoneInfo("Asia/Kolkata")


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _env_opt_bool(name: str) -> bool | None:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return None
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _env_opt_float(name: str) -> float | None:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return None
    return float(raw)


def get_entry_engine_mode(env_val: str | None = None) -> EntryMode:
    """Resolve SMART_TRADING_ENTRY_ENGINE cleanly with default 'shadow'."""
    raw = env_val if env_val is not None else os.environ.get("SMART_TRADING_ENTRY_ENGINE", "shadow")
    norm = str(raw).strip().lower()
    if norm == "new":
        return EntryMode.NEW
    if norm == "old":
        return EntryMode.OLD
    return EntryMode.SHADOW


@dataclass
class EntryEngineConfig:
    """Configurable ablation and calibration parameters (all safe to perturb on DEV)."""

    mode: EntryMode = EntryMode.SHADOW
    use_volume: bool = True
    use_vwap_context: bool = True
    use_option_response: bool = True
    use_resting_book: bool = True
    use_opportunity_remaining: bool = True
    use_directional_permission: bool = True
    block_open_15m: bool = True
    block_post_1515: bool = True
    cooldown_sec: float = 120.0
    max_evidence: float = 10.0
    tau_wall_sec: float = 9.0
    tau_0dte_sec: float = 7.0
    enter_building: float = 1.4
    exit_building: float = 0.6
    enter_birth: float = 2.4
    enter_confirmed: float = 4.2
    min_birth_vel: float = 0.10
    min_birth_eff: float = 0.12
    min_vwap_z_align: float = 0.40
    min_book_ofi_z: float = 0.40
    min_book_ofi_streak: int = 2
    max_spread_pts: float = 0.40
    max_oi_delta_60s: float = 0.0
    require_structure_onset: bool = True
    min_opp_default: float = 0.45
    min_opp_midday: float = 0.55
    min_opp_close: float = 0.40
    min_opt_response_ratio: float = 0.28
    reversal_hold_sec: float = 12.0
    min_move_feasibility: float = 0.30
    default_strike_bias: str = "ITM_1"
    snapshot_log_interval_sec: float = 15.0

    # Phase 2B robustness refinements (strictly flag-gated; default False preserves exact Phase 2 behavior)
    phase_2b_enabled: bool = False
    min_fut_health_for_entry: float | None = None
    state_degraded_health_floor: float | None = None
    phase_2b_cooldown_sec: float | None = None
    strict_post_1515: bool | None = None
    fix_counter_vwap_perm_latch: bool | None = None
    split_mature_continuation: bool | None = None
    min_mature_continuation_strength: float = 0.50
    use_resting_book_antiblink: bool | None = None
    block_morning_continuation: bool = False
    last_entry_time_hhmm: str | None = None

    def resolved_min_fut_health(self) -> float:
        """Minimum futures health required to execute a new option entry."""
        if self.min_fut_health_for_entry is not None:
            return float(self.min_fut_health_for_entry)
        return 0.98 if self.phase_2b_enabled else 0.70

    def resolved_state_health_floor(self) -> float:
        """Futures health floor below which causal flow accumulation resets as degraded."""
        if self.state_degraded_health_floor is not None:
            return float(self.state_degraded_health_floor)
        return 0.55 if self.phase_2b_enabled else 0.70

    def resolved_cooldown_sec(self) -> float:
        """Post-entry signal cooldown preserving Phase 2 120s unless Phase 2B (90s) or explicit override."""
        if self.phase_2b_cooldown_sec is not None:
            return float(self.phase_2b_cooldown_sec)
        if self.phase_2b_enabled and abs(float(self.cooldown_sec) - 120.0) < 1e-9:
            return 90.0
        return float(self.cooldown_sec)

    def resolved_strict_post_1515(self) -> bool:
        if self.strict_post_1515 is not None:
            return bool(self.strict_post_1515)
        return bool(self.phase_2b_enabled)

    def resolved_fix_counter_vwap_perm_latch(self) -> bool:
        if self.fix_counter_vwap_perm_latch is not None:
            return bool(self.fix_counter_vwap_perm_latch)
        return bool(self.phase_2b_enabled)

    def resolved_split_mature_continuation(self) -> bool:
        if self.split_mature_continuation is not None:
            return bool(self.split_mature_continuation)
        return bool(self.phase_2b_enabled)

    def resolved_use_resting_book_antiblink(self) -> bool:
        if self.use_resting_book_antiblink is not None:
            return bool(self.use_resting_book_antiblink)
        return True if self.phase_2b_enabled else bool(self.use_resting_book)

    @classmethod
    def from_env(cls, *, mode: EntryMode | None = None) -> "EntryEngineConfig":
        """Build EntryEngineConfig from environment variables with safe Phase 2B rollout flags."""
        p2b = _env_bool("SMART_TRADING_ENTRY_PHASE2B", False)
        min_mat = _env_opt_float("SMART_TRADING_ENTRY_MIN_MATURE_CONT")
        last_hhmm = os.environ.get("SMART_TRADING_ENTRY_LAST_HHMM")
        return cls(
            mode=mode if mode is not None else get_entry_engine_mode(),
            use_resting_book=_env_bool("SMART_TRADING_ENTRY_USE_RESTING_BOOK", True),
            phase_2b_enabled=p2b,
            min_fut_health_for_entry=_env_opt_float("SMART_TRADING_ENTRY_MIN_FUT_HEALTH"),
            state_degraded_health_floor=_env_opt_float("SMART_TRADING_ENTRY_STATE_HEALTH_FLOOR"),
            phase_2b_cooldown_sec=_env_opt_float("SMART_TRADING_ENTRY_COOLDOWN_SEC"),
            strict_post_1515=_env_opt_bool("SMART_TRADING_ENTRY_STRICT_1515"),
            fix_counter_vwap_perm_latch=_env_opt_bool("SMART_TRADING_ENTRY_FIX_VWAP_LATCH"),
            split_mature_continuation=_env_opt_bool("SMART_TRADING_ENTRY_SPLIT_MATURE"),
            min_mature_continuation_strength=float(min_mat) if min_mat is not None else 0.50,
            use_resting_book_antiblink=_env_opt_bool("SMART_TRADING_ENTRY_OFI_ANTIBLINK"),
            block_morning_continuation=_env_bool("SMART_TRADING_ENTRY_BLOCK_MORN_CONT", False),
            last_entry_time_hhmm=last_hhmm.strip() if last_hhmm and last_hhmm.strip() else None,
        )


class EntryEngineV2:
    """Self-contained causal NIFTY option entry engine behind SMART_TRADING_ENTRY_ENGINE."""

    def __init__(self, config: EntryEngineConfig | None = None) -> None:
        self.cfg = config or EntryEngineConfig(mode=get_entry_engine_mode())
        state_health_floor = self.cfg.resolved_state_health_floor()
        self.features = CausalFeatureExtractor()
        self.opt_tracker = OptionQuoteTracker()
        self.accumulator = EvidenceAccumulator(
            max_evidence=self.cfg.max_evidence,
            tau_wall_sec=self.cfg.tau_wall_sec,
            tau_0dte_sec=self.cfg.tau_0dte_sec,
            use_volume=self.cfg.use_volume,
            use_vwap_context=self.cfg.use_vwap_context,
            use_resting_book=self.cfg.use_resting_book,
            degraded_health_floor=state_health_floor,
        )
        self.state_machine = FlowStateMachine(
            enter_building=self.cfg.enter_building,
            exit_building=self.cfg.exit_building,
            enter_birth=self.cfg.enter_birth,
            enter_confirmed=self.cfg.enter_confirmed,
            min_birth_vel=self.cfg.min_birth_vel,
            min_birth_eff=self.cfg.min_birth_eff,
            degraded_health_floor=state_health_floor,
        )
        self.permission_guard = DirectionalPermissionTracker(
            reversal_hold_sec=self.cfg.reversal_hold_sec,
            degraded_health_floor=state_health_floor,
            prevent_counter_vwap_latch=self.cfg.resolved_fix_counter_vwap_perm_latch(),
        )
        self.opportunity_scorer = OpportunityRemainingScorer(
            min_opp_score_default=self.cfg.min_opp_default,
            min_opp_score_midday=self.cfg.min_opp_midday,
            min_opp_score_close_surge=self.cfg.min_opp_close,
        )
        self.strike_selector = ComparativeStrikeSelector(
            min_move_feasibility=self.cfg.min_move_feasibility,
            default_bias=self.cfg.default_strike_bias,
        )
        self._last_entry_ts: float = -1e9
        self._last_logged_snapshot_ts: float = -1e9
        self._ofi_pos_streak: int = 0
        self._ofi_neg_streak: int = 0
        self.last_features: FlowFeaturesSnapshot | None = None
        self.last_evidence: EvidenceSnapshot | None = None
        self.last_decision: EntryDecisionRecord | None = None
        self.transition_log: list[StateTransitionEvent] = []

    def reset_session(self) -> None:
        self.features.reset()
        self.opt_tracker.reset()
        self.accumulator.reset()
        self.state_machine.reset()
        self.permission_guard.reset()
        self._last_entry_ts = -1e9
        self._last_logged_snapshot_ts = -1e9
        self._ofi_pos_streak = 0
        self._ofi_neg_streak = 0
        self.last_features = None
        self.last_evidence = None
        self.last_decision = None
        self.transition_log.clear()

    def handle_gap(self, *, gap_seconds: float, full_reset: bool = False) -> None:
        """Invalidate cross-gap deltas immediately; full reset only for >120s / rollover."""
        self._ofi_pos_streak = 0
        self._ofi_neg_streak = 0
        if full_reset or gap_seconds > 120.0:
            self.features.mark_gap(full_reset=True)
            self.accumulator.reset()
            self.state_machine.reset()
            self.permission_guard.reset()
        else:
            self.features.mark_gap(full_reset=False)

    def on_option_tick(
        self,
        *,
        symbol: str,
        ts: float,
        depth: Mapping[str, Any] | None,
        volume_traded: float = 0.0,
        oi: float = 0.0,
    ) -> bool:
        return self.opt_tracker.update(symbol=symbol, ts=ts, depth=depth, volume_traded=volume_traded, oi=oi)

    def note_old_signal_extension_veto(self, direction: str) -> None:
        """Allow live shadow integration to inform Regret Guard when old engine rejects extended trend."""
        if self.last_features is None:
            return
        side = "CE" if str(direction).upper() == "BUY" else "PE"
        self.permission_guard.latch_dominant_candidate(side, self.last_features)

    def on_futures_tick(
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
        expiry_date: date | None = None,
        fut_health_score: float = 1.0,
        gap_degraded: bool = False,
        cross_gap: bool = False,
        option_symbol_lookup: Callable[[str, float], str | None] | None = None,
        option_health_lookup: Callable[[str], tuple[float, str]] | None = None,
        old_agreed: bool | None = None,
        enforce_cooldown: bool = True,
    ) -> EntryDecisionRecord:
        """Process one futures tick causally and produce structured decision record."""
        ts_f = float(ts)
        prev_state = self.state_machine.state
        prev_transitions_n = len(self.state_machine.transitions)

        feats = self.features.update(
            ts=ts_f,
            fut_ltp=fut_ltp,
            depth=depth,
            volume_traded=volume_traded,
            vwap_official=vwap_official,
            spot_ltp=spot_ltp,
            atr_fut=atr_fut,
            ofi_z=ofi_z,
            kobp_fut=kobp_fut,
            dte=dte,
            fut_health_score=fut_health_score,
            cross_gap=cross_gap,
        )
        self.last_features = feats
        degraded = bool(gap_degraded or feats.fut_health_score < self.cfg.resolved_state_health_floor())
        entry_fut_degraded = bool(gap_degraded or feats.fut_health_score < self.cfg.resolved_min_fut_health())
        if feats.cross_gap or degraded:
            self._ofi_pos_streak = 0
            self._ofi_neg_streak = 0
        else:
            if feats.ofi_z >= self.cfg.min_book_ofi_z:
                self._ofi_pos_streak += 1
                self._ofi_neg_streak = 0
            elif feats.ofi_z <= -self.cfg.min_book_ofi_z:
                self._ofi_neg_streak += 1
                self._ofi_pos_streak = 0
            else:
                self._ofi_pos_streak = 0
                self._ofi_neg_streak = 0
        ev = self.accumulator.update(feats, degraded=degraded)
        self.last_evidence = ev

        # Check soft exhaustion warning without leaking future option ticks
        exhaust_warn = False
        prem_mature = False
        lead_side = "CE" if ev.ce_evidence >= ev.pe_evidence else "PE"
        sign_l = 1.0 if lead_side == "CE" else -1.0
        if abs(feats.vwap_z) >= 2.2 and (sign_l * feats.vwap_z) > 0.0:
            if sign_l * feats.accel_5s <= 0.0 and sign_l * feats.reliable_vol_pressure_15s < 0.12:
                exhaust_warn = True
        if sign_l * feats.disp_60s >= 22.0 and sign_l * feats.vel_5s <= 0.10:
            if self.cfg.resolved_split_mature_continuation():
                cont_s_l = OpportunityRemainingScorer.compute_continuation_strength(feats, side=lead_side)
                if cont_s_l < self.cfg.min_mature_continuation_strength:
                    prem_mature = True
            else:
                prem_mature = True

        flow_state = self.state_machine.step(
            feats,
            ev,
            degraded=degraded,
            prem_consumed_mature=prem_mature,
            exhaustion_warning=exhaust_warn,
        )
        if len(self.state_machine.transitions) > prev_transitions_n:
            for tr in list(self.state_machine.transitions)[-(len(self.state_machine.transitions) - prev_transitions_n) :]:
                self.transition_log.append(tr)

        perm = (
            self.permission_guard.step(feats, ev, flow_state, degraded=degraded)
            if self.cfg.use_directional_permission
            else DirectionalPermission.ALLOW_BOTH
        )

        def _finish(
            decision: str,
            rejects: list[str],
            *,
            side: str | None = None,
            selected: StrikeCandidateEval | None = None,
            opp: OpportunityScore | None = None,
            atm_e: StrikeCandidateEval | None = None,
            itm1_e: StrikeCandidateEval | None = None,
        ) -> EntryDecisionRecord:
            action_dir = ("BUY" if side == "CE" else "SELL") if side in ("CE", "PE") else None
            sig_age = max(0.0, ts_f - self.state_machine.state_entered_ts) if self.state_machine.state_entered_ts > 0.0 else 0.0
            rec = EntryDecisionRecord(
                ts=ts_f,
                decision=decision,
                action_direction=action_dir,
                selected_option_type=side,
                selected_symbol=selected.symbol if selected else None,
                selected_strike_mode=selected.strike_mode if selected else None,
                rejection_reasons=rejects,
                current_flow_state=flow_state.value,
                previous_flow_state=prev_state.value,
                directional_permission=perm.value,
                candidate_type=opp.candidate_type if opp else CandidateType.UNCLASSIFIED.value,
                futures_health_score=feats.fut_health_score,
                signal_age_sec=round(sig_age, 2),
                ce_evidence=ev.ce_evidence,
                pe_evidence=ev.pe_evidence,
                opportunity_score=opp,
                atm_eval=atm_e,
                itm1_eval=itm1_e,
                features=feats,
                old_agreed=old_agreed,
            )
            self.last_decision = rec
            if decision in ("ENTER", "REJECT") or (flow_state != prev_state) or (ts_f - self._last_logged_snapshot_ts >= self.cfg.snapshot_log_interval_sec):
                self._last_logged_snapshot_ts = ts_f
                if decision in ("ENTER", "REJECT") or flow_state != prev_state:
                    logger.info(
                        "ENTRY_V2_CANDIDATE ts=%.3f dec=%s side=%s strike=%s type=%s state=%s perm=%s ce=%.2f pe=%.2f opp=%.2f reasons=%s",
                        ts_f,
                        decision,
                        side or "-",
                        selected.strike_mode if selected else "-",
                        rec.candidate_type,
                        flow_state.value,
                        perm.value,
                        ev.ce_evidence,
                        ev.pe_evidence,
                        opp.opportunity_remaining_score if opp else 0.0,
                        ",".join(rejects) if rejects else "OK",
                    )
            return rec

        if entry_fut_degraded or degraded or perm == DirectionalPermission.NO_ENTRY_DATA_RISK:
            return _finish("REJECT" if prev_state != FlowState.NEUTRAL else "NO_SIGNAL", ["REJECTED_DATA_HEALTH_OR_GAP"])

        if self.cfg.block_open_15m and feats.time_bucket == "OPEN_0915_0930":
            return _finish("NO_SIGNAL", ["REJECTED_OPEN_15M_DISCOVERY_WINDOW"])
        if self.cfg.block_post_1515:
            if self.cfg.last_entry_time_hhmm:
                hh, mm = (int(x) for x in self.cfg.last_entry_time_hhmm.split(":"))
                dt_ist = datetime.fromtimestamp(ts_f, IST)
                if (dt_ist.hour * 60 + dt_ist.minute) >= (hh * 60 + mm):
                    return _finish("NO_SIGNAL", ["REJECTED_POST_1515_CUTOFF"])
            elif self.cfg.resolved_strict_post_1515():
                dt_ist = datetime.fromtimestamp(ts_f, IST)
                if (dt_ist.hour * 60 + dt_ist.minute) >= (15 * 60 + 15) or feats.time_bucket == "POST_1515":
                    return _finish("NO_SIGNAL", ["REJECTED_POST_1515_CUTOFF"])
            elif feats.time_bucket == "POST_1515":
                return _finish("NO_SIGNAL", ["REJECTED_POST_1515_CUTOFF"])

        # Actionable latent states: BIRTH, CONFIRMED, plus MATURE_BUT_CONTINUING when split enabled.
        is_mature_continuing = (
            self.cfg.resolved_split_mature_continuation()
            and flow_state in (FlowState.MATURE_CE, FlowState.MATURE_PE)
            and flow_state.side is not None
            and OpportunityRemainingScorer.compute_continuation_strength(feats, side=flow_state.side)
            >= self.cfg.min_mature_continuation_strength
        )
        if not is_mature_continuing and flow_state not in (
            FlowState.FLOW_BIRTH_CE,
            FlowState.FLOW_BIRTH_PE,
            FlowState.CONFIRMED_CE,
            FlowState.CONFIRMED_PE,
        ):
            if self.cfg.resolved_split_mature_continuation() and flow_state in (FlowState.MATURE_CE, FlowState.MATURE_PE):
                return _finish("REJECT", ["REJECTED_MATURE_AND_DECAYING"], side=flow_state.side)
            if flow_state in (FlowState.REVERSAL_CANDIDATE_CE, FlowState.REVERSAL_CANDIDATE_PE):
                cand_s = flow_state.side
                return _finish("REJECT", [f"REJECTED_REGRET_GUARD_{perm.value}"], side=cand_s)
            return _finish("NO_SIGNAL", ["NO_ACTIONABLE_FLOW_STATE"])

        side = flow_state.side
        assert side is not None
        sign = 1.0 if side == "CE" else -1.0
        brk_dir = feats.brk_180s_bull if side == "CE" else feats.brk_180s_bear
        pb_decel = feats.pullback_decel_bull if side == "CE" else feats.pullback_decel_bear

        # Prevent blind cooldown firing during stagnant CONFIRMED/MATURE trends unless fresh breakout/pullback + velocity
        if flow_state in (FlowState.CONFIRMED_CE, FlowState.CONFIRMED_PE, FlowState.MATURE_CE, FlowState.MATURE_PE):
            if not (brk_dir or pb_decel) or (sign * feats.vel_5s) < self.cfg.min_birth_vel:
                return _finish("NO_SIGNAL", ["CONFIRMED_AWAITING_STRUCTURE_OR_PULLBACK"], side=side)

        rejects: list[str] = []

        if self.cfg.use_vwap_context:
            perm_reversed = (side == "CE" and perm == DirectionalPermission.ALLOW_CE) or (
                side == "PE" and perm == DirectionalPermission.ALLOW_PE
            )
            if not perm_reversed and (sign * feats.vwap_z) < self.cfg.min_vwap_z_align:
                rejects.append(f"REJECTED_WEAK_VWAP_ALIGNMENT (vwap_z={sign * feats.vwap_z:.2f}<{self.cfg.min_vwap_z_align:.2f})")
            if self.cfg.require_structure_onset and not (brk_dir or pb_decel):
                rejects.append("REJECTED_NO_PULLBACK_OR_BREAKOUT_STRUCTURE")

        if feats.time_bucket == "MIDDAY_1115_1345":
            ev_val = ev.ce_evidence if side == "CE" else ev.pe_evidence
            if ev_val < (self.cfg.enter_birth + 0.7):
                rejects.append("REJECTED_MIDDAY_HIGHER_THRESHOLD")

        atm_strike, itm1_strike = self.strike_selector.resolve_strikes(feats.spot_ltp, side)
        atm_sym = option_symbol_lookup(side, atm_strike) if option_symbol_lookup else None
        itm1_sym = option_symbol_lookup(side, itm1_strike) if option_symbol_lookup else None
        atm_h, atm_h_r = option_health_lookup(atm_sym) if (atm_sym and option_health_lookup) else (1.0, "OK")
        itm1_h, itm1_h_r = option_health_lookup(itm1_sym) if (itm1_sym and option_health_lookup) else (1.0, "OK")

        atm_eval = self.strike_selector.evaluate_strike(
            strike_mode="ATM",
            symbol=atm_sym,
            option_type=side,
            strike=atm_strike,
            features=feats,
            opt_tracker=self.opt_tracker,
            opt_health_score=atm_h,
            opt_health_reason=atm_h_r,
            expiry_date=expiry_date,
            use_option_response=self.cfg.use_option_response,
        )
        itm1_eval = self.strike_selector.evaluate_strike(
            strike_mode="ITM_1",
            symbol=itm1_sym,
            option_type=side,
            strike=itm1_strike,
            features=feats,
            opt_tracker=self.opt_tracker,
            opt_health_score=itm1_h,
            opt_health_reason=itm1_h_r,
            expiry_date=expiry_date,
            use_option_response=self.cfg.use_option_response,
        )

        winner, sel_reason = self.strike_selector.select_best(atm_eval=atm_eval, itm1_eval=itm1_eval)
        if winner is None:
            rejects.append(sel_reason)
            opp_fallback = self.opportunity_scorer.evaluate(f=feats, strike_eval=itm1_eval or atm_eval, side=side, flow_state=flow_state, permission=perm)
            return _finish("REJECT", rejects, side=side, opp=opp_fallback, atm_e=atm_eval, itm1_e=itm1_eval)

        if self.cfg.use_option_response:
            if winner.spread_pts > self.cfg.max_spread_pts:
                rejects.append(f"REJECTED_WIDE_OPTION_SPREAD ({winner.spread_pts:.2f}>{self.cfg.max_spread_pts:.2f})")
            if winner.oi_delta_60s > self.cfg.max_oi_delta_60s:
                rejects.append(f"REJECTED_OPTION_OI_WRITER_BUILDUP (oi60={winner.oi_delta_60s:.0f})")
            if winner.expected_opt_change_30s > 1.0 and winner.option_response_ratio < self.cfg.min_opt_response_ratio:
                rejects.append(f"REJECTED_WEAK_OPTION_RESPONSE (ratio={winner.option_response_ratio:.2f})")

        if self.cfg.resolved_use_resting_book_antiblink():
            ofi_dir = sign * feats.ofi_z
            ofi_streak = self._ofi_pos_streak if side == "CE" else self._ofi_neg_streak
            if ofi_dir < self.cfg.min_book_ofi_z:
                rejects.append(f"REJECTED_RESTING_BOOK_MISALIGNED (ofi={ofi_dir:.2f}<{self.cfg.min_book_ofi_z:.2f})")
            elif ofi_streak < self.cfg.min_book_ofi_streak:
                rejects.append(f"REJECTED_RESTING_BOOK_SINGLE_TICK_BLINK (streak={ofi_streak}<{self.cfg.min_book_ofi_streak})")

        opp = self.opportunity_scorer.evaluate(
            f=feats,
            strike_eval=winner,
            side=side,
            flow_state=flow_state,
            permission=perm,
        )
        ctype_enum = CandidateType(opp.candidate_type)

        if self.cfg.block_morning_continuation and feats.time_bucket == "MORNING_0930_1115" and ctype_enum == CandidateType.CONTINUATION:
            rejects.append("REJECTED_MORNING_CONTINUATION_DISABLED")

        if self.cfg.use_directional_permission:
            perm_ok, perm_reason = self.permission_guard.allows(side, ctype_enum)
            if not perm_ok and perm_reason:
                rejects.append(perm_reason)

        if self.cfg.use_opportunity_remaining:
            if ctype_enum == CandidateType.CHASE:
                # Latch dominance on same side so CHASE/extension never flips into opposite FADE!
                self.permission_guard.latch_dominant_candidate(side, feats)
                rejects.append("REJECTED_CHASE_LATE_ENTRY")
            min_opp = self.opportunity_scorer.min_score_for_bucket(feats.time_bucket)
            if opp.opportunity_remaining_score < min_opp:
                rejects.append(f"REJECTED_LOW_OPPORTUNITY_REMAINING ({opp.opportunity_remaining_score:.2f}<{min_opp:.2f})")

        if enforce_cooldown and (ts_f - self._last_entry_ts) < self.cfg.resolved_cooldown_sec():
            rejects.append("REJECTED_SIGNAL_COOLDOWN")

        if rejects:
            return _finish("REJECT", rejects, side=side, selected=winner, opp=opp, atm_e=atm_eval, itm1_e=itm1_eval)

        self._last_entry_ts = ts_f
        return _finish("ENTER", [], side=side, selected=winner, opp=opp, atm_e=atm_eval, itm1_e=itm1_eval)
