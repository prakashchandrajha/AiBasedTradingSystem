"""Generator and validator for AGENTS.md usage contracts in GitTool v3."""
from __future__ import annotations

import os
import sys
from pathlib import Path

from gittool.registry import generate_agents_md


def render_agents_md(repo_root: Path | str | None = None) -> str:
    """Renders AGENTS.md combining optional prelude and command registry."""
    root = Path(repo_root or os.getcwd()).resolve()
    prelude_path = root / "docs" / "agent_prelude.md"
    if not prelude_path.exists() and (root / "desk" / "docs" / "agent_prelude.md").exists():
        prelude_path = root / "desk" / "docs" / "agent_prelude.md"
    prelude_text = ""
    if prelude_path.exists():
        try:
            prelude_text = prelude_path.read_text(encoding="utf-8").strip() + "\n\n"
        except OSError:
            pass

    body = generate_agents_md()
    if prelude_text:
        return f"{prelude_text}{body}"
    return body


def run_agents_md_cli(args: list[str], repo_root: Path | str | None = None) -> int:
    """CLI handler for `gittool agents-md [--write] [--check]`."""
    root = Path(repo_root or os.getcwd()).resolve()
    target_path = root / "AGENTS.md"
    if not target_path.exists() and (root / "desk" / "AGENTS.md").exists():
        target_path = root / "desk" / "AGENTS.md"

    rendered = render_agents_md(root)

    if "--write" in args:
        target_path.write_text(rendered, encoding="utf-8")
        print(f"✅ AGENTS.md successfully generated at {target_path}")
        return 0

    if "--check" in args:
        if not target_path.exists():
            print("❌ AGENTS.md does not exist. Run 'gittool agents-md --write'", file=sys.stderr)
            return 1
        existing = target_path.read_text(encoding="utf-8")
        if existing.strip() != rendered.strip():
            print("❌ AGENTS.md is out of date with Command Registry! Run 'gittool agents-md --write' to sync.", file=sys.stderr)
            return 1
        print("✅ AGENTS.md is in sync with Command Registry.")
        return 0

    # Default: print to stdout
    print(rendered)
    return 0
