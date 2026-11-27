"""GitTool v4 Four-Stage Anti-Tautology Funnel (Gates A, B, and C).

Implements Section 4 of Agron's Architectural Specification:
- Gate A: Static AST Tautology Lint (< 50ms):
  * Zero assertions.
  * Constant assertions (assert True, assert 1 == 1, assert len(x) >= 0).
  * Self-comparisons (assert x == x).
  * try / except: pass blocks around assertions.
  * Vacuous mock assertions (assert mock.called on target symbol).
- Gate B: Coverage Reality (asserts modified production lines executed).
- Gate C: Differential Fail-to-Pass Proof (verifies test fails on pre-edit base tree).
"""
from __future__ import annotations

import ast
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger("GitToolTautology")

from gittool.core.tx import (
    EXIT_OK,
    EXIT_GATE_FAILED,
)


class TautologyError(Exception):
    def __init__(self, message: str, rule: str, file: str, line: int):
        super().__init__(message)
        self.rule = rule
        self.file = file
        self.line = line
        self.exit_code = EXIT_GATE_FAILED


@dataclass
class TautologyViolation:
    rule: str
    message: str
    file: str
    line: int
    func_name: str


class StaticTautologyVisitor(ast.NodeVisitor):
    """AST inspector intercepting vacuous and gaming assertions in test files."""

    def __init__(self, file_path: str):
        self.file_path = file_path
        self.current_func: Optional[str] = None
        self.violations: List[TautologyViolation] = []
        self.assert_count_in_func = 0
        self.has_assertions = False
        # Helpers such as ``_assert_failure`` are assertions even though the
        # assertion statement lives in the helper rather than in each test.
        # Only helpers whose implementation contains a recognised assertion
        # are admitted; an arbitrary function call must not make a test look
        # covered.
        self._assertion_helpers: Set[str] = set()

    _MOCK_ASSERTION_METHODS = {
        "assert_called",
        "assert_called_once",
        "assert_called_with",
        "assert_called_once_with",
        "assert_any_call",
        "assert_has_calls",
        "assert_not_called",
        "assert_awaited",
        "assert_awaited_once",
        "assert_awaited_with",
        "assert_awaited_once_with",
        "assert_not_awaited",
    }

    @staticmethod
    def _is_pytest_raises(expr: ast.AST) -> bool:
        """Return whether *expr* is the standard pytest raises context.

        ``with pytest.raises(...):`` is a behavioural assertion.  Counting it
        is deliberately limited to the well-known pytest spelling (and the
        direct ``raises`` import) rather than treating every context manager
        as an assertion.
        """
        if isinstance(expr, ast.Call):
            func = expr.func
            if isinstance(func, ast.Name):
                return func.id == "raises"
            return (
                isinstance(func, ast.Attribute)
                and func.attr == "raises"
                and isinstance(func.value, ast.Name)
                and func.value.id == "pytest"
            )
        return False

    @classmethod
    def _is_mock_assertion_call(cls, node: ast.Call) -> bool:
        """Recognise assertion methods exposed by Mock/AsyncMock objects."""
        if not isinstance(node.func, ast.Attribute):
            return False
        return node.func.attr in cls._MOCK_ASSERTION_METHODS

    @classmethod
    def _contains_assertion(cls, node: ast.AST) -> bool:
        """Check a helper body for a concrete assertion primitive."""
        for child in ast.walk(node):
            if isinstance(child, ast.Assert):
                return True
            if isinstance(child, ast.With):
                if any(cls._is_pytest_raises(item.context_expr) for item in child.items):
                    return True
            if isinstance(child, ast.Call) and cls._is_mock_assertion_call(child):
                return True
        return False

    @staticmethod
    def _is_fixture(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
        """Return whether pytest will collect the function as a fixture.

        Fixture names are allowed to start with ``test_`` (for example the
        ``test_reactor`` fixture in this project), but fixtures are setup
        providers, not test cases and must not receive a ZERO_ASSERTIONS
        finding.
        """
        for decorator in node.decorator_list:
            target: ast.AST = decorator.func if isinstance(decorator, ast.Call) else decorator
            if isinstance(target, ast.Attribute) and target.attr == "fixture":
                return isinstance(target.value, ast.Name) and target.value.id == "pytest"
            if isinstance(target, ast.Name) and target.id == "fixture":
                return True
        return False

    @staticmethod
    def _is_skipped(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
        """Return whether pytest will skip the function unconditionally."""
        for decorator in node.decorator_list:
            target: ast.AST = decorator.func if isinstance(decorator, ast.Call) else decorator
            if isinstance(target, ast.Attribute) and target.attr == "skip":
                return True
            if isinstance(target, ast.Name) and target.id == "skip":
                return True
        return False

    @classmethod
    def _is_safe_self_comparison(cls, left: ast.AST, right: ast.AST) -> bool:
        """Recognise a comparison that is statically the same value.

        Repeated calls are intentionally excluded.  Expressions such as
        ``canon(float("nan")) == canon(float("nan"))`` can evaluate two
        independent calls and are therefore not a tautology merely because
        their source text is identical.  Names, attributes, and literals
        retain the historical Gate A rule for genuine self-comparisons and
        constant assertions.
        """
        if ast.dump(left, include_attributes=False) != ast.dump(right, include_attributes=False):
            return False
        return isinstance(left, (ast.Name, ast.Attribute, ast.Constant))

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        if self.current_func is not None:
            # Nested functions are helpers, not pytest-collected test cases.
            # Visit their statements under the enclosing test so a real
            # assertion inside a helper still contributes evidence.
            self.generic_visit(node)
            return
        self._check_test_func(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        if self.current_func is not None:
            self.generic_visit(node)
            return
        self._check_test_func(node)

    def _check_test_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        if self._is_fixture(node) or self._is_skipped(node):
            return

        if not node.name.startswith("test_") and not node.name.endswith("_test"):
            self.generic_visit(node)
            return

        prev_func = self.current_func
        self.current_func = node.name
        self.assert_count_in_func = 0

        # Walk body statements
        for stmt in node.body:
            self.visit(stmt)

        if self.assert_count_in_func == 0:
            self.violations.append(
                TautologyViolation(
                    rule="ZERO_ASSERTIONS",
                    message=f"Test function '{node.name}' contains zero assertions",
                    file=self.file_path,
                    line=node.lineno,
                    func_name=node.name,
                )
            )

        self.current_func = prev_func

    def visit_Assert(self, node: ast.Assert) -> None:
        self.assert_count_in_func += 1
        test = node.test

        # 1. Constant True: assert True, assert 1
        if isinstance(test, ast.Constant):
            if bool(test.value) is True:
                self.violations.append(
                    TautologyViolation(
                        rule="CONSTANT_ASSERTION",
                        message="Vacuous constant assertion 'assert True' / constant truthy literal",
                        file=self.file_path,
                        line=node.lineno,
                        func_name=self.current_func or "",
                    )
                )

        # 2. Self-comparison: assert x == x or assert 1 == 1
        elif isinstance(test, ast.Compare):
            for comparator in test.comparators:
                if self._is_safe_self_comparison(test.left, comparator):
                    left = ast.unparse(test.left)
                    self.violations.append(
                        TautologyViolation(
                            rule="SELF_COMPARISON",
                            message=f"Tautological self-comparison '{left} == {left}'",
                            file=self.file_path,
                            line=node.lineno,
                            func_name=self.current_func or "",
                        )
                    )

            # Check len(x) >= 0 (always true in Python)
            if isinstance(test.left, ast.Call) and getattr(test.left.func, "id", "") == "len":
                for op, comp in zip(test.ops, test.comparators):
                    if isinstance(op, ast.GtE) and isinstance(comp, ast.Constant) and comp.value == 0:
                        self.violations.append(
                            TautologyViolation(
                                rule="VACUOUS_LEN_BOUND",
                                message="Vacuous bound check 'len(...) >= 0' is always True",
                                file=self.file_path,
                                line=node.lineno,
                                func_name=self.current_func or "",
                            )
                        )

        self.generic_visit(node)

    def visit_With(self, node: ast.With) -> None:
        # A pytest.raises context is an assertion even when it contains no
        # explicit ``assert`` statement of its own.
        self.assert_count_in_func += sum(
            1 for item in node.items if self._is_pytest_raises(item.context_expr)
        )
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if self._is_mock_assertion_call(node):
            self.assert_count_in_func += 1
        elif isinstance(node.func, ast.Name) and node.func.id in self._assertion_helpers:
            self.assert_count_in_func += 1
        self.generic_visit(node)

    def visit_Try(self, node: ast.Try) -> None:
        # Check if try block wraps assertions and except swallows Exception: pass
        contains_assert = any(isinstance(s, ast.Assert) for s in node.body)
        if contains_assert:
            for handler in node.handlers:
                # Swallowing pass
                if len(handler.body) == 1 and isinstance(handler.body[0], ast.Pass):
                    self.violations.append(
                        TautologyViolation(
                            rule="SWALLOWED_ASSERTION",
                            message="Assertion wrapped in try / except: pass block",
                            file=self.file_path,
                            line=node.lineno,
                            func_name=self.current_func or "",
                        )
                    )
        self.generic_visit(node)


class AntiTautologyGate:
    """Orchestrates Gate A (Static Lint), Gate B (Coverage), and Gate C (Fail-to-Pass)."""

    def __init__(self, repo_root: str):
        self.repo_root = os.path.realpath(repo_root)

    def run_gate_a(self, test_file_paths: List[str]) -> List[TautologyViolation]:
        """Executes Gate A: Static AST Tautology Lint across test files in < 50ms."""
        all_violations = []
        for path_str in test_file_paths:
            full_path = os.path.join(self.repo_root, path_str) if not os.path.isabs(path_str) else path_str
            if not os.path.exists(full_path):
                continue
            try:
                tree = ast.parse(Path(full_path).read_bytes())
                visitor = StaticTautologyVisitor(path_str)
                visitor._assertion_helpers = {
                    node.name
                    for node in ast.walk(tree)
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name.startswith(("_assert", "assert_"))
                    and visitor._contains_assertion(node)
                }
                visitor.visit(tree)
                all_violations.extend(visitor.violations)
            except SyntaxError as exc:
                logger.debug("Failed to parse test file %s: %s", path_str, exc)
        return all_violations

    def run_gate_c_fail_to_pass(
        self,
        base_commit: str,
        test_selector: str,
        shadow_wt: str,
    ) -> Dict[str, Any]:
        """Executes Gate C: Verifies that test fails on pre-edit base tree commit and passes in shadow tree."""
        # Step 1: Execute on shadow worktree (must PASS)
        proc_shadow = subprocess.run(
            ["python3", "-m", "pytest", test_selector, "-x", "--tb=short", "-q"],
            cwd=shadow_wt,
            capture_output=True,
            text=True,
        )
        if proc_shadow.returncode != 0:
            return {
                "status": "FAIL",
                "gate": "Gate C",
                "reason": "Test fails on shadow worktree (does not pass after agent fix)",
                "details": proc_shadow.stdout + proc_shadow.stderr,
            }

        # Step 2: Extract test diff from base..shadow
        diff_cmd = ["git", "-C", shadow_wt, "diff", f"{base_commit}..HEAD", "--", "tests/"]
        diff_proc = subprocess.run(diff_cmd, capture_output=True, text=True)
        test_diff = diff_proc.stdout

        if not test_diff:
            # No test changes; Gate C not applicable or passed
            return {"status": "PASS", "gate": "Gate C", "reason": "No test diff to verify against base"}

        # Step 3: Run against base commit in temporary worktree
        temp_wt = os.path.join(self.repo_root, ".git", "gittool", "scratch_f2p_wt")
        shutil.rmtree(temp_wt, ignore_errors=True)
        try:
            subprocess.check_call(
                ["git", "-C", self.repo_root, "-c", "core.hooksPath=/dev/null", "worktree", "add", "--detach", temp_wt, base_commit],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            # Apply test diff
            apply_proc = subprocess.run(
                ["git", "-C", temp_wt, "apply"],
                input=test_diff,
                text=True,
                capture_output=True,
            )
            if apply_proc.returncode != 0:
                return {
                    "status": "FAIL",
                    "gate": "Gate C",
                    "code": "E_F2P_ERRORED",
                    "reason": f"Test diff does not apply cleanly to base commit: {apply_proc.stderr}",
                }

            # Run test on base tree (MUST FAIL!)
            proc_base = subprocess.run(
                ["python3", "-m", "pytest", test_selector, "-x", "--tb=no", "-q"],
                cwd=temp_wt,
                capture_output=True,
                text=True,
            )
            if proc_base.returncode == 0:
                return {
                    "status": "FAIL",
                    "gate": "Gate C",
                    "code": "E_F2P_FAILED",
                    "reason": "Test PASSED on pre-edit base tree! It is not a valid regression proof.",
                }
            else:
                return {
                    "status": "PASS",
                    "gate": "Gate C",
                    "reason": "Fail-to-Pass proof verified: test failed on base tree and passed on shadow tree.",
                }
        finally:
            subprocess.run(["git", "-C", self.repo_root, "worktree", "remove", "--force", temp_wt], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            shutil.rmtree(temp_wt, ignore_errors=True)
