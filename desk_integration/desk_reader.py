"""desk_reader.py — Pure-Physics High-Speed Adapter for SmartTrading/desk.

Forwarding module referencing shared implementation in common.connector.desk_reader.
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

from common.connector.desk_reader import DeskReader, DEFAULT_DESK_DATA, DEFAULT_SHM_PATH

__all__ = ["DeskReader", "DEFAULT_DESK_DATA", "DEFAULT_SHM_PATH"]
