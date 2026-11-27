"""Architectural rules: import cycles and declared layer boundaries.

Two checks, deliberately different in kind:

* **import cycles** are checked with or without any configuration. A new import
  edge that closes a cycle is an architectural regression by any standard, and a
  real project's layering is usually discoverable from the graph alone.
* **layer boundaries** are checked only against a human-owned
  ``contract/architecture.toml``. Inventing rules the maintainers never agreed
  to is exactly the blind refactoring this tool exists to prevent.

Only edges *newly introduced by the change* are examined. Pre-existing
violations are reported as context, never as the agent's fault.
"""
from __future__ import annotations

import fnmatch
import os
from collections import deque
from dataclasses import dataclass, field


@dataclass(frozen=True)
class LayerRule:
    name: str
    modules: tuple[str, ...]
    may_import: tuple[str, ...]
    description: str = ""


@dataclass
class Conventions:
    layers: tuple[LayerRule, ...] = ()
    forbidden: tuple[tuple[str, str], ...] = ()       # (importer_glob, imported_glob)
    from_contract: bool = False
    source: str = ""

    def layer_of(self, module: str, rel: str) -> str | None:
        for layer in self.layers:
            if any(_matches(p, module, rel) for p in layer.modules):
                return layer.name
        return None

    def to_dict(self) -> dict:
        return {
            "from_contract": self.from_contract,
            "source": self.source,
            "layers": [{"name": l.name, "modules": list(l.modules),
                        "may_import": list(l.may_import)} for l in self.layers],
            "forbidden_pairs": [list(p) for p in self.forbidden],
        }


def _matches(pattern: str, module: str, rel: str) -> bool:
    return fnmatch.fnmatch(module, pattern) or fnmatch.fnmatch(rel, pattern)


def load_conventions(root: str) -> Conventions:
    """Read ``contract/architecture.toml`` when present."""
    path = os.path.join(root, "contract", "architecture.toml")
    if not os.path.isfile(path):
        return Conventions()
    try:
        import tomllib

        with open(path, "rb") as handle:
            data = tomllib.load(handle)
    except Exception as exc:
        return Conventions(source=f"{path} unreadable: {exc}")

    layers = []
    for row in data.get("layer", []) or []:
        layers.append(LayerRule(
            name=str(row.get("name", "?")),
            modules=tuple(row.get("modules", []) or []),
            may_import=tuple(row.get("may_import", []) or []),
            description=str(row.get("description", "")),
        ))
    forbidden = []
    for row in data.get("forbidden", []) or []:
        importer, imported = row.get("importer"), row.get("imported")
        if importer and imported:
            forbidden.append((str(importer), str(imported)))
    return Conventions(tuple(layers), tuple(forbidden), True, path)


@dataclass(frozen=True)
class Violation:
    kind: str            # IMPORT_CYCLE | LAYER_VIOLATION | FORBIDDEN_DEP
    importer: str
    imported: str
    detail: str

    def to_dict(self) -> dict:
        return {"kind": self.kind, "importer": self.importer,
                "imported": self.imported, "detail": self.detail}


@dataclass
class ConventionReport:
    new_edges: tuple[tuple[str, str], ...] = ()
    violations: tuple[Violation, ...] = ()
    preexisting_cycles: tuple[tuple[str, ...], ...] = ()
    from_contract: bool = False
    verdict: str = "PASS"
    notes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def failed(self) -> bool:
        return self.verdict == "FAIL" or bool(self.violations)

    def to_dict(self, limit: int = 25) -> dict:
        counts: dict[str, int] = {}
        for item in self.violations:
            counts[item.kind] = counts.get(item.kind, 0) + 1
        return {
            "verdict": self.verdict,
            "from_contract": self.from_contract,
            "new_dependency_count": len(self.new_edges),
            "new_dependencies": [f"{a} -> {b}" for a, b in self.new_edges[:limit]],
            "violation_counts": dict(sorted(counts.items())),
            "violations": [v.to_dict() for v in self.violations[:limit]],
            "preexisting_cycle_count": len(self.preexisting_cycles),
            "notes": list(self.notes),
        }


def reachable(imports: dict, start: str, limit: int = 20000) -> set[str]:
    """Modules reachable from *start* by following project imports."""
    seen: set[str] = set()
    queue = deque([start])
    while queue and len(seen) < limit:
        node = queue.popleft()
        for nxt in imports.get(node, ()):
            if nxt not in seen:
                seen.add(nxt)
                queue.append(nxt)
    return seen


def check_conventions(conventions: Conventions, base, cand, graph,
                      new_edges: tuple[tuple[str, str], ...]) -> ConventionReport:
    """Judge only the import edges the change introduced."""
    violations: list[Violation] = []

    for importer, imported in new_edges:
        if importer in reachable(graph.module_imports, imported):
            violations.append(Violation(
                "IMPORT_CYCLE", importer, imported,
                f"new import closes a cycle: {imported} already reaches {importer}"))

    for importer, imported in new_edges:
        rel_importer = cand.modules.get(importer, importer)
        rel_imported = cand.modules.get(imported, imported)
        for pattern_a, pattern_b in conventions.forbidden:
            if _matches(pattern_a, importer, rel_importer) and \
                    _matches(pattern_b, imported, rel_imported):
                violations.append(Violation(
                    "FORBIDDEN_DEP", importer, imported,
                    f"contract forbids {pattern_a} importing {pattern_b}"))
        importer_layer = conventions.layer_of(importer, rel_importer)
        imported_layer = conventions.layer_of(imported, rel_imported)
        if importer_layer and imported_layer and importer_layer != imported_layer:
            rule = next(l for l in conventions.layers if l.name == importer_layer)
            if imported_layer not in rule.may_import and "*" not in rule.may_import:
                violations.append(Violation(
                    "LAYER_VIOLATION", importer, imported,
                    f"layer '{importer_layer}' may not import layer '{imported_layer}'"))

    deduped = tuple(dict.fromkeys(violations))
    verdict = "FAIL" if any(v.kind in ("IMPORT_CYCLE", "FORBIDDEN_DEP", "LAYER_VIOLATION")
                            for v in deduped) else "PASS"
    notes: list[str] = []
    if base is not None and not new_edges:
        notes.append("no new inter-module imports introduced")
    if not conventions.from_contract:
        notes.append("no contract/architecture.toml: layer boundaries not enforced")
    return ConventionReport(new_edges, deduped, (), conventions.from_contract,
                            verdict, tuple(notes))
