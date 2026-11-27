"""Walk outward from every change to everything that could break.

Two independent closures are computed:

* the **call closure** - reverse call-graph edges: who calls the changed code,
  transitively. This is where collateral damage actually lives.
* the **import closure** - reverse import edges: who at least loads the changed
  code's module. Weaker evidence, but it catches a module imported for its side
  effects, where the change alters the effect rather than a return value.

The report is explicit about its own confidence. Dynamic dispatch is invisible
to a call graph, so the blind-spot count is surfaced rather than hidden, and
``confidence`` drops when the closure hit a hop limit.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from gittool.analysis.callgraph import CallGraph
from gittool.analysis.diffmodel import DiffModel
from gittool.analysis.project import ProjectModel

_HIGH, _MEDIUM, _LOW = "high", "medium", "low"
_CALLABLE_KINDS = ("function", "async_function", "method", "async_method")


@dataclass(frozen=True)
class ImpactedDef:
    module: str
    qualname: str
    hops: int
    risk: str
    reason: str            # changed | caller | importer | public_entry


@dataclass
class ImpactReport:
    seeds: tuple[tuple[str, str], ...] = ()
    impacted: tuple[ImpactedDef, ...] = ()
    impacted_modules: tuple[str, ...] = ()
    public_surface: tuple[str, ...] = ()
    harvest_targets: dict[str, tuple[str, ...]] = field(default_factory=dict)
    blind_spots: int = 0
    confidence: str = _HIGH
    notes: tuple[str, ...] = ()

    def to_dict(self, limit: int = 60) -> dict:
        counts: dict[str, int] = {}
        for item in self.impacted:
            counts[item.risk] = counts.get(item.risk, 0) + 1
        return {
            "seed_count": len(self.seeds),
            "impacted_count": len(self.impacted),
            "risk_counts": dict(sorted(counts.items())),
            "impacted_modules": list(self.impacted_modules),
            "public_surface": list(self.public_surface),
            "harvest_targets": {m: list(q) for m, q in sorted(self.harvest_targets.items())},
            "blind_spots": self.blind_spots,
            "confidence": self.confidence,
            "notes": list(self.notes),
            "top": [
                {"module": i.module, "qualname": i.qualname, "hops": i.hops,
                 "risk": i.risk, "reason": i.reason}
                for i in self.impacted[:limit]
            ],
            "truncated": max(len(self.impacted) - limit, 0),
        }


def _reverse_call_index(graph: CallGraph) -> dict:
    rev: dict[tuple[str, str], set] = {}
    for edge in graph.edges:
        rev.setdefault((edge.target_module, edge.target), set()).add(
            (edge.caller_module, edge.caller))
    return {k: tuple(sorted(v)) for k, v in rev.items()}


def _reverse_import_index(model: ProjectModel, graph: CallGraph) -> dict:
    """Importers keyed by both resolved module and raw dotted target.

    Keying on the raw target as well means a *deleted* module still has its
    former importers reported, which is exactly when that information matters.
    """
    rev: dict[str, set] = {}
    for module, targets in graph.module_imports.items():
        for target in targets:
            rev.setdefault(target, set()).add(module)
    for index in model.indexes.values():
        for target in index.import_targets():
            rev.setdefault(target, set()).add(index.module)
    return {k: tuple(sorted(v)) for k, v in rev.items()}


def _risk_for(hops: int, reason: str) -> str:
    if reason == "changed":
        return _HIGH
    if hops <= 1 and reason == "caller":
        return _HIGH
    if reason in ("caller", "public_entry") or hops <= 2:
        return _MEDIUM
    return _LOW


def compute_impact(diff: DiffModel, model: ProjectModel, graph: CallGraph, *,
                   call_hops: int = 3, import_hops: int = 2,
                   harvest_hops: int = 2, max_nodes: int = 4000) -> ImpactReport:
    """Compute the blast radius of the changes in *diff* over *model*/*graph*."""
    seeds: list[tuple[str, str]] = []
    for change in diff.changes:
        seeds.append((change.module, change.qualname))
    for rel in diff.added_files:
        index = model.indexes.get(rel)
        if index:
            seeds.append((index.module, "<module>"))
    for rel in diff.removed_files:
        seeds.append((rel[:-3].replace("/", "."), "<module>"))
    seeds = list(dict.fromkeys(seeds))
    if not seeds:
        return ImpactReport(confidence=_HIGH, notes=("no definition-level change detected",))

    rev_calls = _reverse_call_index(graph)
    rev_imports = _reverse_import_index(model, graph)

    impacted: dict[tuple[str, str], ImpactedDef] = {}
    for module, qual in seeds:
        impacted[(module, qual)] = ImpactedDef(module, qual, 0, _HIGH, "changed")

    queue = deque((m, q, 0) for m, q in seeds)
    truncated = False
    while queue:
        module, qual, hops = queue.popleft()
        if hops >= call_hops:
            continue
        for caller_module, caller in rev_calls.get((module, qual), ()):
            key = (caller_module, caller)
            if key in impacted:
                continue
            if len(impacted) >= max_nodes:
                truncated = True
                continue
            impacted[key] = ImpactedDef(caller_module, caller, hops + 1,
                                        _risk_for(hops + 1, "caller"), "caller")
            queue.append((caller_module, caller, hops + 1))

    # import closure (separate hop budget, weaker evidence)
    import_queue = deque((m, 0) for m, _q in seeds)
    seen_modules = {m for m, _q in seeds}
    imported_extra: set[str] = set()
    while import_queue:
        module, hops = import_queue.popleft()
        if hops >= import_hops:
            continue
        for importer in rev_imports.get(module, ()):
            if importer in seen_modules:
                continue
            seen_modules.add(importer)
            imported_extra.add(importer)
            import_queue.append((importer, hops + 1))

    public_surface: list[str] = []
    for (module, qual), item in impacted.items():
        defs = model.defs_for_module(module)
        info = defs.get(qual)
        if info is None or qual == "<module>":
            continue
        if info.is_public and not rev_calls.get((module, qual)):
            public_surface.append(f"{module}:{qual}")

    harvest: dict[str, list[str]] = {}
    for (module, qual), item in impacted.items():
        if qual == "<module>" or item.hops > harvest_hops:
            continue
        defs = model.defs_for_module(module)
        info = defs.get(qual)
        if info is not None and info.kind in _CALLABLE_KINDS:
            harvest.setdefault(module, []).append(qual)

    ordered = sorted(impacted.values(), key=lambda i: (i.hops, i.module, i.qualname))
    blind = len(graph.relevant_blind_spots())
    ratio = graph.blind_spot_ratio()
    if truncated or ratio > 0.6:
        confidence = _LOW
    elif ratio > 0.3:
        confidence = _MEDIUM
    else:
        confidence = _HIGH

    notes: list[str] = []
    if len(graph.unresolved) > 4 * max(blind, 1):
        notes.append(
            f"{len(graph.unresolved)} unresolved calls ignored "
            f"({blind} project-relevant blind spots)")
    if truncated:
        notes.append(f"call closure truncated at {max_nodes} nodes")
    if not harvest:
        notes.append("no callable harvest targets found (changes may be module-level)")
    if imported_extra:
        notes.append(f"{len(imported_extra)} additional module(s) import changed modules")

    return ImpactReport(
        seeds=tuple(seeds),
        impacted=tuple(ordered),
        impacted_modules=tuple(sorted({i.module for i in ordered} | imported_extra)),
        public_surface=tuple(sorted(set(public_surface))),
        harvest_targets={m: tuple(sorted(set(q))) for m, q in sorted(harvest.items())},
        blind_spots=blind, confidence=confidence, notes=tuple(notes),
    )
