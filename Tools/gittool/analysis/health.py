"""Static project health audit with explicit limits on its evidence.

This module does not execute tests, so source references can never establish
that a module is tested or qualify it for the BEST tier.
"""
from __future__ import annotations

import ast
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from gittool.analysis.callgraph import build_call_graph
from gittool.analysis.environment import discover_environment
from gittool.analysis.mock_detector import scan_test_files_for_mocks
from gittool.analysis.project import ProjectModel, build_project_model, is_test_file
from gittool.analysis.smells import count_smells


@dataclass
class ModuleHealth:
    module: str
    file_rel: str
    tier: str  # "BEST" | "GOOD" | "BAD" | "WORST"
    reasons: list[str] = field(default_factory=list)
    caller_count: int = 0
    test_reference_detected: bool = False
    smell_count: int = 0
    invariant_reference_detected: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "module": self.module,
            "file": self.file_rel,
            "tier": self.tier,
            "reasons": self.reasons,
            "caller_count": self.caller_count,
            "is_tested": False,
            "test_reference_detected": self.test_reference_detected,
            "test_evidence": "REFERENCE_ONLY" if self.test_reference_detected else "NONE",
            "smell_count": self.smell_count,
            "has_invariants": False,
            "invariant_reference_detected": self.invariant_reference_detected,
        }


@dataclass
class HealthReport:
    root: str
    total_files: int
    total_modules: int
    best_count: int
    good_count: int
    bad_count: int
    worst_count: int
    worst_modules: list[ModuleHealth] = field(default_factory=list)
    bad_modules: list[ModuleHealth] = field(default_factory=list)
    good_modules: list[ModuleHealth] = field(default_factory=list)
    best_modules: list[ModuleHealth] = field(default_factory=list)
    orphaned_modules: list[str] = field(default_factory=list)
    untested_core_modules: list[str] = field(default_factory=list)
    smells_summary: dict[str, int] = field(default_factory=dict)
    environment_gaps: list[str] = field(default_factory=list)

    def to_dict(self, limit: int = 20) -> dict[str, Any]:
        return {
            "root": self.root,
            "evidence_scope": "STATIC_ANALYSIS",
            "total_files": self.total_files,
            "total_modules": self.total_modules,
            "summary": {
                "BEST": self.best_count,
                "GOOD": self.good_count,
                "BAD": self.bad_count,
                "WORST": self.worst_count,
            },
            "worst_sample": [m.to_dict() for m in self.worst_modules[:limit]],
            "bad_sample": [m.to_dict() for m in self.bad_modules[:limit]],
            "good_count": self.good_count,
            "best_sample": [m.to_dict() for m in self.best_modules[:limit]],
            "orphaned_count": len(self.orphaned_modules),
            "orphaned_sample": self.orphaned_modules[:limit],
            "untested_core_count": len(self.untested_core_modules),
            "untested_core_sample": self.untested_core_modules[:limit],
            "smells_summary": self.smells_summary,
            "environment_gaps_count": len(self.environment_gaps),
            "environment_gaps_sample": self.environment_gaps[:limit],
        }


def audit_project_health(root: str, model: ProjectModel | None = None) -> HealthReport:
    """Execute a comprehensive quantitative health audit across a project repository."""
    root = os.path.abspath(root)
    if model is None:
        model = build_project_model(root)

    graph = build_call_graph(model)
    env_spec = discover_environment(root)

    # 1. Collect all test contents for coverage indexing
    test_contents: dict[str, str] = {}
    for rel, abs_p in model.files.items():
        if is_test_file(rel):
            try:
                test_contents[rel] = Path(abs_p).read_text(encoding="utf-8")
            except Exception:
                pass

    all_test_blob = "\n".join(test_contents.values())

    # 2. Check smells across all Python files
    file_smells: dict[str, dict[str, list[int]]] = {}
    total_smells: dict[str, int] = {}
    for rel, abs_p in model.files.items():
        if not rel.endswith(".py"):
            continue
        try:
            tree = ast.parse(Path(abs_p).read_text(encoding="utf-8"), filename=rel)
            found: dict[str, list[int]] = {}
            targets = [tree] + [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
            for node in targets:
                for k, lines in count_smells(node).items():
                    found.setdefault(k, []).extend(lines)
            if found:
                file_smells[rel] = found
                for k, lines in found.items():
                    total_smells[k] = total_smells.get(k, 0) + len(lines)
        except Exception:
            file_smells[rel] = {"PARSE_ERROR": [1]}
            total_smells["PARSE_ERROR"] = total_smells.get("PARSE_ERROR", 0) + 1

    # 3. Classify modules
    module_health_list: list[ModuleHealth] = []
    orphaned_modules: list[str] = []
    untested_core_modules: list[str] = []

    for mod, rel in sorted(model.modules.items()):
        if is_test_file(rel) or "gittool" in rel or "fixtures" in rel:
            continue

        base_name = os.path.basename(rel).replace(".py", "")
        callers = [e for e in graph.edges if e.target_module == mod]
        importers = [m for m, imps in graph.module_imports.items() if mod in imps]
        caller_count = len(callers) + len(importers)

        test_reference_detected = (
            f"import {base_name}" in all_test_blob
            or f"from {mod}" in all_test_blob
            or f"{mod}." in all_test_blob
        )

        smells = file_smells.get(rel, {})
        has_swallowed = "SWALLOWED_EXCEPTION" in smells or "BARE_EXCEPT" in smells or "PARSE_ERROR" in smells
        smell_count = sum(len(lines) for lines in smells.values())
        invariant_reference_detected = any(
            "invariants" in Path(rel).parts and base_name in content
            for rel, content in test_contents.items()
        )

        reasons: list[str] = []
        tier = "GOOD"

        # Tier decision rules
        if has_swallowed:
            tier = "WORST"
            for k in ("SWALLOWED_EXCEPTION", "BARE_EXCEPT", "PARSE_ERROR"):
                if k in smells:
                    reasons.append(f"{k} at lines {smells[k]}")
        elif caller_count == 0 and not rel.startswith("scripts/"):
            tier = "BAD"
            orphaned_modules.append(mod)
            reasons.append("Orphaned module: 0 static incoming callers or imports")
            if rel.startswith("src/"):
                untested_core_modules.append(rel)
                reasons.append("Production core module with 0 callers")
        elif not test_reference_detected and rel.startswith("src/"):
            tier = "BAD"
            untested_core_modules.append(rel)
            reasons.append("Untested production module: 0 mentions in test suite")
        elif test_reference_detected and smell_count == 0:
            tier = "GOOD"
            reasons.append("Test reference detected; execution and results were not checked by this static audit")
        else:
            tier = "GOOD"
            if invariant_reference_detected:
                reasons.append("Invariant test reference detected; execution and results were not checked")
            if smell_count > 0:
                reasons.append(f"Minor smells: {smell_count} non-critical occurrences")

        mh = ModuleHealth(
            module=mod,
            file_rel=rel,
            tier=tier,
            reasons=reasons,
            caller_count=caller_count,
            test_reference_detected=test_reference_detected,
            smell_count=smell_count,
            invariant_reference_detected=invariant_reference_detected,
        )
        module_health_list.append(mh)

    worst_mods = [m for m in module_health_list if m.tier == "WORST"]
    bad_mods = [m for m in module_health_list if m.tier == "BAD"]
    good_mods = [m for m in module_health_list if m.tier == "GOOD"]
    best_mods = [m for m in module_health_list if m.tier == "BEST"]

    env_dict = env_spec.to_dict()
    env_gaps = env_dict.get("referenced_but_undeclared", [])

    return HealthReport(
        root=root,
        total_files=len(model.files),
        total_modules=len(model.modules),
        best_count=len(best_mods),
        good_count=len(good_mods),
        bad_count=len(bad_mods),
        worst_count=len(worst_mods),
        worst_modules=worst_mods,
        bad_modules=bad_mods,
        good_modules=good_mods,
        best_modules=best_mods,
        orphaned_modules=orphaned_modules,
        untested_core_modules=untested_core_modules,
        smells_summary=total_smells,
        environment_gaps=env_gaps,
    )
