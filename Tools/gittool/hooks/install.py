"""Installer for gittool lifecycle hooks (pre-commit, reference-transaction)."""

from __future__ import annotations

import os
import stat
import subprocess
from typing import Tuple

from gittool.custom_vcs import is_standard_git_repository


PRE_COMMIT_SCRIPT = """#!/bin/sh
# gittool v4 unbypassable pre-commit hook
REPO_ROOT=$(git rev-parse --show-toplevel 2>/dev/null) || exit 1
export PYTHONPATH="$REPO_ROOT:$PYTHONPATH"
exec python3 -m gittool.hooks.pre_commit "$@"
"""

REFERENCE_TRANSACTION_SCRIPT = """#!/bin/sh
# gittool v4 unbypassable reference-transaction hook
REPO_ROOT=$(git rev-parse --show-toplevel 2>/dev/null) || exit 1
export PYTHONPATH="$REPO_ROOT:$PYTHONPATH"
exec python3 -m gittool.hooks.reference_transaction "$@"
"""


def get_git_hooks_dir(repo_path: str = ".") -> str:
    """Discovers the active git hooks directory using git rev-parse."""
    try:
        hooks_rel = subprocess.check_output(
            ["git", "rev-parse", "--git-path", "hooks"],
            cwd=repo_path,
        ).decode("utf-8").strip()
        if os.path.isabs(hooks_rel):
            return hooks_rel
        return os.path.normpath(os.path.join(repo_path, hooks_rel))
    except (OSError, subprocess.CalledProcessError):
        # Fallback to standard .git/hooks
        return os.path.join(repo_path, ".git", "hooks")


def install_hooks(repo_path: str = ".") -> Tuple[bool, str]:
    """Install hooks only when native Git can actually execute them.

    A GitTool custom workspace has a ``.git`` directory used as a state
    namespace, not a Git object database.  Writing files below ``.git/hooks``
    there creates a misleading promise because no native Git process will run
    them.  Existing native hooks are also never overwritten silently.
    """
    repo_path = os.path.abspath(repo_path)
    if not is_standard_git_repository(repo_path):
        return False, (
            "native Git hooks are unavailable in a GitTool custom workspace; "
            "use the GitTool session/verify workflow instead"
        )

    hooks_dir = get_git_hooks_dir(repo_path)
    os.makedirs(hooks_dir, exist_ok=True)

    installed = []
    
    # 1. Install pre-commit.  Refuse to destroy an unrelated operator hook.
    pre_commit_path = os.path.join(hooks_dir, "pre-commit")
    if os.path.exists(pre_commit_path):
        existing = open(pre_commit_path, encoding="utf-8", errors="replace").read()
        if "gittool v4 unbypassable pre-commit hook" not in existing:
            return False, f"refusing to overwrite existing hook: {pre_commit_path}"
    with open(pre_commit_path, "w", encoding="utf-8") as f:
        f.write(PRE_COMMIT_SCRIPT)
    os.chmod(pre_commit_path, 0o755)
    installed.append("pre-commit")

    # 2. Install reference-transaction using the same non-destructive rule.
    ref_tx_path = os.path.join(hooks_dir, "reference-transaction")
    if os.path.exists(ref_tx_path):
        existing = open(ref_tx_path, encoding="utf-8", errors="replace").read()
        if "gittool v4 unbypassable reference-transaction hook" not in existing:
            return False, f"refusing to overwrite existing hook: {ref_tx_path}"
    with open(ref_tx_path, "w", encoding="utf-8") as f:
        f.write(REFERENCE_TRANSACTION_SCRIPT)
    os.chmod(ref_tx_path, 0o755)
    installed.append("reference-transaction")

    return True, f"Successfully installed {', '.join(installed)} into {hooks_dir}"
