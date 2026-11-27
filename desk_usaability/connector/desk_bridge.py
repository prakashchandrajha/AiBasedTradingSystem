"""desk_bridge.py — High-Performance Zero-HTTP Bridge connecting AiBasedTradingSystem to SmartTrading/desk.

Forwarding module referencing shared implementation in common.connector.desk_bridge.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Ensure Trading-System root is in sys.path
_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from common.connector.desk_bridge import DeskBridge, ExecutionPlan, TradePermission

__all__ = ["DeskBridge", "ExecutionPlan", "TradePermission"]
