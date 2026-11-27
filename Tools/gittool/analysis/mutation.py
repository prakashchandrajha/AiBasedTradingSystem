"""Mutation Self-Sabotage Engine: Generates AST mutants to prove verification gates have real teeth.

If a verification pipeline declares code 'VERIFIED' but fails to catch deliberately
injected mutants, it exposes that the verification is sugar-coating or untested.
"""
from __future__ import annotations

import ast
import copy
from dataclasses import dataclass
from typing import Any, Callable


@dataclass
class Mutant:
    mutant_id: str
    kind: str
    lineno: int
    description: str
    mutated_source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "mutant_id": self.mutant_id,
            "kind": self.kind,
            "lineno": self.lineno,
            "description": self.description,
        }


class _MutationGenerator(ast.NodeTransformer):
    def __init__(self, target_qualname: str):
        self.target_qualname = target_qualname
        self.mutants: list[Mutant] = []
        self._counter = 0

    def generate_all(self, tree: ast.AST, original_source: str) -> list[Mutant]:
        mutants = []
        # Find target node
        parts = self.target_qualname.split(".")
        curr = tree
        target_node = None
        for p in parts:
            found = None
            for n in ast.iter_child_nodes(curr):
                if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == p:
                    found = n
                    break
            if not found:
                break
            curr = found
        target_node = curr if isinstance(curr, (ast.FunctionDef, ast.AsyncFunctionDef)) else None

        if not target_node:
            return []

        # 1. Flip boolean constants inside target function
        for node in ast.walk(target_node):
            if isinstance(node, ast.Constant) and isinstance(node.value, bool):
                m_tree = copy.deepcopy(tree)
                m_target = self._find_matching_node(m_tree, node)
                if m_target:
                    m_target.value = not m_target.value
                    mutants.append(
                        Mutant(
                            mutant_id=f"MUT-BOOL-{len(mutants)+1}",
                            kind="FLIP_BOOLEAN",
                            lineno=node.lineno,
                            description=f"Flipped boolean {node.value} -> {not node.value} on line {node.lineno}",
                            mutated_source=ast.unparse(m_tree),
                        )
                    )

        # 2. Invert comparison operators
        cmp_map = {
            ast.Eq: ast.NotEq,
            ast.NotEq: ast.Eq,
            ast.Lt: ast.GtE,
            ast.LtE: ast.Gt,
            ast.Gt: ast.LtE,
            ast.GtE: ast.Lt,
            ast.In: ast.NotIn,
            ast.NotIn: ast.In,
        }
        for node in ast.walk(target_node):
            if isinstance(node, ast.Compare):
                for idx, op in enumerate(node.ops):
                    op_type = type(op)
                    if op_type in cmp_map:
                        m_tree = copy.deepcopy(tree)
                        m_target = self._find_matching_node(m_tree, node)
                        if m_target and idx < len(m_target.ops):
                            m_target.ops[idx] = cmp_map[op_type]()
                            mutants.append(
                                Mutant(
                                    mutant_id=f"MUT-CMP-{len(mutants)+1}",
                                    kind="INVERT_COMPARISON",
                                    lineno=node.lineno,
                                    description=f"Inverted comparison {op_type.__name__} -> {cmp_map[op_type].__name__} on line {node.lineno}",
                                    mutated_source=ast.unparse(m_tree),
                                )
                            )

        # 3. Negate If conditions
        for node in ast.walk(target_node):
            if isinstance(node, ast.If):
                m_tree = copy.deepcopy(tree)
                m_target = self._find_matching_node(m_tree, node)
                if m_target:
                    m_target.test = ast.UnaryOp(op=ast.Not(), operand=m_target.test)
                    mutants.append(
                        Mutant(
                            mutant_id=f"MUT-IF-{len(mutants)+1}",
                            kind="NEGATE_CONDITION",
                            lineno=node.lineno,
                            description=f"Negated if condition '{ast.unparse(node.test)}' on line {node.lineno}",
                            mutated_source=ast.unparse(m_tree),
                        )
                    )

        # 4. Zero numeric constants
        for node in ast.walk(target_node):
            if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
                if node.value != 0:
                    m_tree = copy.deepcopy(tree)
                    m_target = self._find_matching_node(m_tree, node)
                    if m_target:
                        m_target.value = 0
                        mutants.append(
                            Mutant(
                                mutant_id=f"MUT-NUM-{len(mutants)+1}",
                                kind="ZERO_CONSTANT",
                                lineno=node.lineno,
                                description=f"Zeroed constant {node.value} -> 0 on line {node.lineno}",
                                mutated_source=ast.unparse(m_tree),
                            )
                        )

        return mutants

    def _find_matching_node(self, tree: ast.AST, target: ast.AST) -> Any | None:
        """Find matching node in cloned tree by line, column, and AST type."""
        for n in ast.walk(tree):
            if type(n) is type(target) and getattr(n, "lineno", None) == getattr(target, "lineno", None):
                if getattr(n, "col_offset", None) == getattr(target, "col_offset", None):
                    return n
        return None


def generate_mutants(source_code: str, qualname: str, max_mutants: int = 10) -> list[Mutant]:
    """Generate up to max_mutants AST mutants for the specified function qualname."""
    try:
        tree = ast.parse(source_code)
    except SyntaxError:
        return []

    gen = _MutationGenerator(qualname)
    all_mutants = gen.generate_all(tree, source_code)
    return all_mutants[:max_mutants]


def audit_mutation_survivorship(
    source_code: str,
    qualname: str,
    verifier_fn: Callable[[str], bool],  # returns True if mutant was caught/killed, False if survived
    max_mutants: int = 5,
) -> dict[str, Any]:
    """Audit verification effectiveness by testing if verifier_fn catches injected mutants.

    If any mutant survives (i.e. verifier_fn returns False), the gate is compromised.
    """
    mutants = generate_mutants(source_code, qualname, max_mutants=max_mutants)
    if not mutants:
        return {
            "verdict": "SKIPPED",
            "reason": "No mutable AST constructs found in target function",
            "mutants_generated": 0,
            "killed_count": 0,
            "survivors": [],
            "mutation_score": 1.0,
        }

    killed = []
    survivors = []

    for m in mutants:
        caught = verifier_fn(m.mutated_source)
        if caught:
            killed.append(m.to_dict())
        else:
            survivors.append(m.to_dict())

    score = len(killed) / len(mutants) if mutants else 1.0
    verdict = "PASSED" if not survivors else "COMPROMISED"

    return {
        "verdict": verdict,
        "mutation_score": score,
        "mutants_generated": len(mutants),
        "killed_count": len(killed),
        "survivors": survivors,
        "killed": killed,
    }
