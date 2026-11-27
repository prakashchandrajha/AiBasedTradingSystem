"""Machine-Native AST Diagnostics Engine for git-tool.

Pinpoints source code lines, AST node diffs, and exact failing input vectors
so that an autonomous AI agent can self-correct in a single round-trip without
guessing.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
from typing import Any


def locate_symbol_node(tree: ast.AST, qualname: str) -> ast.AST | None:
    """Finds the AST FunctionDef/AsyncFunctionDef/ClassDef matching qualname."""
    parts = qualname.split(".")
    curr_nodes = [tree]

    for part in parts:
        next_nodes = []
        for n in curr_nodes:
            for item in getattr(n, "body", []):
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    if item.name == part:
                        next_nodes.append(item)
        if not next_nodes:
            return None
        curr_nodes = next_nodes

    return curr_nodes[0] if curr_nodes else None


def extract_return_expressions(node: ast.AST) -> list[tuple[int, str]]:
    """Finds all return and yield statements inside a function."""
    returns = []
    for item in ast.walk(node):
        if isinstance(item, ast.Return):
            expr_str = ast.unparse(item.value) if item.value is not None else "None"
            returns.append((getattr(item, "lineno", 0), expr_str))
        elif isinstance(item, ast.Yield):
            expr_str = f"yield {ast.unparse(item.value)}" if item.value is not None else "yield"
            returns.append((getattr(item, "lineno", 0), expr_str))
        elif isinstance(item, ast.YieldFrom):
            expr_str = f"yield from {ast.unparse(item.value)}"
            returns.append((getattr(item, "lineno", 0), expr_str))
    returns.sort(key=lambda r: r[0])
    return returns


def diagnose_function_divergence(
    module_rel_path: str,
    qualname: str,
    candidate_source: str,
    baseline_source: str | None,
    divergence: dict[str, Any],
) -> dict[str, Any]:
    """Produces machine-actionable diagnostic coordinates and remediation guidance."""
    diag: dict[str, Any] = {
        "function": divergence.get("function", qualname),
        "file": module_rel_path,
        "line_range": (0, 0),
        "kind": divergence.get("kind"),
        "field": divergence.get("field"),
        "input_args": divergence.get("input_args"),
        "baseline": divergence.get("baseline"),
        "candidate": divergence.get("candidate"),
        "max_ulp": divergence.get("max_ulp"),
        "ast_deltas": [],
        "remedy": "",
    }

    try:
        cand_tree = ast.parse(candidate_source)
        cand_node = locate_symbol_node(cand_tree, qualname)
    except SyntaxError:
        diag["remedy"] = f"Candidate file {module_rel_path} has a syntax error."
        return diag

    if cand_node is None:
        diag["remedy"] = f"Symbol '{qualname}' not found in candidate source {module_rel_path}."
        return diag

    start_line = getattr(cand_node, "lineno", 0)
    end_line = getattr(cand_node, "end_lineno", start_line)
    diag["line_range"] = (start_line, end_line)

    cand_returns = extract_return_expressions(cand_node)
    diag["candidate_returns"] = cand_returns

    base_returns = []
    if baseline_source:
        try:
            base_tree = ast.parse(baseline_source)
            base_node = locate_symbol_node(base_tree, qualname)
            if base_node:
                base_returns = extract_return_expressions(base_node)
                diag["baseline_returns"] = base_returns
        except Exception:
            pass

    # Compare return statements
    if base_returns and cand_returns:
        if base_returns != cand_returns:
            diag["ast_deltas"].append({
                "type": "RETURN_EXPR_CHANGED",
                "baseline_returns": [r[1] for r in base_returns],
                "candidate_returns": [r[1] for r in cand_returns],
            })

    # Build prescription
    field = divergence.get("field", "res")
    kind = divergence.get("kind", "NUMERIC")
    args = divergence.get("input_args")
    base_val = divergence.get("baseline")
    cand_val = divergence.get("candidate")

    if kind == "NUMERIC":
        diag["remedy"] = (
            f"Numeric divergence in '{qualname}' (lines {start_line}-{end_line} in {module_rel_path}). "
            f"On input {args}, candidate returned {cand_val} while baseline produced {base_val}. "
            f"Inspect return expressions {[r[1] for r in cand_returns]} for arithmetic deviations."
        )
    elif kind == "EXCEPTION":
        diag["remedy"] = (
            f"Exception mismatch in '{qualname}' (lines {start_line}-{end_line} in {module_rel_path}). "
            f"Candidate: {cand_val}, Baseline: {base_val} on input {args}."
        )
    else:
        diag["remedy"] = (
            f"Structural divergence in '{qualname}' (lines {start_line}-{end_line} in {module_rel_path}). "
            f"Return shape or data type diverged on input {args}."
        )

    return diag
