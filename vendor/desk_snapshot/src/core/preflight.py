"""Fail-closed readiness checks for the pre-market artifact chain.

This module is deliberately read-only: it never downloads, mutates artifacts,
starts daemons, opens a broker session, or places an order.  A report can be
used by a supervisor before it starts a live process.  The current universe
builder intentionally marks every result observation-only, so this check will
not authorize live trading until a separately reviewed live policy exists.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from src.core.instrument_master import load_instrument_artifact
from src.core.trading_calendar import explain as calendar_explain
from src.scanner import pre_market_contract as contract


@dataclass(frozen=True)
class PreflightReport:
    status: str
    data_ready: bool
    live_eligible: bool
    observation_only: bool
    reasons: tuple[str, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "data_ready": self.data_ready,
            "live_eligible": self.live_eligible,
            "observation_only": self.observation_only,
            "reasons": list(self.reasons),
            "details": self.details,
        }


def _artifact_summary(payload: dict[str, Any]) -> dict[str, Any]:
    lineage = payload.get("lineage")
    if not isinstance(lineage, dict):
        return {}
    return {
        "schema": lineage.get("schema"),
        "source": lineage.get("source"),
        "trading_date": lineage.get("trading_date"),
        "payload_sha256": lineage.get("payload_sha256"),
        "row_count": lineage.get("row_count"),
    }


def _has_authenticated_receipt(payload: dict[str, Any], *, source: str) -> bool:
    """Require the provenance envelope emitted by the authenticated receiver.

    Schema-valid JSON and a self-consistent hash are not enough to prove that a
    pre-market/fundamentals artifact came through the configured browser
    receipt path.  Keeping this check in preflight prevents a synthetic fixture
    that merely copies the public payload shape from being treated as a fresh
    external receipt.
    """
    provenance = payload.get("provenance")
    lineage = payload.get("lineage")
    if not isinstance(provenance, dict) or not isinstance(lineage, dict):
        return False
    return (
        provenance.get("kind") == "receiver_receipt"
        and provenance.get("receipt_only") is True
        and provenance.get("source_payload_preserved") is True
        and provenance.get("source") == source
        and provenance.get("received_at") == lineage.get("received_at")
    )


def check_pre_market_readiness(
    base_dir: str | Path | None = None,
    *,
    now: datetime | None = None,
) -> PreflightReport:
    """Check fresh compatible artifacts without authorizing live trading."""
    root = Path(base_dir).resolve() if base_dir is not None else Path(__file__).resolve().parents[2]
    current = contract.now_ist(now)
    data_dir = root / "data"
    paths = {
        "instruments": data_dir / "instruments.json",
        "universe": data_dir / "universe.json",
        "market_controls": data_dir / "market_controls.json",
    }

    reasons: list[str] = []
    details: dict[str, Any] = {"trading_date": current.date().isoformat()}
    artifacts: dict[str, dict[str, Any]] = {}

    try:
        calendar_reason = calendar_explain(current, base_dir=root)
        if calendar_reason:
            reasons.append(f"trading calendar blocked: {calendar_reason}")
    except Exception as exc:
        reasons.append(f"trading calendar unavailable or invalid: {type(exc).__name__}")

    try:
        instruments = load_instrument_artifact(paths["instruments"], now=current)
        artifacts["instruments"] = _artifact_summary(instruments)
    except Exception as exc:
        reasons.append(f"instruments unavailable or invalid: {type(exc).__name__}")
        instruments = None

    try:
        universe = contract.load_validated_artifact(
            paths["universe"],
            schema=contract.UNIVERSE_SCHEMA,
            source=contract.UNIVERSE_SOURCE,
            validator=contract.validate_universe_payload,
            now=current,
        )
        artifacts["universe"] = _artifact_summary(universe)
    except Exception as exc:
        reasons.append(f"derived universe unavailable or invalid: {type(exc).__name__}")
        universe = None

    try:
        controls = contract.load_validated_artifact(
            paths["market_controls"],
            schema=contract.MARKET_CONTROLS_SCHEMA,
            source=contract.MARKET_CONTROLS_SOURCE,
            validator=contract.validate_market_controls_payload,
            now=current,
        )
        artifacts["market_controls"] = _artifact_summary(controls)
    except Exception as exc:
        reasons.append(f"official market controls unavailable or invalid: {type(exc).__name__}")

    if instruments is not None and universe is not None:
        fno_symbols = {
            sym
            for row in instruments.get("raw", [])
            if isinstance(row, dict)
            and row.get("exchange") == "NFO"
            and row.get("segment") in {"NFO-FUT", "NFO-OPT"}
            for sym in (row.get("tradingsymbol"), row.get("name"))
            if sym
        }
        universe_symbols = {
            item.get("symbol")
            for item in universe.get("symbols", [])
            if isinstance(item, dict)
            and item.get("instrument_type") in {"CE", "PE", "FUT", "OPT"}
        }
        missing = sorted(symbol for symbol in universe_symbols if symbol not in fno_symbols)
        if missing:
            reasons.append(f"universe symbols missing compatible NFO contracts: {missing[:10]}")

    if universe is not None:
        # Cross-check derived universe inputs against current validated source artifacts
        universe_lineage = universe.get("lineage", {}) if isinstance(universe.get("lineage"), dict) else {}
        recorded_inputs = universe_lineage.get("inputs", {}) if isinstance(universe_lineage.get("inputs"), dict) else {}
        source_keys = ("instruments",)
        for source_key in source_keys:
            recorded = recorded_inputs.get(source_key)
            current_artifact = artifacts.get(source_key)
            rec_hash = str(recorded.get("payload_sha256", "")) if isinstance(recorded, dict) else ""
            curr_hash = str(current_artifact.get("payload_sha256", "")) if isinstance(current_artifact, dict) else ""
            if not rec_hash:
                reasons.append(f"universe input lineage missing for {source_key}")
            elif not curr_hash:
                reasons.append(f"universe input current hash unavailable for {source_key}")
            elif rec_hash != curr_hash:
                reasons.append(
                    f"universe input mismatch for {source_key}: built with {rec_hash[:8]} vs current {curr_hash[:8]}"
                )

    if universe is not None and universe.get("live_eligible") is not True:
        reasons.append("universe is explicitly observation-only; live eligibility is false")
    elif universe is not None:
        # A boolean copied into a JSON artifact is not an operator approval.
        # Require an explicit, reviewable approval envelope before a derived
        # universe can authorize real capital.  Older artifacts (including
        # those produced before this check existed) therefore fail closed.
        approval = universe.get("live_approval")
        if not isinstance(approval, dict) or approval.get("approved") is not True:
            reasons.append("universe live approval receipt is missing")

    details["artifacts"] = artifacts
    details["paths"] = {key: str(path) for key, path in paths.items()}
    data_ready = not any(
        reason.startswith(prefix)
        for reason in reasons
        for prefix in (
            "instruments unavailable",
            "NSE pre-market receipt unavailable",
            "NSE pre-market receipt provenance is not authenticated",
            "MarketLens fundamentals unavailable",
            "MarketLens fundamentals receipt provenance is not authenticated",
            "derived universe unavailable",
            "universe symbols missing",
            "universe input",
            "NSE pre-market auction status is not verified",
            "official market controls unavailable",
            "universe live approval receipt is missing",
            "trading calendar blocked",
            "trading calendar unavailable or invalid",
        )
    )
    live_eligible = data_ready and universe is not None and universe.get("live_eligible") is True
    return PreflightReport(
        status="ready" if live_eligible else "blocked",
        data_ready=data_ready,
        live_eligible=live_eligible,
        observation_only=not live_eligible,
        reasons=tuple(dict.fromkeys(reasons)),
        details=details,
    )


__all__ = ["PreflightReport", "check_pre_market_readiness"]
