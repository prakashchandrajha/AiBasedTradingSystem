"""modules.desk package — Unified High-Speed Telemetry, Freshness Guard, Ledger & Desk Bridge."""
from modules.desk.engine import (
    DeskTelemetryEngine,
    DeskPulse,
    FrictionEstimate,
    DeskPermissionResult,
)

# Pin desk math to our vendored snapshot before the connector can reach into
# SmartTrading's live working tree (see execution/desk_pin.py).
import sys as _sys
from pathlib import Path as _Path

_EXECUTION_DIR = _Path(__file__).resolve().parents[1] / "execution"
if str(_EXECUTION_DIR) not in _sys.path:
    _sys.path.insert(0, str(_EXECUTION_DIR))

import desk_pin  # noqa: E402

desk_pin.seal()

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
