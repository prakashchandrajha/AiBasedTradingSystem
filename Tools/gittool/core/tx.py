"""GitTool v4 TxManager: Ephemeral Shadow Trees and ACID Agent Transactions.

Implements Pillar 1 of Agron's Architectural Specification:
- Throwaway index isolation preserving stat cache ($O(\text{dirty files})$).
- Deterministic base commit creation (@0 +0000) anchored at refs/gittool/tx/<tx_id>/base.
- Ephemeral worktree materializer with suppressed hooks and symlinked .venv.
- sitecustomize.py Shadow Import Leak Guard raising exit code 13 (E_SHADOW_LEAK).
- Incremental checkpointing and sub-second rollbacks.
- In-database 3-way merge reconciliation (git merge-tree --write-tree).
- Write-Ahead Logging (wal.jsonl) with crash recovery.
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("GitToolTx")


# Exit code constants matching Pillar 6 taxonomy
EXIT_OK = 0
EXIT_GATE_FAILED = 10
EXIT_CONFLICT = 11
EXIT_PRECONDITION = 12
EXIT_INTEGRITY = 13
EXIT_USAGE = 20
EXIT_NOT_FOUND = 21
EXIT_INTERNAL = 30


class TxError(Exception):
    """Base exception for TxManager errors with an exit code attribute."""
    def __init__(self, message: str, exit_code: int = EXIT_INTERNAL):
        super().__init__(message)
        self.exit_code = exit_code


class ConflictError(TxError):
    def __init__(self, message: str, conflicting_files: Optional[List[str]] = None):
        super().__init__(message, exit_code=EXIT_CONFLICT)
        self.conflicting_files = conflicting_files or []


class IntegrityError(TxError):
    def __init__(self, message: str):
        super().__init__(message, exit_code=EXIT_INTEGRITY)


@dataclass
class TxInfo:
    tx_id: str
    base_tree: str
    base_commit: str
    shadow_worktree: str
    checkpoint_count: int = 0
    current_commit: str = ""
    status: str = "BEGUN"


class TxManager:
    """Manages transactional shadow workspaces, checkpoints, merges, and crash recovery."""

    def __init__(self, repo_root: Optional[str] = None):
        if repo_root is None:
            try:
                raw_root = subprocess.check_output(
                    ["git", "rev-parse", "--show-toplevel"],
                    text=True,
                    stderr=subprocess.PIPE,
                ).strip()
            except (OSError, subprocess.CalledProcessError) as exc:
                raise TxError(
                    "Transactions require a standard Git repository with an object database",
                    EXIT_PRECONDITION,
                ) from exc
            self.repo_root = os.path.realpath(raw_root)
        else:
            self.repo_root = os.path.realpath(repo_root)

        try:
            raw_git_dir = subprocess.check_output(
                ["git", "-C", self.repo_root, "rev-parse", "--git-dir"],
                text=True,
                stderr=subprocess.PIPE,
            ).strip()
        except (OSError, subprocess.CalledProcessError) as exc:
            raise TxError(
                "Transactions require a standard Git repository with an object database",
                EXIT_PRECONDITION,
            ) from exc
        self.git_dir = (
            raw_git_dir
            if os.path.isabs(raw_git_dir)
            else os.path.realpath(os.path.join(self.repo_root, raw_git_dir))
        )
        self.tx_root = os.path.join(self.git_dir, "gittool", "tx")
        os.makedirs(self.tx_root, exist_ok=True)

    def _get_tx_dir(self, tx_id: str) -> str:
        return os.path.join(self.tx_root, tx_id)

    def _get_wal_path(self, tx_id: str) -> str:
        return os.path.join(self._get_tx_dir(tx_id), "wal.jsonl")

    def _append_wal(self, tx_id: str, entry: Dict[str, Any]) -> None:
        wal_path = self._get_wal_path(tx_id)
        entry["ts"] = int(time.time())
        with open(wal_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def _read_wal(self, tx_id: str) -> List[Dict[str, Any]]:
        wal_path = self._get_wal_path(tx_id)
        if not os.path.exists(wal_path):
            return []
        entries = []
        with open(wal_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    entries.append(json.loads(line))
        return entries

    def begin(
        self,
        backend: str = "worktree",
        sparse: Optional[List[str]] = None,
        sandbox: bool = False,
    ) -> TxInfo:
        """Initializes a new isolated transaction and materializes the shadow workspace."""
        tx_id = f"tx_{int(time.time())}_{uuid.uuid4().hex[:6]}"
        tx_dir = self._get_tx_dir(tx_id)
        os.makedirs(tx_dir, exist_ok=True)

        throwaway_index = os.path.join(tx_dir, "index")
        real_index = subprocess.check_output(
            ["git", "-C", self.repo_root, "rev-parse", "--git-path", "index"],
            text=True,
            stderr=subprocess.PIPE,
        ).strip()
        if not os.path.isabs(real_index):
            real_index = os.path.join(self.repo_root, real_index)

        # Preserve stat cache so only modified files are hashed
        if os.path.exists(real_index):
            shutil.copy2(real_index, throwaway_index)
        else:
            open(throwaway_index, "w").close()

        # Stage all tracked and untracked (non-ignored) developer files into throwaway index
        env = os.environ.copy()
        env["GIT_INDEX_FILE"] = throwaway_index

        subprocess.check_call(
            ["git", "-C", self.repo_root, "add", "-A", "--", "."],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        base_tree = subprocess.check_output(
            ["git", "-C", self.repo_root, "write-tree"],
            env=env,
            text=True,
            stderr=subprocess.PIPE,
        ).strip()

        # Pinned author & committer dates for deterministic commit OID
        env.update({
            "GIT_AUTHOR_NAME": "gittool",
            "GIT_AUTHOR_EMAIL": "gittool@localhost",
            "GIT_COMMITTER_NAME": "gittool",
            "GIT_COMMITTER_EMAIL": "gittool@localhost",
            "GIT_AUTHOR_DATE": "@0 +0000",
            "GIT_COMMITTER_DATE": "@0 +0000",
        })

        # Try to resolve HEAD, or commit root if empty
        head_commit = None
        try:
            head_commit = subprocess.check_output(
                ["git", "-C", self.repo_root, "rev-parse", "HEAD"],
                text=True,
                stderr=subprocess.PIPE,
            ).strip()
        except subprocess.CalledProcessError:
            head_commit = None

        commit_cmd = ["git", "-C", self.repo_root, "commit-tree", base_tree]
        if head_commit:
            commit_cmd.extend(["-p", head_commit])
        commit_cmd.extend(["-m", f"gittool-{tx_id}-base"])

        base_commit = subprocess.check_output(
            commit_cmd,
            env=env,
            text=True,
            stderr=subprocess.PIPE,
        ).strip()

        # Anchor base commit under refs/gittool/tx/<id>/base
        subprocess.check_call(
            ["git", "-C", self.repo_root, "update-ref", f"refs/gittool/tx/{tx_id}/base", base_commit],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        # Materialize shadow workspace (worktree backend with hooks suppressed)
        shadow_wt = os.path.join(tx_dir, "wt")
        worktree_cmd = [
            "git", "-C", self.repo_root,
            "-c", "core.hooksPath=/dev/null",
            "worktree", "add", "--detach", shadow_wt, base_commit,
        ]
        subprocess.check_call(
            worktree_cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        # Apply cone sparse checkout if requested
        if sparse:
            subprocess.check_call(
                ["git", "-C", shadow_wt, "sparse-checkout", "set", "--cone", *sparse],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

        # Symlink existing .venv if present in repo root
        repo_venv = os.path.join(self.repo_root, ".venv")
        shadow_venv = os.path.join(shadow_wt, ".venv")
        if os.path.exists(repo_venv) and not os.path.exists(shadow_venv):
            try:
                os.symlink(repo_venv, shadow_venv)
            except OSError as exc:
                logger.debug("Failed to symlink .venv to shadow workspace: %s", exc)

        # Add sitecustomize.py to worktree exclude so it is never staged into git objects
        git_dir = subprocess.check_output(
            ["git", "-C", shadow_wt, "rev-parse", "--git-dir"],
            text=True,
        ).strip()
        exclude_file = os.path.join(git_dir, "info", "exclude")
        os.makedirs(os.path.dirname(exclude_file), exist_ok=True)
        with open(exclude_file, "a", encoding="utf-8") as f:
            f.write("\nsitecustomize.py\n.venv\n")

        # Inject sitecustomize.py shadow leak guard
        self._inject_leak_guard(shadow_wt)

        # Record WAL entry
        self._append_wal(tx_id, {
            "state": "BEGUN",
            "tx_id": tx_id,
            "base_tree": base_tree,
            "base_commit": base_commit,
            "backend": backend,
        })

        return TxInfo(
            tx_id=tx_id,
            base_tree=base_tree,
            base_commit=base_commit,
            shadow_worktree=shadow_wt,
            checkpoint_count=0,
            current_commit=base_commit,
            status="BEGUN",
        )

    def get_env(self, tx_id: str) -> Dict[str, str]:
        """Returns hermetic environment variables for test execution inside shadow workspace."""
        tx_dir = self._get_tx_dir(tx_id)
        shadow_wt = os.path.join(tx_dir, "wt")
        shadow_home = os.path.join(tx_dir, "home")
        os.makedirs(shadow_home, exist_ok=True)

        env = os.environ.copy()
        env["GITTOOL_ROOT"] = self.repo_root
        env["GITTOOL_SHADOW"] = shadow_wt
        env["GITTOOL_TX"] = tx_id
        env["PYTHONPATH"] = f"{shadow_wt}:{os.path.join(shadow_wt, 'src')}"
        env["PYTHONSAFEPATH"] = "1"
        env["HOME"] = shadow_home
        env["XDG_CACHE_HOME"] = os.path.join(shadow_home, ".cache")
        return env

    def _inject_leak_guard(self, shadow_wt: str) -> None:
        """Injects sitecustomize.py into shadow worktree to intercept import leakage (E_SHADOW_LEAK)."""
        leak_guard_code = f'''# GitTool v4 Ephemeral Shadow Import Leak Guard
import os, sys

def _gittool_check_leak():
    repo_root = {json.dumps(self.repo_root)}
    shadow_wt = {json.dumps(shadow_wt)}
    for name, mod in list(sys.modules.items()):
        f = getattr(mod, "__file__", None)
        if f and isinstance(f, str):
            f_norm = os.path.realpath(f)
            # Check if imported file resides in developer workspace rather than shadow worktree or .venv
            if f_norm.startswith(repo_root) and not f_norm.startswith(shadow_wt) and "/.venv/" not in f_norm:
                sys.stderr.write(f"E_SHADOW_LEAK: module '{{name}}' leaked from '{{f_norm}}'\\n")
                sys.stderr.flush()
                os._exit({EXIT_INTEGRITY})

def _gittool_excepthook(exc_type, exc_val, exc_tb):
    _gittool_check_leak()
    sys.__excepthook__(exc_type, exc_val, exc_tb)

sys.excepthook = _gittool_excepthook

import atexit
atexit.register(_gittool_check_leak)
'''
        guard_path = os.path.join(shadow_wt, "sitecustomize.py")
        with open(guard_path, "w", encoding="utf-8") as f:
            f.write(leak_guard_code)

    def checkpoint(self, tx_id: str, label: str) -> str:
        """Creates an incremental checkpoint commit from modified shadow workspace files."""
        tx_dir = self._get_tx_dir(tx_id)
        shadow_wt = os.path.join(tx_dir, "wt")
        if not os.path.exists(shadow_wt):
            raise TxError(f"Shadow worktree not found for transaction {tx_id}", EXIT_NOT_FOUND)

        wal = self._read_wal(tx_id)
        cp_count = sum(1 for e in wal if e.get("state") == "CHECKPOINTED") + 1
        prev_commit = wal[-1].get("commit") or wal[0].get("base_commit")

        subprocess.check_call(
            ["git", "-C", shadow_wt, "add", "-A"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        cp_tree = subprocess.check_output(
            ["git", "-C", shadow_wt, "write-tree"],
            text=True,
            stderr=subprocess.PIPE,
        ).strip()

        env = os.environ.copy()
        env.update({
            "GIT_AUTHOR_NAME": "gittool",
            "GIT_AUTHOR_EMAIL": "gittool@localhost",
            "GIT_COMMITTER_NAME": "gittool",
            "GIT_COMMITTER_EMAIL": "gittool@localhost",
        })

        commit_msg = f"cp-{label}"
        cp_commit = subprocess.check_output(
            ["git", "-C", shadow_wt, "commit-tree", cp_tree, "-p", prev_commit, "-m", commit_msg],
            env=env,
            text=True,
            stderr=subprocess.PIPE,
        ).strip()

        ref_name = f"refs/gittool/tx/{tx_id}/cp/{cp_count}-{label}"
        subprocess.check_call(
            ["git", "-C", self.repo_root, "update-ref", ref_name, cp_commit],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        self._append_wal(tx_id, {
            "state": "CHECKPOINTED",
            "label": label,
            "ordinal": cp_count,
            "tree": cp_tree,
            "commit": cp_commit,
            "ref": ref_name,
        })

        return cp_commit

    def rollback(self, tx_id: str, to_target: str = "base") -> str:
        """Rolls back shadow worktree to a previous checkpoint or the base commit in sub-second time."""
        tx_dir = self._get_tx_dir(tx_id)
        shadow_wt = os.path.join(tx_dir, "wt")
        if not os.path.exists(shadow_wt):
            raise TxError(f"Shadow worktree not found for transaction {tx_id}", EXIT_NOT_FOUND)

        wal = self._read_wal(tx_id)
        target_commit = None

        if to_target == "base":
            target_commit = wal[0].get("base_commit")
        else:
            for entry in reversed(wal):
                if entry.get("state") == "CHECKPOINTED" and (
                    entry.get("label") == to_target
                    or str(entry.get("ordinal")) == to_target
                ):
                    target_commit = entry.get("commit")
                    break

        if not target_commit:
            raise TxError(f"Target checkpoint '{to_target}' not found in transaction {tx_id}", EXIT_NOT_FOUND)

        # Reset hard to target commit; omit -x so linked .venv and sitecustomize.py remain intact
        subprocess.check_call(
            ["git", "-C", shadow_wt, "reset", "--hard", target_commit],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        subprocess.check_call(
            ["git", "-C", shadow_wt, "clean", "-fd"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        self._append_wal(tx_id, {
            "state": "ROLLEDBACK",
            "target": to_target,
            "target_commit": target_commit,
        })

        return target_commit

    def commit(
        self,
        tx_id: str,
        mode: str = "worktree",
        message: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Atomically reconciles concurrent developer edits via in-DB 3-way merge and applies patch via WAL."""
        tx_dir = self._get_tx_dir(tx_id)
        shadow_wt = os.path.join(tx_dir, "wt")
        lock_file = os.path.join(self.git_dir, "gittool", "commit.lock")

        with open(lock_file, "w") as lock_fh:
            # Acquire exclusive flock to prevent concurrent apply collisions
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                wal = self._read_wal(tx_id)
                if not wal:
                    raise TxError(f"Transaction {tx_id} has no WAL records", EXIT_INTERNAL)

                base_commit = wal[0]["base_commit"]
                base_tree = wal[0]["base_tree"]

                # Ensure shadow changes are staged
                subprocess.check_call(
                    ["git", "-C", shadow_wt, "add", "-A"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                shadow_tree = subprocess.check_output(
                    ["git", "-C", shadow_wt, "write-tree"],
                    text=True,
                    stderr=subprocess.PIPE,
                ).strip()

                # Snapshot developer's current live workspace D1
                throwaway_index = os.path.join(tx_dir, "d1_index")
                real_index = subprocess.check_output(
                    ["git", "-C", self.repo_root, "rev-parse", "--git-path", "index"],
                    text=True,
                    stderr=subprocess.PIPE,
                ).strip()
                if not os.path.isabs(real_index):
                    real_index = os.path.join(self.repo_root, real_index)

                if os.path.exists(real_index):
                    shutil.copy2(real_index, throwaway_index)
                else:
                    open(throwaway_index, "w").close()

                d1_env = os.environ.copy()
                d1_env["GIT_INDEX_FILE"] = throwaway_index

                subprocess.check_call(
                    ["git", "-C", self.repo_root, "add", "-A", "--", "."],
                    env=d1_env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                d1_tree = subprocess.check_output(
                    ["git", "-C", self.repo_root, "write-tree"],
                    env=d1_env,
                    text=True,
                    stderr=subprocess.PIPE,
                ).strip()

                # Step 1: Record VERIFIED state in WAL
                self._append_wal(tx_id, {
                    "state": "VERIFIED",
                    "shadow_tree": shadow_tree,
                })

                # Step 2: In-DB 3-Way Merge if developer made concurrent edits
                target_tree = shadow_tree
                if d1_tree != base_tree:
                    self._append_wal(tx_id, {
                        "state": "MERGING",
                        "base": base_tree,
                        "d1": d1_tree,
                        "shadow": shadow_tree,
                    })

                    # Developer modified files concurrently. Wrap trees in ephemeral commits for merge-tree
                    c_env = os.environ.copy()
                    c_env.update({
                        "GIT_AUTHOR_NAME": "gittool",
                        "GIT_AUTHOR_EMAIL": "gittool@localhost",
                        "GIT_COMMITTER_NAME": "gittool",
                        "GIT_COMMITTER_EMAIL": "gittool@localhost",
                        "GIT_AUTHOR_DATE": "@0 +0000",
                        "GIT_COMMITTER_DATE": "@0 +0000",
                    })
                    d1_commit = subprocess.check_output(
                        ["git", "-C", self.repo_root, "commit-tree", d1_tree, "-p", base_commit, "-m", "merge-d1"],
                        env=c_env,
                        text=True,
                    ).strip()
                    shadow_commit = subprocess.check_output(
                        ["git", "-C", self.repo_root, "commit-tree", shadow_tree, "-p", base_commit, "-m", "merge-s"],
                        env=c_env,
                        text=True,
                    ).strip()

                    merge_cmd = [
                        "git", "-C", self.repo_root,
                        "merge-tree", "--write-tree",
                        d1_commit, shadow_commit,
                    ]
                    merge_proc = subprocess.run(
                        merge_cmd,
                        capture_output=True,
                        text=True,
                    )
                    if merge_proc.returncode != 0:
                        # Conflict detected! Parse conflicting files from merge-tree output
                        conflict_paths = []
                        for line in merge_proc.stdout.splitlines():
                            line = line.strip()
                            if "\t" in line:
                                parts = line.split("\t", 1)
                                if len(parts) == 2 and parts[1] not in conflict_paths:
                                    conflict_paths.append(parts[1])
                            elif line.startswith("CONFLICT") and " in " in line:
                                fname = line.split(" in ", 1)[1].strip()
                                if fname not in conflict_paths:
                                    conflict_paths.append(fname)
                        raise ConflictError(
                            f"Concurrent developer edits conflict with transaction {tx_id}",
                            conflicting_files=conflict_paths,
                        )
                    target_tree = merge_proc.stdout.strip().splitlines()[0]

                # Step 3: Write-Ahead Log WAL update
                self._append_wal(tx_id, {
                    "state": "APPLYING",
                    "from_tree": d1_tree,
                    "target_tree": target_tree,
                    "mode": mode,
                })

                # Step 3: Generate binary full-index patch and check applicability
                patch_file = os.path.join(tx_dir, "final.patch")
                diff_cmd = [
                    "git", "-C", self.repo_root,
                    "diff", "--binary", "--full-index",
                    d1_tree, target_tree,
                ]
                with open(patch_file, "wb") as pf:
                    subprocess.check_call(diff_cmd, stdout=pf)

                # Check patch cleanly
                apply_check = subprocess.run(
                    ["git", "-C", self.repo_root, "apply", "--check", "--whitespace=nowarn", patch_file],
                    capture_output=True,
                    text=True,
                )
                if apply_check.returncode != 0:
                    raise IntegrityError(f"E_APPLY_MISMATCH: Patch check failed: {apply_check.stderr}")

                # Step 4: Apply patch to live workspace
                subprocess.check_call(
                    ["git", "-C", self.repo_root, "apply", "--whitespace=nowarn", patch_file],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )

                # Step 5: Post-apply verification (re-snapshot and verify tree == target_tree)
                verify_index = os.path.join(tx_dir, "verify_index")
                shutil.copy2(real_index, verify_index)
                v_env = os.environ.copy()
                v_env["GIT_INDEX_FILE"] = verify_index
                subprocess.check_call(
                    ["git", "-C", self.repo_root, "add", "-A", "--", "."],
                    env=v_env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                applied_tree = subprocess.check_output(
                    ["git", "-C", self.repo_root, "write-tree"],
                    env=v_env,
                    text=True,
                    stderr=subprocess.PIPE,
                ).strip()

                if applied_tree != target_tree:
                    # Rollback patch application immediately
                    subprocess.run(
                        ["git", "-C", self.repo_root, "apply", "-R", patch_file],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    raise IntegrityError(
                        f"E_APPLY_MISMATCH: Applied tree {applied_tree} does not match verified tree {target_tree}"
                    )

                # Step 6: Commit mode execution
                commit_oid = None
                if mode == "stage":
                    subprocess.check_call(
                        ["git", "-C", self.repo_root, "add", "-A", "--", "."],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                elif mode == "commit":
                    # Stage and create commit on HEAD
                    subprocess.check_call(
                        ["git", "-C", self.repo_root, "add", "-A", "--", "."],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    head_oid = subprocess.check_output(
                        ["git", "-C", self.repo_root, "rev-parse", "HEAD"],
                        text=True,
                    ).strip()
                    commit_msg = message or f"gittool tx commit {tx_id}"
                    commit_oid = subprocess.check_output(
                        ["git", "-C", self.repo_root, "commit-tree", target_tree, "-p", head_oid, "-m", commit_msg],
                        text=True,
                    ).strip()
                    # Compare-And-Swap update-ref
                    subprocess.check_call(
                        ["git", "-C", self.repo_root, "update-ref", "HEAD", commit_oid, head_oid],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    # Advance index and working tree to match new commit
                    subprocess.check_call(
                        ["git", "-C", self.repo_root, "read-tree", "-m", "-u", head_oid, commit_oid],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )

                self._append_wal(tx_id, {
                    "state": "COMMITTED",
                    "tree": target_tree,
                    "commit": commit_oid,
                })

                return {
                    "status": "committed",
                    "tx_id": tx_id,
                    "target_tree": target_tree,
                    "mode": mode,
                    "commit_oid": commit_oid,
                }
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    def recover(self, tx_id: str) -> Dict[str, Any]:
        """Recovers an interrupted transaction by inspecting wal.jsonl and converging workspace state."""
        wal = self._read_wal(tx_id)
        if not wal:
            return {"status": "empty", "tx_id": tx_id}

        last_entry = wal[-1]
        state = last_entry.get("state")

        if state == "COMMITTED":
            return {"status": "already_committed", "tx_id": tx_id, "tree": last_entry.get("tree")}

        if state == "APPLYING":
            target_tree = last_entry.get("target_tree")
            from_tree = last_entry.get("from_tree")

            # Check current workspace tree
            tx_dir = self._get_tx_dir(tx_id)
            rec_index = os.path.join(tx_dir, "recover_index")
            real_index = subprocess.check_output(
                ["git", "-C", self.repo_root, "rev-parse", "--git-path", "index"],
                text=True,
            ).strip()
            if not os.path.isabs(real_index):
                real_index = os.path.join(self.repo_root, real_index)

            if os.path.exists(real_index):
                shutil.copy2(real_index, rec_index)
            r_env = os.environ.copy()
            r_env["GIT_INDEX_FILE"] = rec_index

            subprocess.check_call(
                ["git", "-C", self.repo_root, "add", "-A", "--", "."],
                env=r_env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            curr_tree = subprocess.check_output(
                ["git", "-C", self.repo_root, "write-tree"],
                env=r_env,
                text=True,
            ).strip()

            if curr_tree == target_tree:
                self._append_wal(tx_id, {"state": "COMMITTED", "tree": target_tree, "recovered": True})
                return {"status": "recovered_committed", "tx_id": tx_id, "tree": target_tree}
            elif curr_tree == from_tree:
                self._append_wal(tx_id, {"state": "REVERTED_PRE_APPLY", "tree": from_tree})
                return {"status": "reverted_pre_apply", "tx_id": tx_id, "tree": from_tree}
            else:
                return {
                    "status": "E_DIVERGED",
                    "tx_id": tx_id,
                    "current_tree": curr_tree,
                    "expected_target": target_tree,
                    "expected_from": from_tree,
                }

        return {"status": "in_progress", "tx_id": tx_id, "state": state}
