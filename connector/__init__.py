"""Single unified connector package for AiBasedTradingSystem, routed through common.connector."""

from __future__ import annotations

import sys
from pathlib import Path

# Ensure Trading-System root is in sys.path
_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from common.connector.desk_bridge import DeskBridge, ExecutionPlan, TradePermission
from common.connector.desk_engine import DeskEngine, FrictionAnalysis
from common.connector.desk_reader import DeskReader
from common.connector.agent_interface import AgentDeskInterface

__all__ = [
    "DeskBridge",
    "ExecutionPlan",
    "TradePermission",
    "DeskEngine",
    "FrictionAnalysis",
    "DeskReader",
    "AgentDeskInterface",
]
