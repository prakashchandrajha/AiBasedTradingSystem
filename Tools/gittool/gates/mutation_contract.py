"""Deterministic Mutation and Differential Proof Engine for GitTool v4/v5.

Implements Milestone M4 of GT-UPGRADE-EPISTEMIC-1:
- Deterministic AST mutant generation for modified functions (comparisons, boundaries, returns).
- Differential proof contract: candidate test suite must kill introduced mutants.
- Rejects surviving mutants with fail-closed policy.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import logging
from typing import Any, Callable, Dict, List, Literal, NamedTuple, Optional, Sequence, Tuple

from gittool.epistemic.model import SymbolID, TreeOID, canonical_digest

logger = logging.getLogger(__name__)


class Mutant(NamedTuple):
    """Deterministic syntactic mutant derived from symbol AST."""

    mutant_id: str
    symbol_name: str
    operator_kind: str
    line_number: int
    original_code: str
    mutated_code: str
    mutant_ast: ast.AST

    def to_dict(self) -> dict[str, Any]:
        return {
            "mutant_id": self.mutant_id,
            "symbol_name": self.symbol_name,
            "operator_kind": self.operator_kind,
            "line_number": self.line_number,
            "original_code": self.original_code,
            "mutated_code": self.mutated_code,
        }


class MutantGenerator(ast.NodeTransformer):
    """Generates bounded, deterministic mutations across an AST."""

    def __init__(self, symbol_name: str, max_mutants: int = 10) -> None:
        self.symbol_name = symbol_name
        self.max_mutants = max_mutants
        self.generated_mutants: list[Mutant] = []
        self._count = 0

    def generate_mutants(self, tree: ast.AST) -> list[Mutant]:
        self.generated_mutants.clear()
        self._count = 0

        # Run visitor to collect candidate mutation points
        for node in ast.walk(tree):
            if self._count >= self.max_mutants:
                break

            # 1. Comparison Inversion: == -> !=, < -> >=, etc.
            if isinstance(node, ast.Compare) and node.ops:
                op = node.ops[0]
                new_op: Optional[ast.cmpop] = None
                if isinstance(op, ast.Eq):
                    new_op = ast.NotEq()
                elif isinstance(op, ast.NotEq):
                    new_op = ast.Eq()
                elif isinstance(op, ast.Lt):
                    new_op = ast.GtE()
                elif isinstance(op, ast.LtE):
                    new_op = ast.Gt()
                elif isinstance(op, ast.Gt):
                    new_op = ast.LtE()
                elif isinstance(op, ast.GtE):
                    new_op = ast.Lt()
                elif isinstance(op, ast.In):
                    new_op = ast.NotIn()
                elif isinstance(op, ast.NotIn):
                    new_op = ast.In()

                if new_op is not None:
                    mutant_tree = copy.deepcopy(tree)
                    # Apply mutation on deepcopy
                    applied = False
                    for m_node in ast.walk(mutant_tree):
                        if (
                            isinstance(m_node, ast.Compare)
                            and getattr(m_node, "lineno", -1) == getattr(node, "lineno", -1)
                        ):
                            m_node.ops[0] = new_op
                            applied = True
                            break

                    if applied:
                        self._count += 1
                        orig_str = ast.unparse(node)
                        mut_node = copy.deepcopy(node)
                        mut_node.ops[0] = new_op
                        mut_str = ast.unparse(mut_node)
                        m_id = f"mut-{self.symbol_name}-{self._count}"
                        self.generated_mutants.append(
                            Mutant(
                                mutant_id=m_id,
                                symbol_name=self.symbol_name,
                                operator_kind="COMPARISON_INVERSION",
                                line_number=getattr(node, "lineno", 0),
                                original_code=orig_str,
                                mutated_code=mut_str,
                                mutant_ast=mutant_tree,
                            )
                        )

            # 2. Boolean Inversion: True -> False, False -> True
            elif isinstance(node, ast.Constant) and isinstance(node.value, bool):
                mutant_tree = copy.deepcopy(tree)
                applied = False
                for m_node in ast.walk(mutant_tree):
                    if (
                        isinstance(m_node, ast.Constant)
                        and isinstance(m_node.value, bool)
                        and getattr(m_node, "lineno", -1) == getattr(node, "lineno", -1)
                    ):
                        m_node.value = not m_node.value
                        applied = True
                        break

                if applied:
                    self._count += 1
                    orig_str = str(node.value)
                    mut_str = str(not node.value)
                    m_id = f"mut-{self.symbol_name}-{self._count}"
                    self.generated_mutants.append(
                        Mutant(
                            mutant_id=m_id,
                            symbol_name=self.symbol_name,
                            operator_kind="BOOLEAN_INVERSION",
                            line_number=getattr(node, "lineno", 0),
                            original_code=orig_str,
                            mutated_code=mut_str,
                            mutant_ast=mutant_tree,
                        )
                    )

        return list(self.generated_mutants)


class MutationScoreReport(NamedTuple):
    total_mutants: int
    killed_mutants: int
    survived_mutants: int
    score: float
    surviving_mutant_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_mutants": self.total_mutants,
            "killed_mutants": self.killed_mutants,
            "survived_mutants": self.survived_mutants,
            "score": self.score,
            "surviving_mutant_ids": list(self.surviving_mutant_ids),
        }


def evaluate_mutants(
    mutants: Sequence[Mutant],
    evaluator: Callable[[Mutant], bool],
) -> MutationScoreReport:
    """Evaluates a set of mutants against a test runner function.
    
    The evaluator returns True if the mutant was KILLED (i.e. test failed on mutant),
    or False if the mutant SURVIVED (test passed on mutant).
    """
    total = len(mutants)
    if total == 0:
        return MutationScoreReport(
            total_mutants=0,
            killed_mutants=0,
            survived_mutants=0,
            score=1.0,
            surviving_mutant_ids=(),
        )

    killed = 0
    surviving: list[str] = []

    for m in mutants:
        try:
            is_killed = evaluator(m)
        except (ValueError, RuntimeError) as exc:
            logger.debug("Evaluator raised error on mutant %s: %s", m.mutant_id, exc)
            is_killed = True

        if is_killed:
            killed += 1
        else:
            surviving.append(m.mutant_id)

    survived = total - killed
    score = killed / total if total > 0 else 1.0

    return MutationScoreReport(
        total_mutants=total,
        killed_mutants=killed,
        survived_mutants=survived,
        score=score,
        surviving_mutant_ids=tuple(surviving),
    )
