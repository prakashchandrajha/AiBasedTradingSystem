"""modules.desk package — Unified High-Speed Telemetry, Freshness Guard, Ledger & Desk Bridge."""
from modules.desk.engine import (
    DeskTelemetryEngine,
    DeskPulse,
    FrictionEstimate,
    DeskPermissionResult,
)

# Unified access to low-level Desk physics & bridge
try:
    from common.connector.desk_bridge import DeskBridge, ExecutionPlan, TradePermission
    from common.connector.desk_engine import DeskEngine, FrictionAnalysis
    from common.connector.desk_reader import DeskReader
    from common.connector.agent_interface import AgentDeskInterface
except ImportError:
    DeskBridge = None  # type: ignore
    ExecutionPlan = None  # type: ignore
    TradePermission = None  # type: ignore
    DeskEngine = None  # type: ignore
    FrictionAnalysis = None  # type: ignore
    DeskReader = None  # type: ignore
    AgentDeskInterface = None  # type: ignore

DeskPulseResult = DeskPulse

__all__ = [
    "DeskTelemetryEngine",
    "DeskPulse",
    "DeskPulseResult",
    "FrictionEstimate",
    "DeskPermissionResult",
    "DeskBridge",
    "ExecutionPlan",
    "TradePermission",
    "DeskEngine",
    "FrictionAnalysis",
    "DeskReader",
    "AgentDeskInterface",
]
