"""Ephemeral isolated worktree manager for parallel verification and lock-free fuzzing."""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from types import TracebackType
from typing import Optional, Type


class EphemeralVerificationEnvironment:
    """Manages ephemeral detached Git worktrees for parallel property verification.

    Each worktree maintains its own independent index (.git/worktrees/<ID>/index) and HEAD pointer,
    allowing CPU-bound fuzzing or property testing to execute in parallel without touching
    active files or locking the primary repository.
    """

    def __init__(
        self,
        main_repo_path: str = ".",
        commit_sha: str = "HEAD",
        no_checkout: bool = False,
        base_tmp_dir: Optional[str] = None,
    ) -> None:
        self.main_repo_path = os.path.abspath(main_repo_path)
        self.commit_sha = commit_sha
        self.no_checkout = no_checkout
        self.worktree_id = f"eval_{uuid.uuid4().hex[:10]}"

        parent_dir = base_tmp_dir or "/tmp"
        self.worktree_path = os.path.join(parent_dir, self.worktree_id)

    def __enter__(self) -> str:
        cmd = ["git", "worktree", "add", "--detach"]
        if self.no_checkout:
            cmd.append("--no-checkout")
        cmd.extend([self.worktree_path, self.commit_sha])

        res = subprocess.run(
            cmd,
            cwd=self.main_repo_path,
            capture_output=True,
            text=True,
        )
        if res.returncode != 0:
            raise RuntimeError(f"Failed to create ephemeral worktree at {self.worktree_path}: {res.stderr}")

        return self.worktree_path

    def __exit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc_val: Optional[BaseException],
        exc_tb: Optional[TracebackType],
    ) -> None:
        # Force-remove worktree registration
        subprocess.run(
            ["git", "worktree", "remove", "--force", self.worktree_path],
            cwd=self.main_repo_path,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        # Prune stale worktree metadata
        subprocess.run(
            ["git", "worktree", "prune"],
            cwd=self.main_repo_path,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        # Ensure temporary filesystem cleanup
        if os.path.exists(self.worktree_path):
            shutil.rmtree(self.worktree_path, ignore_errors=True)
