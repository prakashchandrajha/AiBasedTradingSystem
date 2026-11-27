"""desk_engine.py — High-Performance Quantitative Physics & Risk Engine from SmartTrading/desk.

Forwarding module referencing shared implementation in common.connector.desk_engine.
"""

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

from common.connector.desk_engine import DeskEngine, FrictionAnalysis

__all__ = ["DeskEngine", "FrictionAnalysis"]
