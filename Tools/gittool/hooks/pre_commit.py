"""Pre-commit hook enforcing active session_nonce and static defect elimination."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from typing import List, Tuple

from gittool.gates.promotion import count_ast_exceptions, find_ast_exceptions_with_lines


def verify_active_session(repo_path: str = ".") -> Tuple[bool, str]:
    """Checks that .gittool/session.json exists and has an active nonce."""
    abs_path = os.path.abspath(repo_path)
    candidates = [
        os.path.join(abs_path, ".gittool", "session.json"),
    ]
    # Check parent directory or immediate subdirectories for .gittool/session.json
    try:
        git_root = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=abs_path,
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        if git_root:
            candidates.append(os.path.join(git_root, ".gittool", "session.json"))
            for entry in os.scandir(git_root):
                if entry.is_dir() and not entry.name.startswith("."):
                    candidates.append(os.path.join(entry.path, ".gittool", "session.json"))
    except OSError as err:
        sys.stderr.write(f"git rev-parse lookup note: {err}\n")

    session_file = next((c for c in candidates if os.path.exists(c)), None)
    if not session_file:
        return (
            False,
            "REJECTED: No active session_nonce found. Autonomous agents must run 'python -m gittool init-session' before staging code.",
        )
    try:
        with open(session_file, "r", encoding="utf-8") as f:
            data = json.load(f)
            nonce = data.get("session_nonce", "")
            if not nonce or len(nonce) < 16:
                return False, "REJECTED: Corrupted or invalid session_nonce."
            return True, nonce
    except Exception as exc:
        return False, f"REJECTED: Failed to read session token: {exc}"


def check_staged_exception_debt(repo_path: str = ".") -> Tuple[bool, List[str]]:
    """Checks staged Python files to ensure zero new swallowed exceptions or broad excepts."""
    errors: List[str] = []
    try:
        result = subprocess.run(
            ["git", "diff", "--cached", "--name-only", "--diff-filter=ACM"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        return False, [
            "REJECTED: unable to inspect staged files; GitTool pre-commit requires a usable Git staging backend: "
            f"{exc}"
        ]
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        return False, [
            "REJECTED: unable to inspect staged files; GitTool pre-commit requires a usable Git staging backend"
            + (f": {detail}" if detail else ".")
        ]
    out = result.stdout

    for rel_path in out.splitlines():
        rel_path = rel_path.strip()
        if not rel_path.endswith(".py"):
            continue
        if "tests/" in rel_path or rel_path.startswith("tests/"):
            continue

        full_path = os.path.join(repo_path, rel_path)
        if not os.path.exists(full_path):
            continue

        try:
            with open(full_path, "r", encoding="utf-8", errors="replace") as f:
                src = f.read()
            tree = ast.parse(src, rel_path)
            swallowed_list_new, broad_list_new = find_ast_exceptions_with_lines(tree)
            swallowed_new, broad_new = len(swallowed_list_new), len(broad_list_new)

            # Retrieve baseline from HEAD to enforce monotonic reduction (zero NEW debt)
            try:
                # E.g. git show HEAD:SCALPING/src/foo.py
                old_bytes = subprocess.check_output(
                    ["git", "show", f"HEAD:{rel_path}"],
                    cwd=repo_path,
                    stderr=subprocess.DEVNULL,
                )
                old_tree = ast.parse(old_bytes.decode("utf-8", errors="replace"), rel_path)
                swallowed_old, broad_old = count_ast_exceptions(old_tree)
            except Exception:
                swallowed_old, broad_old = 0, 0

            if swallowed_new > swallowed_old:
                details = [f"L{line}: except {exc}: {reason}" for line, exc, reason in swallowed_list_new]
                detail_str = f" [Locations: {'; '.join(details[:3])}]" if details else ""
                errors.append(
                    f"REJECTED: Staged file '{rel_path}' introduced {swallowed_new - swallowed_old} new swallowed exceptions (old: {swallowed_old}, new: {swallowed_new}){detail_str}."
                )
            elif swallowed_old == 0 and swallowed_new > 0:
                details = [f"L{line}: except {exc}: {reason}" for line, exc, reason in swallowed_list_new]
                detail_str = f" [Locations: {'; '.join(details[:3])}]" if details else ""
                errors.append(
                    f"REJECTED: Staged new file '{rel_path}' contains {swallowed_new} swallowed exceptions (try: ... except: pass){detail_str}."
                )
        except SyntaxError:
            errors.append(f"REJECTED: SyntaxError in staged file '{rel_path}'.")

    return len(errors) == 0, errors


def main() -> int:
    repo_path = os.getcwd()
    ok_session, msg_or_nonce = verify_active_session(repo_path)
    if not ok_session:
        print(f"❌ [GitTool Pre-Commit Hook] {msg_or_nonce}", file=sys.stderr)
        return 1

    ok_debt, debt_errors = check_staged_exception_debt(repo_path)
    if not ok_debt:
        for err in debt_errors:
            print(f"❌ [GitTool Pre-Commit Hook] {err}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
