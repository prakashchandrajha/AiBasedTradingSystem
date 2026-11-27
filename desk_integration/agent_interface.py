"""agent_interface.py — Clean Agent & IDE Interface for SmartTrading/desk in AiBasedTradingSystem.

Forwarding module referencing shared implementation in common.connector.agent_interface.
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

from common.connector.agent_interface import AgentDeskInterface, main

__all__ = ["AgentDeskInterface", "main"]

if __name__ == "__main__":
    main()
