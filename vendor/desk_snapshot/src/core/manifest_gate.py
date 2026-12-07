"""
src/core/manifest_gate.py
Directive #006/#007 Capability Gate.
Evaluates calibration manifests and enforces fail-closed capability flags.
No blocked, missing, stale, or mismatched manifest can expose active execution.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from datetime import datetime, date
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

DEFAULT_MANIFEST_DIR = Path(__file__).resolve().parents[2] / "data" / "calibration" / "directive_007"
DEFAULT_MANIFEST_PATH = DEFAULT_MANIFEST_DIR / "manifest.json"

# This is a wire-level contract.  A manifest with a missing flag, an extra flag,
# or a truthy/non-boolean value must never be interpreted as an activation
# request.  Keep the ordering stable so canonical fixtures and diagnostics are
# deterministic.
CAPABILITY_FLAG_KEYS: Tuple[str, ...] = (
    "CONFLATION_OFI_ENABLED",
    "ADAPTIVE_TARGET_ENABLED",
    "BAYESIAN_RANKER_ENABLED",
    "LIQUIDITY_GEOMETRY_ENABLED",
    "QUEUE_DEPLETION_ENABLED",
    "LEAD_LAG_ENABLED",
    "HAWKES_FRONTIER_ENABLED",
)


def _validate_active_flags(data: Dict[str, Any]) -> Optional[str]:
    """Return a fail-closed diagnostic for the manifest flag object.

    The manifest is an attestation of what was produced during offline replay,
    not an authorization channel.  Nevertheless, accepting a malformed flag
    object would make the artifact ambiguous, so the exact seven-key schema and
    strict boolean ``False`` values are required for every manifest.
    """
    flags = data.get("active_flags")
    if not isinstance(flags, dict):
        return "ACTIVE_FLAGS_MUST_BE_DICT"

    expected = set(CAPABILITY_FLAG_KEYS)
    actual = set(flags)
    missing = sorted(expected - actual, key=str)
    extra = sorted(actual - expected, key=str)
    if missing or extra:
        details = []
        if missing:
            details.append(f"missing={missing}")
        if extra:
            details.append(f"extra={extra}")
        return "ACTIVE_FLAGS_SCHEMA_MISMATCH: " + ", ".join(details)

    invalid = [
        key
        for key in CAPABILITY_FLAG_KEYS
        if not isinstance(flags[key], bool) or flags[key] is not False
    ]
    if invalid:
        return f"ACTIVE_FLAGS_MUST_BE_STRICT_FALSE: {invalid}"
    return None


def compute_canonical_payload_sha256(payload: Dict[str, Any]) -> str:
    """Computes SHA-256 over canonical JSON excluding payload_sha256 key."""
    clean = {k: v for k, v in payload.items() if k != "payload_sha256"}
    canonical_bytes = json.dumps(
        clean,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical_bytes).hexdigest()


def verify_manifest(
    manifest_or_path: str | Path | Dict[str, Any],
    *,
    expected_db_sha256: Optional[str] = None,
    expected_db_size: Optional[int] = None,
    expected_model_version: Optional[str] = None,
    expected_feature_schema_hash: Optional[str] = None,
    current_date_ist: Optional[str] = None,
    max_stale_days: int = 1,
) -> Tuple[bool, str, Dict[str, Any]]:
    """
    Validates a calibration manifest artifact against strict integrity requirements.
    Directive #007 Section 1.1 / 2.1:
      - manifest exists and is valid JSON
      - payload_sha256 is valid and matches recomputed canonical hash
      - deployment_mode == "SHADOW_ONLY"
      - calibration_status == "CALIBRATION_READY_FOR_SEPARATE_REVIEW"
      - source_db_sha256 and source_db_size_bytes match replay input
      - model_version and feature_schema_hash match consumer
      - manifest trading dates are strictly within max_stale_days of current_date_ist and not in the future
    """
    if isinstance(manifest_or_path, (str, Path)):
        p = Path(manifest_or_path)
        if not p.exists():
            return False, f"MANIFEST_FILE_NOT_FOUND: {p}", {}
        try:
            with p.open("r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            return False, f"INVALID_MANIFEST_JSON: {e}", {}
    elif isinstance(manifest_or_path, dict):
        data = dict(manifest_or_path)
    else:
        return False, "INVALID_MANIFEST_TYPE", {}

    if not isinstance(data, dict):
        return False, "MANIFEST_NOT_A_DICT", {}

    # 1. Payload hash recomputation
    stored_hash = data.get("payload_sha256")
    if not stored_hash or not isinstance(stored_hash, str):
        return False, "MISSING_OR_INVALID_PAYLOAD_SHA256", data

    recomputed = compute_canonical_payload_sha256(data)
    if stored_hash.lower() != recomputed.lower():
        return False, f"PAYLOAD_SHA256_MISMATCH: stored={stored_hash} recomputed={recomputed}", data

    # 2. Source DB stat and hash checks
    if expected_db_sha256 is not None:
        actual_db_sha = data.get("source_db_sha256")
        if not actual_db_sha or actual_db_sha.lower() != expected_db_sha256.lower():
            return False, f"SOURCE_DB_SHA256_MISMATCH: actual={actual_db_sha} expected={expected_db_sha256}", data

    if expected_db_size is not None:
        actual_db_size = data.get("source_db_size_bytes")
        if actual_db_size != expected_db_size:
            return False, f"SOURCE_DB_SIZE_MISMATCH: actual={actual_db_size} expected={expected_db_size}", data

    # 3. Model version and schema hash checks
    if expected_model_version is not None:
        actual_version = data.get("model_version") or data.get("runner_version")
        if not actual_version or actual_version != expected_model_version:
            return False, f"MODEL_VERSION_MISMATCH: actual={actual_version} expected={expected_model_version}", data

    if expected_feature_schema_hash is not None:
        actual_fsh = data.get("feature_schema_hash")
        if not actual_fsh or actual_fsh.lower() != expected_feature_schema_hash.lower():
            return False, f"FEATURE_SCHEMA_HASH_MISMATCH: actual={actual_fsh} expected={expected_feature_schema_hash}", data

    # 4. Calibration status and deployment mode checks.  Report a blocked
    # artifact as not-ready before applying date freshness: a stale blocked
    # inventory is still blocked for its primary calibration reason, while
    # ready artifacts continue through the strict date gate below.
    status = data.get("calibration_status")
    dep_mode = data.get("deployment_mode")
    validation_errors: list[str] = []

    if isinstance(status, str) and status.startswith("CALIBRATION_BLOCKED"):
        flag_error = _validate_active_flags(data)
        if flag_error:
            validation_errors.append(flag_error)
        models = data.get("models")
        if not isinstance(models, list):
            validation_errors.append("BLOCKED_MANIFEST_MODELS_MUST_BE_LIST")
        elif models:
            validation_errors.append("BLOCKED_MANIFEST_MUST_HAVE_EMPTY_MODELS")

    if dep_mode != "SHADOW_ONLY":
        validation_errors.append(f"UNAUTHORIZED_DEPLOYMENT_MODE: {dep_mode}")

    if status != "CALIBRATION_READY_FOR_SEPARATE_REVIEW":
        validation_errors.insert(0, f"CALIBRATION_NOT_READY: status={status}")
        return False, "; ".join(validation_errors), data

    # 5. Dates check (Directive #007: strict staleness and future prevention)
    today_str = current_date_ist or datetime.now(IST).date().isoformat()
    try:
        today_date = date.fromisoformat(today_str)
    except ValueError:
        today_date = datetime.now(IST).date()

    trading_dates = data.get("exact_session_dates") or data.get("trading_dates") or []
    if not isinstance(trading_dates, list) or len(trading_dates) == 0:
        return False, "MISSING_TRADING_DATES", data

    parsed_dates = []
    for d in trading_dates:
        try:
            d_date = date.fromisoformat(str(d))
            parsed_dates.append(d_date)
        except ValueError:
            return False, f"MALFORMED_TRADING_DATE_IN_MANIFEST: {d}", data
        if d_date > today_date:
            return False, f"FUTURE_TRADING_DATE_IN_MANIFEST: {d} > {today_str}", data

    latest_session_date = max(parsed_dates)
    age_days = (today_date - latest_session_date).days
    if age_days > max_stale_days:
        return False, f"STALE_MANIFEST_DATES: latest session {latest_session_date} is {age_days} days old (max allowed: {max_stale_days})", data

    flag_error = _validate_active_flags(data)
    if flag_error:
        return False, flag_error, data

    return True, "OK", data


def get_effective_capabilities(
    manifest_or_path: str | Path | Dict[str, Any] | None = None,
    *,
    test_override_flags: Optional[Dict[str, bool]] = None,
) -> Dict[str, bool]:
    """
    Returns effective capability flags.
    Directive #006/#007:
    Production import path strictly returns all False.
    Even if manifest is CALIBRATION_READY_FOR_SEPARATE_REVIEW, deployment_mode == 'SHADOW_ONLY'
    ensures effective flags remain False until explicit reviewed activation.
    Test fixtures may provide test_override_flags explicitly as an argument.
    """
    if test_override_flags is not None:
        return {
            "CONFLATION_OFI_ENABLED": bool(test_override_flags.get("CONFLATION_OFI_ENABLED", False)),
            "ADAPTIVE_TARGET_ENABLED": bool(test_override_flags.get("ADAPTIVE_TARGET_ENABLED", False)),
            "BAYESIAN_RANKER_ENABLED": bool(test_override_flags.get("BAYESIAN_RANKER_ENABLED", False)),
            "LIQUIDITY_GEOMETRY_ENABLED": bool(test_override_flags.get("LIQUIDITY_GEOMETRY_ENABLED", False)),
            "QUEUE_DEPLETION_ENABLED": bool(test_override_flags.get("QUEUE_DEPLETION_ENABLED", False)),
            "LEAD_LAG_ENABLED": bool(test_override_flags.get("LEAD_LAG_ENABLED", False)),
            "HAWKES_FRONTIER_ENABLED": bool(test_override_flags.get("HAWKES_FRONTIER_ENABLED", False)),
        }

    # Production gate: default fail-closed
    return {
        "CONFLATION_OFI_ENABLED": False,
        "ADAPTIVE_TARGET_ENABLED": False,
        "BAYESIAN_RANKER_ENABLED": False,
        "LIQUIDITY_GEOMETRY_ENABLED": False,
        "QUEUE_DEPLETION_ENABLED": False,
        "LEAD_LAG_ENABLED": False,
        "HAWKES_FRONTIER_ENABLED": False,
    }
