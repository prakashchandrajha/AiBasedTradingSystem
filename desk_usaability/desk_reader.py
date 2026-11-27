"""desk_reader.py — Pure-Physics High-Speed Adapter for SmartTrading/desk.

Forwarding module referencing shared implementation in common.connector.desk_reader.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Ensure Trading-System root is in sys.path
_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from common.connector.desk_reader import DeskReader, DEFAULT_DESK_DATA, DEFAULT_SHM_PATH

__all__ = ["DeskReader", "DEFAULT_DESK_DATA", "DEFAULT_SHM_PATH"]
