"""GitTool v4 Model Context Protocol (MCP) Harness Enforcement Hooks.

Implements Section 6 of Agron's Architectural Specification:
1. PreToolUse File-Write Interception Hook:
   - Intercepts raw file edit/write attempts when GITTOOL_TX is active.
   - Rewrites developer workspace paths to .git/gittool/tx/<id>/wt/ or enforces gittool apply-node.
2. PreToolUse Shell-Wrapping Hook:
   - Transparently prefixes test execution commands (pytest, python -m unittest, cargo test, npm test)
     with 'gittool trace --'.
3. Stop Hook (Transaction Guard):
   - Intercepts agent turn termination if transaction is in BEGUN or CHECKPOINTED state.
   - Enforces completion via 'gittool tx commit' or 'gittool tx rollback'.
"""
from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger("GitToolMCPHooks")


class PreToolUseWriteInterceptor:
    """Redirects developer workspace writes to active shadow worktree."""

    @staticmethod
    def intercept(
        target_path: str,
        repo_root: str,
        active_tx_id: Optional[str] = None,
        enforce_apply_node: bool = False,
    ) -> Tuple[bool, str, Optional[str]]:
        """Returns (allowed, modified_path, error_message)."""
        abs_target = os.path.abspath(target_path)
        abs_root = os.path.abspath(repo_root)

        # Check if write touches policy
        if abs_target.endswith(".gittool/policy.toml") or "/.gittool/policy.toml" in abs_target:
            return False, target_path, "E_POLICY_CHANGE: Modifying .gittool/policy.toml is forbidden by Anti-Reward-Hacking policy."

        if not active_tx_id:
            # No transaction active; allow normal edit or prompt tx begin
            return True, target_path, None

        if enforce_apply_node and abs_target.endswith(".py"):
            return False, target_path, "E_PRECONDITION: Direct file writes forbidden during active transaction. Use 'gittool apply-node' for AST-verified patching."

        shadow_wt = os.path.join(abs_root, ".git", "gittool", "tx", active_tx_id, "wt")
        if abs_target.startswith(abs_root) and not abs_target.startswith(shadow_wt):
            rel = os.path.relpath(abs_target, abs_root)
            redirected = os.path.join(shadow_wt, rel)
            return True, redirected, None

        return True, target_path, None


class PreToolUseShellWrapper:
    """Wraps test execution commands with 'gittool trace --'."""

    TEST_PATTERNS = [
        re.compile(r"^\s*pytest(\s+|$)"),
        re.compile(r"^\s*python3?\s+-m\s+pytest(\s+|$)"),
        re.compile(r"^\s*python3?\s+-m\s+unittest(\s+|$)"),
        re.compile(r"^\s*cargo\s+test(\s+|$)"),
        re.compile(r"^\s*npm\s+test(\s+|$)"),
    ]

    @classmethod
    def wrap_command(cls, command_line: str) -> Tuple[str, bool]:
        """Prefixes test command with 'gittool trace --' if matched."""
        trimmed = command_line.strip()
        for pat in cls.TEST_PATTERNS:
            if pat.search(trimmed):
                if not trimmed.startswith("gittool trace --"):
                    return f"gittool trace -- {trimmed}", True
        return command_line, False


class StopTransactionGuard:
    """Guards against orphaned transactions on agent stop/turn finalization."""

    @staticmethod
    def check_turn_stop(repo_root: str, active_tx_id: Optional[str] = None) -> Tuple[bool, Optional[str]]:
        """Returns (can_stop, block_reason)."""
        if not active_tx_id:
            return True, None

        wal_file = os.path.join(repo_root, ".git", "gittool", "tx", active_tx_id, "wal.jsonl")
        if not os.path.exists(wal_file):
            return True, None

        last_state = "UNKNOWN"
        try:
            with open(wal_file, "r", encoding="utf-8") as f:
                lines = [l.strip() for l in f if l.strip()]
                if lines:
                    last_state = json.loads(lines[-1]).get("state", "UNKNOWN")
        except (OSError, json.JSONDecodeError) as exc:
            logger.debug("Failed to read wal.jsonl: %s", exc)

        if last_state in ("BEGUN", "CHECKPOINTED", "VERIFIED", "APPLYING"):
            return (
                False,
                f"E_TRANSACTION_ACTIVE: Transaction '{active_tx_id}' is in state '{last_state}'. "
                f"Must finalize via 'gittool tx commit' or 'gittool tx rollback' before stopping."
            )

        return True, None
