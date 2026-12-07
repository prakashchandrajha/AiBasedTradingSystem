"""Standalone FastMCP tool server inside SmartTrading exposing `rank_strikes`.

Allows IDE agents to rank live option strikes by L1-L5 swept fill cost and
statutory `TradingCalcy` fees given a caller-supplied direction and expected move,
completely decoupled from scanner alert generation.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

DESK_ROOT = Path(__file__).resolve().parents[2]
if str(DESK_ROOT) not in sys.path:
    sys.path.insert(0, str(DESK_ROOT))

from src.execution.strike_selector import rank_strikes
from src.microstructure.v2_params import RISK_FREE_RATE

try:
    from mcp.server.fastmcp import FastMCP
except ModuleNotFoundError:  # pragma: no cover
    from mcp.server.mcpserver import MCPServer as FastMCP  # type: ignore[assignment]

mcp = FastMCP(
    "smart-trading-strike-selector",
    instructions=(
        "Standalone physics-only option strike cost-utility selector for SmartTrading. "
        "Caller supplies direction and expected_move_pts; never estimates direction."
    ),
)


@mcp.tool()
def rank_option_strikes(
    direction: str,
    chain_snapshot: dict[str, Any],
    forward: float,
    tau_years: float,
    lots: int,
    expected_move_pts: float,
    r: float = RISK_FREE_RATE,
) -> str:
    """Rank CE or PE strikes by Black-76 gain minus L1-L5 sweep and statutory F&O fees."""
    ranked = rank_strikes(
        direction=direction,
        chain_snapshot=chain_snapshot,
        forward=forward,
        tau_years=tau_years,
        lots=lots,
        expected_move_pts=expected_move_pts,
        r=r,
    )
    return json.dumps(ranked, indent=2)


if __name__ == "__main__":  # pragma: no cover
    mcp.run(transport="stdio")
