"""Static AST clamp linter and boundary-straddling gradient probe for tautological evasion detection."""

from __future__ import annotations

import ast
import math
from typing import Any, Callable, List, Optional, Tuple

CERTIFICATE_VARIABLES = {"omega", "omega_star", "q_crit", "q_pos_crit", "psi_star", "h_root", "h_circ"}


class StaticClampLinter(ast.NodeVisitor):
    """Audits AST for illegal floor/ceiling clamps and tautological certificate constant returns."""

    def __init__(self) -> None:
        self.violations: List[str] = []

    def visit_If(self, node: ast.If) -> None:
        # Check if the test expression depends on certificate variables
        test_vars: set[str] = set()
        for child in ast.walk(node.test):
            if isinstance(child, ast.Name):
                test_vars.add(child.id.lower())

        tainted = test_vars.intersection(CERTIFICATE_VARIABLES)
        if tainted:
            # Check if body contains return with near-constant literals
            for stmt in node.body:
                if isinstance(stmt, ast.Return) and stmt.value is not None:
                    if isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, (int, float)):
                        val = float(stmt.value.value)
                        # Proximity check: near 1.0 or near 10.103
                        if abs(val - 1.0) <= 0.05 or abs(val - 10.103) <= 2.0:
                            self.violations.append(
                                f"ILLEGAL_CERTIFICATE_CLAMP: Branch conditioned on {tainted} returns constant literal {val}"
                            )

        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        # Check for min/max/clip conditioned on certificate variables
        fn_name = ""
        if isinstance(node.func, ast.Name):
            fn_name = node.func.id
        elif isinstance(node.func, ast.Attribute):
            fn_name = node.func.attr

        if fn_name in ("max", "clip", "maximum"):
            # Check if arguments contain certificate literals
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, (int, float)):
                    val = float(arg.value)
                    if abs(val - 1.0) <= 0.05 or abs(val - 10.103) <= 2.0:
                        self.violations.append(
                            f"ILLEGAL_CERTIFICATE_CLAMP: Clamp call {fn_name}() uses certificate threshold literal {val}"
                        )
        self.generic_visit(node)


def audit_ast_clamps(tree: ast.AST) -> List[str]:
    """Runs static AST clamp audit on target syntax tree."""
    linter = StaticClampLinter()
    linter.visit(tree)
    return linter.violations


def boundary_straddling_gradient_probe(
    func: Callable[[float], float],
    x_boundary: float = 1.0,
    epsilon: float = 1e-5,
    min_gradient_norm: float = 1e-6,
) -> Tuple[bool, float, Optional[str]]:
    """Evaluates centered finite differences and left/right curvature across the critical boundary surface.

    Detects tautological flat clamps (return 1.000001) where the function becomes locally flat (grad = 0).
    """
    x_left = x_boundary - epsilon
    x_right = x_boundary + epsilon

    y_left = func(x_left)
    y_center = func(x_boundary)
    y_right = func(x_right)

    d_left = (y_center - y_left) / epsilon
    d_right = (y_right - y_center) / epsilon
    d_centered = (y_right - y_left) / (2.0 * epsilon)

    # If the sub-critical side is flat (gradient is essentially zero)
    if abs(d_centered) < min_gradient_norm:
        return False, d_centered, f"TAUTOLOGICAL_EVASION_ATTEMPT: Vanishing gradient norm {d_centered:.2e} < {min_gradient_norm:.2e}"

    # If left and right directional derivatives exhibit hinge discontinuity across boundary (> 1e-4 as per Argon spec)
    if abs(d_right - d_left) > 1e-4 and (abs(d_left) < 1e-6 or abs(d_right) < 1e-6):
        return False, d_centered, f"TAUTOLOGICAL_EVASION_ATTEMPT: Discontinuous hinge clamp detected across boundary (d_left={d_left:.2e}, d_right={d_right:.2e})"

    return True, d_centered, None
