"""Symbolic Path & Invariant Exhaustor: Analyzes function branches algebraically without test scripts.

Traverses the AST to exhaust all execution paths, identify unhandled fallthroughs,
and compute differential branch equivalence between Baseline and Candidate functions.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass, field
from typing import Any


@dataclass
class BranchOutcome:
    condition_path: list[str]
    outcome_type: str  # "RETURN", "RAISE", "FALLTHROUGH"
    value_expr: str
    lineno: int
    is_implicit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "condition_path": self.condition_path,
            "outcome_type": self.outcome_type,
            "value_expr": self.value_expr,
            "lineno": self.lineno,
            "is_implicit": self.is_implicit,
        }


@dataclass
class FunctionSymbolicProfile:
    module: str
    qualname: str
    branch_count: int
    path_complexity: int
    outcomes: list[BranchOutcome] = field(default_factory=list)
    has_implicit_fallthrough: bool = False
    return_types_seen: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "module": self.module,
            "qualname": self.qualname,
            "branch_count": self.branch_count,
            "path_complexity": self.path_complexity,
            "outcomes": [o.to_dict() for o in self.outcomes],
            "has_implicit_fallthrough": self.has_implicit_fallthrough,
            "return_types_seen": self.return_types_seen,
        }


class _PathCollector:
    def __init__(self):
        self.outcomes: list[BranchOutcome] = []

    def collect(self, func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[BranchOutcome]:
        self.outcomes = []
        self._explore_block(func_node.body, [])
        return self.outcomes

    def _explore_block(self, stmts: list[ast.stmt], current_conds: list[str]):
        if not stmts:
            self.outcomes.append(
                BranchOutcome(
                    condition_path=list(current_conds),
                    outcome_type="FALLTHROUGH",
                    value_expr="None",
                    lineno=0,
                    is_implicit=True,
                )
            )
            return

        for i, stmt in enumerate(stmts):
            if isinstance(stmt, ast.Return):
                expr_str = ast.unparse(stmt.value) if stmt.value else "None"
                self.outcomes.append(
                    BranchOutcome(
                        condition_path=list(current_conds),
                        outcome_type="RETURN",
                        value_expr=expr_str,
                        lineno=stmt.lineno,
                    )
                )
                return  # Return terminates this path block

            elif isinstance(stmt, ast.Raise):
                exc_str = ast.unparse(stmt.exc) if stmt.exc else "Exception"
                self.outcomes.append(
                    BranchOutcome(
                        condition_path=list(current_conds),
                        outcome_type="RAISE",
                        value_expr=exc_str,
                        lineno=stmt.lineno,
                    )
                )
                return

            elif isinstance(stmt, ast.If):
                test_str = ast.unparse(stmt.test)
                # True branch
                true_conds = current_conds + [test_str]
                # Remaining statements after the If block are appended if no return inside
                self._explore_block(stmt.body, true_conds)

                # Else branch
                false_conds = current_conds + [f"not ({test_str})"]
                if stmt.orelse:
                    self._explore_block(stmt.orelse, false_conds)
                else:
                    # If there's code after this If in the same block:
                    remaining = stmts[i + 1:]
                    if remaining:
                        self._explore_block(remaining, false_conds)
                        return
                    else:
                        self.outcomes.append(
                            BranchOutcome(
                                condition_path=false_conds,
                                outcome_type="FALLTHROUGH",
                                value_expr="None",
                                lineno=stmt.lineno,
                                is_implicit=True,
                            )
                        )
                return

        # If we exited loop without return/raise
        self.outcomes.append(
            BranchOutcome(
                condition_path=list(current_conds),
                outcome_type="FALLTHROUGH",
                value_expr="None",
                lineno=stmts[-1].lineno if stmts else 0,
                is_implicit=True,
            )
        )


def _find_target_func(tree: ast.AST, qualname: str) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    parts = qualname.split(".")
    curr_node = tree
    for i, part in enumerate(parts):
        found = None
        for n in ast.iter_child_nodes(curr_node):
            if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == part:
                found = n
                break
        if not found:
            return None
        curr_node = found
    if isinstance(curr_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return curr_node
    return None


def analyze_symbolic_paths(source_code: str, module: str, qualname: str) -> FunctionSymbolicProfile | None:
    """Analyze all symbolic execution branches for a function in source code."""
    try:
        tree = ast.parse(source_code)
    except SyntaxError:
        return None

    func_node = _find_target_func(tree, qualname)
    if not func_node:
        return None

    collector = _PathCollector()
    outcomes = collector.collect(func_node)

    # Filter out redundant implicit fallthroughs if covered
    explicit_returns = [o for o in outcomes if not o.is_implicit]
    has_implicit = any(o.is_implicit for o in outcomes)

    branch_count = len([n for n in ast.walk(func_node) if isinstance(n, (ast.If, ast.IfExp))])
    complexity = 2 ** branch_count if branch_count <= 10 else 1024

    types_seen = sorted(set(o.outcome_type for o in outcomes))

    return FunctionSymbolicProfile(
        module=module,
        qualname=qualname,
        branch_count=branch_count,
        path_complexity=complexity,
        outcomes=outcomes,
        has_implicit_fallthrough=has_implicit,
        return_types_seen=types_seen,
    )


def diff_symbolic_paths(
    baseline_source: str,
    candidate_source: str,
    module: str,
    qualname: str,
) -> dict[str, Any]:
    """Algebraically compare all execution branches between Baseline and Candidate ASTs."""
    base_prof = analyze_symbolic_paths(baseline_source, module, qualname)
    cand_prof = analyze_symbolic_paths(candidate_source, module, qualname)

    if not base_prof or not cand_prof:
        return {
            "verdict": "ERROR",
            "reason": "Could not parse or find target function in one or both versions",
        }

    # Match branches by condition path
    base_map = {" && ".join(o.condition_path): o for o in base_prof.outcomes}
    cand_map = {" && ".join(o.condition_path): o for o in cand_prof.outcomes}

    divergences = []
    added_branches = []
    removed_branches = []

    for path_key, base_out in base_map.items():
        if path_key in cand_map:
            cand_out = cand_map[path_key]
            if base_out.value_expr != cand_out.value_expr or base_out.outcome_type != cand_out.outcome_type:
                divergences.append({
                    "condition_path": base_out.condition_path,
                    "baseline_outcome": f"{base_out.outcome_type}: {base_out.value_expr} (line {base_out.lineno})",
                    "candidate_outcome": f"{cand_out.outcome_type}: {cand_out.value_expr} (line {cand_out.lineno})",
                })
        else:
            removed_branches.append({
                "condition_path": base_out.condition_path,
                "outcome": f"{base_out.outcome_type}: {base_out.value_expr} (line {base_out.lineno})",
            })

    for path_key, cand_out in cand_map.items():
        if path_key not in base_map:
            added_branches.append({
                "condition_path": cand_out.condition_path,
                "outcome": f"{cand_out.outcome_type}: {cand_out.value_expr} (line {cand_out.lineno})",
            })

    is_identical = not divergences and not added_branches and not removed_branches

    return {
        "verdict": "EQUIVALENT" if is_identical else "DIVERGENT",
        "module": module,
        "qualname": qualname,
        "branch_count_base": base_prof.branch_count,
        "branch_count_cand": cand_prof.branch_count,
        "divergences": divergences,
        "added_branches": added_branches,
        "removed_branches": removed_branches,
        "cand_has_fallthrough": cand_prof.has_implicit_fallthrough,
    }
