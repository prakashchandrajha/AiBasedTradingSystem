"""Session persistence store for GitTool v3.

Stores sessions in ``.git/gittool/sessions/<id>/`` with append-only
``events.ndjson`` for crash recovery, plus TTL-based garbage collection of
orphaned sessions.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


SESSIONS_DIR_NAME = "gittool"
SESSIONS_SUBDIR = "sessions"
DEFAULT_TTL_HOURS = 24


def _git_dir(project: str) -> Path:
    """Return the .git directory for the project."""
    try:
        out = subprocess.check_output(
            ["git", "-C", project, "rev-parse", "--git-dir"],
            text=True, stderr=subprocess.DEVNULL,
        ).strip()
        p = Path(out)
        if not p.is_absolute():
            p = Path(project) / p
        return p.resolve()
    except (subprocess.SubprocessError, OSError):
        return Path(project) / ".git"


def sessions_root(project: str) -> Path:
    """Return the sessions root directory: .git/gittool/sessions/."""
    return _git_dir(project) / SESSIONS_DIR_NAME / SESSIONS_SUBDIR


def session_path(project: str, session_id: str) -> Path:
    """Return the directory for a specific session."""
    return sessions_root(project) / session_id


def create_session_dir(project: str, session_id: str) -> Path:
    """Create a session directory and return its path."""
    sp = session_path(project, session_id)
    sp.mkdir(parents=True, exist_ok=True)
    (sp / "events.ndjson").touch()
    return sp


def write_session_state(project: str, session_id: str, state: dict[str, Any]) -> None:
    """Persist session state to .git/gittool/sessions/<id>/session.json."""
    sp = session_path(project, session_id)
    sp.mkdir(parents=True, exist_ok=True)
    with open(sp / "session.json", "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)


def read_session_state(project: str, session_id: str) -> dict[str, Any] | None:
    """Read session state from .git/gittool/sessions/<id>/session.json."""
    state_path = session_path(project, session_id) / "session.json"
    if not state_path.exists():
        return None
    try:
        with open(state_path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def append_event(project: str, session_id: str, event: dict[str, Any]) -> None:
    """Append an event to the session's events.ndjson."""
    sp = session_path(project, session_id)
    sp.mkdir(parents=True, exist_ok=True)
    try:
        with open(sp / "events.ndjson", "a", encoding="utf-8") as f:
            f.write(json.dumps(event, sort_keys=True) + "\n")
    except OSError:
        pass


def list_sessions(project: str) -> list[dict[str, Any]]:
    """List all sessions with metadata (id, created_at, last_event, state)."""
    root = sessions_root(project)
    if not root.exists():
        return []
    sessions: list[dict[str, Any]] = []
    for entry in root.iterdir():
        if not entry.is_dir():
            continue
        state = read_session_state(project, entry.name)
        if state is None:
            continue
        # Get last event time
        events_path = entry / "events.ndjson"
        last_event = None
        if events_path.exists():
            try:
                with open(events_path, encoding="utf-8") as f:
                    lines = f.readlines()
                    if lines:
                        last_event = json.loads(lines[-1]).get("ts")
            except (OSError, json.JSONDecodeError):
                pass
        sessions.append({
            "session_id": entry.name,
            "state": state.get("state", "UNKNOWN"),
            "created_at": state.get("created_at"),
            "last_event_ts": last_event,
            "intent": state.get("intent", ""),
        })
    return sorted(sessions, key=lambda s: s.get("last_event_ts") or 0, reverse=True)


def gc_stale_sessions(project: str, ttl_hours: int = DEFAULT_TTL_HOURS) -> list[str]:
    """Garbage-collect sessions older than ttl_hours.

    Returns list of removed session IDs.
    """
    root = sessions_root(project)
    if not root.exists():
        return []

    cutoff = datetime.now(timezone.utc) - timedelta(hours=ttl_hours)
    removed: list[str] = []

    for entry in root.iterdir():
        if not entry.is_dir():
            continue
        session_id = entry.name
        state = read_session_state(project, session_id)
        if state is None:
            # Orphaned directory without state - remove
            shutil.rmtree(entry, ignore_errors=True)
            removed.append(session_id)
            continue

        # Check last event time
        events_path = entry / "events.ndjson"
        last_event_ts = None
        if events_path.exists():
            try:
                with open(events_path, encoding="utf-8") as f:
                    lines = f.readlines()
                    if lines:
                        last_event_ts = json.loads(lines[-1]).get("ts")
            except (OSError, json.JSONDecodeError):
                pass

        if last_event_ts is None:
            # No events - check created_at
            created = state.get("created_at")
            if created:
                try:
                    created_dt = datetime.fromisoformat(created)
                    if created_dt < cutoff:
                        shutil.rmtree(entry, ignore_errors=True)
                        removed.append(session_id)
                except ValueError:
                    pass
        else:
            try:
                last_dt = datetime.fromtimestamp(last_event_ts, tz=timezone.utc)
                if last_dt < cutoff:
                    shutil.rmtree(entry, ignore_errors=True)
                    removed.append(session_id)
            except (ValueError, OSError):
                pass

    return removed


def create_worktree(project: str, session_id: str, base_branch: str = "HEAD") -> str | None:
    """Create a per-session git worktree for isolated editing.

    Returns the worktree path or None if creation failed.
    """
    wt_dir = _git_dir(project).parent / ".git" / "worktrees" / session_id
    try:
        subprocess.check_output(
            ["git", "-C", project, "worktree", "add", "--detach", str(wt_dir), base_branch],
            text=True, stderr=subprocess.DEVNULL,
        )
        return str(wt_dir)
    except (subprocess.SubprocessError, OSError):
        return None


def remove_worktree(worktree_path: str) -> bool:
    """Remove a per-session git worktree."""
    try:
        subprocess.check_output(
            ["git", "worktree", "remove", "--force", worktree_path],
            text=True, stderr=subprocess.DEVNULL,
        )
        return True
    except (subprocess.SubprocessError, OSError):
        return False


def session_age_hours(session: dict[str, Any]) -> float | None:
    """Return session age in hours, or None if unknown."""
    created = session.get("created_at")
    if not created:
        return None
    try:
        created_dt = datetime.fromisoformat(created)
        delta = datetime.now(timezone.utc) - created_dt
        return delta.total_seconds() / 3600.0
    except ValueError:
        return None
