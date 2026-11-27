"""agent_interface.py — Clean Agent & IDE Interface for SmartTrading/desk in AiBasedTradingSystem.

Forwarding module referencing shared implementation in common.connector.agent_interface.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Ensure Trading-System root is in sys.path
_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from common.connector.agent_interface import AgentDeskInterface, main

__all__ = ["AgentDeskInterface", "main"]

if __name__ == "__main__":
    main()
