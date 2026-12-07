"""Structured enums and immutable telemetry models for the Phase 2 causal entry engine."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class EntryMode(str, Enum):
    OLD = "old"
    NEW = "new"
    SHADOW = "shadow"


class FlowState(str, Enum):
    """8-family latent directional flow state machine (CE/PE signed where directional)."""

    NEUTRAL = "NEUTRAL"
    PRESSURE_BUILDING_CE = "PRESSURE_BUILDING_CE"
    PRESSURE_BUILDING_PE = "PRESSURE_BUILDING_PE"
    FLOW_BIRTH_CE = "FLOW_BIRTH_CE"
    FLOW_BIRTH_PE = "FLOW_BIRTH_PE"
    CONFIRMED_CE = "CONFIRMED_CE"
    CONFIRMED_PE = "CONFIRMED_PE"
    MATURE_CE = "MATURE_CE"
    MATURE_PE = "MATURE_PE"
    EXHAUSTION_RISK_CE = "EXHAUSTION_RISK_CE"
    EXHAUSTION_RISK_PE = "EXHAUSTION_RISK_PE"
    REVERSAL_CANDIDATE_CE = "REVERSAL_CANDIDATE_CE"
    REVERSAL_CANDIDATE_PE = "REVERSAL_CANDIDATE_PE"
    DATA_DEGRADED = "DATA_DEGRADED"

    @property
    def side(self) -> str | None:
        if self.value.endswith("_CE"):
            return "CE"
        if self.value.endswith("_PE"):
            return "PE"
        return None


class CandidateType(str, Enum):
    BIRTH = "BIRTH"
    PULLBACK_IGNITION = "PULLBACK_IGNITION"
    CONTINUATION = "CONTINUATION"
    CHASE = "CHASE"
    FADE = "FADE"
    REVERSAL = "REVERSAL"
    UNCLASSIFIED = "UNCLASSIFIED"


class DirectionalPermission(str, Enum):
    ALLOW_CE = "ALLOW_CE"
    ALLOW_PE = "ALLOW_PE"
    ALLOW_BOTH = "ALLOW_BOTH"
    CE_DOMINANT = "CE_DOMINANT"
    PE_DOMINANT = "PE_DOMINANT"
    REVERSAL_PENDING = "REVERSAL_PENDING"
    NO_ENTRY_DATA_RISK = "NO_ENTRY_DATA_RISK"


@dataclass(frozen=True)
class FlowFeaturesSnapshot:
    """Strictly causal microstructure snapshot across independent Families 1-4."""

    ts: float
    fut_ltp: float
    spot_ltp: float
    vwap_fut: float
    atr_fut: float
    time_bucket: str
    dte: int | None
    dte_bucket: str
    cross_gap: bool
    fut_health_score: float

    # Family 1: Futures displacement & kinematics
    disp_2s: float
    disp_5s: float
    disp_10s: float
    disp_30s: float
    disp_60s: float
    disp_3_ticks: float
    disp_5_ticks: float
    disp_10_ticks: float
    vel_5s: float
    vel_10s: float
    vel_30s: float
    accel_5s: float
    eff_10s: float
    eff_30s: float
    eff_60s: float
    realized_range_60s: float

    # Family 2: Traded-volume pressure (explicit UNCLASSIFIED awareness)
    signed_vol_5s: float
    signed_vol_15s: float
    signed_vol_30s: float
    classified_ratio_5s: float
    classified_ratio_15s: float
    classified_ratio_30s: float
    unclassified_ratio_15s: float
    vol_pressure_5s: float
    vol_pressure_15s: float
    vol_pressure_30s: float
    reliable_vol_pressure_15s: float
    pressure_accel_15s: float
    price_per_signed_vol_15s: float

    # Family 3: Resting book context (secondary modifier ONLY, zero hard veto)
    ofi_z: float
    kobp_fut: float
    fut_l1_imb: float
    pull_stack_ratio: float

    # Family 4: Trend context & pullback structure (futures primary, spot sanity check)
    vwap_slope_60s: float
    vwap_dist_pts: float
    vwap_z: float
    recent_high_180s: float
    recent_low_180s: float
    recent_high_300s: float
    recent_low_300s: float
    pullback_from_high_pts: float
    pullback_from_low_pts: float
    pullback_depth_ratio_bull: float
    pullback_depth_ratio_bear: float
    pullback_decel_bull: bool
    pullback_decel_bear: bool
    spot_consistent: bool
    trend_efficiency_ratio: float
    brk_180s_bull: bool = False
    brk_180s_bear: bool = False


@dataclass(frozen=True)
class EvidenceSnapshot:
    """Bounded causal directional evidence scores (uncalibrated scores in [0, max_cap])."""

    ts: float
    ce_evidence: float
    pe_evidence: float
    net_evidence: float
    ce_increment: float
    pe_increment: float
    family_contributions_ce: dict[str, float] = field(default_factory=dict)
    family_contributions_pe: dict[str, float] = field(default_factory=dict)
    decayed_only: bool = False


@dataclass(frozen=True)
class StateTransitionEvent:
    ts: float
    prev_state: str
    new_state: str
    reason: str
    confidence: float
    ce_evidence: float
    pe_evidence: float


@dataclass(frozen=True)
class StrikeCandidateEval:
    """Execution, cost, delta response, and feasibility audit for ATM vs ITM_1."""

    strike_mode: str
    symbol: str
    option_type: str
    strike: float
    available: bool
    unavailable_reason: str
    quote_age_sec: float
    opt_health_score: float
    opt_health_reason: str
    bid_l1: float
    ask_l1: float
    spread_pts: float
    entry_ask_sweep_65: float
    entry_bid_sweep_65: float
    outlay_rs: float
    rt_fees_rs: float
    l1_ask_qty: float
    l5_ask_qty: float
    delta: float
    gamma: float
    theta_per_min: float
    opt_change_10s: float
    opt_change_30s: float
    opt_change_60s: float
    opt_change_120s: float
    expected_opt_change_30s: float
    option_response_ratio: float
    volume_delta_60s: float
    oi_delta_60s: float
    target_premium_move_pts: float
    required_futures_move_pts: float
    expected_response_speed_pts_per_s: float
    move_feasibility: float = 0.0
    score: float = 0.0


@dataclass(frozen=True)
class OpportunityScore:
    target_premium_move_pts: float
    required_futures_move_pts: float
    move_feasibility: float
    premium_consumption_30s: float
    premium_consumption_60s: float
    premium_consumption_120s: float
    continuation_strength: float
    opportunity_remaining_score: float
    candidate_type: str


@dataclass(frozen=True)
class EntryDecisionRecord:
    """Full structured candidate telemetry emitted by EntryEngineV2 (new or shadow)."""

    ts: float
    decision: str  # ENTER | REJECT | NO_SIGNAL
    action_direction: str | None  # BUY (CE) | SELL (PE)
    selected_option_type: str | None  # CE | PE
    selected_symbol: str | None
    selected_strike_mode: str | None
    rejection_reasons: list[str]
    current_flow_state: str
    previous_flow_state: str
    directional_permission: str
    candidate_type: str
    futures_health_score: float
    signal_age_sec: float
    ce_evidence: float
    pe_evidence: float
    opportunity_score: OpportunityScore | None
    atm_eval: StrikeCandidateEval | None
    itm1_eval: StrikeCandidateEval | None
    features: FlowFeaturesSnapshot
    old_agreed: bool | None = None

    def to_log_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        return payload
