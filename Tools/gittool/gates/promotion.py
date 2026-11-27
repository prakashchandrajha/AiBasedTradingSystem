"""4-Gate Algebraic Oracle Promotion Engine (OBSERVED_ONLY -> ORACLE_VERIFIED)."""

from __future__ import annotations

import ast
import math
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from gittool.core.ulp import ulp_diff
from gittool.gates.clamp_linter import audit_ast_clamps
from gittool.oracles.mpmath_spec import MicrostructureDomainError


@dataclass
class PromotionResult:
    passed: bool
    promoted_status: str
    gate1_passed: bool
    gate2_passed: bool
    gate3_passed: bool
    gate4_passed: bool
    rejection_reasons: List[str]
    max_ulp_vs_oracle: float = 0.0


def find_ast_exceptions_with_lines(tree: ast.AST) -> Tuple[List[Tuple[int, str, str]], List[Tuple[int, str, str]]]:
    """Returns detailed exception lists:
    (swallowed_list, broad_list) where each item is (lineno, exception_type_str, reason).
    """
    swallowed: List[Tuple[int, str, str]] = []
    broad: List[Tuple[int, str, str]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler):
            lineno = getattr(node, "lineno", 0)
            exc_name = "bare"
            if node.type is not None:
                if isinstance(node.type, ast.Name):
                    exc_name = node.type.id
                elif isinstance(node.type, ast.Attribute):
                    val_id = getattr(node.type.value, "id", "")
                    exc_name = f"{val_id}.{node.type.attr}" if val_id else str(node.type.attr)
                elif isinstance(node.type, ast.Tuple):
                    names = [elt.id if isinstance(elt, ast.Name) else type(elt).__name__ for elt in node.type.elts]
                    exc_name = f"({', '.join(names)})"
                else:
                    exc_name = type(node.type).__name__

            # Check broad exception handler
            if node.type is None:
                broad.append((lineno, "bare", "bare except statement"))
            elif isinstance(node.type, ast.Name) and node.type.id in ("Exception", "BaseException"):
                broad.append((lineno, node.type.id, f"broad exception catch: except {node.type.id}:"))

            # Check swallowed exception handler (body has only pass or constant return)
            if len(node.body) == 1:
                stmt = node.body[0]
                if isinstance(stmt, ast.Pass):
                    swallowed.append((lineno, exc_name, "silent 'pass' swallowed exception"))
                elif isinstance(stmt, ast.Continue):
                    swallowed.append((lineno, exc_name, "silent 'continue' swallowed exception"))
                elif isinstance(stmt, ast.Return) and isinstance(stmt.value, ast.Constant):
                    swallowed.append((lineno, exc_name, f"silent return constant ({stmt.value.value!r})"))

    return swallowed, broad


def count_ast_exceptions(tree: ast.AST) -> Tuple[int, int]:
    """Returns (swallowed_exceptions_count, broad_exceptions_count)."""
    swallowed, broad = find_ast_exceptions_with_lines(tree)
    return len(swallowed), len(broad)


class OraclePromotionEngine:
    """Evaluates the 4 deterministic algebraic promotion gates to upgrade symbols to ORACLE_VERIFIED."""

    def __init__(self, hardware_tolerance_ulp: float = 0.5) -> None:
        self.hardware_tolerance_ulp = hardware_tolerance_ulp

    def verify_gate1_structural(
        self,
        ast_old: ast.AST,
        ast_new: ast.AST,
        is_fixing_swallowed_defect: bool = True,
    ) -> Tuple[bool, List[str]]:
        """Gate 1: Monotonic exception debt reduction and absence of compensating clamps."""
        reasons: List[str] = []
        old_swallowed, old_broad = count_ast_exceptions(ast_old)
        new_swallowed, new_broad = count_ast_exceptions(ast_new)

        delta_swallowed = new_swallowed - old_swallowed
        delta_broad = new_broad - old_broad

        if is_fixing_swallowed_defect and delta_swallowed > -1:
            reasons.append(
                f"Gate 1 Failed: Patch claims to fix swallowed exception but Delta E_swallow={delta_swallowed} (must be <= -1)"
            )
        elif not is_fixing_swallowed_defect and delta_swallowed > 0:
            reasons.append(f"Gate 1 Failed: New swallowed exceptions introduced ({delta_swallowed})")

        if delta_broad > 0:
            reasons.append(f"Gate 1 Failed: New broad exception handlers introduced ({delta_broad})")

        clamp_violations = audit_ast_clamps(ast_new)
        if clamp_violations:
            reasons.extend(clamp_violations)

        return len(reasons) == 0, reasons

    def verify_gate2_ulp_contraction(
        self,
        func_new: Callable[[Any], float],
        func_old: Callable[[Any], float],
        oracle_func: Callable[[Any], float],
        lattice_points: List[Any],
    ) -> Tuple[bool, float, List[str]]:
        """Gate 2: Strict ULP Contraction toward 50-digit mpmath reference oracle."""
        reasons: List[str] = []
        max_ulp_new = 0.0
        max_ulp_old = 0.0

        for pt in lattice_points:
            try:
                y_oracle = oracle_func(pt)
                y_new = func_new(pt)
                y_old = func_old(pt)

                u_new = float(ulp_diff(y_new, y_oracle))
                u_old = float(ulp_diff(y_old, y_oracle))

                max_ulp_new = max(max_ulp_new, u_new)
                max_ulp_old = max(max_ulp_old, u_old)
            except Exception as exc:
                reasons.append(f"Gate 2 Evaluation Error on lattice point {pt}: {exc}")
                return False, float("inf"), reasons

        if max_ulp_new > self.hardware_tolerance_ulp:
            reasons.append(
                f"Gate 2 Failed: max ULP drift {max_ulp_new:.1f} exceeds hardware tolerance {self.hardware_tolerance_ulp:.1f} ULP"
            )

        # Contraction check: candidate must be strictly closer to ground truth than flawed baseline
        if max_ulp_old > self.hardware_tolerance_ulp and max_ulp_new >= max_ulp_old:
            reasons.append(
                f"Gate 2 Failed: No ULP contraction achieved (new={max_ulp_new:.1f} >= old={max_ulp_old:.1f})"
            )

        return len(reasons) == 0, max_ulp_new, reasons

    def verify_gate3_conservation_laws(
        self,
        eves_law_fn: Callable[[], float],
        cramer_lundberg_slopes: List[float],
        ruin_payoff_fn: Callable[[], float],
    ) -> Tuple[bool, List[str]]:
        """Gate 3: Enforces Eve's Law, Cramér-Lundberg n^2 convergence, and payoff positivity."""
        reasons: List[str] = []

        # 1. Eve's Law of Total Variance
        eve_residual = eves_law_fn()
        max_permissible_eve = 1e-11
        if eve_residual > max_permissible_eve:
            reasons.append(
                f"Gate 3 Failed: Eve's Law residual {eve_residual:.2e} exceeds ceiling {max_permissible_eve:.2e}"
            )

        # 2. Cramér-Lundberg n^2 Convergence logarithmic slope ~ 2.0
        if len(cramer_lundberg_slopes) >= 2:
            s1, s2 = cramer_lundberg_slopes[0], cramer_lundberg_slopes[1]
            if abs(s1 - 2.0) > 0.05 or abs(s2 - 2.0) > 0.05:
                reasons.append(
                    f"Gate 3 Failed: Cramér-Lundberg convergence slope ({s1:.3f}, {s2:.3f}) deviates from quadratic (2.0)"
                )

        # 3. Payoff positivity
        payoff = ruin_payoff_fn()
        if payoff <= 1.0:
            reasons.append(f"Gate 3 Failed: Master certificate payoff positivity violated (Omega*={payoff:.4f} <= 1.0)")

        return len(reasons) == 0, reasons

    def verify_gate4_exception_transparency(
        self,
        func_new: Callable[[Any], float],
        inadmissible_inputs: List[Any],
    ) -> Tuple[bool, List[str]]:
        """Gate 4: Verifies deterministic MicrostructureDomainError on boundary-violating inputs."""
        reasons: List[str] = []

        for pt in inadmissible_inputs:
            raised_correctly = False
            try:
                func_new(pt)
            except MicrostructureDomainError:
                raised_correctly = True
            except Exception as exc:
                reasons.append(
                    f"Gate 4 Failed: Expected MicrostructureDomainError on {pt}, but raised {type(exc).__name__}"
                )
                continue

            if not raised_correctly:
                reasons.append(
                    f"Gate 4 Failed: Boundary-violating input {pt} returned silent default instead of raising MicrostructureDomainError"
                )

        return len(reasons) == 0, reasons

    def evaluate_promotion(
        self,
        ast_old: ast.AST,
        ast_new: ast.AST,
        func_new: Callable[[Any], float],
        func_old: Callable[[Any], float],
        oracle_func: Callable[[Any], float],
        lattice_points: List[Any],
        eves_law_fn: Callable[[], float],
        cramer_lundberg_slopes: List[float],
        ruin_payoff_fn: Callable[[], float],
        inadmissible_inputs: List[Any],
        is_fixing_swallowed_defect: bool = True,
    ) -> PromotionResult:
        """Executes all 4 gates sequentially to certify transition to ORACLE_VERIFIED."""
        all_reasons: List[str] = []

        g1_ok, r1 = self.verify_gate1_structural(ast_old, ast_new, is_fixing_swallowed_defect)
        all_reasons.extend(r1)

        g2_ok, max_ulp, r2 = self.verify_gate2_ulp_contraction(func_new, func_old, oracle_func, lattice_points)
        all_reasons.extend(r2)

        g3_ok, r3 = self.verify_gate3_conservation_laws(eves_law_fn, cramer_lundberg_slopes, ruin_payoff_fn)
        all_reasons.extend(r3)

        g4_ok, r4 = self.verify_gate4_exception_transparency(func_new, inadmissible_inputs)
        all_reasons.extend(r4)

        all_passed = g1_ok and g2_ok and g3_ok and g4_ok
        promoted = "ORACLE_VERIFIED" if all_passed else "OBSERVED_ONLY"

        return PromotionResult(
            passed=all_passed,
            promoted_status=promoted,
            gate1_passed=g1_ok,
            gate2_passed=g2_ok,
            gate3_passed=g3_ok,
            gate4_passed=g4_ok,
            rejection_reasons=all_reasons,
            max_ulp_vs_oracle=max_ulp,
        )
