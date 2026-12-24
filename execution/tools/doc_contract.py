#!/usr/bin/env python3
"""Doc contract — a phase doc must describe this repo, not someone's memory of it.

`doc_drift.py` protects the reason-code table. This check protects the rest of the
contract that `AGENTS.md` §5 and `00_START_HERE.md` promise:

  1. every `ai-docs/NN_*.md` carries every fixed-template section,
  2. every tool a doc names exists in `mcp_server.py` (or is a real function in this repo,
     so a code-path mention is allowed and a stale tool name is not),
  3. every file path a doc names exists in this repo.

`./run_trader.sh selftest` runs `--check`, and the test suite calls it too.

  python3 execution/doc_contract.py --check   # exit 1 on a broken section/tool/path
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Dict, List, Set, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DOCS_DIR = PROJECT_ROOT / "ai-docs"
MCP_SERVER = PROJECT_ROOT / "mcp_server.py"

# The router has its own shape (phase table + doc index) and is not a phase doc.
ROUTER_DOC = "00_START_HERE.md"

TEMPLATE_SECTIONS = (
    "Header",
    "Read first",
    "Objective",
    "Inputs & tools",
    "Rules",
    "Decision table",
    "Output",
    "Failure modes",
    "Exit criteria",
    "Handover",
    "Related",
)

TOOL_VERBS = (
    "get_",
    "log_",
    "arm_",
    "cancel_",
    "authorize_",
    "manage_",
    "inspect_",
    "query_",
    "list_",
    "audit_",
    "check_",
    "clear_",
    "run_",
)

PATH_SUFFIXES = (".md", ".py", ".sh", ".yaml", ".yml")
PATH_ROOTS = (
    "", "ai-docs/", "ai-docs/audit/", "scripts/",
    "execution/", "execution/core/", "execution/data/", "execution/analytics/",
    "execution/trade/", "execution/cockpit/", "execution/tools/", "simulator/", "modules/",
)

# Placeholders and expressions, not repo paths: `ai-docs/journal/YYYY-MM-DD.md`,
# `NN_*.md`, `sqrt(poll/bar)`, `exit_lots=lots//2`.
PATH_PLACEHOLDERS = ("YYYY", "NN_", "<", ">", "{", "}", "*", "...", "=", "(", ")", "₹")

HEADING_RE = re.compile(r"^##\s+(.+?)\s*$", re.M)
TOKEN_RE = re.compile(r"`([^`]+)`")
TOOL_RE = re.compile(r"@mcp\.tool\s*\n(?:async\s+)?def\s+(\w+)")
DEF_RE = re.compile(r"^\s*(?:async\s+)?def\s+(\w+)", re.M)
PATH_RE = re.compile(r"^[A-Za-z0-9_./-]+$")


def phase_docs() -> List[Path]:
    return sorted(p for p in DOCS_DIR.glob("[0-9][0-9]_*.md") if p.name != ROUTER_DOC)


def _section_names(text: str) -> List[str]:
    names = []
    for raw in HEADING_RE.findall(text):
        name = re.sub(r"^\d+\.\s*", "", raw).strip().lower()
        names.append(name)
    return names


def missing_sections(text: str) -> List[str]:
    """Template sections the doc does not carry (`Failure modes → codes` counts)."""
    names = _section_names(text)
    return [
        section
        for section in TEMPLATE_SECTIONS
        if not any(name == section.lower() or name.startswith(section.lower()) for name in names)
    ]


def registered_tools() -> Set[str]:
    try:
        return set(TOOL_RE.findall(MCP_SERVER.read_text(encoding="utf-8")))
    except OSError:
        return set()


def repo_functions() -> Set[str]:
    """Every `def` name in this repo, so a code-path mention is not a stale tool name."""
    names: Set[str] = set()
    patterns = ("*.py", "execution/**/*.py", "modules/**/*.py", "stock_scanner/**/*.py", "simulator/**/*.py", "tests/*.py")
    for pattern in patterns:
        for path in PROJECT_ROOT.glob(pattern):
            try:
                names.update(DEF_RE.findall(path.read_text(encoding="utf-8")))
            except OSError:
                continue
    return names


def tool_mentions(text: str) -> Set[str]:
    return {
        token
        for token in TOKEN_RE.findall(text)
        if re.fullmatch(r"[a-z][a-z0-9_]*", token) and token.startswith(TOOL_VERBS)
    }


def unknown_tools(text: str, tools: Set[str], functions: Set[str]) -> List[str]:
    return sorted(t for t in tool_mentions(text) if t not in tools and t not in functions)


def path_mentions(text: str) -> Set[str]:
    out = set()
    for token in TOKEN_RE.findall(text):
        if not PATH_RE.match(token) or not token.endswith(PATH_SUFFIXES):
            continue
        if any(marker in token for marker in PATH_PLACEHOLDERS):
            continue
        out.add(token)
    return out


def _path_exists(token: str) -> bool:
    return any((PROJECT_ROOT / (root + token)).is_file() for root in PATH_ROOTS)


def missing_paths(text: str) -> List[str]:
    return sorted(token for token in path_mentions(text) if not _path_exists(token))


def audit() -> List[Tuple[str, str, List[str]]]:
    """(doc, category, problems) for every phase doc. Empty list means the contract holds."""
    tools = registered_tools()
    functions = repo_functions()
    problems: List[Tuple[str, str, List[str]]] = []
    for doc in phase_docs():
        try:
            text = doc.read_text(encoding="utf-8")
        except OSError as exc:
            problems.append((doc.name, "unreadable", [str(exc)]))
            continue
        for category, found in (
            ("missing template section", missing_sections(text)),
            ("unknown tool", unknown_tools(text, tools, functions)),
            ("missing file path", missing_paths(text)),
        ):
            if found:
                problems.append((doc.name, category, found))
    return problems


def check() -> int:
    problems = audit()
    total_docs = len(phase_docs())
    print(
        f"doc-contract: {total_docs} phase docs, {len(registered_tools())} MCP tools registered"
    )
    for doc, category, found in problems:
        print(f"  FAIL {doc}: {category}: {', '.join(found)}")
    if problems:
        print("Fix the doc (or the code it describes); a doc that describes an old repo is a bug.")
        return 1
    print("doc-contract OK")
    return 0


def main(argv: List[str] | None = None) -> int:  # pragma: no cover
    parser = argparse.ArgumentParser(description="ai-docs section / tool / path contract check")
    parser.add_argument("--check", action="store_true", help="Fail on a broken contract")
    parser.parse_args(argv)
    return check()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
