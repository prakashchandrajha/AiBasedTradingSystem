"""Detect call sites the change just broke, statically.

A test suite only covers the call sites it happens to execute. This gate covers
*every* call site in the project: each call that resolves to a project
definition is re-checked against the candidate shape and reported only when the
failure is new.  Calls that were already invalid in the baseline remain context
instead of becoming a new failure merely because the gate noticed them.

Reasons (matching the report schema):
    ARITY           too many or too few positional arguments
    UNKNOWN_KWARG   a keyword the new signature no longer accepts
    REMOVED_SYMBOL  a call to something that no longer exists

A call that passes ``*args``/``**kwargs`` cannot be judged statically; it is
reported as *uncertain*, never silently treated as safe.
"""
from __future__ import annotations

from dataclasses import dataclass

from gittool.analysis.callgraph import CallGraph, resolve_call
from gittool.analysis.diffmodel import DiffModel
from gittool.analysis.project import ProjectModel

_ARITY_PREFIXES = ("TOO_MANY_POSITIONAL", "MISSING_ARG", "MISSING_KWONLY")


@dataclass(frozen=True)
class BrokenCaller:
    target: str          # "module:qualname" of the callee
    caller: str          # "module:qualname" of the call site's owner
    file: str
    line: int
    reason: str          # ARITY | UNKNOWN_KWARG | REMOVED_SYMBOL
    witness: str
    confidence: str = "exact"
    prescription: str = ""

    def to_dict(self) -> dict:
        return {
            "target": self.target, "caller": self.caller, "file": self.file,
            "line": self.line, "reason": self.reason, "witness": self.witness,
            "confidence": self.confidence, "prescription": self.prescription,
        }


@dataclass
class ApiCompatReport:
    broken: tuple[BrokenCaller, ...] = ()
    uncertain: tuple[dict, ...] = ()
    checked_calls: int = 0
    verdict: str = "PASS"

    def to_dict(self, limit: int = 40) -> dict:
        by_reason: dict[str, int] = {}
        for item in self.broken:
            by_reason[item.reason] = by_reason.get(item.reason, 0) + 1
        return {
            "verdict": self.verdict,
            "broken_count": len(self.broken),
            "broken_by_reason": dict(sorted(by_reason.items())),
            "checked_calls": self.checked_calls,
            "uncertain_count": len(self.uncertain),
            "broken": [b.to_dict() for b in self.broken[:limit]],
            "uncertain": list(self.uncertain[:limit]),
            "truncated": max(len(self.broken) - limit, 0),
        }


def _reason(problem: str) -> str:
    if problem.startswith("UNKNOWN_KWARG"):
        return "UNKNOWN_KWARG"
    if problem.startswith(_ARITY_PREFIXES):
        return "ARITY"
    return "ARITY"


def _imports(graph: CallGraph, module: str, target_module: str) -> bool:
    return module == target_module or target_module in graph.module_imports.get(module, ())


def _drops_first(info) -> bool:
    """Whether the indexed signature includes an implicit receiver.

    Instance/class methods receive ``self``/``cls`` implicitly.  A
    ``@staticmethod`` is lexically a class member but receives no implicit
    receiver, so every declared positional parameter remains caller-supplied.
    Class definitions use the signature of ``__init__`` as their constructor
    signature, whose first parameter is implicit for the same reason.
    """
    return "staticmethod" not in info.decorators and (
        info.is_method or info.kind == "class"
    )


def _call_shape(call) -> tuple:
    """The parts of a call that help match it to its baseline occurrence."""
    return (call.n_positional, call.keywords, call.has_star, call.has_starstar)


def _match_baseline_calls(base: ProjectModel, cand: ProjectModel) -> dict[tuple[str, int], object | None]:
    """Match candidate call occurrences to baseline occurrences.

    Line numbers are the strongest identity available from the relation index;
    when a surrounding edit moved a call, the same call shape is a useful
    fallback.  Calls with no match are genuinely new and therefore cannot
    suppress a candidate finding.
    """
    matches: dict[tuple[str, int], object | None] = {}
    for index in cand.indexes.values():
        base_index = base.index_for_module(index.module)
        if base_index is None:
            for number in range(len(index.calls)):
                matches[(index.rel_path, number)] = None
            continue

        candidate_groups: dict[tuple[str, str], list[tuple[int, object]]] = {}
        baseline_groups: dict[tuple[str, str], list[object]] = {}
        for number, call in enumerate(index.calls):
            candidate_groups.setdefault((call.caller, call.callee), []).append((number, call))
        for call in base_index.calls:
            baseline_groups.setdefault((call.caller, call.callee), []).append(call)

        for key, candidates in candidate_groups.items():
            available = list(baseline_groups.get(key, ()))
            used: set[int] = set()
            for number, call in candidates:
                # Prefer a call on the same source line.  If a call changed its
                # arguments in place, this still pairs it with its old shape so
                # baseline failure suppression works.
                exact = [
                    (pos, old) for pos, old in enumerate(available)
                    if pos not in used and old.lineno == call.lineno
                ]
                same_shape = [
                    (pos, old) for pos, old in enumerate(available)
                    if pos not in used and _call_shape(old) == _call_shape(call)
                ]
                choices = exact or same_shape
                if not choices and len(candidates) == len(available):
                    choices = [
                        (pos, old) for pos, old in enumerate(available)
                        if pos not in used
                    ]
                if choices:
                    pos, old = min(choices, key=lambda item: abs(item[1].lineno - call.lineno))
                    used.add(pos)
                    matches[(index.rel_path, number)] = old
                else:
                    matches[(index.rel_path, number)] = None
    return matches


def _prescription(*, file: str, line: int, callee: str,
                  n_positional: int | None, target: str, reason: str,
                  problem: str | None = None, signature: str | None = None) -> str:
    """Give a concrete, location-rich repair instruction for one finding."""
    positional = "unknown" if n_positional is None else str(n_positional)
    where = f"{file}:{line}"
    if signature is None:
        new_shape = "new signature: unavailable (symbol was removed)"
    else:
        new_shape = f"new signature: {signature}"

    if reason == "REMOVED_SYMBOL":
        action = ("remove or update this call and its import to use a replacement "
                  "symbol, or restore the removed symbol")
    elif problem and problem.startswith("MISSING_ARG:"):
        name = problem.split(":", 1)[1]
        action = f"supply required argument `{name}` positionally or by keyword"
    elif problem and problem.startswith("MISSING_KWONLY:"):
        name = problem.split(":", 1)[1]
        action = f"supply required keyword-only argument `{name}`"
    elif problem and problem.startswith("UNKNOWN_KWARG:"):
        name = problem.split(":", 1)[1]
        action = f"remove or rename keyword `{name}`, or make the callee accept it"
    elif problem and problem.startswith("TOO_MANY_POSITIONAL"):
        action = "remove the extra positional arguments or update the call to match"
    else:
        action = "update the call arguments to match the callee"

    return (f"At {where}, fix callee `{callee}` ({positional} positional args) "
            f"targeting `{target}`: {action}; {new_shape}.")


def _uncertain(*, target: str, caller: str, file: str, line: int,
               reason: str, witness: str, confidence: str,
               prescription: str) -> dict:
    return {
        "target": target,
        "caller": caller,
        "file": file,
        "line": line,
        "reason": reason,
        "witness": witness,
        "confidence": confidence,
        "prescription": prescription,
    }


def _is_new_failure(base: ProjectModel, module: str, call, hit: tuple[str, str],
                    baseline_call) -> bool:
    """Return whether a candidate incompatibility was introduced.

    A baseline call is suppressing evidence only when it resolves to the same
    project definition and is itself statically incompatible with the baseline
    signature.  An unresolved or differently resolved baseline call does not
    establish that the candidate failure pre-existed.
    """
    if baseline_call is None:
        return True
    old_hit = resolve_call(base, module, baseline_call.caller, baseline_call.callee)
    if old_hit != hit:
        return True
    old_info = base.defs_for_module(old_hit[0]).get(old_hit[1])
    if old_info is None or baseline_call.has_star or baseline_call.has_starstar:
        return True
    old_problems = old_info.signature.check_call(
        baseline_call.n_positional,
        baseline_call.keywords,
        drop_first=_drops_first(old_info),
    )
    return bool(not old_problems)


def _candidate_removed_binding_is_project(cand: ProjectModel, index, call,
                                          removed_hit: tuple[str, str]) -> bool:
    """Avoid treating an explicitly rebound external call as a removal.

    Baseline resolution proves what the old call meant, but it does not prove
    what an unresolved candidate name means after imports or assignments were
    edited.  A retained project import, a project-local call, or a receiver
    method is enough for an exact removal finding.  An explicit non-project
    import is deliberately left to uncertainty instead.
    """
    head = call.callee.split(".", 1)[0]
    if head in ("self", "cls") or removed_hit[0] == index.module:
        return True
    edge = index.imports.get(head)
    if edge is None:
        # There is no competing import binding in the candidate.  Keep the
        # baseline-proven direct name useful (and report a likely NameError).
        return True
    base = edge.resolve(index.module, index.is_package)
    imported_modules = {base}
    if base and edge.name:
        imported_modules.add(f"{base}.{edge.name}")
    return removed_hit[0] in imported_modules


def check_api_compat(base: ProjectModel, cand: ProjectModel, diff: DiffModel,
                     graph: CallGraph) -> ApiCompatReport:
    """Re-check project calls and report only newly introduced breakage."""
    removed = {(c.module, c.qualname): c for c in diff.by_kind("removed")}
    # ``diff_projects`` records removed definitions from files that remain in
    # the tree.  A whole removed module has no candidate index, so derive those
    # targets here as well without importing or executing the project.
    for module in base.modules:
        candidate_defs = cand.defs_for_module(module)
        for qualname in base.defs_for_module(module):
            if module not in cand.modules or qualname not in candidate_defs:
                removed.setdefault((module, qualname), None)
    findings: list[BrokenCaller] = []
    uncertain: list[dict] = []
    checked = 0

    baseline_matches = _match_baseline_calls(base, cand)
    for index in cand.indexes.values():
        for number, call in enumerate(index.calls):
            hit = resolve_call(cand, index.module, call.caller, call.callee)
            if hit is None:
                continue
            info = cand.defs_for_module(hit[0]).get(hit[1])
            if info is None:
                continue

            target = f"{hit[0]}:{hit[1]}"
            caller = f"{index.module}:{call.caller}"
            if call.has_star or call.has_starstar:
                uncertain.append(_uncertain(
                    target=target,
                    caller=caller,
                    file=index.rel_path,
                    line=call.lineno,
                    reason="STAR_ARGS",
                    witness=(f"{call.callee}(*args/**kwargs) cannot be judged "
                             "statically"),
                    confidence="uncertain",
                    prescription=(
                        f"At {index.rel_path}:{call.lineno}, review callee "
                        f"`{call.callee}` ({call.n_positional} positional args "
                        f"plus star arguments) against new signature: "
                        f"{info.signature.describe()} for `{target}`; expand "
                        "the star inputs or add a focused runtime check."),
                ))
                continue

            checked += 1
            problems = info.signature.check_call(
                call.n_positional,
                call.keywords,
                drop_first=_drops_first(info),
            )
            if not problems:
                continue
            baseline_call = baseline_matches.get((index.rel_path, number))
            if not _is_new_failure(base, index.module, call, hit, baseline_call):
                continue
            for problem in problems:
                reason = _reason(problem)
                findings.append(BrokenCaller(
                    target=target,
                    caller=caller,
                    file=index.rel_path,
                    line=call.lineno,
                    reason=reason,
                    witness=f"{call.callee} -> {info.signature.describe()} : {problem}",
                    confidence="exact",
                    prescription=_prescription(
                        file=index.rel_path,
                        line=call.lineno,
                        callee=call.callee,
                        n_positional=call.n_positional,
                        target=target,
                        reason=reason,
                        problem=problem,
                        signature=info.signature.describe(),
                    ),
                ))

    # Resolve removals through the baseline model first.  The candidate may no
    # longer contain the import at all, so candidate-only unresolved heuristics
    # cannot be the source of truth for this case.
    proven_removed: set[tuple[str, str, int]] = set()
    for index in cand.indexes.values():
        for call in index.calls:
            if resolve_call(cand, index.module, call.caller, call.callee) is not None:
                continue
            old_hit = resolve_call(base, index.module, call.caller, call.callee)
            if old_hit not in removed:
                continue
            if not _candidate_removed_binding_is_project(cand, index, call, old_hit):
                continue
            target = f"{old_hit[0]}:{old_hit[1]}"
            caller = f"{index.module}:{call.caller}"
            old_info = base.defs_for_module(old_hit[0]).get(old_hit[1])
            old_signature = old_info.signature.describe() if old_info else None
            findings.append(BrokenCaller(
                target=target,
                caller=caller,
                file=index.rel_path,
                line=call.lineno,
                reason="REMOVED_SYMBOL",
                witness=(f"{call.callee} -> {old_hit[1]} no longer exists"),
                confidence="exact",
                prescription=_prescription(
                    file=index.rel_path,
                    line=call.lineno,
                    callee=call.callee,
                    n_positional=call.n_positional,
                    target=target,
                    reason="REMOVED_SYMBOL",
                    signature=None,
                ) + (f" Baseline signature was {old_signature}." if old_signature else ""),
            ))
            proven_removed.add((index.module, call.callee, call.lineno))

    # Keep the old tail/import heuristic only as an uncertainty.  It can be
    # useful for star imports and dynamic bindings, but it must never claim a
    # project symbol was proven when baseline resolution was unavailable.
    for unresolved in graph.unresolved:
        if unresolved.kind in ("builtin", "external"):
            continue
        for removed_module, removed_qualname in removed:
            tail = removed_qualname.rsplit(".", 1)[-1]
            if unresolved.callee.rsplit(".", 1)[-1] != tail:
                continue
            if not _imports(graph, unresolved.module, removed_module):
                continue
            if (unresolved.module, unresolved.callee, unresolved.lineno) in proven_removed:
                continue
            index = cand.index_for_module(unresolved.module)
            target = f"{removed_module}:{removed_qualname}"
            caller = f"{unresolved.module}:{unresolved.caller}"
            prescription = _prescription(
                file=index.rel_path if index else "",
                line=unresolved.lineno,
                callee=unresolved.callee,
                n_positional=None,
                target=target,
                reason="REMOVED_SYMBOL",
                signature=None,
            )
            uncertain.append(_uncertain(
                target=target,
                caller=caller,
                file=index.rel_path if index else "",
                line=unresolved.lineno,
                reason="REMOVED_SYMBOL",
                witness=(f"{unresolved.callee} may refer to removed "
                         f"{removed_qualname}; baseline binding was not proven"),
                confidence="probable",
                prescription=prescription,
            ))

    deduped = tuple(sorted(set(findings),
                           key=lambda b: (b.target, b.caller, b.line, b.reason,
                                          b.witness)))
    verdict = "FAIL" if deduped else "PASS"
    return ApiCompatReport(deduped, tuple(uncertain), checked, verdict)
