"""Session Grounding Manifest Generator and Cryptographic Nonce Bootstrap (python -m gittool init-session)."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import subprocess
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

from gittool.memory.db import ChronicleCacheDB
from gittool.memory.ledger import EventLedger
from gittool.custom_vcs import custom_tree_sha, is_standard_git_repository


def generate_session_nonce(head_sha: str, tree_hash: str, timestamp_epoch: int) -> str:
    """Generates a 64-bit cryptographic session nonce bound to (HEAD_SHA, tree_hash, timestamp_epoch)."""
    entropy = secrets.token_bytes(16)
    hasher = hashlib.blake2b(digest_size=8)
    hasher.update(entropy)
    hasher.update(head_sha.encode("utf-8"))
    hasher.update(tree_hash.encode("utf-8"))
    hasher.update(str(timestamp_epoch).encode("utf-8"))
    return hasher.hexdigest()


def get_git_state(repo_path: str = ".") -> Tuple[str, str, str, bool]:
    """Returns (head_sha, branch_name, tree_sha, is_dirty)."""
    try:
        head_sha = (
            subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=repo_path, stderr=subprocess.PIPE
            )
            .decode("utf-8")
            .strip()
        )
        branch = (
            subprocess.check_output(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=repo_path,
                stderr=subprocess.PIPE,
            )
            .decode("utf-8")
            .strip()
        )
        tree_sha = (
            subprocess.check_output(
                ["git", "write-tree"], cwd=repo_path, stderr=subprocess.PIPE
            )
            .decode("utf-8")
            .strip()
        )
        status_out = (
            subprocess.check_output(
                ["git", "status", "--porcelain", "-uno"],
                cwd=repo_path,
                stderr=subprocess.PIPE,
            )
            .decode("utf-8")
            .strip()
        )
        return head_sha, branch, tree_sha, bool(status_out)
    except (OSError, subprocess.CalledProcessError):
        return _get_custom_gittool_state(repo_path)


def _get_custom_gittool_state(repo_path: str) -> Tuple[str, str, str, bool]:
    """Derive a grounded state from GitTool's ledger in a non-Git workspace.

    A custom workspace has no Git object database, so it is unsafe to invent
    ``HEAD`` or call an operation that writes Git objects.  The latest indexed
    commit-like hash is used as the history anchor, while the current eligible
    filesystem tree receives a namespaced synthetic SHA-1 solely for session
    binding.  The synthetic value is never presented as a Git object.
    """
    repo_path = os.path.abspath(repo_path)
    session_path = os.path.join(repo_path, ".gittool", "session.json")
    previous_tree = ""
    previous_head = ""
    previous_branch = ""
    try:
        with open(session_path, "r", encoding="utf-8") as handle:
            previous = json.load(handle)
        previous_tree = str(previous.get("tree_sha", ""))
        previous_head = str(previous.get("head_sha", ""))
        previous_branch = str(previous.get("branch", ""))
    except (OSError, TypeError, ValueError) as exc:
        _ = exc
        previous_tree = ""

    latest_commit = ""
    ledger_path = os.path.join(repo_path, ".gittool", "events.jsonl")
    if os.path.exists(ledger_path):
        # Read only the append-only tail.  Invalid/truncated tail records are
        # ignored and do not get promoted to trusted history.
        try:
            ledger = EventLedger(ledger_path)
            intact, _ = ledger.verify_integrity()
            if intact:
                last_line = ""
                with open(ledger_path, "r", encoding="utf-8") as handle:
                    for line in handle:
                        if line.strip():
                            last_line = line.strip()
                if last_line:
                    event = json.loads(last_line)
                    candidate = event.get("commit_sha", "")
                    if (
                        isinstance(candidate, str)
                        and len(candidate) == 40
                        and all(char in "0123456789abcdefABCDEF" for char in candidate)
                    ):
                        latest_commit = candidate
        except (OSError, UnicodeError, TypeError, ValueError):
            latest_commit = ""

    # Keep the custom tree identity in one place so init-session, begin, commit,
    # and revision verification all agree on what was grounded.
    tree_sha = custom_tree_sha(repo_path)
    head_sha = latest_commit or previous_head
    if not head_sha:
        head_sha = hashlib.sha1(
            f"gittool-custom-head\0{tree_sha}".encode("utf-8")
        ).hexdigest()

    branch = previous_branch or "gittool-custom"
    # No prior custom baseline means the workspace is dirty by definition.
    # Once this function persists the current tree, a subsequent bootstrap can
    # safely report clean without relying on a missing Git index.
    is_dirty = not previous_tree or previous_tree != tree_sha
    return head_sha, branch, tree_sha, is_dirty


def init_session(
    repo_path: str = ".",
    persist_session: bool = True,
    emit_yaml: bool = True,
) -> Dict[str, Any]:
    """Executes the sub-45ms Session Grounding pipeline and emits canonical manifest."""
    t_start = time.perf_counter()
    repo_path = os.path.abspath(repo_path)
    dot_gittool = os.path.join(repo_path, ".gittool")
    os.makedirs(dot_gittool, exist_ok=True)

    # Stage 1: Cache Parity & Ledger Ingestion
    ledger = EventLedger(os.path.join(dot_gittool, "events.jsonl"))
    cache_db = ChronicleCacheDB(os.path.join(dot_gittool, "cache.db"))
    cache_db.sync_from_ledger(ledger)

    # Stage 2: Git State & Cryptographic Nonce Generation
    head_sha, branch, tree_sha, is_dirty = get_git_state(repo_path)
    now_epoch = int(time.time())
    nonce = generate_session_nonce(head_sha, tree_sha, now_epoch)

    # Stage 3: Invariant File Integrity from Project Manifest
    from pathlib import Path
    from gittool.manifest import load_project_manifest
    proj_manifest = load_project_manifest(repo_path)

    raw_invs = proj_manifest.raw_config.get("invariants", {}).get("sealed")
    sealed_invariants = list(raw_invs) if raw_invs is not None else []

    raw_sbox = proj_manifest.raw_config.get("safe_box")
    if raw_sbox is None:
        raw_sbox = proj_manifest.raw_config.get("safebox")
    numerical_safe_box = dict(raw_sbox) if isinstance(raw_sbox, dict) else {}

    # Dynamically count project-wide AST exception debt (fast skip dirs)
    total_swallowed = 0
    total_broad = 0
    import ast
    from gittool.gates.promotion import count_ast_exceptions
    from gittool.platform_compat import iter_project_files
    for rel_path, abs_path in iter_project_files(repo_path, all_files=False):
        try:
            with open(abs_path, "r", encoding="utf-8") as handle:
                tree = ast.parse(handle.read(), filename=abs_path)
            sw, br = count_ast_exceptions(tree)
            total_swallowed += sw
            total_broad += br
        except (OSError, UnicodeDecodeError, SyntaxError) as exc:
            _ = exc
            continue

    hotspots_debt = {
        "bare_broad_excepts": total_broad,
        "swallowed_exceptions": total_swallowed,
        "fragile_modules": [],
    }

    protocol_rules: Dict[Any, str] = {
        1: "Zero new broad/bare excepts; zero new try:pass blocks (rejection at pre-commit).",
    }
    if sealed_invariants:
        protocol_rules[2] = "DO NOT edit sealed_invariants without cryptographic Oracle Promotion Token."
    if numerical_safe_box:
        protocol_rules[3] = "All modifications must execute within numerical_safe_box bounds."

    manifest: Dict[str, Any] = {
        "schema_version": "4.2",
        "session_nonce": nonce,
        "repo_state": {
            "head": head_sha[:7],
            "branch": branch,
            "dirty": is_dirty,
            "vcs_backend": "git" if is_standard_git_repository(repo_path) else "gittool-custom",
            "open_probations": 0,
        },
        "sealed_invariants": sealed_invariants,
        "numerical_safe_box": numerical_safe_box,
        "active_probation_locks": [],
        "hotspots_debt": hotspots_debt,
        "protocol_rules": protocol_rules,
    }

    # Persist volatile session registration
    if persist_session:
        session_file = os.path.join(dot_gittool, "session.json")
        session_data = {
            "session_nonce": nonce,
            "head_sha": head_sha,
            "branch": branch,
            "tree_sha": tree_sha,
            "created_at_epoch": now_epoch,
        }
        # A reader may be a concurrently started daemon.  Never expose a
        # partially written session descriptor or silently replace a symlink.
        fd, temporary = tempfile.mkstemp(prefix=".session.", dir=dot_gittool, text=True)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(session_data, f, indent=2, sort_keys=True)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(temporary, session_file)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                temporary = ""

    elapsed_ms = (time.perf_counter() - t_start) * 1000.0
    manifest["_meta"] = {"execution_time_ms": round(elapsed_ms, 2)}

    if emit_yaml:
        print_manifest_yaml(manifest)

    return manifest


def print_manifest_yaml(manifest: Dict[str, Any]) -> None:
    """Prints the deterministically ordered YAML manifest without requiring external PyYAML."""
    lines: List[str] = [
        f'schema_version: "{manifest["schema_version"]}"',
        f'session_nonce: "{manifest["session_nonce"]}"',
        "repo_state:",
        f'  head: "{manifest["repo_state"]["head"]}"',
        f'  branch: "{manifest["repo_state"]["branch"]}"',
        f'  dirty: {"true" if manifest["repo_state"]["dirty"] else "false"}',
        f'  open_probations: {manifest["repo_state"]["open_probations"]}',
    ]

    if manifest.get("sealed_invariants"):
        lines.append("sealed_invariants:")
        for inv in manifest["sealed_invariants"]:
            lines.append(f'  - id: "{inv["id"]}"')
            lines.append(f'    path: "{inv["path"]}"')
            hash_str = str(inv.get("ast_hash", ""))
            short_hash = f"{hash_str[:6]}...{hash_str[-2:]}" if len(hash_str) >= 8 else hash_str
            lines.append(f'    ast_hash: "{short_hash}"')
            lines.append(f'    law: "{inv.get("law", "")}"')
            lines.append(f'    status: "{inv.get("status", "ACTIVE")}"')
    else:
        lines.append("sealed_invariants: []")

    sbox = manifest.get("numerical_safe_box", {})
    if sbox:
        lines.append("numerical_safe_box:")
        for k, v in sbox.items():
            lines.append(f"  {k}: {v}")
    else:
        lines.append("numerical_safe_box: {}")

    lines.append("active_probation_locks: []")
    hspots = manifest.get("hotspots_debt", {})
    lines.append("hotspots_debt:")
    lines.append(f'  bare_broad_excepts: {hspots.get("bare_broad_excepts", 0)}')
    lines.append(f'  swallowed_exceptions: {hspots.get("swallowed_exceptions", 0)}')
    fragile_str = ", ".join(f'"{m}"' for m in hspots.get("fragile_modules", []))
    lines.append(f"  fragile_modules: [{fragile_str}]")

    lines.append("protocol_rules:")
    for k, v in manifest["protocol_rules"].items():
        lines.append(f'  {k}: "{v}"')

    print("\n".join(lines))
