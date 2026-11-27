"""desk_engine.py — High-Performance Quantitative Physics & Risk Engine from SmartTrading/desk.

Forwarding module referencing shared implementation in common.connector.desk_engine.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Ensure Trading-System root is in sys.path
_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from common.connector.desk_engine import DeskEngine, FrictionAnalysis

__all__ = ["DeskEngine", "FrictionAnalysis"]
