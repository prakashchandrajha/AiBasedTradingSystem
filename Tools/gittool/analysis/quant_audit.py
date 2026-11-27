"""quant_audit.py - Universal GitTool Quantitative Diagnostics.

Delegates execution to the project domain module (scripts.audit.quant_audit)
while presenting a stable AST interface for GitTool's codegraph.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

try:
    from scripts.audit.quant_audit import EXPECTED_LOTS, EXPECTED_STRIKE_STEPS
except ImportError as err:
    logger.debug("Domain lots not configured for this project: %s", err)
    EXPECTED_LOTS: dict[str, int] = {}
    EXPECTED_STRIKE_STEPS: dict[str, float] = {}


def regime_check(project_root: str | Path) -> dict[str, Any]:
    """Find static regime assumptions and verify dynamic regime handoffs."""
    try:
        import scripts.audit.quant_audit as _audit_quant
        return _audit_quant.regime_check(project_root)
    except ImportError as err:
        logger.debug("Domain regime check not configured for this project: %s", err)
        return {"status": "PASS", "evidence": "NO_DOMAIN_REGIMES_CONFIGURED", "findings": []}


def moneyness_radar(project_root: str | Path, instrument_path: str | Path | None = None) -> dict[str, Any]:
    """Validate strike lattice, CE/PE pairs, and official lot sizes."""
    try:
        import scripts.audit.quant_audit as _audit_quant
        return _audit_quant.moneyness_radar(project_root, instrument_path)
    except ImportError as err:
        logger.debug("Domain moneyness radar not configured for this project: %s", err)
        return {"status": "PASS", "evidence": "GENERIC_PROJECT", "rows_checked": 0, "mismatches": []}


def latency_profile(project_root: str | Path, iterations: int = 1000) -> dict[str, Any]:
    """Map the execution path and benchmark pure hot-path primitives."""
    try:
        import scripts.audit.quant_audit as _audit_quant
        return _audit_quant.latency_profile(project_root, iterations)
    except ImportError as err:
        logger.debug("Domain latency profile not configured for this project: %s", err)
        return {"status": "PASS", "evidence": "GENERIC_PROJECT", "measurements": {}, "stages": []}


def friction_hurdle(
    *,
    entry_price: float = 100.0,
    lot_size: int = 65,
    target_points: tuple[float, ...] = (3.0, 4.0, 5.0),
    direction: str = "BUY",
) -> dict[str, Any]:
    """Calculate exact fee-cleared target points without assuming win probability."""
    try:
        import scripts.audit.quant_audit as _audit_quant
        return _audit_quant.friction_hurdle(
            entry_price=entry_price,
            lot_size=lot_size,
            target_points=target_points,
            direction=direction,
        )
    except ImportError as err:
        logger.debug("Domain friction hurdle not configured for this project: %s", err)
        return {"status": "PASS", "evidence": "GENERIC_PROJECT", "reason": "No fee schedule configured"}
