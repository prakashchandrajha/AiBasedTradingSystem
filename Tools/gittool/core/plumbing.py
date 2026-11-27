"""Low-level Git plumbing primitives for zero-disk candidate synthesis and persistent object streaming."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import subprocess
import tempfile
from typing import List, Optional, Tuple

logger = logging.getLogger("GitToolPlumbing")


class PersistentGitObjectBridge:
    """Maintains persistent bi-directional pipes to git cat-file for high-throughput zero-overhead object access."""

    def __init__(self, repo_path: str = ".") -> None:
        self.repo_path = os.path.abspath(repo_path)
        self._batch_proc: Optional[subprocess.Popen[bytes]] = None
        self._check_proc: Optional[subprocess.Popen[bytes]] = None

    def _ensure_batch_proc(self) -> subprocess.Popen[bytes]:
        if self._batch_proc is None or self._batch_proc.poll() is not None:
            self._batch_proc = subprocess.Popen(
                ["git", "cat-file", "--batch"],
                cwd=self.repo_path,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        return self._batch_proc

    def _ensure_check_proc(self) -> subprocess.Popen[bytes]:
        if self._check_proc is None or self._check_proc.poll() is not None:
            self._check_proc = subprocess.Popen(
                ["git", "cat-file", "--batch-check"],
                cwd=self.repo_path,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        return self._check_proc

    def read_object(self, object_id: str) -> Tuple[str, str, bytes]:
        """Reads raw object payload via persistent cat-file --batch pipe.

        Returns (sha, type, payload_bytes).
        """
        proc = self._ensure_batch_proc()
        assert proc.stdin is not None
        assert proc.stdout is not None

        proc.stdin.write(f"{object_id}\n".encode("utf-8"))
        proc.stdin.flush()

        header_line = proc.stdout.readline()
        if not header_line:
            raise BrokenPipeError("git cat-file --batch pipe terminated unexpectedly.")

        header_str = header_line.decode("utf-8", errors="replace").strip()
        if "missing" in header_str:
            raise KeyError(f"Object {object_id} not found in Git repository database.")

        parts = header_str.split()
        if len(parts) < 3:
            raise ValueError(f"Malformed header from git cat-file: {header_str}")

        obj_sha, obj_type, obj_size_str = parts[0], parts[1], parts[2]
        obj_size = int(obj_size_str)

        payload = proc.stdout.read(obj_size)
        proc.stdout.read(1)  # Consume trailing LF
        return obj_sha, obj_type, payload

    def check_object(self, object_id: str) -> Tuple[str, str, int]:
        """Checks object metadata via persistent cat-file --batch-check pipe without reading payload.

        Returns (sha, type, size_bytes).
        """
        proc = self._ensure_check_proc()
        assert proc.stdin is not None
        assert proc.stdout is not None

        proc.stdin.write(f"{object_id}\n".encode("utf-8"))
        proc.stdin.flush()

        header_line = proc.stdout.readline()
        if not header_line:
            raise BrokenPipeError("git cat-file --batch-check pipe terminated unexpectedly.")

        header_str = header_line.decode("utf-8", errors="replace").strip()
        if "missing" in header_str:
            raise KeyError(f"Object {object_id} not found in Git repository database.")

        parts = header_str.split()
        if len(parts) < 3:
            raise ValueError(f"Malformed header from git cat-file: {header_str}")

        return parts[0], parts[1], int(parts[2])

    def close(self) -> None:
        """Closes all subprocess pipes and reaps child processes."""
        for attr in ("_batch_proc", "_check_proc"):
            proc: Optional[subprocess.Popen[bytes]] = getattr(self, attr)
            if proc is not None:
                if proc.stdin:
                    try:
                        proc.stdin.close()
                    except OSError as exc:
                        logger.debug("Failed to close stdin: %s", exc)
                if proc.stdout:
                    try:
                        proc.stdout.close()
                    except OSError as exc:
                        logger.debug("Failed to close stdout: %s", exc)
                if proc.stderr:
                    try:
                        proc.stderr.close()
                    except OSError as exc:
                        logger.debug("Failed to close stderr: %s", exc)
                try:
                    proc.terminate()
                    proc.wait(timeout=1.0)
                except (subprocess.TimeoutExpired, OSError) as exc:
                    try:
                        proc.kill()
                        proc.wait(timeout=1.0)
                    except (subprocess.TimeoutExpired, OSError) as kill_exc:
                        logger.debug("Failed to kill proc: %s", kill_exc)
                setattr(self, attr, None)

    def __enter__(self) -> "PersistentGitObjectBridge":
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()

    def __del__(self) -> None:
        self.close()


def hash_object(content: bytes, write: bool = True, repo_path: str = ".") -> str:
    """Stores or hashes raw bytes directly in the Git object database via git hash-object."""
    cmd = ["git", "hash-object", "--stdin"]
    if write:
        cmd.insert(2, "-w")
    proc = subprocess.Popen(
        cmd,
        cwd=repo_path,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    stdout, stderr = proc.communicate(input=content)
    if proc.returncode != 0:
        raise RuntimeError(f"git hash-object failed: {stderr.decode('utf-8', errors='replace')}")
    return stdout.decode("utf-8").strip()


def make_tree(entries: List[Tuple[str, str, str, str]], repo_path: str = ".") -> str:
    """Builds a Git tree object from entries using git mktree.

    Each entry is a tuple: (mode, obj_type, sha, file_path).
    Note: file_path must not contain slashes (for nested trees, use synthesize_candidate_commit).
    """
    lines = [f"{mode} {obj_type} {sha}\t{path}" for mode, obj_type, sha, path in entries]
    payload = "\n".join(lines) + ("\n" if lines else "")
    proc = subprocess.Popen(
        ["git", "mktree"],
        cwd=repo_path,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    stdout, stderr = proc.communicate(input=payload.encode("utf-8"))
    if proc.returncode != 0:
        raise RuntimeError(f"git mktree failed: {stderr.decode('utf-8', errors='replace')}")
    return stdout.decode("utf-8").strip()


def commit_tree(
    tree_sha: str,
    parent_shas: List[str],
    commit_msg: str,
    repo_path: str = ".",
) -> str:
    """Synthesizes a detached commit object directly from a tree SHA and parents."""
    cmd = ["git", "commit-tree", tree_sha]
    for p in parent_shas:
        cmd.extend(["-p", p])
    cmd.extend(["-m", commit_msg])

    proc = subprocess.Popen(
        cmd,
        cwd=repo_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    stdout, stderr = proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"git commit-tree failed: {stderr.decode('utf-8', errors='replace')}")
    return stdout.decode("utf-8").strip()


def synthesize_candidate_commit(
    repo_path: str,
    parent_sha: str,
    file_path: str,
    content: bytes,
    commit_msg: str = "gittool: candidate patch",
) -> str:
    """Synthesizes a candidate commit in-memory without dirtying the working directory or acquiring index.lock.

    Uses an isolated temporary index file (GIT_INDEX_FILE) to handle arbitrary directory depth cleanly.
    """
    blob_sha = hash_object(content, write=True, repo_path=repo_path)

    fd, temp_idx = tempfile.mkstemp(prefix="gittool_idx_")
    os.close(fd)
    env = os.environ.copy()
    env["GIT_INDEX_FILE"] = temp_idx

    try:
        subprocess.check_call(
            ["git", "read-tree", parent_sha],
            cwd=repo_path,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        subprocess.check_call(
            ["git", "update-index", "--add", "--cacheinfo", "100644", blob_sha, file_path],
            cwd=repo_path,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        new_tree_sha = (
            subprocess.check_output(
                ["git", "write-tree"],
                cwd=repo_path,
                env=env,
                stderr=subprocess.PIPE,
            )
            .decode("utf-8")
            .strip()
        )
        return commit_tree(new_tree_sha, [parent_sha], commit_msg, repo_path=repo_path)
    finally:
        Path(temp_idx).unlink(missing_ok=True)


def compute_stable_patch_id(repo_path: str, commit_sha: str) -> str:
    """Computes git patch-id --stable for a commit, invariant to whitespace and hunk offsets."""
    try:
        subprocess.check_call(
            ["git", "rev-parse", "--verify", f"{commit_sha}^"],
            cwd=repo_path,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        diff_cmd = ["git", "diff-tree", "-p", f"{commit_sha}^", commit_sha]
    except subprocess.CalledProcessError:
        diff_cmd = ["git", "diff-tree", "-p", "--root", commit_sha]

    diff_proc = subprocess.Popen(
        diff_cmd,
        cwd=repo_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    patch_proc = subprocess.Popen(
        ["git", "patch-id", "--stable"],
        cwd=repo_path,
        stdin=diff_proc.stdout,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if diff_proc.stdout is not None:
        diff_proc.stdout.close()

    out, _ = patch_proc.communicate()
    diff_proc.wait()

    if diff_proc.stderr:
        diff_proc.stderr.close()
    if patch_proc.stderr:
        patch_proc.stderr.close()

    if out:
        return out.decode("utf-8").split()[0]
    raise ValueError(f"Could not compute patch-id for commit {commit_sha}")


def parse_line_porcelain_provenance(
    repo_path: str,
    file_path: str,
    start_line: int,
    end_line: int,
    commit_sha: str = "HEAD",
) -> List[Tuple[str, str]]:
    """Runs git blame with multi-pass copy and move detection on a specific AST line range.

    Returns a list of (commit_sha, line_content) pairs.
    """
    cmd = [
        "git",
        "blame",
        "-w",
        "-M",
        "-C",
        "-C",
        f"-L{start_line},{end_line}",
        "--line-porcelain",
        commit_sha,
        "--",
        file_path,
    ]
    raw_output = subprocess.check_output(cmd, cwd=repo_path).decode("utf-8", errors="replace")

    line_provenance: List[Tuple[str, str]] = []
    current_commit: Optional[str] = None

    for line in raw_output.splitlines():
        if line.startswith("\t"):
            line_content = line[1:]
            if current_commit is not None:
                line_provenance.append((current_commit, line_content))
        else:
            tokens = line.split()
            if tokens and len(tokens[0]) == 40 and all(c in "0123456789abcdefABCDEF" for c in tokens[0]):
                current_commit = tokens[0]

    return line_provenance
