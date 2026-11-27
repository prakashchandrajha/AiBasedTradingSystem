"""pipeline.py - Universal GitTool Execution Pipeline Topology Analyzer.

Delegates execution to the project domain module (scripts.audit.pipeline)
while presenting a stable AST interface for GitTool's codegraph.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

try:
    from scripts.audit.pipeline import PIPELINE_STAGES
except ImportError as err:
    logger.debug("Domain pipeline stages not configured for this project: %s", err)
    PIPELINE_STAGES: list[dict[str, Any]] = []


def get_pipeline_topology() -> list[dict[str, Any]]:
    """Return the end-to-end execution pipeline topology."""
    try:
        import scripts.audit.pipeline as _audit_pipeline
        return _audit_pipeline.get_pipeline_topology()
    except ImportError as err:
        logger.debug("Domain pipeline topology not configured for this project: %s", err)
        return PIPELINE_STAGES
