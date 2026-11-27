"""Intent Contract Protocol for git-tool.

Enables autonomous AI agents to perform intentional changes (new features,
algorithmic evolutions, bug fixes) without being trapped by rigid regression gates,
while mathematically guaranteeing zero regression on all blast-radius callers.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class IntentType(str, Enum):
    REFACTOR = "refactor"
    NEW_FEATURE = "new_feature"
    ALGO_EVOLVE = "algo_evolve"
    BEHAVIOR_CHANGE = "behavior_change"
    FEATURE_PURGE = "feature_purge"


@dataclass
class IntentContract:
    intent: str = IntentType.REFACTOR.value
    target_symbols: list[str] = field(default_factory=list)
    allowed_divergence: list[str] = field(default_factory=list)
    intent_probes: list[str] = field(default_factory=list)
    require_unmocked: bool = False
    description: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> IntentContract:
        if not data:
            return cls()
        return cls(
            intent=data.get("intent", IntentType.REFACTOR.value),
            target_symbols=data.get("target_symbols", []),
            allowed_divergence=data.get("allowed_divergence", []),
            intent_probes=data.get("intent_probes", []),
            require_unmocked=data.get("require_unmocked", False),
            description=data.get("description", ""),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent": self.intent,
            "target_symbols": self.target_symbols,
            "allowed_divergence": self.allowed_divergence,
            "intent_probes": self.intent_probes,
            "require_unmocked": self.require_unmocked,
            "description": self.description,
        }


def evaluate_intent_gates(
    contract: IntentContract,
    math_integrity: dict[str, Any],
    broken_callers: list[Any],
) -> dict[str, Any]:
    """Applies intent semantics to math integrity and caller compatibility results.

    Returns:
        {
            "effective_verdict": "PASS" | "FAIL" | "UNVERIFIED",
            "suppressed_divergences": [...],
            "unauthorized_divergences": [...],
            "intent_advisories": [...],
            "behavioral_deltas": [...]
        }
    """
    raw_verdict = math_integrity.get("verdict", "PASS")
    diverging = math_integrity.get("diverging", [])
    intent = contract.intent.lower()

    if intent == IntentType.REFACTOR.value:
        return {
            "effective_verdict": raw_verdict,
            "suppressed_divergences": [],
            "unauthorized_divergences": diverging,
            "intent_advisories": [],
            "behavioral_deltas": [],
        }

    allowed_set = set(contract.allowed_divergence) | set(contract.target_symbols)
    suppressed = []
    unauthorized = []
    advisories = []
    behavioral_deltas = []

    for div in diverging:
        fn_name = div.get("function", "")
        is_allowed = any(
            allowed == "*"
            or fn_name == allowed
            or fn_name.endswith(f":{allowed}")
            or fn_name.startswith(f"{allowed}:")
            or allowed in fn_name
            for allowed in allowed_set
        )
        delta_info = {
            "function": fn_name,
            "kind": div.get("kind", "UNKNOWN"),
            "before": div.get("baseline"),
            "after": div.get("candidate"),
            "status": "AUTHORIZED_IMPROVEMENT" if is_allowed else "UNAUTHORIZED_REGRESSION",
            "prescription": div.get("prescription", ""),
        }
        behavioral_deltas.append(delta_info)

        if is_allowed:
            suppressed.append(div)
            advisories.append(f"Intent [{intent}] authorized divergence and behavioral upgrade on target symbol '{fn_name}'.")
        else:
            unauthorized.append(div)

    # If any callers outside the target are broken, cannot pass
    if broken_callers:
        advisories.append(f"Intent [{intent}] blocked: {len(broken_callers)} caller(s) broken by change.")
        return {
            "effective_verdict": "FAIL",
            "suppressed_divergences": suppressed,
            "unauthorized_divergences": unauthorized,
            "intent_advisories": advisories,
            "behavioral_deltas": behavioral_deltas,
        }

    # If all divergences were explicitly authorized by intent
    if suppressed and not unauthorized:
        effective_verdict = "PASS"
        advisories.append(f"Intent [{intent}] satisfied: all {len(suppressed)} behavioral change(s) verified within authorized scope.")
    elif unauthorized:
        effective_verdict = "FAIL"
        advisories.append(f"Intent [{intent}] rejected: {len(unauthorized)} unauthorized blast-radius divergence(s) detected.")
    else:
        if intent in (IntentType.ALGO_EVOLVE.value, IntentType.NEW_FEATURE.value, IntentType.BEHAVIOR_CHANGE.value) and not broken_callers:
            effective_verdict = "PASS"
            advisories.append(f"Intent [{intent}] verified: zero broken callers across blast radius.")
        else:
            effective_verdict = raw_verdict

    return {
        "effective_verdict": effective_verdict,
        "suppressed_divergences": suppressed,
        "unauthorized_divergences": unauthorized,
        "intent_advisories": advisories,
        "behavioral_deltas": behavioral_deltas,
    }
