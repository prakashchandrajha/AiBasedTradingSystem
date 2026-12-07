"""Canonical, validated handling for the Kite instrument master.

The Kite CSV is a large external input and is also used by code which maps a
human symbol to a broker token.  This module is intentionally the only place
where that CSV is interpreted.  The parser normalises the fields which are
used for identity, drops unsupported exchanges (notably BSE), and seals the
result with the same lineage contract used by the other scanner artifacts.

No broker client is imported here.  In particular, importing this module is
safe in tests and in paper-only processes.
"""
from __future__ import annotations

import csv
import io
import json
import os
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

from src.scanner.pre_market_contract import (
    INSTRUMENTS_SCHEMA,
    IST,
    KITE_INSTRUMENTS_URL,
    DataContractError,
    now_ist,
    payload_hash,
    stamp_payload,
    write_json_atomic,
)


SUPPORTED_EXCHANGES = frozenset({"NSE", "NFO", "CDS", "MCX"})
_DERIVATIVE_EXCHANGES = frozenset({"NFO", "CDS", "MCX"})
_CSV_COLUMNS = (
    "instrument_token",
    "exchange_token",
    "tradingsymbol",
    "name",
    "last_price",
    "expiry",
    "strike",
    "tick_size",
    "lot_size",
    "instrument_type",
    "segment",
    "exchange",
)
_CSV_COLUMN_SET = frozenset(_CSV_COLUMNS)
_DERIVATIVE_SEGMENT_SUFFIXES = ("-FUT", "-OPT")


class InstrumentMasterError(DataContractError):
    """Raised when the instrument master cannot be trusted."""


def _error(message: str) -> InstrumentMasterError:
    return InstrumentMasterError(message)


def _as_text(value: Any, label: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise _error(f"{label} must be a string")
    text = value.strip()
    if not allow_empty and not text:
        raise _error(f"{label} must be non-empty")
    return text


def _positive_integer(value: Any, label: str) -> int:
    """Parse an exact positive decimal integer, never a float-like value."""
    if isinstance(value, bool):
        raise _error(f"{label} must be a positive integer")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        # A token/lot represented as ``1.0`` or ``+1`` is not an exact CSV
        # integer.  Reject leading zeroes as well so two spellings cannot
        # create different canonical payloads.
        if not text or not text.isdigit() or (len(text) > 1 and text[0] == "0"):
            raise _error(f"{label} must be an exact positive integer")
        parsed = int(text)
    else:
        raise _error(f"{label} must be an exact positive integer")
    if parsed <= 0:
        raise _error(f"{label} must be positive")
    return parsed


def _parse_expiry(value: Any, label: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = _as_text(value, label)
    try:
        parsed = date.fromisoformat(text)
    except (TypeError, ValueError) as exc:
        raise _error(f"{label} must be an ISO date (YYYY-MM-DD)") from exc
    # fromisoformat accepts some representations which are useful in general
    # date handling but are not the exact wire form of the Kite master.
    if parsed.isoformat() != text:
        raise _error(f"{label} must be an ISO date (YYYY-MM-DD)")
    return parsed


def _is_derivative(row: Mapping[str, Any]) -> bool:
    exchange = str(row.get("exchange", "")).strip()
    segment = str(row.get("segment", "")).strip()
    instrument_type = str(row.get("instrument_type", "")).strip().upper()
    if segment == "INDICES":
        return False
    return (
        exchange in _DERIVATIVE_EXCHANGES
        or segment.endswith(_DERIVATIVE_SEGMENT_SUFFIXES)
        or instrument_type in {"FUT", "OPT"}
    )


def _validate_segment(exchange: str, segment: str, label: str) -> None:
    if not segment:
        raise _error(f"{label}.segment must be non-empty")
    if segment == "INDICES":
        return
    if segment != exchange and not segment.startswith(exchange + "-"):
        raise _error(f"{label}.segment does not belong to {exchange}")


def _normalise_row(
    row: Mapping[str, Any],
    index: int,
    *,
    require_full_csv: bool,
    reject_unsupported: bool,
) -> dict[str, Any] | None:
    if not isinstance(row, Mapping):
        raise _error(f"instrument row {index} must be an object")

    if require_full_csv:
        missing = sorted(_CSV_COLUMN_SET.difference(row.keys()))
        if missing:
            raise _error(f"instrument row {index} is missing columns: {', '.join(missing)}")

    exchange = _as_text(row.get("exchange"), f"instrument row {index}.exchange")
    if exchange not in SUPPORTED_EXCHANGES:
        if reject_unsupported:
            raise _error(f"unsupported exchange in instrument artifact: {exchange}")
        return None

    # These are the fields needed to establish a safe identity and lot-size
    # relationship.  The full CSV validator additionally checks that every
    # official column exists and that every row has a value for it.
    tradingsymbol = _as_text(
        row.get("tradingsymbol"), f"instrument row {index}.tradingsymbol"
    )
    name = _as_text(row.get("name"), f"instrument row {index}.name", allow_empty=True)
    segment = _as_text(row.get("segment"), f"instrument row {index}.segment")
    instrument_type = _as_text(
        row.get("instrument_type"), f"instrument row {index}.instrument_type"
    ).upper()
    _validate_segment(exchange, segment, f"instrument row {index}")

    token_value = row.get("instrument_token")
    token = _positive_integer(token_value, f"instrument row {index}.instrument_token")
    if segment == "INDICES" and str(row.get("lot_size", "")).strip() == "0":
        lot_size = 0
    else:
        lot_size = _positive_integer(row.get("lot_size"), f"instrument row {index}.lot_size")

    expiry_value = row.get("expiry", "")
    expiry_text = _as_text(
        expiry_value, f"instrument row {index}.expiry", allow_empty=True
    )
    expiry_date: date | None = None
    if expiry_text:
        expiry_date = _parse_expiry(expiry_text, f"instrument row {index}.expiry")
        expiry_text = expiry_date.isoformat()
    elif _is_derivative(
        {
            "exchange": exchange,
            "segment": segment,
            "instrument_type": instrument_type,
        }
    ):
        raise _error(f"instrument row {index}.expiry is required for derivatives")

    # Full CSV rows must not have missing values in any column.  Empty expiry
    # is the one deliberate exception for non-derivative instruments (e.g. underlying indices).
    if require_full_csv:
        for column in _CSV_COLUMNS:
            if column not in row or row[column] is None:
                raise _error(f"instrument row {index}.{column} is missing")

    normalised: dict[str, Any] = {}
    for column in _CSV_COLUMNS:
        if column not in row:
            # nearest_lot_sizes accepts a compact raw fixture; canonical CSV
            # parsing never reaches this branch.
            continue
        value = row[column]
        if isinstance(value, str):
            value = value.strip()
        normalised[column] = value

    # Identity-bearing numeric fields are canonical integers.  Keeping the
    # remaining source columns as strings preserves the official CSV shape.
    normalised["instrument_token"] = token
    normalised["lot_size"] = lot_size
    normalised["tradingsymbol"] = tradingsymbol
    normalised["name"] = name
    normalised["segment"] = segment
    normalised["instrument_type"] = instrument_type
    normalised["exchange"] = exchange
    normalised["expiry"] = expiry_text
    normalised["_expiry_date"] = expiry_date
    return normalised


def _validate_rows(
    raw: Any,
    *,
    require_full_csv: bool,
    reject_unsupported: bool,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    if not isinstance(raw, list):
        raise _error("instrument artifact.raw must be a list")
    if not raw:
        raise _error("instrument master contains no supported rows")

    rows: list[dict[str, Any]] = []
    symbols: dict[str, int] = {}
    tokens: dict[int, str] = {}
    fingerprints: set[str] = set()
    for index, row in enumerate(raw):
        normalised = _normalise_row(
            row,
            index,
            require_full_csv=require_full_csv,
            reject_unsupported=reject_unsupported,
        )
        if normalised is None:
            continue
        symbol = normalised["tradingsymbol"]
        token = normalised["instrument_token"]
        previous_token = symbols.get(symbol)
        if previous_token is not None and previous_token != token:
            raise _error(
                f"conflicting instrument token for tradingsymbol {symbol}: "
                f"{previous_token} vs {token}"
            )
        previous_symbol = tokens.get(token)
        if previous_symbol is not None and previous_symbol != symbol:
            raise _error(
                f"instrument token {token} is assigned to both "
                f"{previous_symbol} and {symbol}"
            )

        # Exact duplicate rows are harmless and retain source row-count
        # fidelity.  A same-symbol row with changed metadata is not harmless;
        # it is a second conflicting identity and is rejected.
        fingerprint_row = {
            key: value
            for key, value in normalised.items()
            if key != "_expiry_date"
        }
        fingerprint = json.dumps(
            fingerprint_row, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        )
        if symbol in symbols and fingerprint not in fingerprints:
            raise _error(f"conflicting duplicate instrument row for {symbol}")
        symbols[symbol] = token
        tokens[token] = symbol
        fingerprints.add(fingerprint)
        rows.append(normalised)

    if not rows:
        raise _error("instrument master contains no supported rows")
    return rows, symbols


def _without_private_fields(row: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in row.items() if not key.startswith("_")}


def _canonical_rows(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    result = [_without_private_fields(row) for row in rows]
    result.sort(
        key=lambda row: (
            str(row.get("exchange", "")),
            str(row.get("tradingsymbol", "")),
            str(row.get("expiry", "")),
            int(row.get("instrument_token", 0)),
        )
    )
    return result


def validate_instruments_payload(payload: Any) -> dict[str, Any]:
    """Validate a sealed canonical instrument artifact.

    The return value is deliberately small so it can be passed directly as a
    validator result to :func:`validate_artifact` in the shared contract.
    """
    if not isinstance(payload, Mapping):
        raise _error("instrument artifact must be an object")
    if set(payload.keys()) - {"map", "raw", "lineage"}:
        extra = sorted(set(payload.keys()) - {"map", "raw", "lineage"})
        raise _error(f"instrument artifact has unexpected fields: {', '.join(extra)}")

    raw, derived_map = _validate_rows(
        payload.get("raw"), require_full_csv=True, reject_unsupported=True
    )
    provided_map = payload.get("map")
    if not isinstance(provided_map, Mapping):
        raise _error("instrument artifact.map must be an object")
    if not provided_map:
        raise _error("instrument artifact.map must not be empty")

    normalised_map: dict[str, int] = {}
    for symbol, token in provided_map.items():
        if not isinstance(symbol, str) or not symbol.strip() or symbol.strip() != symbol:
            raise _error("instrument artifact.map contains an invalid symbol")
        normalised_map[symbol] = _positive_integer(token, f"instrument artifact.map[{symbol}]")
    if normalised_map != derived_map:
        raise _error("instrument artifact.map does not match artifact.raw")

    lineage = payload.get("lineage")
    if not isinstance(lineage, Mapping):
        raise _error("instrument artifact.lineage must be an object")
    if lineage.get("schema") != INSTRUMENTS_SCHEMA:
        raise _error("instrument artifact lineage schema mismatch")
    _as_text(lineage.get("source"), "instrument artifact lineage.source")
    trading_date = _as_text(
        lineage.get("trading_date"), "instrument artifact lineage.trading_date"
    )
    _parse_expiry(trading_date, "instrument artifact lineage.trading_date")
    received_at = _as_text(
        lineage.get("received_at"), "instrument artifact lineage.received_at"
    )
    try:
        received = datetime.fromisoformat(received_at)
    except ValueError as exc:
        raise _error("instrument artifact lineage.received_at must be ISO datetime") from exc
    if received.tzinfo is None:
        raise _error("instrument artifact lineage.received_at must include timezone")
    if not isinstance(lineage.get("row_count"), int) or isinstance(
        lineage.get("row_count"), bool
    ):
        raise _error("instrument artifact lineage.row_count must be an integer")
    if lineage["row_count"] != len(raw):
        raise _error("instrument artifact lineage.row_count does not match raw")
    stored_hash = lineage.get("payload_sha256")
    if not isinstance(stored_hash, str) or not stored_hash.startswith("sha256:"):
        raise _error("instrument artifact lineage.payload_sha256 is missing")
    body = {"map": dict(normalised_map), "raw": _canonical_rows(raw)}
    # Canonical parser output hashes normalised integer token/lot fields.  A
    # sealed legacy artifact may still carry those two fields as CSV strings;
    # accept it only when its original sealed body hash is intact, while all
    # identity and map checks above still use exact integer semantics.
    original_body = {key: value for key, value in payload.items() if key != "lineage"}
    if payload_hash(body) != stored_hash and payload_hash(original_body) != stored_hash:
        raise _error("instrument artifact payload hash mismatch")

    return {
        "row_count": len(raw),
        "map_count": len(normalised_map),
        "symbols": tuple(sorted(normalised_map)),
    }


def parse_instrument_csv(text: str | bytes, *, now: datetime | None = None) -> dict[str, Any]:
    """Parse and seal a Kite instrument CSV into the canonical artifact."""
    if isinstance(text, bytes):
        try:
            text = text.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise _error("instrument CSV is not valid UTF-8") from exc
    if not isinstance(text, str) or not text.strip():
        raise _error("instrument CSV must be non-empty text")

    stream = io.StringIO(text, newline="")
    reader = csv.DictReader(stream)
    if not reader.fieldnames:
        raise _error("instrument CSV has no header")
    fields = list(reader.fieldnames)
    if fields:
        fields[0] = fields[0].lstrip("\ufeff")
        reader.fieldnames = fields
    if len(fields) != len(set(fields)):
        raise _error("instrument CSV header contains duplicate columns")
    missing = sorted(_CSV_COLUMN_SET.difference(fields))
    if missing:
        raise _error(f"instrument CSV header is missing columns: {', '.join(missing)}")

    rows: list[dict[str, Any]] = []
    for index, row in enumerate(reader):
        # Unsupported exchanges are intentionally outside this contract.  A
        # malformed BSE row must not be able to shadow an NSE symbol (or make a
        # valid supported response fail); rows with no classifiable exchange
        # remain malformed and are rejected below.
        raw_exchange = row.get("exchange")
        if isinstance(raw_exchange, str) and raw_exchange.strip() not in SUPPORTED_EXCHANGES:
            continue
        if None in row:
            raise _error(f"instrument CSV row {index} has an invalid column count")
        # A short row for a supported (or unclassifiable) exchange is
        # malformed; unsupported exchange rows were deliberately skipped above.
        if any(value is None for value in row.values()):
            raise _error(f"instrument CSV row {index} has missing columns")
        normalised = _normalise_row(
            row,
            index,
            require_full_csv=True,
            reject_unsupported=False,
        )
        if normalised is not None:
            rows.append(normalised)

    if not rows:
        raise _error("instrument CSV contains no supported rows")
    canonical_rows, symbol_map = _validate_rows(
        rows, require_full_csv=True, reject_unsupported=True
    )
    raw = _canonical_rows(canonical_rows)
    body = {"map": dict(sorted(symbol_map.items())), "raw": raw}
    stamped = stamp_payload(
        body,
        source=KITE_INSTRUMENTS_URL,
        schema=INSTRUMENTS_SCHEMA,
        row_count=len(raw),
        now=now,
    )
    # Validate our own output before returning it.  This also ensures future
    # changes to stamp_payload cannot silently produce an un-loadable artifact.
    validate_instruments_payload(stamped)
    return stamped


def _compact_lot_row(row: Mapping[str, Any], index: int) -> dict[str, Any] | None:
    """Normalise the compact raw rows accepted by nearest_lot_sizes."""
    if not isinstance(row, Mapping):
        raise _error(f"lot-size row {index} must be an object")
    exchange = _as_text(row.get("exchange"), f"lot-size row {index}.exchange")
    if exchange not in SUPPORTED_EXCHANGES:
        return None
    segment = _as_text(row.get("segment"), f"lot-size row {index}.segment")
    _validate_segment(exchange, segment, f"lot-size row {index}")
    if not _is_derivative(
        {"exchange": exchange, "segment": segment, "instrument_type": row.get("instrument_type", "")}
    ):
        return None
    symbol = _as_text(row.get("tradingsymbol"), f"lot-size row {index}.tradingsymbol")
    name = _as_text(row.get("name", ""), f"lot-size row {index}.name", allow_empty=True)
    if not name:
        raise _error(f"lot-size row {index}.name must be non-empty for derivatives")
    expiry = _parse_expiry(row.get("expiry"), f"lot-size row {index}.expiry")
    lot_size = _positive_integer(row.get("lot_size"), f"lot-size row {index}.lot_size")
    if "instrument_token" in row:
        _positive_integer(row.get("instrument_token"), f"lot-size row {index}.instrument_token")
    return {
        "exchange": exchange,
        "segment": segment,
        "instrument_type": str(row.get("instrument_type", "")).strip().upper(),
        "tradingsymbol": symbol,
        "name": name,
        "expiry": expiry,
        "lot_size": lot_size,
    }


def nearest_lot_sizes(raw: Any, *, now: datetime | None = None) -> dict[str, int]:
    """Return active exact-contract and deterministic base-name lot sizes.

    Expired derivative rows are excluded.  For each underlying and expiry an
    active lot size must be unique; an ambiguity raises rather than allowing
    CSV order to decide which value wins.  Futures are preferred as the base
    membership source, with options as a fallback when an underlying has no
    futures row.
    """
    if isinstance(raw, Mapping) and "raw" in raw:
        raw = raw["raw"]
    if not isinstance(raw, list):
        raise _error("lot-size input must be a list of raw instrument rows")

    today = now_ist(now).date()
    active: list[dict[str, Any]] = []
    for index, row in enumerate(raw):
        normalised = _compact_lot_row(row, index)
        if normalised is None or normalised["expiry"] < today:
            continue
        active.append(normalised)

    exact: dict[str, int] = {}
    exact_identity: dict[str, tuple[str, date, int]] = {}
    by_underlying_expiry: dict[tuple[str, str, date], set[int]] = {}
    for row in active:
        symbol = row["tradingsymbol"]
        lot_size = row["lot_size"]
        prior = exact.get(symbol)
        if prior is not None and prior != lot_size:
            raise _error(f"conflicting lot sizes for contract {symbol}")
        exact[symbol] = lot_size
        identity = (row["exchange"], row["expiry"], lot_size)
        prior_identity = exact_identity.get(symbol)
        if prior_identity is not None and prior_identity[2] != lot_size:
            raise _error(f"conflicting active contract rows for {symbol}")
        exact_identity[symbol] = identity

        group = (row["exchange"], row["name"], row["expiry"])
        by_underlying_expiry.setdefault(group, set()).add(lot_size)

    for (exchange, name, expiry), lots in by_underlying_expiry.items():
        if len(lots) > 1:
            values = ", ".join(str(value) for value in sorted(lots))
            raise _error(
                f"ambiguous lot sizes for {exchange} {name} expiry {expiry.isoformat()}: {values}"
            )

    candidates: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in active:
        candidates.setdefault((row["exchange"], row["name"]), []).append(row)

    base: dict[str, int] = {}
    for (exchange, name), rows in candidates.items():
        futures = [
            row
            for row in rows
            if row["segment"].endswith("-FUT") or row["instrument_type"] == "FUT"
        ]
        preferred = futures or rows
        nearest_expiry = min(row["expiry"] for row in preferred)
        nearest = [row for row in preferred if row["expiry"] == nearest_expiry]
        lots = {row["lot_size"] for row in nearest}
        if len(lots) != 1:
            raise _error(
                f"ambiguous nearest lot size for {exchange} {name} "
                f"expiry {nearest_expiry.isoformat()}"
            )
        lot_size = next(iter(lots))
        previous = base.get(name)
        if previous is not None and previous != lot_size:
            raise _error(f"ambiguous base lot size for underlying {name}")
        base[name] = lot_size

    result = dict(sorted(exact.items()))
    # Preserve exact contract mappings when an underlying happens to have the
    # same text as a tradingsymbol.  This is the old consumer's flat shape.
    for name, lot_size in sorted(base.items()):
        result.setdefault(name, lot_size)
    return result


def _validate_freshness_locally(
    payload: Mapping[str, Any], path: str | os.PathLike[str], *, now: datetime | None
) -> dict[str, Any]:
    """Fallback for checkouts where the shared loader is not yet installed."""
    validation = validate_instruments_payload(payload)
    current = now_ist(now)
    lineage = payload["lineage"]
    if lineage["trading_date"] != current.date().isoformat():
        raise _error("instrument artifact is not from today's IST calendar date")
    received = datetime.fromisoformat(lineage["received_at"]).astimezone(IST)
    if received.date() != current.date() or received > current:
        raise _error("instrument artifact receipt is stale or in the future")
    mtime = datetime.fromtimestamp(Path(path).stat().st_mtime, IST)
    if mtime.date() != current.date() or mtime > current:
        raise _error("instrument artifact mtime is stale or in the future")
    if mtime < received:
        raise _error("instrument artifact mtime predates its receipt")
    return validation


def load_instrument_artifact(
    path: str | os.PathLike[str], *, now: datetime | None = None
) -> dict[str, Any]:
    """Load an instrument artifact through the shared contract loader.

    The local fallback exists only to keep this module usable while the shared
    helper is being rolled out; once available, that helper remains the source
    of truth for freshness and lineage policy.
    """
    from src.scanner import pre_market_contract as contract

    loader: Callable[..., Any] | None = getattr(contract, "load_validated_artifact", None)
    if loader is not None:
        try:
            return loader(
                path,
                schema=INSTRUMENTS_SCHEMA,
                source=KITE_INSTRUMENTS_URL,
                validator=validate_instruments_payload,
                now=now,
            )
        except DataContractError as exc:
            raise InstrumentMasterError(str(exc)) from exc
    with open(path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    _validate_freshness_locally(payload, path, now=now)
    return payload


def write_instrument_artifact(
    path: str | os.PathLike[str], payload: Mapping[str, Any]
) -> None:
    """Write a canonical instrument artifact atomically after validation."""
    validate_instruments_payload(payload)
    write_json_atomic(path, payload)


__all__ = [
    "SUPPORTED_EXCHANGES",
    "InstrumentMasterError",
    "validate_instruments_payload",
    "parse_instrument_csv",
    "nearest_lot_sizes",
    "load_instrument_artifact",
    "write_instrument_artifact",
]
