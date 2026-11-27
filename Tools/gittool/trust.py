"""Repo-wide trust and safety verdict helpers for AI-assisted work.

This makes gittool behave like a safety gate instead of a passive audit log.
The verdict is intentionally conservative: anything that is failed, unverified,
or structurally broken is never treated as safe to ship.
"""
from __future__ import annotations

from typing import Any, Mapping


_TRUST_RANK = {"UNSAFE": 0, "RISKY": 1, "SAFE": 2}
_EVIDENCE_RANK = {"STATIC": 0, "TESTED": 1, "REPLAYED": 2, "LIVE_OBSERVED": 3}


def _minimum_trust_met(verdict: str, minimum_trust: str) -> bool:
    verdict_key = str(verdict or "SAFE").upper()
    minimum_key = str(minimum_trust or "SAFE").upper()
    return _TRUST_RANK.get(verdict_key, 0) >= _TRUST_RANK.get(minimum_key, 0)


def classify_trust(
    report: Mapping[str, Any], *,
    allow_unverified: bool = False,
    trust_mode: str = "strict",
    minimum_trust: str = "SAFE",
) -> dict[str, Any]:
    """Return a repo-safety verdict for a verification report.

    Verdicts:
      - SAFE: no failures, no structural breakage, no unresolved risk
      - RISKY: some warnings or unverified evidence but not a hard failure
      - UNSAFE: hard failure, broken callers, syntax errors, or failed gates

        Evidence levels are tracked separately:
            - NO_CHANGE: candidate tree matches the captured baseline
            - STATIC: static analysis ran, but no behavioral evidence was collected
            - TESTED: test suite evidence
            - REPLAYED: canonical baseline inputs were replayed on the candidate
            - LIVE_OBSERVED: externally supplied evidence from real execution

    A test-only PASS is intentionally not considered safe-to-ship unless the
    evidence is stronger than tests alone.
    """
    state = str(report.get("state", "")).upper()
    math = report.get("math_integrity") or {}
    verdict = str(math.get("verdict", "PASS")).upper()
    evidence_level = str(report.get("evidence_level") or "STATIC").upper()

    errors = report.get("static_errors") or []
    broken_callers = report.get("broken_callers") or []
    new_test_failures = report.get("new_test_failures") or []
    smoke = report.get("import_smoke") or {}
    smoke_failed = smoke.get("verdict") == "FAIL"
    unverified_reasons = list(math.get("unverified_reasons") or [])

    reasons: list[str] = []
    if errors:
        reasons.append("static_errors")
    if broken_callers:
        reasons.append("broken_callers")
    if new_test_failures:
        reasons.append("new_test_failures")
    if smoke_failed:
        reasons.append("import_smoke_failed")
    if verdict == "FAIL":
        reasons.append("math_integrity_fail")
    if verdict == "UNVERIFIED":
        reasons.extend(unverified_reasons)

    if state in {"FAILED", "ABORTED"} or verdict == "FAIL" or errors or broken_callers or new_test_failures or smoke_failed:
        final = "UNSAFE"
    elif verdict == "UNVERIFIED":
        final = "UNSAFE" if not allow_unverified else "RISKY"
    elif verdict == "PASS" and not reasons:
        final = "SAFE"
    else:
        final = "RISKY"

    # A clean no-op proves only that this session introduced no change. For a
    # changed candidate, require replay-or-better evidence before calling it safe,
    # unless the intentional change is a feature_purge/behavior_change verified by tests.
    if final == "SAFE" and evidence_level != "NO_CHANGE":
        session_intent = str(report.get("intent", "")).lower()
        if session_intent in ("feature_purge", "behavior_change", "new_feature", "algo_evolve") and evidence_level == "TESTED":
            pass
        elif _EVIDENCE_RANK.get(evidence_level, -1) < _EVIDENCE_RANK["REPLAYED"]:
            final = "RISKY"

    if trust_mode == "permissive" and final == "UNSAFE" and not any((errors, broken_callers, new_test_failures, smoke_failed)):
        final = "RISKY"

    min_trust = str(minimum_trust or "SAFE").upper()
    minimum_trust_met = _minimum_trust_met(final, min_trust)
    safe_to_ship = final == "SAFE" and minimum_trust_met
    return {
        "verdict": final,
        "safe_to_ship": safe_to_ship,
        "trust_mode": trust_mode,
        "evidence_level": evidence_level,
        "minimum_trust": min_trust,
        "minimum_trust_met": minimum_trust_met,
        "reasons": reasons,
        "state": state,
    }
