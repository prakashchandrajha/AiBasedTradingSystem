"""Git-Tool Monotonic Exception Debt Gate and Declarative Safe-Box Evaluator."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

from gittool.core.config import SafeBoxRule, SmellRadarConfig


@dataclass(frozen=True)
class ASTViolation:
    rule_id: str
    category: str  # "SWALLOWED_EXCEPTION" | "BROAD_CATCH" | "BARE_EXCEPT" | "SAFEBOX_BOUNDS"
    file_path: str
    line: int
    snippet: str
    rationale: str


class GenericASTGate(ast.NodeVisitor):
    """Evaluates monotonic exception debt and declarative .gittool.toml Safe-Box rules."""

    def __init__(
        self,
        file_path: str,
        smell_config: SmellRadarConfig,
        safebox_rules: List[SafeBoxRule],
    ) -> None:
        self.file_path = file_path
        self.smell_config = smell_config
        self.safebox_rules = safebox_rules
        self.violations: List[ASTViolation] = []
        self.bare_except_count = 0
        self.broad_catch_count = 0
        self.swallowed_count = 0

    def analyze(self, source_text: str) -> List[ASTViolation]:
        try:
            tree = ast.parse(source_text, filename=self.file_path)
            self.visit(tree)
        except SyntaxError as e:
            self.violations.append(
                ASTViolation(
                    rule_id="SYNTAX_ERROR",
                    category="SYNTAX",
                    file_path=self.file_path,
                    line=e.lineno or 1,
                    snippet=str(e.text or "").strip(),
                    rationale=f"File contains invalid syntax: {e.msg}",
                )
            )
        return self.violations

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        # 1. Bare except check
        if node.type is None:
            self.bare_except_count += 1
            if self.smell_config.ban_bare_except:
                self.violations.append(
                    ASTViolation(
                        rule_id="SMELL_BARE_EXCEPT",
                        category="BARE_EXCEPT",
                        file_path=self.file_path,
                        line=node.lineno,
                        snippet="except:",
                        rationale="Bare 'except:' traps SystemExit/KeyboardInterrupt and hides critical failures.",
                    )
                )

        # 2. Broad exception check
        has_raise = any(isinstance(stmt, ast.Raise) for stmt in ast.walk(node))
        exc_name = ""
        if isinstance(node.type, ast.Name):
            exc_name = node.type.id
        elif isinstance(node.type, ast.Attribute):
            exc_name = node.type.attr

        if exc_name in self.smell_config.broad_exception_types and not has_raise:
            self.broad_catch_count += 1
            if self.smell_config.allow_new_broad_catches == 0:
                self.violations.append(
                    ASTViolation(
                        rule_id="SMELL_BROAD_CATCH",
                        category="BROAD_CATCH",
                        file_path=self.file_path,
                        line=node.lineno,
                        snippet=f"except {exc_name}:",
                        rationale=f"Broad catch of '{exc_name}' without re-raising masks runtime faults.",
                    )
                )

        # 3. Swallowed exception check (pass, continue, return literal)
        swallow_kind = ""
        if node.body:
            last_stmt = node.body[-1]
            if isinstance(last_stmt, ast.Pass):
                swallow_kind = "pass"
            elif isinstance(last_stmt, ast.Continue):
                swallow_kind = "continue"
            elif isinstance(last_stmt, ast.Return) and isinstance(last_stmt.value, ast.Constant):
                swallow_kind = f"return {last_stmt.value.value!r}"

        if swallow_kind and not has_raise:
            self.swallowed_count += 1
            if self.smell_config.allow_new_swallowed_exceptions == 0:
                self.violations.append(
                    ASTViolation(
                        rule_id="SMELL_SWALLOWED_EXC",
                        category="SWALLOWED_EXCEPTION",
                        file_path=self.file_path,
                        line=node.lineno,
                        snippet=f"except ...: {swallow_kind}",
                        rationale="Exception block terminates in pass, continue, or constant return without re-raising.",
                    )
                )

        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            if isinstance(target, ast.Name):
                self._check_safebox_rule(target.id, node.value, node.lineno)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if isinstance(node.target, ast.Name) and node.value is not None:
            self._check_safebox_rule(node.target.id, node.value, node.lineno)
        self.generic_visit(node)

    def _check_safebox_rule(self, symbol_name: str, value_node: ast.expr, lineno: int) -> None:
        for rule in self.safebox_rules:
            if not re.fullmatch(rule.symbol_pattern, symbol_name):
                continue

            if not isinstance(value_node, ast.Constant):
                self.violations.append(
                    ASTViolation(
                        rule_id=rule.id,
                        category="SAFEBOX_BOUNDS",
                        file_path=self.file_path,
                        line=lineno,
                        snippet=f"{symbol_name} = {ast.unparse(value_node)}",
                        rationale=f"Safe-Box symbol '{symbol_name}' must be assigned a static literal constant.",
                    )
                )
                continue

            val = value_node.value
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                if (rule.min_value is not None and val < rule.min_value) or (
                    rule.max_value is not None and val > rule.max_value
                ):
                    self.violations.append(
                        ASTViolation(
                            rule_id=rule.id,
                            category="SAFEBOX_BOUNDS",
                            file_path=self.file_path,
                            line=lineno,
                            snippet=f"{symbol_name} = {val}",
                            rationale=f"{rule.rationale} (Got {val}, expected [{rule.min_value}, {rule.max_value}]).",
                        )
                    )
            elif rule.allowed_set is not None and str(val) not in rule.allowed_set:
                self.violations.append(
                    ASTViolation(
                        rule_id=rule.id,
                        category="SAFEBOX_BOUNDS",
                        file_path=self.file_path,
                        line=lineno,
                        snippet=f"{symbol_name} = {val!r}",
                        rationale=f"{rule.rationale} (Got {val!r}, allowed: {rule.allowed_set}).",
                    )
                )


def check_monotonic_debt(
    file_path: str,
    head_text: str,
    staged_text: str,
    smell_config: SmellRadarConfig,
    safebox_rules: List[SafeBoxRule],
) -> Tuple[bool, List[ASTViolation]]:
    """Enforces Delta D(f) <= 0 and D_bare(f) <= 0 between HEAD and staged blobs."""
    head_gate = GenericASTGate(file_path, smell_config, safebox_rules)
    staged_gate = GenericASTGate(file_path, smell_config, safebox_rules)

    if head_text:
        head_gate.analyze(head_text)
    staged_violations = staged_gate.analyze(staged_text)

    # Monotonic debt calculations
    head_total_smells = head_gate.bare_except_count + head_gate.broad_catch_count + head_gate.swallowed_count
    staged_total_smells = staged_gate.bare_except_count + staged_gate.broad_catch_count + staged_gate.swallowed_count

    delta_d = staged_total_smells - head_total_smells
    delta_bare = staged_gate.bare_except_count - head_gate.bare_except_count

    # If debt increased or any safebox violations occurred, reject
    has_safebox_violations = any(v.category == "SAFEBOX_BOUNDS" for v in staged_violations)
    if delta_d > 0 or delta_bare > 0 or has_safebox_violations:
        return False, staged_violations

    return True, []
