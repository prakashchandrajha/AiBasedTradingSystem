"""Surgical Context Envelope CLI command (python -m gittool context <symbol>)."""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, Optional

from gittool.analysis.safebox import (
    format_context_envelope_yaml,
    generate_surgical_context_envelope,
)


def emit_context_envelope(
    symbol_or_module: str,
    repo_path: str = ".",
    nonce: Optional[str] = None,
) -> None:
    """Emits sub-600 token surgical context envelope for the requested symbol or fragile module."""
    repo_path = os.path.abspath(repo_path)
    dot_gittool = os.path.join(repo_path, ".gittool")
    session_file = os.path.join(dot_gittool, "session.json")

    active_nonce = nonce or ""
    if not active_nonce and os.path.exists(session_file):
        try:
            with open(session_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                active_nonce = data.get("session_nonce", "")
        except (OSError, json.JSONDecodeError):
            active_nonce = ""

    if not active_nonce:
        active_nonce = "UNGROUNDED_SESSION_MISSING_NONCE"

    envelope = generate_surgical_context_envelope(
        symbol_qualname=symbol_or_module,
        module_path=symbol_or_module.replace(".", "/") + ".py",
        # This compatibility helper has no AST-grounded graph result.  It must
        # not invent project-specific dependencies or numerical bounds.
        coupled_modules=[],
        safebox_parameters={},
        active_nonce=active_nonce,
    )

    print(format_context_envelope_yaml(envelope))
