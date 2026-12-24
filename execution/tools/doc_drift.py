#!/usr/bin/env python3
"""Doc drift — every reason code the code emits must be in the failures doc.

If an agent meets an undocumented code it cannot know what to do next, and the failure
doc slowly stops describing the system. `./run_trader.sh selftest` runs `--check`.

  python3 execution/doc_drift.py --check   # exit 1 on a code missing from the doc
  python3 execution/doc_drift.py --emit    # markdown rows for a new code

Three ways a code is emitted, all scanned:

  1. a quoted literal on a line that talks about a reason/alert/rule/exit,
  2. an f-string prefix (`f"SAFE_MODE_EXIT_COOLDOWN:{minutes}m"` → `SAFE_MODE_EXIT_COOLDOWN`),
  3. a module-level constant that names a code (`..._CODE` / `..._REASON` = "<code>").

Prefix matching is one-directional: a *documented* prefix in `DYNAMIC_SUFFIX_PREFIXES` may
cover a longer dynamic suffix. The reverse — an emitted code that merely starts with a
documented one — is never allowed, because that is exactly how a truncated or misspelled
code used to hide.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Iterable, List, Set

EXECUTION_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = EXECUTION_DIR.parent
DOC_PATH = PROJECT_ROOT / "ai-docs" / "04_execution_failures.md"

SOURCES = [
    *(EXECUTION_DIR.rglob("*.py")),
    PROJECT_ROOT / "mcp_server.py",
]

# A quoted ALL_CAPS token with at least one underscore, on a line that talks about a
# reason/alert/rule/exit. Bare status words are not codes.
CODE_RE = re.compile(r'"([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)"')
# An f-string's static prefix is its leading ALL_CAPS run, before the first substituted tail
# (`f"SAFE_MODE_EXIT_COOLDOWN:{minutes}m"` → `SAFE_MODE_EXIT_COOLDOWN`). Requiring the run to
# lead the string keeps `{POLICY_PATH}` substitutions out, so build a code as a leading prefix.
FSTRING_CODE_RE = re.compile(r'f"([A-Z][A-Z0-9_]*[A-Z0-9])')
# A module-level constant that holds a code: SOMETHING_CODE = "ORDER_REJECTION_STREAK".
CONSTANT_CODE_RE = re.compile(
    r'^([A-Z][A-Z0-9_]*(?:CODE|REASON)[A-Z0-9_]*)\s*(?::[^=]+)?=\s*'
    r'"([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)"\s*$'
)
HINTS = ("reason", "alert", "rule", "exit_code", "reason_code", "status")
NOT_CODES = {
    "EXTERNAL_CIO_ONLY",
    "PAPER_ONLY",
    "LONG_DELTA",
    "SHORT_DELTA",
}

# Documented prefixes that may cover a longer dynamic suffix, e.g. a code followed by
# `:<detail>` or `_<contract>`. Small and explicit on purpose: a code may only be covered
# in this direction, and only for the prefixes listed here.
DYNAMIC_SUFFIX_PREFIXES = frozenset(
    {
        "SAFE_MODE_ACTIVE",
        "SAFE_MODE_EXIT_COOLDOWN",
    }
)


def collect_codes(paths: Iterable[Path] = SOURCES) -> Set[str]:
    codes: Set[str] = set()
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            low = line.lower()
            if any(hint in low for hint in HINTS):
                codes.update(CODE_RE.findall(line))
            # Codes assembled by an f-string were invisible to the quoted-token scan.
            for token in FSTRING_CODE_RE.findall(line):
                if "_" in token:
                    codes.add(token)
            const = CONSTANT_CODE_RE.match(line)
            if const:
                codes.add(const.group(2))
    return {code for code in codes if code not in NOT_CODES}


def documented_codes(path: Path = DOC_PATH) -> Set[str]:
    """Reads the `| CODE | ...` rows of the reason-code table."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return set()
    codes: Set[str] = set()
    in_table = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("## "):
            in_table = "reason code" in stripped.lower()
            continue
        if not in_table or not stripped.startswith("|"):
            continue
        first = stripped.split("|")[1] if len(stripped.split("|")) > 1 else ""
        token = first.strip().strip("`").strip()
        if token and token.upper() == token and token not in ("CODE",) and "_" in token:
            codes.add(token)
    return codes


def _covered(code: str, documented: Set[str]) -> bool:
    """An emitted code is covered by an exact row or an allow-listed dynamic prefix."""
    if code in documented:
        return True
    return any(
        code.startswith(prefix + ":") or code.startswith(prefix + "_")
        for prefix in DYNAMIC_SUFFIX_PREFIXES
        if prefix in documented
    )


def _still_emitted(document: str, emitted: Set[str]) -> bool:
    """Whether a documented code is still emitted (the mirror of `_covered`)."""
    if document in emitted:
        return True
    if document not in DYNAMIC_SUFFIX_PREFIXES:
        return False
    return any(
        code.startswith(document + ":") or code.startswith(document + "_")
        for code in emitted
    )


def check(path: Path = DOC_PATH) -> int:
    emitted = collect_codes()
    documented = documented_codes(path)
    missing = sorted(code for code in emitted if not _covered(code, documented))
    extra = sorted(code for code in documented if not _still_emitted(code, emitted))

    print(f"doc-drift: {len(emitted)} emitted, {len(documented)} documented in {path.name}")
    for code in extra:
        print(f"  WARN documented but no longer emitted: {code}")
    for code in missing:
        print(f"  FAIL emitted but missing from {path.name}: {code}")
    if missing:
        print("Add each missing code to the reason-code table (meaning + next step).")
        return 1
    print("doc-drift OK")
    return 0


def emit(path: Path = DOC_PATH) -> int:
    documented = documented_codes(path)
    for code in sorted(code for code in collect_codes() if not _covered(code, documented)):
        print(f"| `{code}` | TODO: meaning | TODO: mandatory next step |")
    return 0


def main(argv: List[str] | None = None) -> int:  # pragma: no cover
    parser = argparse.ArgumentParser(description="Reason-code / failures-doc drift check")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="Fail on an undocumented code")
    group.add_argument("--emit", action="store_true", help="Print rows for new codes")
    args = parser.parse_args(argv)
    return check() if args.check else emit()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
