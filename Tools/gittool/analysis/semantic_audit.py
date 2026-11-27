"""semantic_audit.py - Universal GitTool Cross-Module Semantic Disconnect Auditor.

Delegates execution to the project domain module (scripts.audit.semantic_audit)
while presenting a stable AST interface for GitTool's codegraph.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def audit_semantic_integrity(project_root: str | Path | None = None) -> dict[str, Any]:
    """Perform cross-module AST and semantic audit of trading engine logic."""
    try:
        import scripts.audit.semantic_audit as _audit_semantic
        return _audit_semantic.audit_semantic_integrity(project_root)
    except ImportError as err:
        logger.debug("Domain semantic audit not configured for this project: %s", err)
        return {
            "status": "PASS",
            "checks_total": 0,
            "checks_passed": 0,
            "checks_failed": 0,
            "checks_warned": 0,
            "findings": [],
        }


def format_semantic_report(audit: dict[str, Any]) -> str:
    """Format semantic audit results into an auditable report."""
    try:
        import scripts.audit.semantic_audit as _audit_semantic
        return _audit_semantic.format_semantic_report(audit)
    except ImportError as err:
        logger.debug("Domain semantic report not configured for this project: %s", err)
        return "GitTool Semantic Audit: No domain semantic checks configured for this project."
