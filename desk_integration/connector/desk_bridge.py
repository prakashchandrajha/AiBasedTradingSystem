"""desk_bridge.py — Forwarding module to common.connector.desk_bridge."""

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

from common.connector.desk_bridge import (
    DeskBridge,
    ExecutionPlan,
    TradePermission,
)

__all__ = ["DeskBridge", "ExecutionPlan", "TradePermission"]
