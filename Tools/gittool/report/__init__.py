"""Deterministic, token-efficient projections for gittool responses.

The engine owns the verification result and deliberately returns the complete
report.  This module is a presentation boundary for clients that do not need
every diagnostic payload in every turn.  Summary projections keep the fields
that answer the safety question first, then expose bounded actionable context.

The functions do not mutate their input.  ``detail='full'`` is an explicit
escape hatch and returns every source field, while still adding the same
``detail``/``truncated`` markers used by summaries.
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Literal


Detail = Literal["summary", "full"]
DEFAULT_LIMIT = 3

__all__ = [
    "DEFAULT_LIMIT",
    "Detail",
    "compact_report",
    "project_inspection",
    "project_health",
    "project_report",
    "project_verification",
]


def _normalize_detail(detail: str | None) -> str:
    """Normalize the public detail spelling and reject ambiguous modes."""
    if detail is None:
        return "summary"
    if isinstance(detail, bool):
        # This is useful for direct Python callers while MCP exposes the safer
        # Literal["summary", "full"] schema.
        return "full" if detail else "summary"
    mode = str(detail).strip().lower()
    if mode == "compact":
        mode = "summary"
    if mode not in {"summary", "full"}:
        raise ValueError("detail must be 'summary' or 'full'")
    return mode


def _plain(value: Any) -> Any:
    """Convert common Pydantic/dataclass-like values to JSON-shaped values."""
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, (set, frozenset)):
        items = [_plain(item) for item in value]
        return sorted(items, key=_stable_text)
    if hasattr(value, "model_dump"):
        return _plain(value.model_dump())
    if hasattr(value, "dict") and not isinstance(value, (str, bytes, bytearray)):
        return _plain(value.dict())
    if hasattr(value, "to_dict"):
        try:
            return _plain(value.to_dict())
        except TypeError:
            # Some domain objects require a caller-supplied limit.  Leave such
            # values alone rather than changing the engine's serialization API.
            pass
    if hasattr(value, "value") and not isinstance(value, (str, bytes, bytearray)):
        # Covers Enum values without importing or depending on enum versions.
        return _plain(value.value)
    return value


def _mapping(value: Any) -> Mapping[str, Any]:
    plain = _plain(value)
    return plain if isinstance(plain, Mapping) else {}


def _items(value: Any) -> list[Any]:
    """Treat a scalar as one item, without splitting strings into characters."""
    if value is None:
        return []
    if isinstance(value, Mapping):
        return [value]
    if isinstance(value, (str, bytes, bytearray)):
        return [value]
    if isinstance(value, (list, tuple, set, frozenset)):
        return list(value)
    try:
        return list(value)
    except TypeError:
        return [value]


def _stable_text(value: Any) -> str:
    try:
        return json.dumps(
            _plain(value),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
    except (TypeError, ValueError):
        return repr(value)


def _record_key(value: Any) -> tuple[str, ...]:
    """Stable semantic ordering for caller-independent list projections."""
    row = _mapping(value)
    fields = (
        "file", "line", "module", "qualname", "function", "target", "caller",
        "reason", "kind", "message", "detail", "witness", "prescription",
    )
    if row:
        return tuple(_stable_text(row.get(field, "")) for field in fields) + (_stable_text(row),)
    return (_stable_text(value),)


def _ordered(value: Any) -> list[Any]:
    return sorted(_items(value), key=_record_key)


def _limit(value: int) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return DEFAULT_LIMIT


def _bounded(value: Any, limit: int) -> tuple[list[Any], int]:
    rows = _ordered(value)
    limit = _limit(limit)
    return rows[:limit], max(0, len(rows) - limit)


def _count(value: Any, fallback: Any = 0) -> int:
    if value is None:
        value = fallback
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return max(0, int(value))
    return len(_items(value))


def _fallback_count(container: Mapping[str, Any], items_key: str, *count_keys: str) -> int:
    for key in count_keys:
        if key in container and container.get(key) is not None:
            return _count(container.get(key))
    if items_key in container and container.get(items_key) is not None:
        return _count(container.get(items_key))
    return 0


def _sum_counts(value: Any) -> int:
    row = _mapping(value)
    if row:
        return sum(_count(item) for item in row.values())
    return _count(value)


def _clip(value: Any, max_chars: int = 360) -> tuple[Any, bool]:
    """Bound verbose witness/detail values while retaining an omission signal."""
    if isinstance(value, str):
        if len(value) <= max_chars:
            return value, False
        return value[: max_chars - 1] + "…", True
    if isinstance(value, (int, float, bool)) or value is None:
        return value, False
    rendered = _stable_text(value)
    if len(rendered) <= max_chars:
        return value, False
    return rendered[: max_chars - 1] + "…", True


def _message(row: Mapping[str, Any], default: str) -> tuple[str, bool]:
    for key in (
        "message", "detail", "reason", "error", "failure", "witness", "callee", "function", "kind",
    ):
        value = row.get(key)
        if value not in (None, ""):
            return _clip(str(value))
    return _clip(default)


def _failure(kind: str, value: Any, fields: tuple[str, ...]) -> dict[str, Any]:
    """Keep the actionable identity of one failure, not its full payload."""
    row = _mapping(value)
    if not row:
        message, clipped = _clip(str(value))
        result: dict[str, Any] = {"kind": kind, "message": message}
        if clipped:
            result["message_truncated"] = True
        return result

    result = {"kind": kind}
    source_kind = row.get("kind")
    if source_kind not in (None, "", kind):
        result["source_kind"] = source_kind

    message, clipped = _message(row, kind)
    result["message"] = message
    if clipped:
        result["message_truncated"] = True

    for field in fields:
        if field not in row or row[field] is None:
            continue
        value, was_clipped = _clip(row[field])
        result[field] = value
        if was_clipped:
            result[f"{field}_truncated"] = True
    return result


_FAILURE_FIELDS = (
    "file", "line", "module", "qualname", "function", "target", "caller",
    "reason", "witness", "prescription", "remedy", "detail", "missing", "callee",
    "importer", "imported", "baseline", "candidate", "max_ulp", "ratio",
    "condition_path",
)


def _failure_rows(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Collect safety-relevant failures in stable severity/category order."""
    math = _mapping(report.get("math_integrity"))
    latency = _mapping(report.get("latency"))
    smoke = _mapping(report.get("import_smoke"))
    conventions = _mapping(report.get("conventions"))
    intent = _mapping(report.get("intent_evaluation"))

    grouped: list[tuple[int, str, Any]] = []

    def add(priority: int, kind: str, values: Any) -> None:
        for value in _items(values):
            grouped.append((priority, kind, value))

    add(0, "static_error", report.get("static_errors"))
    add(1, "test_failure", report.get("new_test_failures"))
    add(2, "broken_caller", report.get("broken_callers"))
    add(3, "math_divergence", math.get("diverging"))
    add(3, "intent_violation", intent.get("unauthorized_divergences"))
    add(4, "import_failure", smoke.get("new_failures"))
    add(5, "convention_violation", conventions.get("violations"))
    add(6, "latency_regression", latency.get("top_regressions"))

    # Diagnostics are useful only when they have a concrete remedy; the raw
    # divergence above already carries the primary safety finding.
    for diagnostic in _items(report.get("diagnostics")):
        row = _mapping(diagnostic)
        if row.get("remedy") or row.get("prescription"):
            add(7, "diagnostic", diagnostic)

    grouped.sort(key=lambda item: (item[0], _record_key(item[2]), item[1]))
    return [_failure(item[1], item[2], _FAILURE_FIELDS) for item in grouped]


def _unique_strings(value: Any) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in _items(value):
        text = str(item)
        if text not in seen:
            seen.add(text)
            result.append(text)
    return result


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "yes", "1", "on"}:
            return True
        if lowered in {"false", "no", "0", "off"}:
            return False
        return default
    return bool(value) if value is not None else default


def _trust_summary(value: Any, limit: int) -> dict[str, Any]:
    row = _mapping(value)
    # Missing trust data must never look safe to an AI caller.
    result: dict[str, Any] = {
        "verdict": str(row.get("verdict") or "UNSAFE"),
        "safe_to_ship": _as_bool(row.get("safe_to_ship"), False),
    }
    for key in (
        "trust_mode", "evidence_level", "minimum_trust", "minimum_trust_met", "state",
    ):
        if key in row:
            result[key] = row[key]
    reasons = _unique_strings(row.get("reasons"))
    if reasons:
        result["reasons"], omitted = reasons[:_limit(limit)], max(0, len(reasons) - _limit(limit))
        if omitted:
            result["reasons_truncated"] = omitted
    return result


def _verification_counts(report: Mapping[str, Any], math: Mapping[str, Any], latency: Mapping[str, Any],
                         smoke: Mapping[str, Any]) -> dict[str, int]:
    diff = _mapping(report.get("diff"))
    impact = _mapping(report.get("impact"))
    api = _mapping(report.get("api_compat"))
    conventions = _mapping(report.get("conventions"))
    smells = _mapping(report.get("smells"))
    counts = {
        "changed_files": _fallback_count(diff, "changed_files", "changed_file_count"),
        "definition_changes": _sum_counts(diff.get("definition_change_counts")),
        "impacted_symbols": _fallback_count(impact, "top", "impacted_count"),
        "impact_blind_spots": _count(impact.get("blind_spots")),
        "imports_checked": _count(smoke.get("checked")),
        "api_calls_checked": _count(api.get("checked_calls")),
        "api_uncertain_calls": _count(api.get("uncertain_count")),
        "convention_violations": _fallback_count(conventions, "violations", "violation_count"),
        "smells_introduced": _fallback_count(smells, "introduced", "introduced_count"),
        "new_test_failures": _count(report.get("new_test_failures")),
        "broken_callers": _count(report.get("broken_callers")),
        "math_divergences": _fallback_count(math, "diverging", "diverging_count"),
        "unverified_reasons": _fallback_count(math, "unverified_reasons", "unverified_reason_count"),
        "latency_regressions": _fallback_count(latency, "top_regressions", "regression_count"),
        "import_failures": _fallback_count(smoke, "new_failures", "new_failure_count"),
        "static_errors": _count(report.get("static_errors")),
        "diagnostics": _count(report.get("diagnostics")),
        "culprit_files": _count(report.get("culprit_files")),
        "next_actions": _count(report.get("next_actions")),
        "advisories_suppressed": _count(report.get("advisories_suppressed")),
        "top_failures": _count(_failure_rows(report)),
    }
    # Preserve count-only subreports when a producer has omitted their arrays.
    if not counts["broken_callers"]:
        counts["broken_callers"] = _fallback_count(_mapping(report.get("api_compat")), "broken", "broken_count")
    if not counts["static_errors"]:
        counts["static_errors"] = _fallback_count(_mapping(report.get("static")), "errors", "error_count")
    if not counts["top_failures"]:
        counts["top_failures"] = sum(
            counts[key]
            for key in (
                "new_test_failures", "broken_callers", "math_divergences", "import_failures",
                "static_errors", "latency_regressions",
            )
        )
    counts["failures"] = counts["top_failures"]
    return counts


def _full(value: Any, detail: str) -> dict[str, Any]:
    result = _plain(value)
    if not isinstance(result, Mapping):
        result = {"value": result}
    else:
        result = dict(result)
    result["detail"] = detail
    result["truncated"] = detail != "full"
    return result


def project_verification(report: Mapping[str, Any] | Any, *, detail: str = "summary",
                         limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    """Project one verification report without mutating the engine result.

    Summary mode is intentionally a small, stable schema.  It carries final
    state, every gate verdict, trust/safe-to-ship, evidence, tree identity,
    counts, bounded actionable failures, and the engine's next actions.
    """
    mode = _normalize_detail(detail)
    if mode == "full":
        return _full(report, mode)

    source = _mapping(report)
    math = _mapping(source.get("math_integrity"))
    latency = _mapping(source.get("latency"))
    smoke = _mapping(source.get("import_smoke"))
    intent = _mapping(source.get("intent_evaluation"))
    failures = _failure_rows(source)
    limit = _limit(limit)
    top_failures = failures[:limit]

    math_verdict = str(math.get("verdict") or "UNVERIFIED")
    latency_verdict = str(latency.get("verdict") or "UNVERIFIED")
    trust = _trust_summary(source.get("trust"), limit)

    counts = _verification_counts(source, math, latency, smoke)
    omitted_failure_count = max(0, counts["top_failures"] - len(top_failures))
    omitted_sections = [
        key for key in (
            "diff", "impact", "import_smoke", "conventions", "smells", "api_compat",
            "static_errors", "diagnostics", "intent_evaluation",
        ) if source.get(key) is not None
    ]

    result: dict[str, Any] = {
        "schema_version": str(source.get("schema_version") or "gt.verify/3"),
        "detail": "summary",
        # Summary mode omits full diagnostic sections by design.  This is true
        # even when the current report happens to contain fewer than `limit`
        # failures, so callers never mistake the projection for completeness.
        "truncated": True,
        "state": str(source.get("state") or "UNKNOWN"),
        "tree_hash": source.get("tree_hash"),
        "enforcement": str(source.get("enforcement") or "advisory"),
        "evidence_level": str(source.get("evidence_level") or "UNKNOWN"),
        "verdicts": {
            "state": str(source.get("state") or "UNKNOWN"),
            "math_integrity": math_verdict,
            "latency": latency_verdict,
            "intent": str(intent.get("effective_verdict") or "NOT_EVALUATED"),
            "trust": trust["verdict"],
            "safe_to_ship": trust["safe_to_ship"],
        },
        "trust": trust,
        "math_integrity": {
            "verdict": math_verdict,
            "changed_line_coverage": math.get("changed_line_coverage"),
            "diverging_count": counts["math_divergences"],
            "unverified_reason_count": counts["unverified_reasons"],
            "unverified_reasons": _unique_strings(math.get("unverified_reasons"))[:limit],
        },
        "latency": {
            "verdict": latency_verdict,
            "mode": latency.get("mode"),
            "ratio_ci95": latency.get("ratio_ci95"),
            "scaling_slope_delta": latency.get("scaling_slope_delta"),
            "regression_count": counts["latency_regressions"],
        },
        "counts": counts,
        "top_failures": top_failures,
        "next_actions": _unique_strings(source.get("next_actions")),
    }
    if source.get("culprit_files") is not None:
        culprit_files, _ = _bounded(source.get("culprit_files"), limit)
        result["culprit_files"] = culprit_files
    if omitted_failure_count:
        result["truncated_failures"] = omitted_failure_count
    if omitted_sections:
        result["omitted"] = omitted_sections
    return result


def _definition_summary(value: Any) -> dict[str, Any]:
    row = _mapping(value)
    keys = ("qualname", "kind", "lineno", "end_lineno", "signature", "file", "is_public")
    return {key: row[key] for key in keys if key in row}


def project_inspection(inspection: Mapping[str, Any] | Any, *, detail: str = "summary",
                       limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    """Project symbol inspection while retaining blast-radius essentials."""
    mode = _normalize_detail(detail)
    if mode == "full":
        return _full(inspection, mode)

    source = _mapping(inspection)
    limit = _limit(limit)
    incoming, incoming_omitted = _bounded(source.get("incoming_callers"), limit)
    outgoing, outgoing_omitted = _bounded(source.get("outgoing_calls"), limit)
    blind, blind_omitted = _bounded(source.get("blind_spots"), limit)
    counts = {
        "incoming_callers": _count(source.get("incoming_callers")),
        "outgoing_calls": _count(source.get("outgoing_calls")),
        "blind_spots": _count(source.get("blind_spots")),
    }
    result: dict[str, Any] = {
        "detail": "summary",
        "truncated": True,
        "state": str(source.get("state") or "UNKNOWN"),
        "tree_hash": source.get("tree_hash"),
        "module": source.get("module"),
        "qualname": source.get("qualname"),
        "definition": _definition_summary(source.get("definition")),
        "counts": counts,
        "incoming_callers": incoming,
        "outgoing_calls": outgoing,
        "blind_spots": blind,
        "blind_spot_ratio": source.get("blind_spot_ratio", 0.0),
        "project_blind_spot_ratio": source.get("project_blind_spot_ratio", 0.0),
        "blind_spot_warning": source.get("blind_spot_warning"),
    }
    next_actions = _unique_strings(source.get("next_actions"))
    if next_actions:
        result["next_actions"] = next_actions
    omitted = {
        "incoming_callers": incoming_omitted,
        "outgoing_calls": outgoing_omitted,
        "blind_spots": blind_omitted,
    }
    omitted = {key: value for key, value in omitted.items() if value}
    if omitted:
        result["truncated_counts"] = omitted
    return result


def _health_tier_counts(source: Mapping[str, Any]) -> dict[str, int]:
    summary = _mapping(source.get("summary"))
    counts: dict[str, int] = {}
    for tier in ("BEST", "GOOD", "BAD", "WORST"):
        key = f"{tier.lower()}_count"
        value = source.get(key)
        if value is None:
            value = summary.get(tier)
        if value is None:
            value = summary.get(tier.lower())
        counts[tier] = _count(value)
    return counts


def _health_sample(source: Mapping[str, Any], key: str, limit: int) -> tuple[list[Any], int]:
    value = source.get(key)
    if value is None:
        value = {
            "worst_sample": "worst_modules",
            "bad_sample": "bad_modules",
        }.get(key)
        value = source.get(value) if value else None
    rows, omitted = _bounded(value, limit)
    normalized: list[Any] = []
    for row in rows:
        mapping = _mapping(row)
        if mapping:
            item = dict(mapping)
            if "reasons" in item:
                item["reasons"] = sorted(_unique_strings(item["reasons"]))
            normalized.append(item)
        else:
            normalized.append(str(row))
    return normalized, omitted


def _health_count(source: Mapping[str, Any], count_key: str, sample_key: str) -> int:
    value = source.get(count_key)
    if value is not None:
        return _count(value)
    return _count(source.get(sample_key))


def project_health(report: Mapping[str, Any] | Any, *, detail: str = "summary",
                   limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    """Project a static project-health audit into a bounded AI-facing summary."""
    mode = _normalize_detail(detail)
    if mode == "full":
        return _full(report, mode)

    source = _mapping(report)
    limit = _limit(limit)
    tier_counts = _health_tier_counts(source)
    worst_sample, worst_sample_omitted = _health_sample(source, "worst_sample", limit)
    bad_sample, bad_sample_omitted = _health_sample(source, "bad_sample", limit)

    environment_gaps = source.get("environment_gaps_sample")
    if environment_gaps is None:
        environment_gaps = source.get("environment_gaps")
    environment_sample, environment_sample_omitted = _bounded(environment_gaps, limit)
    environment_sample = [str(item) for item in environment_sample]
    environment_gap_count = source.get("environment_gaps_count")
    if environment_gap_count is None:
        environment_gap_count = _count(environment_gaps)
    else:
        environment_gap_count = _count(environment_gap_count)

    orphaned_count = _health_count(source, "orphaned_count", "orphaned_sample")
    untested_count = _health_count(source, "untested_core_count", "untested_core_sample")
    total_files = _count(source.get("total_files"))
    total_modules = _count(source.get("total_modules"))
    smells = _mapping(source.get("smells_summary"))

    truncated = {
        "worst_sample": max(0, tier_counts["WORST"] - len(worst_sample)),
        "bad_sample": max(0, tier_counts["BAD"] - len(bad_sample)),
        "environment_gaps_sample": max(0, environment_gap_count - len(environment_sample)),
    }
    # When the source only contains a pre-bounded sample, preserve the actual
    # source omission as well as the caller's smaller summary limit.
    truncated["worst_sample"] = max(truncated["worst_sample"], worst_sample_omitted)
    truncated["bad_sample"] = max(truncated["bad_sample"], bad_sample_omitted)
    truncated["environment_gaps_sample"] = max(
        truncated["environment_gaps_sample"], environment_sample_omitted,
    )
    truncated = {key: value for key, value in truncated.items() if value}

    result: dict[str, Any] = {
        "detail": "summary",
        "truncated": True,
        "root": source.get("root"),
        "evidence_scope": str(source.get("evidence_scope") or "STATIC_ANALYSIS"),
        "totals": {"files": total_files, "modules": total_modules},
        "total_files": total_files,
        "total_modules": total_modules,
        "tier_counts": tier_counts,
        "best_count": tier_counts["BEST"],
        "good_count": tier_counts["GOOD"],
        "bad_count": tier_counts["BAD"],
        "worst_count": tier_counts["WORST"],
        "worst_sample": worst_sample,
        "bad_sample": bad_sample,
        "counts": {
            "orphaned_modules": orphaned_count,
            "untested_core_modules": untested_count,
            "environment_gaps": environment_gap_count,
        },
        "orphaned_count": orphaned_count,
        "untested_core_count": untested_count,
        "environment_gaps_count": environment_gap_count,
        "environment_gaps_sample": environment_sample,
        "smells_summary": {str(key): _count(value) for key, value in sorted(smells.items())},
        "sample_limit": limit,
    }
    if truncated:
        result["truncated_counts"] = truncated
    result["omitted"] = [
        "best_sample", "good_sample", "orphaned_sample", "untested_core_sample",
    ]
    return result


def project_report(response: Mapping[str, Any] | Any, *, detail: str = "summary",
                   limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    """Project either a verification report or a symbol inspection response."""
    source = _mapping(response)
    if "summary" in source and (
        "worst_sample" in source or "bad_sample" in source or "evidence_scope" in source
    ):
        return project_health(source, detail=detail, limit=limit)
    if "definition" in source and (
        "incoming_callers" in source or "outgoing_calls" in source or "blind_spots" in source
    ):
        return project_inspection(source, detail=detail, limit=limit)
    return project_verification(source, detail=detail, limit=limit)


def compact_report(response: Mapping[str, Any] | Any, *, detail: str = "summary",
                   limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    """Compatibility alias for callers that describe summary mode as compact."""
    return project_report(response, detail=detail, limit=limit)


def wrap_envelope(
    cmd_name: str,
    data: Any,
    verdict: str | None = None,
    session: str | None = None,
    tree_hash: str | None = None,
    next_steps: list[Any] | None = None,
    warnings: list[str] | None = None,
    error: Any | None = None,
    budget: Any | None = None,
    elapsed_ms: int = 0,
) -> Any:
    """Wraps any GitTool output into the canonical v3 typed Envelope."""
    from gittool.schema.envelope import Envelope, Verdict, BudgetReport, ErrorBody, NextStep
    from gittool.schema.errors import get_error_def

    # Auto-infer verdict if not explicitly provided
    if verdict is None:
        if isinstance(data, Mapping):
            v_cand = data.get("verdict") or data.get("state")
            if v_cand in ("PASS", "VERIFIED", "pass"):
                verdict = "pass"
            elif v_cand in ("FAIL", "FAILED", "fail"):
                verdict = "fail"
            elif v_cand in ("PARTIAL", "partial"):
                verdict = "partial"
            elif v_cand in ("SKIPPED", "skipped"):
                verdict = "skipped"
            else:
                verdict = "pass" if not error else "fail"
        else:
            verdict = "pass" if not error else "fail"

    v_typed: Verdict = verdict if verdict in (
        "pass", "fail", "partial", "skipped", "needs_human", "trusted_deterministic_only", "trusted"
    ) else ("pass" if verdict in ("PASS", "VERIFIED") else "fail")

    # Extract session and tree_hash from data if available
    if session is None and isinstance(data, Mapping):
        session = data.get("session_id") or data.get("session")
    if tree_hash is None and isinstance(data, Mapping):
        tree_hash = data.get("tree_hash") or data.get("base_tree_hash") or data.get("tree")

    # Parse next steps
    parsed_next: list[NextStep] = []
    if next_steps:
        for n in next_steps:
            if isinstance(n, Mapping):
                parsed_next.append(NextStep(cmd=str(n.get("cmd", "")), why=str(n.get("why", ""))))
            elif isinstance(n, NextStep):
                parsed_next.append(n)

    # Parse error body
    err_body: ErrorBody | None = None
    if error:
        if isinstance(error, ErrorBody):
            err_body = error
        elif isinstance(error, Mapping):
            edef = get_error_def(str(error.get("code", "E_INTERNAL")))
            err_body = ErrorBody(
                code=edef.code,
                error_class=error.get("error_class") or edef.error_class,
                message=error.get("message") or edef.description,
                retryable=bool(error.get("retryable", edef.retryable)),
                hint=error.get("hint") or edef.hint,
                next=parsed_next,
            )

    parsed_budget: BudgetReport | None = None
    if budget:
        if isinstance(budget, BudgetReport):
            parsed_budget = budget
        elif isinstance(budget, Mapping):
            parsed_budget = BudgetReport(
                used=int(budget.get("used", 0)),
                limit=int(budget.get("limit", 800)),
                degraded=bool(budget.get("degraded", False)),
            )

    return Envelope(
        schema=f"gittool.{cmd_name}/1",
        schema_minor=0,
        ok=(v_typed in ("pass", "trusted", "trusted_deterministic_only")),
        verdict=v_typed,
        session=str(session) if session else None,
        tree_hash=str(tree_hash) if tree_hash else None,
        data=_plain(data),
        next=parsed_next,
        warnings=list(warnings or []),
        error=err_body,
        budget=parsed_budget,
        elapsed_ms=int(elapsed_ms),
    )


def emit_envelope(
    cmd_name: str,
    data: Any,
    verdict: str | None = None,
    session: str | None = None,
    tree_hash: str | None = None,
    next_steps: list[Any] | None = None,
    warnings: list[str] | None = None,
    error: Any | None = None,
    budget: Any | None = None,
    elapsed_ms: int = 0,
    compact: bool = True,
) -> str:
    """Creates envelope and returns serialized JSON string."""
    env = wrap_envelope(
        cmd_name=cmd_name,
        data=data,
        verdict=verdict,
        session=session,
        tree_hash=tree_hash,
        next_steps=next_steps,
        warnings=warnings,
        error=error,
        budget=budget,
        elapsed_ms=elapsed_ms,
    )
    return env.to_json(compact=compact)
