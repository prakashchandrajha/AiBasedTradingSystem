"""Deterministic explain mode for GitTool v3.

Provides structured data + plain-English narration for errors, symbols, sessions,
and diffs without requiring external LLM dependencies.
"""
from __future__ import annotations

import json
import subprocess
import sys
from typing import Any, Literal
from pydantic import BaseModel

from gittool.report import emit_envelope
from gittool.schema.commands import ExplainData
from gittool.schema.errors import ErrorCode, get_error_def


def _estimate_tokens(text: str) -> int:
    """Estimate token count for a string.

    Tries tiktoken if available; falls back to a conservative 3.5 chars/token
    heuristic with a 10 percent safety margin.
    """
    try:
        import tiktoken  # type: ignore
        enc = tiktoken.get_encoding("cl100k_base")
        return len(enc.encode(text))
    except Exception:
        return int(len(text) / 3.5 * 1.1) + 1


def _session_id(sess: Any) -> str:
    """Derive a stable session id from session_dir or base tree hash."""
    h0 = getattr(sess, "h0", None) or ""
    if h0:
        return f"s_{h0[:12]}"
    sd = getattr(sess, "session_dir", "") or ""
    return f"s_{abs(hash(sd)) & 0xFFFFFFFF:08x}"


def _modified_files(sess: Any) -> list[str]:
    """Return repo-relative modified files for the session, best effort."""
    mf = getattr(sess, "modified_files", None)
    if mf is not None:
        return list(mf)
    # Fallback: diff snapshot vs current tree
    try:
        import subprocess
        h0 = getattr(sess, "h0", None)
        proj = getattr(sess, "project", None)
        if h0 and proj:
            out = subprocess.check_output(
                ["git", "-C", str(proj), "diff-tree", "-r", "--name-only", "--no-commit-id", h0, "HEAD"],
                text=True, stderr=subprocess.DEVNULL,
            )
            return [l.strip() for l in out.splitlines() if l.strip()]
    except Exception:
        pass
    return []


def explain_error(error_code_str: str, budget: int = 300) -> tuple[ExplainData, list[dict[str, str]]]:
    """Explains a known error code deterministically from error specifications."""
    edef = get_error_def(error_code_str)

    plain = (
        f"GitTool Error {edef.code} ({edef.title}):\n"
        f"Classification: {edef.error_class}\n"
        f"Description: {edef.description}\n"
        f"Prescriptive Hint: {edef.hint}"
    )

    next_steps: list[dict[str, str]] = []
    if edef.default_next_cmd:
        next_steps.append({"cmd": edef.default_next_cmd, "why": edef.hint})

    data = ExplainData(
        target=edef.code,
        kind="error",
        what_changed=[],
        why={"source": "none", "text": "Error explanation derived from error registry"},
        blast_radius={},
        risk="high" if edef.error_class == "gate" else "medium",
        plain=plain,
    )
    return data, next_steps


def explain_session(engine: Any, budget: int = 300) -> tuple[ExplainData, list[dict[str, str]]]:
    """Explains current session status, intent, and unverified diffs."""
    sess = getattr(engine, "session", None)
    if not sess:
        return explain_error("E_NO_SESSION", budget)

    sess_id = _session_id(sess)
    intent_text = getattr(sess, "intent", "Unstated") or "Unstated"
    base_tree = getattr(sess, "h0", None) or "none"
    modified = _modified_files(sess)

    plain = (
        f"Session {sess_id} is in state [{getattr(sess, 'state', 'UNKNOWN')}].\n"
        f"Intent: {intent_text}\n"
        f"Base Tree OID: {base_tree[:8] if base_tree != 'none' else 'none'}\n"
        f"Modified Files: {len(modified)} files touched."
    )

    state = getattr(sess, "state", "BEGUN")
    next_cmd = "gittool edit-ack" if state in ("BEGUN", "EDITING") else "gittool verify --incremental"
    next_steps = [{"cmd": next_cmd, "why": f"Transition from current {state} state"}]

    data = ExplainData(
        target=sess_id,
        kind="session",
        what_changed=[{"file": f, "change": "modified"} for f in modified],
        why={"source": "intent", "text": intent_text},
        blast_radius={"modified_files_count": len(modified)},
        risk="low" if state == "VERIFIED" else "medium",
        plain=plain,
    )
    return data, next_steps


def explain_diff(
    diff_range: str, budget: int = 300, project: str | None = None
) -> tuple[ExplainData, list[dict[str, str]]]:
    """Narrate changes between two refs in plain English.

    Uses git diff to list changed files and summarizes each change.
    Returns structured ExplainData with kind="diff".
    """
    root = project or "."
    try:
        out = subprocess.check_output(
            ["git", "-C", str(root), "diff", "--stat", diff_range],
            text=True, stderr=subprocess.DEVNULL,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        return explain_error("E_DIFF_FAILED", budget)

    if not out.strip():
        plain = f"No changes found in diff range '{diff_range}'."
        data = ExplainData(
            target=diff_range,
            kind="diff",
            what_changed=[],
            why={"source": "git", "text": f"Diff {diff_range} produced no changes"},
            blast_radius={},
            risk="low",
            plain=plain,
        )
        return data, [{"cmd": "gittool status", "why": "check current session state"}]

    # Parse --stat output: lines like " file.py | 10 ++++------"
    changed_files: list[dict[str, str]] = []
    total_insertions = 0
    total_deletions = 0
    for line in out.strip().splitlines():
        line = line.strip()
        if not line or line.startswith(" "):
            continue
        # Parse: path | N ++--
        parts = line.split("|")
        if len(parts) < 2:
            continue
        path = parts[0].strip()
        stats = parts[1].strip()
        insertions = stats.count("+")
        deletions = stats.count("-")
        total_insertions += insertions
        total_deletions += deletions
        changed_files.append({
            "file": path,
            "insertions": insertions,
            "deletions": deletions,
            "stats": stats,
        })

    # Get actual diff content for the top changed files (bounded by budget)
    diff_details: list[str] = []
    for cf in changed_files[:5]:
        try:
            diff_out = subprocess.check_output(
                ["git", "-C", str(root), "diff", diff_range, "--", cf["file"]],
                text=True, stderr=subprocess.DEVNULL,
            )
            if diff_out.strip():
                diff_details.append(f"### {cf['file']}\n{diff_out[:500]}")
        except (subprocess.SubprocessError, OSError):
            pass

    detail_text = "\n".join(diff_details)
    detail_tokens = _estimate_tokens(detail_text)

    lines = [
        f"Diff {diff_range}: {len(changed_files)} file(s) changed, "
        f"+{total_insertions}/-{total_deletions} lines.",
    ]
    if diff_details:
        lines.append("\nKey changes:")
        lines.append(detail_text[:1000])

    plain = "\n".join(lines)

    data = ExplainData(
        target=diff_range,
        kind="diff",
        what_changed=[{"file": cf["file"], "change": "modified", "insertions": cf["insertions"], "deletions": cf["deletions"]} for cf in changed_files],
        why={"source": "git", "text": f"Diff analysis of {diff_range}"},
        blast_radius={"files_changed": len(changed_files), "insertions": total_insertions, "deletions": total_deletions},
        risk="high" if total_insertions + total_deletions > 100 else "medium" if changed_files else "low",
        plain=plain,
    )
    next_steps = [{"cmd": f"gittool context {changed_files[0]['file']}", "why": "inspect first changed symbol"}]
    return data, next_steps


def handle_explain(
    target: str | None = None,
    error_code: str | None = None,
    budget: int = 300,
    diff: str | None = None,
    as_json: bool = True,
    engine: Any = None,
    project: str | None = None,
) -> int:
    """CLI handler for `gittool explain`."""
    if error_code:
        data, next_steps = explain_error(error_code, budget=budget)
    elif target and (target.startswith("E_") or target in ErrorCode.__members__):
        data, next_steps = explain_error(target, budget=budget)
    elif diff:
        data, next_steps = explain_diff(diff, budget=budget, project=project)
    elif target in ("--session", "session", None):
        data, next_steps = explain_session(engine, budget=budget)
    else:
        # Fallback to symbol or target string
        data = ExplainData(
            target=target or "unknown",
            kind="symbol",
            what_changed=[],
            why={"source": "none", "text": "Target inspection"},
            blast_radius={},
            risk="low",
            plain=f"Target {target} inspection recorded.",
        )
        next_steps = [{"cmd": f"gittool context {target}", "why": "inspect symbol contract"}]

    used_tokens = _estimate_tokens(data.plain)
    degraded = used_tokens > budget
    if as_json:
        out = emit_envelope(
            cmd_name="explain",
            data=data.model_dump(),
            verdict="pass",
            next_steps=next_steps,
            budget={"used": used_tokens, "limit": budget, "degraded": degraded},
        )
        print(out)
    else:
        print(data.plain)
        if next_steps:
            print("\nRecommended Next Action:")
            for n in next_steps:
                print(f"  ➜ {n['cmd']} ({n['why']})")
    return 0
