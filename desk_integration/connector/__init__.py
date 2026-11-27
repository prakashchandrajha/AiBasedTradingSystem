"""desk_integration.connector — Clean bridge package for AiBasedTradingSystem, routed through common.connector."""

from __future__ import annotations

import sys
from pathlib import Path

# Traverse up to find Trading-System root (where 'common' exists)
curr = Path(__file__).resolve()
while curr != curr.parent:
    if (curr / "common").exists() and (curr / "SmartTrading").exists():
        if str(curr) not in sys.path:
            sys.path.insert(0, str(curr))
        break
    curr = curr.parent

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
