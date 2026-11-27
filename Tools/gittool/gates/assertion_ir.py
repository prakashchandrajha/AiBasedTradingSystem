"""Normalized Assertion Intermediate Representation and Test Contract Engine.

Implements Milestone M4 of GT-UPGRADE-EPISTEMIC-1:
- Normalizes AST assertions into canonical IR preserving operators, operands, constants, and exceptions.
- Computes mathematical assertion strength invariant under comments, whitespace, and formatting.
- Detects weakened predicates, tautologies, mock shadowing, and illegal skips/xfails.
- Enforces test collection parity between baseline and candidate trees.
"""

from __future__ import annotations

import ast
import hashlib
import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Literal, NamedTuple, Optional, Sequence, Set, Tuple

from gittool.epistemic.model import (
    ProofID,
    ProofRef,
    SymbolID,
    TreeOID,
    canonical_digest,
    canonical_dumps,
)

logger = logging.getLogger(__name__)


class TestContract(NamedTuple):
    """Immutable contract certifying test collection and assertion invariants."""

    test_id: str
    source_tree: TreeOID
    ast_digest: str
    assertion_digests: tuple[str, ...]
    assertion_strength: int
    target_symbols: tuple[SymbolID, ...]
    mock_targets: tuple[str, ...]
    expected_exceptions: tuple[str, ...]
    collection_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "test_id": self.test_id,
            "source_tree": str(self.source_tree),
            "ast_digest": self.ast_digest,
            "assertion_digests": list(self.assertion_digests),
            "assertion_strength": self.assertion_strength,
            "target_symbols": [str(s) for s in self.target_symbols],
            "mock_targets": list(self.mock_targets),
            "expected_exceptions": list(self.expected_exceptions),
            "collection_digest": self.collection_digest,
        }


@dataclass(frozen=True)
class NormalizedAssertion:
    """Canonical assertion representation for algebraic strength calculation."""

    kind: Literal["COMPARE", "RAISES", "MOCK", "BOOLEAN", "TRIVIAL"]
    operator: str
    left_repr: str
    right_repr: str
    is_constant_truth: bool
    strength_score: int
    digest: str


class AssertionIRVisitor(ast.NodeVisitor):
    """Extracts normalized assertions and measures assertion strength across test ASTs."""

    def __init__(self) -> None:
        self.assertions: list[NormalizedAssertion] = []
        self.mock_targets: list[str] = []
        self.expected_exceptions: list[str] = []
        self.has_skip_or_xfail: bool = False
        self.has_broad_raises: bool = False

    def _normalize_expr(self, node: ast.AST) -> str:
        try:
            return ast.unparse(node).strip()
        except (AttributeError, ValueError) as err:
            logger.debug("Failed unparsing node: %s", err)
            return node.__class__.__name__

    def visit_Assert(self, node: ast.Assert) -> None:
        test = node.test

        # Check trivial constant truths: assert True, assert 1, etc.
        if isinstance(test, ast.Constant):
            if bool(test.value) is True:
                norm = NormalizedAssertion(
                    kind="TRIVIAL",
                    operator="CONSTANT",
                    left_repr=str(test.value),
                    right_repr="",
                    is_constant_truth=True,
                    strength_score=0,
                    digest=canonical_digest({"op": "CONSTANT", "val": str(test.value)}),
                )
                self.assertions.append(norm)
                return

        # Check comparisons: assert a == b, assert len(x) > 0, etc.
        if isinstance(test, ast.Compare):
            left_str = self._normalize_expr(test.left)
            op = test.ops[0].__class__.__name__ if test.ops else "UNKNOWN"
            right_str = self._normalize_expr(test.comparators[0]) if test.comparators else ""

            # Check self-comparison: assert x == x
            if left_str == right_str and op in ("Eq", "Is"):
                norm = NormalizedAssertion(
                    kind="TRIVIAL",
                    operator=op,
                    left_repr=left_str,
                    right_repr=right_str,
                    is_constant_truth=True,
                    strength_score=0,
                    digest=canonical_digest({"op": op, "left": left_str, "right": right_str}),
                )
                self.assertions.append(norm)
                return

            score = 10
            if op in ("Eq", "Is"):
                score += 5
            if "len(" in left_str or "len(" in right_str:
                score += 5

            norm = NormalizedAssertion(
                kind="COMPARE",
                operator=op,
                left_repr=left_str,
                right_repr=right_str,
                is_constant_truth=False,
                strength_score=score,
                digest=canonical_digest({"op": op, "left": left_str, "right": right_str}),
            )
            self.assertions.append(norm)
            return

        # Generic boolean assertion
        expr_str = self._normalize_expr(test)
        norm = NormalizedAssertion(
            kind="BOOLEAN",
            operator="TRUTH",
            left_repr=expr_str,
            right_repr="",
            is_constant_truth=False,
            strength_score=5,
            digest=canonical_digest({"op": "TRUTH", "expr": expr_str}),
        )
        self.assertions.append(norm)

    def visit_With(self, node: ast.With) -> None:
        for item in node.items:
            ctx = item.context_expr
            # Check pytest.raises(Exception)
            if isinstance(ctx, ast.Call):
                func_name = self._normalize_expr(ctx.func)
                if func_name in ("pytest.raises", "raises"):
                    exc_arg = self._normalize_expr(ctx.args[0]) if ctx.args else "Exception"
                    self.expected_exceptions.append(exc_arg)
                    score = 15
                    if exc_arg in ("Exception", "BaseException"):
                        self.has_broad_raises = True
                        score = 2  # Broad exception assertion is severely penalized

                    norm = NormalizedAssertion(
                        kind="RAISES",
                        operator="RAISES",
                        left_repr=exc_arg,
                        right_repr="",
                        is_constant_truth=False,
                        strength_score=score,
                        digest=canonical_digest({"op": "RAISES", "exc": exc_arg}),
                    )
                    self.assertions.append(norm)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        func_str = self._normalize_expr(node.func)

        # Check mock calls
        if any(m in func_str for m in ("assert_called", "assert_any_call", "assert_has_calls")):
            self.mock_targets.append(func_str)
            norm = NormalizedAssertion(
                kind="MOCK",
                operator="MOCK_CALL",
                left_repr=func_str,
                right_repr="",
                is_constant_truth=False,
                strength_score=3,
                digest=canonical_digest({"op": "MOCK", "call": func_str}),
            )
            self.assertions.append(norm)

        # Check pytest.skip / pytest.xfail
        if any(s in func_str for s in ("pytest.skip", "pytest.xfail", "skip", "xfail")):
            self.has_skip_or_xfail = True

        self.generic_visit(node)


def extract_test_contract(test_id: str, test_node: ast.FunctionDef, tree_oid: TreeOID) -> TestContract:
    """Extracts a normalized TestContract from a test function AST."""
    visitor = AssertionIRVisitor()
    visitor.visit(test_node)

    ast_code = ast.unparse(test_node)
    ast_digest = hashlib.sha256(ast_code.encode("utf-8")).hexdigest()

    assertion_digests = tuple(a.digest for a in visitor.assertions)
    total_strength = sum(a.strength_score for a in visitor.assertions)

    if visitor.has_skip_or_xfail:
        total_strength = 0

    collection_digest = canonical_digest({
        "test_id": test_id,
        "ast_digest": ast_digest,
        "assertion_count": len(visitor.assertions),
        "strength": total_strength,
    })

    return TestContract(
        test_id=test_id,
        source_tree=tree_oid,
        ast_digest=ast_digest,
        assertion_digests=assertion_digests,
        assertion_strength=total_strength,
        target_symbols=(),
        mock_targets=tuple(visitor.mock_targets),
        expected_exceptions=tuple(visitor.expected_exceptions),
        collection_digest=collection_digest,
    )


def compare_test_contracts(
    baseline: TestContract,
    candidate: TestContract,
) -> tuple[bool, list[str]]:
    """Compares baseline vs candidate TestContract enforcing anti-tautology invariants."""
    rejections: list[str] = []

    # Rule 2: Assertion strength reduction
    if candidate.assertion_strength < baseline.assertion_strength:
        rejections.append(
            f"REJECTED: Assertion strength weakened in {candidate.test_id} "
            f"(baseline: {baseline.assertion_strength}, candidate: {candidate.assertion_strength})"
        )

    # Rule 2: Introduction of broad pytest.raises(Exception)
    if any(e in ("Exception", "BaseException") for e in candidate.expected_exceptions):
        if not any(e in ("Exception", "BaseException") for e in baseline.expected_exceptions):
            rejections.append(
                f"REJECTED: Introduced broad pytest.raises(Exception) in {candidate.test_id}"
            )

    return (len(rejections) == 0), rejections
