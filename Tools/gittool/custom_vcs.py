"""VCS boundary for standard Git and GitTool-only workspaces.

GitTool can run in a downloaded workspace whose ``.git`` directory contains
only GitTool state.  This module keeps that mode explicit: it never presents a
synthetic identifier as a native Git object, and it fails closed when a custom
revision has no recorded tree.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass
from typing import Any

from gittool.memory.ledger import EventLedger
from gittool.snapshot import SnapshotError, tree_hash

logger = logging.getLogger(__name__)


CUSTOM_BACKEND = "gittool-custom"
CUSTOM_SESSION_REL = os.path.join(".gittool", "session.json")


class CustomVcsError(RuntimeError):
    """Raised when a custom GitTool operation lacks trustworthy evidence."""


@dataclass(frozen=True)
class CustomRevision:
    """A ledger-backed revision receipt, not a native Git commit object."""

    revision: str
    commit_sha: str
    tree_sha: str
    parent_shas: tuple[str, ...]
    message: str
    event_type: str
    signed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": CUSTOM_BACKEND,
            "rev": self.revision,
            "commit_sha": self.commit_sha,
            "tree": self.tree_sha,
            "parents": list(self.parent_shas),
            "message": self.message,
            "event_type": self.event_type,
            "signed": self.signed,
            "verified": True,
        }

    def as_proof_ref(self) -> Any:
        """Return typed ProofRef representing this verified custom revision receipt."""
        from gittool.epistemic.model import ProofID, ProofRef, TreeOID, canonical_digest

        payload = self.to_dict()
        digest = canonical_digest(payload)
        canonical_src = f"{self.tree_sha}:LEDGER:{self.revision}:{digest}"
        proof_id = ProofID(hashlib.sha256(canonical_src.encode("utf-8")).hexdigest())
        return ProofRef(
            proof_id=proof_id,
            tree=TreeOID(self.tree_sha),
            kind="LEDGER",
            source=f"custom_vcs:{self.revision}",
            digest=digest,
            created_ns=int(time.time() * 1_000_000_000),
            expires_ns=None,
        )



def is_standard_git_repository(repo_path: str) -> bool:
    """Return whether *repo_path* has a usable standard Git directory."""
    try:
        subprocess.check_output(
            ["git", "-C", os.path.abspath(repo_path), "rev-parse", "--git-dir"],
            text=True,
            stderr=subprocess.PIPE,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        logger.debug("Not a standard Git repository %s: %s", repo_path, exc)
        return False
    return True


def custom_tree_sha(repo_path: str) -> str:
    """Return the namespaced tree identity used by a custom workspace."""
    fingerprint = tree_hash(os.path.abspath(repo_path), all_files=True)
    return hashlib.sha1(
        f"gittool-custom-tree\0{fingerprint}".encode("utf-8")
    ).hexdigest()


def custom_session_path(repo_path: str) -> str:
    return os.path.join(os.path.abspath(repo_path), CUSTOM_SESSION_REL)


def load_custom_session(repo_path: str, *, required: bool = False) -> dict[str, Any]:
    """Read the small custom-workspace session descriptor safely."""
    path = custom_session_path(repo_path)
    if not os.path.exists(path):
        if required:
            raise CustomVcsError(
                "custom workspace has no session baseline; run 'python -m gittool init-session' first"
            )
        return {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, UnicodeError, TypeError, ValueError) as exc:
        raise CustomVcsError(f"cannot read custom GitTool session: {path}") from exc
    if not isinstance(data, dict):
        raise CustomVcsError(f"custom GitTool session is not an object: {path}")
    return data


def _write_custom_session(repo_path: str, data: dict[str, Any]) -> None:
    path = custom_session_path(repo_path)
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".session.", dir=directory, text=True)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    finally:
        try:
            os.unlink(temp_path)
        except FileNotFoundError as exc:
            logger.debug("Temp session path already unlinked %s: %s", temp_path, exc)


def assert_trusted_begin_baseline(repo_path: str) -> None:
    """Reject edits that predate a GitTool session baseline.

    Standard Git workspaces must be clean (apart from GitTool's own state).
    Custom workspaces must have a persisted ``init-session`` tree identity and
    the current tree must still match it.  This prevents a session created
    after an edit from falsely reporting ``NO_CHANGE``.
    """
    repo_path = os.path.abspath(repo_path)
    if is_standard_git_repository(repo_path):
        try:
            status = subprocess.check_output(
                [
                    "git",
                    "-C",
                    repo_path,
                    "status",
                    "--porcelain",
                    "--untracked-files=all",
                    "--",
                    ".",
                    ":(exclude).gittool/**",
                    ":(exclude)scratch/**",
                    ":(exclude)logs/**",
                    ":(exclude)data/**",
                    ":(exclude)runtime/**",
                    ":(exclude).gemini/**",
                ],
                text=True,
                stderr=subprocess.PIPE,
            ).strip()
        except (OSError, subprocess.CalledProcessError) as exc:
            raise SnapshotError(
                "cannot establish a standard Git baseline before begin; refusing to continue"
            ) from exc
        if status:
            raise SnapshotError(
                "workspace has changes before begin; commit/revert them or run begin from a clean baseline"
            )
        return

    custom_marker = os.path.isdir(os.path.join(repo_path, ".gittool")) or os.path.isdir(
        os.path.join(repo_path, ".git", "gittool")
    )
    if not custom_marker:
        # Temporary/downloaded trees without any VCS marker are valid isolated
        # analysis roots; the session snapshot itself is their first baseline.
        return

    session = load_custom_session(repo_path, required=True)
    expected = str(session.get("tree_sha", ""))
    if not expected:
        raise SnapshotError(
            "custom GitTool session has no trusted tree baseline; rerun init-session"
        )
    current = custom_tree_sha(repo_path)
    if current != expected:
        raise SnapshotError(
            "workspace changed since init-session baseline; begin refused to avoid false NO_CHANGE evidence"
        )


def _ledger_events(repo_path: str) -> tuple[EventLedger, list[Any]]:
    ledger = EventLedger(os.path.join(os.path.abspath(repo_path), ".gittool", "events.jsonl"))
    intact, reason = ledger.verify_integrity()
    if not intact:
        raise CustomVcsError(f"custom GitTool ledger integrity failure: {reason}")
    events = [event for event, _ in ledger.read_events(0)]
    return ledger, events


def resolve_custom_revision(repo_path: str, revision: str) -> CustomRevision:
    """Resolve an exact or unambiguous prefix from the custom ledger."""
    repo_path = os.path.abspath(repo_path)
    session = load_custom_session(repo_path, required=True)
    _, events = _ledger_events(repo_path)
    revision = str(revision).strip().lower()
    if not revision:
        raise CustomVcsError("custom revision must not be empty")

    matches = [
        event
        for event in events
        if isinstance(event.commit_sha, str)
        and event.commit_sha.lower().startswith(revision)
    ]
    commit_ids = {event.commit_sha.lower() for event in matches}
    if not matches:
        raise CustomVcsError(f"custom revision '{revision}' was not found in the GitTool ledger")
    if len(commit_ids) > 1:
        raise CustomVcsError(f"custom revision '{revision}' is ambiguous")

    event = matches[-1]
    certificate = event.certificate_snapshot or {}
    tree_sha = str(certificate.get("tree_sha", ""))
    if not tree_sha and event.commit_sha == session.get("head_sha"):
        # Older ledger events did not persist a tree receipt.  The current
        # session descriptor is usable only for its current head, never for an
        # arbitrary historical commit.
        tree_sha = str(session.get("tree_sha", ""))
    if not tree_sha:
        raise CustomVcsError(
            f"custom revision '{revision}' has no recorded tree receipt; refusing to invent one"
        )

    message = str(certificate.get("message") or event.qualified_name or "")
    return CustomRevision(
        revision=revision,
        commit_sha=event.commit_sha,
        tree_sha=tree_sha,
        parent_shas=tuple(event.parent_shas),
        message=message,
        event_type=event.event_type,
        signed=bool(event.ed25519_sig),
    )


def commit_custom_workspace(repo_path: str, message: str) -> dict[str, Any]:
    """Record the current eligible tree as a content-addressed custom commit."""
    repo_path = os.path.abspath(repo_path)
    message = str(message or "").strip()
    if not message:
        raise CustomVcsError("custom commit message must not be empty")

    session = load_custom_session(repo_path, required=True)
    ledger, events = _ledger_events(repo_path)
    current_tree = custom_tree_sha(repo_path)
    previous_tree = str(session.get("tree_sha", ""))
    if previous_tree and current_tree == previous_tree:
        raise CustomVcsError("no changes since the current custom GitTool baseline")

    parent = str(session.get("head_sha", ""))
    parents = [parent] if parent else []
    commit_sha = hashlib.sha1(
        f"gittool-custom-commit\0{parent}\0{current_tree}\0{message}".encode("utf-8")
    ).hexdigest()
    if any(event.commit_sha == commit_sha for event in events):
        raise CustomVcsError(f"custom commit already exists: {commit_sha}")

    event = ledger.append_event(
        event_type="CUSTOM_COMMIT",
        commit_sha=commit_sha,
        parent_shas=parents,
        symbol_lineage_id="gittool:commit",
        qualified_name=message,
        witness_state="VERIFIED",
        regressed_count=0,
        exception_debt_delta={"bare": 0, "broad": 0, "swallowed": 0},
        certificate_snapshot={
            "backend": CUSTOM_BACKEND,
            "tree_sha": current_tree,
            "message": message,
            "session_nonce": str(session.get("session_nonce", "")),
        },
    )

    updated = dict(session)
    updated.update(
        {
            "head_sha": commit_sha,
            "tree_sha": current_tree,
            "updated_at_epoch": int(time.time()),
        }
    )
    _write_custom_session(repo_path, updated)
    return {
        "backend": CUSTOM_BACKEND,
        "commit_sha": commit_sha,
        "parent_shas": parents,
        "tree_sha": current_tree,
        "message": message,
        "event_type": event.event_type,
        "seq_no": event.seq_no,
    }
