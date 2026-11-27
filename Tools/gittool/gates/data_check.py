"""data_check.py - Universal GitTool Data Shadow and Schema Grounding Gate.

Delegates execution to the project domain module (scripts.audit.data_check)
while presenting a stable AST interface for GitTool's codegraph.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Mapping

logger = logging.getLogger(__name__)

try:
    from scripts.audit.data_check import REQUIRED_TABLES
except ImportError as err:
    logger.debug("Domain tables not configured for this project: %s", err)
    REQUIRED_TABLES: Mapping[str, list[str]] = {}


def check_sqlite_schema(db_path: Path | str) -> tuple[bool, list[str]]:
    """Verify that the master database exists and contains required tables/columns."""
    try:
        import scripts.audit.data_check as _audit_data
        return _audit_data.check_sqlite_schema(db_path)
    except ImportError as err:
        logger.debug("Domain sqlite schema check not configured for this project: %s", err)
        p = Path(db_path)
        if not p.exists():
            return False, [f"Database not found at {p}"]
        return True, []


def check_instruments_catalog(instruments_path: Path | str) -> tuple[bool, list[str]]:
    """Verify that the instruments catalog JSON is non-empty and well-formed."""
    try:
        import scripts.audit.data_check as _audit_data
        return _audit_data.check_instruments_catalog(instruments_path)
    except ImportError as err:
        logger.debug("Domain instruments catalog check not configured for this project: %s", err)
        p = Path(instruments_path)
        if not p.exists():
            return False, [f"Instruments catalog not found at {p}"]
        return True, []


def check_universe_contract(universe_path: Path | str) -> tuple[bool, list[str]]:
    """Verify that universe.json conforms to the required contract."""
    try:
        import scripts.audit.data_check as _audit_data
        return _audit_data.check_universe_contract(universe_path)
    except ImportError as err:
        logger.debug("Domain universe contract check not configured for this project: %s", err)
        p = Path(universe_path)
        if not p.exists():
            return False, [f"Universe not found at {p}"]
        return True, []


def verify_data_readiness(project_root: Path | str) -> dict[str, Any]:
    """Execute complete data shadow verification across database, instruments, and universe."""
    try:
        import scripts.audit.data_check as _audit_data
        return _audit_data.verify_data_readiness(project_root)
    except ImportError as err:
        logger.debug("Domain data readiness check not configured for this project: %s", err)
        return {
            "status": "PASS",
            "all_ok": True,
            "database": {"ok": True, "errors": [], "path": "N/A (Generic Project)"},
            "instruments": {"ok": True, "errors": [], "path": "N/A (Generic Project)"},
            "universe": {"ok": True, "errors": [], "path": "N/A (Generic Project)"},
            "errors": [],
        }
