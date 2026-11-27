"""Resolve call sites to definitions, and modules to the modules they import.

Resolution is heuristic by necessity (Python is dynamic), but it is *honest*
about it: anything that cannot be resolved to a project definition is recorded
as an unresolved call with a reason, never silently dropped. A dynamic dispatch
through a parameter is not a bug to hide; it is a blind spot to report.
"""
from __future__ import annotations

import builtins
from dataclasses import dataclass, field

from gittool.analysis.project import ProjectModel

_BUILTINS = frozenset(dir(builtins))
_EXTERNAL_KINDS = ("builtin", "external")


@dataclass(frozen=True)
class Edge:
    caller_module: str
    caller: str
    target_module: str
    target: str
    lineno: int


@dataclass(frozen=True)
class UnresolvedCall:
    module: str
    caller: str
    callee: str
    lineno: int
    kind: str          # builtin | external | dynamic | unknown


@dataclass
class CallGraph:
    edges: tuple[Edge, ...] = ()
    unresolved: tuple[UnresolvedCall, ...] = ()
    module_imports: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def callers_of(self, module: str, qual: str) -> tuple[tuple[str, str], ...]:
        out = {(e.caller_module, e.caller) for e in self.edges
               if e.target_module == module and e.target == qual}
        return tuple(sorted(out))

    def targets_of(self, module: str, qual: str) -> tuple[tuple[str, str], ...]:
        out = {(e.target_module, e.target) for e in self.edges
               if e.caller_module == module and e.caller == qual}
        return tuple(sorted(out))

    def importers_of(self, module: str) -> tuple[str, ...]:
        out = {m for m, targets in self.module_imports.items() if module in targets}
        return tuple(sorted(out))

    def relevant_blind_spots(self) -> tuple[UnresolvedCall, ...]:
        """Unresolved calls that could plausibly have named a project definition.

        A builtin or a third-party method is not a blind spot - it cannot be a
        project symbol. What *is*: a capitalised name resolving to no definition
        (a removed or misspelled class/function), or a ``self.``/``cls.``
        attribute that is not defined on the enclosing class (a removed or
        renamed method). Counting the whole unresolved list would drown the
        signal in ``print`` and ``str.strip``.
        """
        return tuple(u for u in self.unresolved
                     if u.kind == "unknown" or u.callee.startswith(("self.", "cls.")))

    def blind_spot_ratio(self) -> float:
        total = len(self.edges) + len(self.unresolved)
        return len(self.relevant_blind_spots()) / total if total else 0.0

    def to_dict(self) -> dict:
        by_kind: dict[str, int] = {}
        for call in self.unresolved:
            by_kind[call.kind] = by_kind.get(call.kind, 0) + 1
        return {
            "edges": len(self.edges),
            "unresolved": len(self.unresolved),
            "unresolved_by_kind": dict(sorted(by_kind.items())),
            "relevant_blind_spots": len(self.relevant_blind_spots()),
            "modules_with_imports": len(self.module_imports),
        }


def _resolve_module(model: ProjectModel, dotted: str) -> str | None:
    """Longest dotted prefix of *dotted* that is a real project module."""
    parts = dotted.split(".") if dotted else []
    for i in range(len(parts), 0, -1):
        candidate = ".".join(parts[:i])
        if candidate in model.modules:
            return candidate
    return None


def _class_of(caller: str, defs: dict) -> str | None:
    if "." not in caller:
        return None
    candidate = caller.rsplit(".", 1)[0]
    info = defs.get(candidate)
    return candidate if info is not None and info.kind == "class" else None


def _resolve_call(model: ProjectModel, module: str, caller: str, callee: str):
    """Return (target_module, target_qualname) or None."""
    defs = model.defs_for_module(module)
    head, _, rest = callee.partition(".")

    if head in ("self", "cls") and rest:
        enclosing = _class_of(caller, defs)
        if enclosing:
            qual = f"{enclosing}.{rest}"
            if qual in defs:
                return module, qual
        return None

    index = model.index_for_module(module)
    edge = index.imports.get(head) if index else None
    if edge is not None:
        name = edge.name
        base = edge.resolve(module, index.is_package)
        # from pkg.mod import Klass  ->  rest may be a method of Klass
        target_mod = _resolve_module(model, base)
        if target_mod:
            candidates = [rest] if rest else []
            if name:
                candidates.append(f"{name}.{rest}" if rest else name)
            for cand in candidates:
                if cand and cand in model.defs_for_module(target_mod):
                    return target_mod, cand
        # from pkg import mod  ->  mod is itself a module, rest are its members
        if name:
            deeper = _resolve_module(model, f"{base}.{name}" if base else name)
            if deeper and rest and rest in model.defs_for_module(deeper):
                return deeper, rest
        return None

    if callee in defs:
        return module, callee
    return None


def resolve_call(model: ProjectModel, module: str, caller: str, callee: str):
    """Public entry point for resolving one call site to a project definition."""
    return _resolve_call(model, module, caller, callee)


def _classify(model: ProjectModel, module: str, callee: str) -> str:
    head = callee.split(".", 1)[0]
    if head in _BUILTINS:
        return "builtin"
    index = model.index_for_module(module)
    if index and head in index.imports:
        return "external"
    if head in ("self", "cls"):
        return "dynamic"
    if head.islower():
        return "dynamic"
    return "unknown"


def build_call_graph(model: ProjectModel) -> CallGraph:
    edges: list[Edge] = []
    unresolved: list[UnresolvedCall] = []
    module_imports: dict[str, tuple[str, ...]] = {}

    for rel, index in model.indexes.items():
        module = index.module
        deps = []
        for target in index.import_targets():
            resolved = _resolve_module(model, target)
            if resolved and resolved != module:
                deps.append(resolved)
        module_imports[module] = tuple(sorted(set(deps)))

        for call in index.calls:
            hit = _resolve_call(model, module, call.caller, call.callee)
            if hit is None:
                unresolved.append(UnresolvedCall(
                    module, call.caller, call.callee, call.lineno,
                    _classify(model, module, call.callee)))
            else:
                edges.append(Edge(module, call.caller, hit[0], hit[1], call.lineno))

    edges.sort(key=lambda e: (e.caller_module, e.caller, e.lineno))
    unresolved.sort(key=lambda u: (u.module, u.lineno))
    return CallGraph(tuple(edges), tuple(unresolved), module_imports)
