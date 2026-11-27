"""GitTool Dynamic Test Slicer.

Identifies the minimal set of test files affected by a symbol or source file modification,
allowing sub-2-second test execution during iteration rather than running the full test suite.
100% domain-agnostic; works on any Python codebase.
"""

from __future__ import annotations

import ast
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Sequence

from gittool.manifest import load_project_manifest

logger = logging.getLogger(__name__)


def find_test_slice(
    target: str | Path,
    repo_root: str | Path | None = None,
    test_dir: str | Path | None = None,
) -> list[str]:
    """Finds test files that import or test the target file or symbol."""
    root = Path(repo_root or os.getcwd()).resolve()
    target_str = str(target).strip()
    target_path = Path(target_str)

    # Determine candidate module names and keywords
    keywords: set[str] = set()
    if target_path.exists():
        rel = target_path.resolve().relative_to(root).as_posix()
        stem = target_path.stem
        keywords.add(stem)
        mod_dotted = rel.replace("/", ".").removesuffix(".py")
        keywords.add(mod_dotted)
        if stem.startswith("test_"):
            # Target is already a test file
            return [rel]
    else:
        # Target might be a symbol name (e.g., 'OptionLattice' or 'OptionResolver')
        keywords.add(target_str)
        if "." in target_str:
            keywords.add(target_str.split(".")[-1])

    # Find test directory
    t_dir = root / (test_dir or "tests")
    if not t_dir.is_dir():
        return []

    matched_tests: list[str] = []

    for test_file in sorted(t_dir.rglob("*.py")):
        if test_file.name.startswith("__"):
            continue
        rel_test = test_file.relative_to(root).as_posix()

        # Heuristic 1: Direct name matching (e.g., test_option_lattice.py for option_lattice.py)
        for kw in keywords:
            if f"test_{kw}" in test_file.stem or f"{kw}_test" in test_file.stem or test_file.stem == f"test_{kw}":
                matched_tests.append(rel_test)
                break
        if rel_test in matched_tests:
            continue

        # Heuristic 2: AST Import inspection
        try:
            content = test_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            logger.debug("Cannot read test file %s: %s", test_file, exc)
            continue

        try:
            tree = ast.parse(content, filename=str(test_file))
        except SyntaxError as exc:
            logger.debug("Syntax error in test file %s: %s", test_file, exc)
            continue

        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                for kw in keywords:
                    if kw in mod or any(alias.name == kw for alias in node.names):
                        matched_tests.append(rel_test)
                        break
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    for kw in keywords:
                        if kw in alias.name:
                            matched_tests.append(rel_test)
                            break
            if rel_test in matched_tests:
                break

    return sorted(list(dict.fromkeys(matched_tests)))


def run_test_slice(
    target: str | Path,
    repo_root: str | Path | None = None,
    extra_args: Sequence[str] | None = None,
) -> int:
    """Executes the test slice for a target symbol or file."""
    root = Path(repo_root or os.getcwd()).resolve()
    manifest = load_project_manifest(root)
    test_slice = find_test_slice(target, repo_root=root)

    if not test_slice:
        print(f"⚠️  No targeted tests found for '{target}'. Running full test suite...", file=sys.stderr)
        cmd = [manifest.test_runner, *manifest.test_args, *(extra_args or [])]
    else:
        print(f"🎯 [GitTool Slicer] Selected {len(test_slice)} test file(s) for '{target}':")
        for t in test_slice:
            print(f"   • {t}")
        cmd = [manifest.test_runner, *manifest.test_args, *(extra_args or []), *test_slice]

    print(f"🚀 Running: {' '.join(cmd)}")
    env = os.environ.copy()
    current_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{root}:{current_pp}" if current_pp else str(root)
    res = subprocess.run(cmd, cwd=root, env=env)
    return res.returncode
