"""payoff.py - Universal GitTool Payoff & Expectancy Analyzer.

Delegates execution to the project domain module (scripts.audit.payoff)
while presenting a stable AST interface for GitTool's codegraph.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def calculate_scalp_expectancy(
    *,
    underlying_atr: float = 30.0,
    delta: float = 0.50,
    lot_size: int = 65,
    stop_atr_mult: float = 0.35,
    target_atr_mult: float = 1.50,
    roundtrip_friction_rs: float = 65.0,
    scratch_gain_pts: float = 1.25,
) -> dict[str, Any]:
    """Calculate the mathematical expectation and required win rate."""
    try:
        import scripts.audit.payoff as _audit_payoff
        return _audit_payoff.calculate_scalp_expectancy(
            underlying_atr=underlying_atr,
            delta=delta,
            lot_size=lot_size,
            stop_atr_mult=stop_atr_mult,
            target_atr_mult=target_atr_mult,
            roundtrip_friction_rs=roundtrip_friction_rs,
            scratch_gain_pts=scratch_gain_pts,
        )
    except ImportError as err:
        logger.debug("Domain payoff calculation not configured for this project: %s", err)
        return {
            "verdict": "GENERIC_PROJECT",
            "required_win_rate_pct": 50.0,
            "expectancy_table": [],
            "status": "PASS",
        }


def format_payoff_report(analysis: dict[str, Any]) -> str:
    """Format payoff analysis into an auditable report."""
    try:
        import scripts.audit.payoff as _audit_payoff
        return _audit_payoff.format_payoff_report(analysis)
    except ImportError as err:
        logger.debug("Domain payoff report not configured for this project: %s", err)
        return "GitTool Payoff Radar: No domain payoff geometry configured for this project."
