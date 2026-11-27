"""Git notes manager for out-of-band institutional metadata and atomic CAS reference updates."""

from __future__ import annotations

import json
import os
import subprocess
from typing import Any, Dict, List, Optional, Union

VAULT_CERTS_REF = "refs/notes/vault/certs"
VAULT_RECEIPTS_REF = "refs/notes/vault/receipts"
VAULT_SZZ_REF = "refs/notes/vault/szz"
VAULT_LESSONS_REF = "refs/notes/vault/lessons"

ALL_VAULT_REFS = [
    VAULT_CERTS_REF,
    VAULT_RECEIPTS_REF,
    VAULT_SZZ_REF,
    VAULT_LESSONS_REF,
]


def configure_vault_notes(repo_path: str = ".") -> None:
    """Configures Git repository settings for persistent notes preservation across rewrites and rebases."""
    repo_path = os.path.abspath(repo_path)
    subprocess.run(
        ["git", "config", "notes.rewriteMode", "concatenate"],
        cwd=repo_path,
        check=True,
    )
    subprocess.run(
        ["git", "config", "notes.rebase.rewrite", "true"],
        cwd=repo_path,
        check=True,
    )
    subprocess.run(
        ["git", "config", "notes.amend.rewrite", "true"],
        cwd=repo_path,
        check=True,
    )
    for ref in ALL_VAULT_REFS:
        # Check if already present to avoid duplicate entries
        existing = subprocess.run(
            ["git", "config", "--get-all", "notes.rewriteRef"],
            cwd=repo_path,
            capture_output=True,
            text=True,
        ).stdout.splitlines()
        if ref not in existing:
            subprocess.run(
                ["git", "config", "--add", "notes.rewriteRef", ref],
                cwd=repo_path,
                check=True,
            )


def atomic_ref_update(
    ref_name: str,
    new_sha: str,
    old_sha: str,
    repo_path: str = ".",
) -> None:
    """Executes atomic reference transaction using NUL-delimited binary protocol.

    If old_sha does not match the actual current ref SHA, the transaction aborts instantly.
    """
    payload = f"update {ref_name}\0{new_sha}\0{old_sha}\0".encode("utf-8")
    proc = subprocess.Popen(
        ["git", "update-ref", "--stdin", "-z"],
        cwd=repo_path,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    _, stderr = proc.communicate(input=payload)
    if proc.returncode != 0:
        raise RuntimeError(
            f"Atomic reference update failed for {ref_name}: {stderr.decode('utf-8', errors='replace')}"
        )


def add_vault_note(
    ref_name: str,
    target_object_sha: str,
    payload: Dict[str, Any],
    repo_path: str = ".",
    force: bool = True,
) -> None:
    """Appends or sets single-line compact JSON metadata to a git note.

    Single-line JSON ensures strict compatibility with the cat_sort_uniq automated merge strategy.
    """
    compact_json = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    cmd = ["git", "notes", f"--ref={ref_name}", "add"]
    if force:
        cmd.append("-f")
    cmd.extend(["-m", compact_json, target_object_sha])

    proc = subprocess.run(
        cmd,
        cwd=repo_path,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Failed to add note on {target_object_sha}: {proc.stderr}")


def show_vault_notes(
    ref_name: str,
    target_object_sha: str,
    repo_path: str = ".",
) -> List[Dict[str, Any]]:
    """Retrieves and parses all JSON metadata records attached to the specified object SHA."""
    proc = subprocess.run(
        ["git", "notes", f"--ref={ref_name}", "show", target_object_sha],
        cwd=repo_path,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return []

    records: List[Dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            # Fallback for plain text annotations
            records.append({"raw_text": line})
    return records


def merge_vault_notes(
    local_ref_name: str,
    remote_ref_name: str,
    strategy: str = "cat_sort_uniq",
    repo_path: str = ".",
) -> None:
    """Merges notes from remote_ref into local_ref using deterministic merge strategy."""
    proc = subprocess.run(
        ["git", "notes", f"--ref={local_ref_name}", "merge", f"-s", strategy, remote_ref_name],
        cwd=repo_path,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Notes merge failed ({local_ref_name} <- {remote_ref_name}): {proc.stderr}")
