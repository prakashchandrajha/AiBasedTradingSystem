"""Mock-Shadow Detection Engine for Git-Tool.

Identifies when test suites mock out or stub target functions using
``unittest.mock.patch``, ``monkeypatch.setattr``, or ``mocker.patch``.
When a target is mock-shadowed in all calling tests, the real production code
is never exercised, creating a dangerous false sense of security where
verification reports 'PASS' without executing a single line of real logic.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from gittool.analysis.project import ProjectModel, is_test_file


@dataclass(frozen=True)
class MockSite:
    test_file: str
    line: int
    patched_target: str
    mock_type: str  # "unittest.mock.patch" | "monkeypatch.setattr" | "mocker.patch"

    def to_dict(self) -> dict[str, Any]:
        return {
            "test_file": self.test_file,
            "line": self.line,
            "patched_target": self.patched_target,
            "mock_type": self.mock_type,
        }


@dataclass
class MockShadowReport:
    target_module: str
    target_qualname: str
    is_mock_shadowed: bool
    mock_sites: tuple[MockSite, ...] = ()
    unshadowed_callers: tuple[str, ...] = ()
    warning: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_module": self.target_module,
            "target_qualname": self.target_qualname,
            "is_mock_shadowed": self.is_mock_shadowed,
            "mock_sites": [s.to_dict() for s in self.mock_sites],
            "unshadowed_callers": list(self.unshadowed_callers),
            "warning": self.warning,
        }


def extract_mock_targets_from_ast(tree: ast.AST, file_rel: str) -> list[MockSite]:
    """Extract all string targets patched via mock libraries in an AST."""
    sites: list[MockSite] = []

    def _check_call(node: ast.Call) -> None:
        func = node.func
        # 1. @patch("path.to.func") or with patch("path.to.func"):
        # Could be patch(...) or mock.patch(...)
        name = ""
        if isinstance(func, ast.Name):
            name = func.id
        elif isinstance(func, ast.Attribute):
            name = func.attr

        if name == "patch" and node.args:
            first_arg = node.args[0]
            if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
                sites.append(MockSite(
                    test_file=file_rel,
                    line=node.lineno,
                    patched_target=first_arg.value,
                    mock_type="unittest.mock.patch",
                ))

        # 2. monkeypatch.setattr("path.to.func", ...) or monkeypatch.setattr(obj, "attr", ...)
        if name == "setattr" and node.args:
            first_arg = node.args[0]
            if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
                sites.append(MockSite(
                    test_file=file_rel,
                    line=node.lineno,
                    patched_target=first_arg.value,
                    mock_type="monkeypatch.setattr",
                ))
            elif len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
                # e.g. monkeypatch.setattr(module, "target", ...)
                obj_name = ""
                if isinstance(first_arg, ast.Name):
                    obj_name = first_arg.id
                elif isinstance(first_arg, ast.Attribute):
                    obj_name = getattr(first_arg.value, "id", "") + "." + first_arg.attr
                sites.append(MockSite(
                    test_file=file_rel,
                    line=node.lineno,
                    patched_target=f"{obj_name}.{node.args[1].value}" if obj_name else node.args[1].value,
                    mock_type="monkeypatch.setattr",
                ))

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            _check_call(node)

    return sites


def scan_test_files_for_mocks(model: ProjectModel) -> list[MockSite]:
    """Scan all discovered test files in the project for mock patch sites."""
    all_sites: list[MockSite] = []
    for rel, abs_path in sorted(model.files.items()):
        if not is_test_file(rel):
            continue
        try:
            content = Path(abs_path).read_text(encoding="utf-8")
            tree = ast.parse(content, filename=rel)
            all_sites.extend(extract_mock_targets_from_ast(tree, rel))
        except Exception:
            continue
    return all_sites


def detect_mock_shadows(
    model: ProjectModel,
    target_module: str,
    target_qualname: str,
    calling_test_files: list[str] | None = None,
) -> MockShadowReport:
    """Determine whether a specific target function is shadowed by mocks.

    Matches:
    - Exact target string: e.g. ``src.execution.reactor.evaluate_trade_permission``
    - Short target name imported in caller: e.g. ``evaluate_trade_permission``
    """
    all_mock_sites = scan_test_files_for_mocks(model)
    full_target = f"{target_module}.{target_qualname}"
    short_target = target_qualname.split(".")[-1]

    matching_sites: list[MockSite] = []
    for site in all_mock_sites:
        if calling_test_files and site.test_file not in calling_test_files:
            continue
        patched = site.patched_target
        if (
            patched == full_target
            or patched.endswith(f".{target_qualname}")
            or patched.endswith(f".{short_target}")
            or patched == target_module
        ):
            matching_sites.append(site)

    # Determine if shadowed.
    # Without an explicit caller list we cannot prove full shadow coverage.
    test_files_with_mocks = {s.test_file for s in matching_sites}
    if calling_test_files is None:
        is_shadowed = False
        unshadowed = []
    else:
        unshadowed = [f for f in calling_test_files if f not in test_files_with_mocks]
        is_shadowed = bool(matching_sites) and not unshadowed

    warning = None
    if is_shadowed and not unshadowed:
        warning = (
            f"CRITICAL: Target {full_target} is MOCK-SHADOWED in all candidate tests "
            f"({len(matching_sites)} mock sites in {len(test_files_with_mocks)} test files). "
            "Real implementation is NOT executed during verification!"
        )

    return MockShadowReport(
        target_module=target_module,
        target_qualname=target_qualname,
        is_mock_shadowed=is_shadowed and not unshadowed,
        mock_sites=tuple(matching_sites),
        unshadowed_callers=tuple(unshadowed),
        warning=warning,
    )
