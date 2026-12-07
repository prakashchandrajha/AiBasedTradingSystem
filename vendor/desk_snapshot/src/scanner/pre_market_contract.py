"""Strict, auditable contracts for pre-market input artifacts.

This module deliberately contains no broker imports, network calls, or trading
side effects.  It is shared by the browser receiver, the universe builder, and
offline tests so the producer and consumer cannot silently disagree about
freshness, timestamps, or payload shape.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo


IST = ZoneInfo("Asia/Kolkata")

NSE_PREMARKET_URL = "https://www.nseindia.com/api/market-data-pre-open?key=ALL"
MARKETLENS_FEED_URL = "https://marketlens.nseindia.com/api/market-breadth"
MARKETLENS_STOCKS_URL = MARKETLENS_FEED_URL
KITE_INSTRUMENTS_URL = "https://api.kite.trade/instruments"

PREMARKET_SCHEMA = "nse.premarket.v1"
FUNDAMENTALS_SCHEMA = "marketlens.fundamentals.v1"
INSTRUMENTS_SCHEMA = "kite.instruments.v1"
UNIVERSE_SCHEMA = "smart_trading.universe.v2"
UNIVERSE_SOURCE = "derived:validated-pre-market-pipeline"
MARKET_CONTROLS_SCHEMA = "nse.market-controls.v1"
MARKET_CONTROLS_SOURCE = "official:operator-supplied"


class DataContractError(ValueError):
    """Raised when an external or persisted artifact is unsafe to consume."""


def now_ist(now: datetime | None = None) -> datetime:
    """Return an aware Asia/Kolkata timestamp for deterministic validation."""
    value = now or datetime.now(IST)
    if value.tzinfo is None:
        return value.replace(tzinfo=IST)
    return value.astimezone(IST)


def trading_date(now: datetime | None = None) -> str:
    return now_ist(now).date().isoformat()


def dated_artifact_path(path: str | os.PathLike[str], now: datetime | None = None) -> Path:
    """Return a sibling artifact path suffixed with the IST trading date."""
    source = Path(path)
    return source.with_name(f"{source.stem}_{trading_date(now)}{source.suffix}")


def _canonical_json(value: Any) -> bytes:
    try:
        return json.dumps(
            value,
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise DataContractError(f"payload is not canonical JSON: {exc}") from exc


def payload_hash(value: Any) -> str:
    """Hash canonical JSON so lineage can detect silent artifact replacement."""
    return "sha256:" + hashlib.sha256(_canonical_json(value)).hexdigest()


def _mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise DataContractError(f"{label} must be an object")
    return value


def _finite_number(value: Any, label: str, *, minimum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DataContractError(f"{label} must be a finite number")
    try:
        converted = float(value)
    except OverflowError:
        raise DataContractError(f"{label} must be finite")
    if not math.isfinite(converted):
        raise DataContractError(f"{label} must be finite")
    if minimum is not None and converted < minimum:
        raise DataContractError(f"{label} must be >= {minimum}")
    return converted


def _symbol(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise DataContractError(f"{label} must be a non-empty trimmed string")
    return value


def validate_option_chain_payload(payload: Any) -> dict[str, Any]:
    """Validate the canonical NSE option chain matrix payload (ATM, ITM, OTM, NTM strikes)."""
    root = _mapping(payload, "NSE option chain payload")
    data = root.get("data", root)
    strikes = data.get("strikes") if isinstance(data, dict) else root.get("symbols")
    if not isinstance(strikes, list) or not strikes:
        raise DataContractError("Option chain payload must contain a non-empty strikes/symbols list")

    underlyings: set[str] = set()
    contract_symbols: set[str] = set()
    for index, raw in enumerate(strikes):
        item = _mapping(raw, f"option chain item {index}")
        sym = _symbol(item.get("symbol"), f"option chain item {index}.symbol")
        contract_symbols.add(sym)
        und = item.get("underlying")
        if und:
            underlyings.add(str(und))
        _finite_number(item.get("strike", 0.0), f"option chain item {index}.strike", minimum=0.0)

    return {
        "row_count": len(strikes),
        "symbols": tuple(sorted(contract_symbols)),
        "underlyings": tuple(sorted(underlyings)),
    }




def validate_universe_payload(payload: Any) -> dict[str, Any]:
    """Validate the derived universe envelope used by strict consumers."""
    root = _mapping(payload, "universe artifact")
    if root.get("schema") != UNIVERSE_SCHEMA:
        raise DataContractError("universe schema mismatch")
    symbols = root.get("symbols")
    if not isinstance(symbols, list) or not symbols or len(symbols) > 150:
        raise DataContractError("universe symbols must contain 1 to 150 entries")
    seen: set[str] = set()
    for index, raw in enumerate(symbols):
        item = _mapping(raw, f"universe symbol {index}")
        symbol = _symbol(item.get("symbol"), f"universe symbol {index}.symbol")
        if symbol in seen:
            raise DataContractError(f"duplicate universe symbol: {symbol}")
        seen.add(symbol)
        adv = _finite_number(item.get("adv"), f"universe symbol {index}.adv", minimum=0.0)
        if adv <= 0:
            raise DataContractError(f"universe symbol {index}.adv must be > 0")
        _finite_number(item.get("gap_pct"), f"universe symbol {index}.gap_pct")
        _finite_number(
            item.get("executable_value"),
            f"universe symbol {index}.executable_value",
            minimum=0.0,
        )
    from src.core.config import TRADING_MODE
    if TRADING_MODE == "LIVE":
        # In LIVE mode, universe MUST be live-eligible
        if root.get("live_eligible") is not True:
            raise DataContractError("universe must be live-eligible when TRADING_MODE=LIVE")
    else:
        # In PAPER mode, universe is valid whether observation-only or live-eligible
        pass
    validation = _mapping(root.get("validation"), "universe validation")
    if validation.get("source_receipts_only") is not True:
        raise DataContractError("universe source receipt status is not explicit")
    return {"row_count": len(symbols), "symbols": tuple(sorted(seen))}


def validate_market_controls_payload(payload: Any) -> dict[str, Any]:
    """Validate manually/officially ingested regulatory control data.

    No URL is guessed here. Each section must carry its own HTTPS source in the
    persisted artifact so an operator can prove which official feed was used.
    """
    root = _mapping(payload, "market controls artifact")
    lineage = _mapping(root.get("lineage"), "market controls lineage")
    if lineage.get("schema") != MARKET_CONTROLS_SCHEMA:
        raise DataContractError("market controls schema mismatch")
    if lineage.get("source") != MARKET_CONTROLS_SOURCE:
        raise DataContractError("market controls source mismatch")
    sections = _mapping(root.get("sections"), "market controls sections")
    required = ("fno_ban", "mwpl", "corporate_actions", "broker")
    for section_name in required:
        section = _mapping(sections.get(section_name), f"market controls {section_name}")
        source = section.get("source")
        if not isinstance(source, str) or not source.startswith("https://"):
            raise DataContractError(f"market controls {section_name}.source must be HTTPS")
        allowed_domain = "api.kite.trade" if section_name == "broker" else "nseindia.com"
        if allowed_domain not in source.lower():
            raise DataContractError(
                f"market controls {section_name}.source must identify an official {allowed_domain} feed"
            )
    fno_ban = sections["fno_ban"].get("symbols")
    if not isinstance(fno_ban, list) or any(
        not isinstance(symbol, str) or not symbol.strip() for symbol in fno_ban
    ):
        raise DataContractError("market controls fno_ban.symbols must be a symbol list")
    mwpl = sections["mwpl"].get("utilization_pct")
    if not isinstance(mwpl, Mapping):
        raise DataContractError("market controls mwpl.utilization_pct must be an object")
    for symbol, value in mwpl.items():
        _symbol(symbol, "market controls mwpl symbol")
        _finite_number(value, f"market controls mwpl[{symbol}]", minimum=0.0)
        if float(value) > 100.0:
            raise DataContractError(f"market controls mwpl[{symbol}] must be <= 100")
    actions = sections["corporate_actions"].get("events")
    if not isinstance(actions, list):
        raise DataContractError("market controls corporate_actions.events must be a list")
    for index, event in enumerate(actions):
        item = _mapping(event, f"market controls corporate action {index}")
        _symbol(item.get("symbol"), f"market controls corporate action {index}.symbol")
        _symbol(item.get("ex_date"), f"market controls corporate action {index}.ex_date")
    broker = sections["broker"]
    available_cash = _finite_number(
        broker.get("available_cash"),
        "market controls broker.available_cash",
        minimum=0.0,
    )
    if available_cash <= 0:
        raise DataContractError("market controls broker.available_cash must be > 0")
    mis_eligible = broker.get("mis_eligible")
    if not isinstance(mis_eligible, Mapping):
        raise DataContractError("market controls broker.mis_eligible must be an object")
    if any(not isinstance(symbol, str) or not isinstance(value, bool)
           for symbol, value in mis_eligible.items()):
        raise DataContractError("market controls broker.mis_eligible has invalid entries")
    spread_pct = broker.get("option_spread_pct", {})
    if not isinstance(spread_pct, Mapping):
        raise DataContractError("market controls broker.option_spread_pct must be an object")
    for symbol, value in spread_pct.items():
        _symbol(symbol, "market controls broker option symbol")
        _finite_number(value, f"market controls broker.option_spread_pct[{symbol}]", minimum=0.0)
        if float(value) > 100.0:
            raise DataContractError(
                f"market controls broker.option_spread_pct[{symbol}] must be <= 100"
            )
    return {
        "row_count": len(fno_ban) + len(mwpl) + len(actions) + len(mis_eligible),
        "fno_ban_count": len(fno_ban),
        "mwpl_count": len(mwpl),
        "corporate_action_count": len(actions),
        "broker_symbol_count": len(mis_eligible),
    }


def stamp_payload(
    payload: Mapping[str, Any],
    *,
    source: str,
    schema: str,
    row_count: int,
    now: datetime | None = None,
    inputs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Attach source, date, receipt time, schema, and content hash lineage."""
    stamped = dict(payload)
    stamped.pop("lineage", None)
    received = now_ist(now)
    stamped["lineage"] = {
        "schema": schema,
        "source": source,
        "trading_date": received.date().isoformat(),
        "received_at": received.isoformat(),
        "row_count": int(row_count),
        "payload_sha256": payload_hash(stamped),
    }
    if inputs:
        stamped["lineage"]["inputs"] = dict(inputs)
    return stamped


def _lineage_datetime(value: Any, label: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise DataContractError(f"{label} must be an ISO datetime")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise DataContractError(f"{label} must be an ISO datetime") from exc
    if parsed.tzinfo is None:
        raise DataContractError(f"{label} must include a timezone")
    return parsed.astimezone(IST)


def validate_artifact(
    payload: Any,
    *,
    schema: str,
    source: str,
    validator: Callable[[Any], Mapping[str, Any]],
    now: datetime | None = None,
) -> dict[str, Any]:
    """Validate a stamped artifact without reading or executing source code.

    The validator checks the source-specific body.  This layer checks the
    common lineage envelope, the body hash, and same-IST-trading-day/future
    timestamp rules.  It intentionally does not claim that browser receipt
    proves exchange finality.
    """
    root = _mapping(payload, "artifact")
    lineage = _mapping(root.get("lineage"), "artifact.lineage")
    if lineage.get("schema") != schema:
        raise DataContractError("artifact lineage schema mismatch")
    if lineage.get("source") != source:
        raise DataContractError("artifact lineage source mismatch")
    current = now_ist(now)
    date_value = lineage.get("trading_date")
    if date_value != current.date().isoformat():
        raise DataContractError("artifact trading date is stale or future")
    received = _lineage_datetime(lineage.get("received_at"), "artifact.lineage.received_at")
    if received.date() != current.date() or received > current:
        raise DataContractError("artifact receipt is stale or future")
    row_count = lineage.get("row_count")
    if isinstance(row_count, bool) or not isinstance(row_count, int) or row_count < 1:
        raise DataContractError("artifact.lineage.row_count must be a positive integer")
    stored_hash = lineage.get("payload_sha256")
    if not isinstance(stored_hash, str) or stored_hash != payload_hash(
        {key: value for key, value in root.items() if key != "lineage"}
    ):
        raise DataContractError("artifact payload hash mismatch")
    details = validator(payload)
    if not isinstance(details, Mapping):
        raise DataContractError("artifact validator returned invalid details")
    validated_count = details.get("row_count")
    if validated_count is not None and validated_count != row_count:
        raise DataContractError("artifact row count does not match lineage")
    return dict(details)


def load_validated_artifact(
    path: str | os.PathLike[str],
    *,
    schema: str,
    source: str,
    validator: Callable[[Any], Mapping[str, Any]],
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read and validate an artifact, including its file mtime freshness."""
    artifact_path = Path(path)
    try:
        stat_result = artifact_path.stat()
    except OSError as exc:
        raise DataContractError("artifact file is unavailable") from exc
    current = now_ist(now)
    mtime = datetime.fromtimestamp(stat_result.st_mtime, IST)
    if mtime.date() != current.date() or mtime > current:
        raise DataContractError("artifact file mtime is stale or future")
    try:
        with artifact_path.open(encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DataContractError("artifact file is not valid JSON") from exc
    validate_artifact(
        payload,
        schema=schema,
        source=source,
        validator=validator,
        now=current,
    )
    return dict(payload)


def write_json_atomic(path: str | os.PathLike[str], payload: Any) -> None:
    """Write JSON beside the destination and atomically replace it.

    The unique tempfile prevents concurrent receiver requests in one process
    from sharing a PID-based filename.  ``os.replace`` ensures readers see the
    previous complete file or the new complete file, never a partial document.
    """
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=True, sort_keys=True, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    except Exception:
        Path(temporary).unlink(missing_ok=True)
        raise
