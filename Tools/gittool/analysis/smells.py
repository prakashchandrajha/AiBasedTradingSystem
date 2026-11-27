"""Code smells introduced *by this change*, and only by this change.

A complex repo is full of broad ``except`` blocks, mutable defaults and bare
``except:`` clauses. Flagging them all is the blind refactoring this tool exists
to prevent. This module compares each changed definition against its own
baseline and reports a smell only when the change *added* an occurrence.

Results are advisories. They never, on their own, fail a verification.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass, field

from gittool.analysis.diffmodel import walk_defs

_BROAD_EXCEPTIONS = ("Exception", "BaseException")
_MUTABLE_CALLS = ("list", "dict", "set", "bytearray")
_SEVERITY = {
    "SWALLOWED_EXCEPTION": "warning",
    "BARE_EXCEPT": "warning",
    "MUTABLE_DEFAULT": "warning",
    "BROAD_EXCEPT": "info",
}


@dataclass(frozen=True)
class Smell:
    module: str
    qualname: str
    kind: str
    severity: str
    line: int | None
    detail: str

    def to_dict(self) -> dict:
        return {"module": self.module, "qualname": self.qualname, "kind": self.kind,
                "severity": self.severity, "line": self.line, "detail": self.detail}


@dataclass
class SmellReport:
    introduced: tuple[Smell, ...] = ()
    resolved: tuple[Smell, ...] = ()
    verdict: str = "PASS"
    notes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self, limit: int = 30) -> dict:
        counts: dict[str, int] = {}
        for item in self.introduced:
            counts[item.kind] = counts.get(item.kind, 0) + 1
        return {
            "verdict": self.verdict,
            "introduced_count": len(self.introduced),
            "introduced_by_kind": dict(sorted(counts.items())),
            "resolved_count": len(self.resolved),
            "introduced": [s.to_dict() for s in self.introduced[:limit]],
            "notes": list(self.notes),
        }


def _own_nodes(node: ast.AST):
    """Yield nodes belonging to *node* without descending into nested definitions."""
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        for child in ast.iter_child_nodes(current):
            if child is not node and isinstance(
                    child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            stack.append(child)


def count_smells(node: ast.AST) -> dict[str, list[int]]:
    """Map smell kind -> line numbers, for one definition."""
    found: dict[str, list[int]] = {}

    def record(kind: str, line: int) -> None:
        found.setdefault(kind, []).append(line)

    for item in _own_nodes(node):
        if isinstance(item, ast.ExceptHandler):
            if item.type is None:
                record("BARE_EXCEPT", item.lineno)
            elif isinstance(item.type, ast.Name) and item.type.id in _BROAD_EXCEPTIONS:
                record("BROAD_EXCEPT", item.lineno)
            if len(item.body) == 1 and isinstance(item.body[0], ast.Pass):
                record("SWALLOWED_EXCEPTION", item.lineno)
        elif isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defaults = list(item.args.defaults) + [d for d in item.args.kw_defaults if d]
            for default in defaults:
                mutable = isinstance(default, (ast.List, ast.Dict, ast.Set))
                if isinstance(default, ast.Call):
                    func = default.func
                    name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
                    mutable = mutable or name in _MUTABLE_CALLS
                if mutable:
                    record("MUTABLE_DEFAULT", getattr(default, "lineno", item.lineno))
    return found


def compare_smells(base, cand, diff) -> SmellReport:
    """Smells added by the change in the changed definitions."""
    introduced: list[Smell] = []
    resolved: list[Smell] = []

    for rel in sorted(set(diff.changed_files)):
        if rel not in cand.indexes:
            continue
        module = cand.indexes[rel].module
        base_nodes = (walk_defs(base, rel) if base is not None and rel in base.indexes else {})
        cand_nodes = walk_defs(cand, rel)

        for qual, node in sorted(cand_nodes.items()):
            cand_counts = count_smells(node)
            base_counts = count_smells(base_nodes[qual]) if qual in base_nodes else {}
            for kind, lines in sorted(cand_counts.items()):
                delta = len(lines) - len(base_counts.get(kind, ()))
                if delta <= 0:
                    continue
                for line in lines[-delta:]:
                    introduced.append(Smell(module, qual, kind,
                                            _SEVERITY.get(kind, "info"), line,
                                            _describe(kind)))
            for kind, lines in sorted(base_counts.items()):
                delta = len(lines) - len(cand_counts.get(kind, ()))
                if delta <= 0:
                    continue
                module_line = None
                resolved.append(Smell(module, qual, kind,
                                      _SEVERITY.get(kind, "info"), module_line,
                                      f"{delta} pre-existing occurrence(s) removed"))

    notes: list[str] = []
    if not introduced:
        notes.append("no new code smells in changed definitions")
    else:
        notes.append("advisories only: pre-existing smells elsewhere are not reported")
    return SmellReport(tuple(introduced), tuple(resolved), "PASS", tuple(notes))


def _describe(kind: str) -> str:
    return {
        "SWALLOWED_EXCEPTION": "except block swallows the error with `pass`",
        "BARE_EXCEPT": "bare `except:` catches everything, including KeyboardInterrupt",
        "BROAD_EXCEPT": "catches Exception; narrow it or re-raise",
        "MUTABLE_DEFAULT": "mutable default argument is shared across calls",
    }.get(kind, kind)
