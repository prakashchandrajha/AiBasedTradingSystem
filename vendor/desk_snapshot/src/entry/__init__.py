"""
desk/src/entry — Phase 2 Causal Flow-Onset Entry Engine Package.

Replaces naive snapshot-level DepthOFI triggers with a causal, conflated-snapshot-safe,
multi-family state machine controlled behind SMART_TRADING_ENTRY_ENGINE=old|new|shadow.
Production exits and research scripts remain strictly decoupled.
"""
from src.entry.directional_permission import DirectionalPermissionTracker
from src.entry.entry_engine_v2 import EntryEngineConfig, EntryEngineV2, get_entry_engine_mode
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

__all__ = [
    "CandidateType",
    "CausalFeatureExtractor",
    "ComparativeStrikeSelector",
    "DirectionalPermission",
    "DirectionalPermissionTracker",
    "EntryDecisionRecord",
    "EntryEngineConfig",
    "EntryEngineV2",
    "EntryMode",
    "EvidenceAccumulator",
    "EvidenceSnapshot",
    "FlowFeaturesSnapshot",
    "FlowState",
    "FlowStateMachine",
    "OpportunityRemainingScorer",
    "OpportunityScore",
    "OptionQuoteTracker",
    "StateTransitionEvent",
    "StrikeCandidateEval",
    "get_entry_engine_mode",
]
