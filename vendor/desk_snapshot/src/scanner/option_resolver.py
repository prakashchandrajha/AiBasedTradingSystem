"""
option_resolver.py
Deterministic, low-latency resolution of Index Option contracts:
- NIFTY 50, BANKNIFTY, FINNIFTY, SENSEX
- Resolves ATM (At-The-Money), ITM, and NTM Gamma contracts from the validated instrument master
- Ingests spot or futures price and determines exact tradingsymbol, token, lot size, and tick size
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
import hashlib
import json
import logging
import math
from pathlib import Path
from numbers import Integral, Real
import re
from typing import Any, Mapping, Sequence

from src.core.trading_calendar import trading_date

INDEX_STRIKE_INTERVALS: dict[str, float] = {
    "NIFTY": 50.0,
    "NIFTY 50": 50.0,
    "BANKNIFTY": 100.0,
    "NIFTY BANK": 100.0,
    "FINNIFTY": 50.0,
    "SENSEX": 100.0,
}

INDEX_CANONICAL_NAME: dict[str, str] = {
    "NIFTY 50": "NIFTY",
    "NIFTY": "NIFTY",
    "NIFTY BANK": "BANKNIFTY",
    "BANKNIFTY": "BANKNIFTY",
    "FINNIFTY": "FINNIFTY",
    "SENSEX": "SENSEX",
}

_OPTION_UNDERLYINGS = frozenset({"NIFTY", "BANKNIFTY", "FINNIFTY", "SENSEX"})
_SEGMENT_EXCHANGE = {"NFO-OPT": "NFO", "BFO-OPT": "BFO"}
_FUTURE_SEGMENT_EXCHANGE = {"NFO-FUT": "NFO"}


def _tradingsymbol_matches_underlying(tradingsymbol: str, underlying: str) -> bool:
    """Require the broker symbol prefix to agree with the master name."""
    return (
        isinstance(tradingsymbol, str)
        and isinstance(underlying, str)
        and tradingsymbol.strip().upper().startswith(underlying.strip().upper())
    )


def _positive_integral(value: Any) -> int | None:
    """Return a positive integer value without silently truncating input."""
    if isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        _err = str(exc)
        return None
    if not math.isfinite(numeric) or numeric <= 0.0 or not numeric.is_integer():
        return None
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        _err = str(exc)
        try:
            result = int(numeric)
        except (TypeError, ValueError, OverflowError) as exc2:
            _err2 = str(exc2)
            return None
    return result if result > 0 else None


def _positive_finite(value: Any) -> float | None:
    """Return a positive finite float, rejecting booleans and overflow."""
    if isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        _err = str(exc)
        return None
    if not math.isfinite(numeric) or numeric <= 0.0:
        return None
    return numeric


@dataclass(frozen=True)
class ResolvedOptionContract:
    underlying: str
    tradingsymbol: str
    instrument_token: int
    expiry: date
    strike: float
    option_type: str  # "CE" or "PE"
    lot_size: int
    tick_size: float


@dataclass(frozen=True)
class ResolvedOptionPair:
    underlying: str
    expiry: date
    atm_strike: float
    call: ResolvedOptionContract
    put: ResolvedOptionContract


@dataclass(frozen=True)
class ResolvedIndexFuture:
    """Validated near-month index future used solely as an L2 signal source."""
    underlying: str
    tradingsymbol: str
    instrument_token: int
    expiry: date
    lot_size: int
    tick_size: float


class OptionResolver:
    """Fast, memory-cached option contract resolver."""

    def __init__(self, instruments_data: Mapping[str, Any] | Sequence[Mapping[str, Any]] | Path | str | None = None):
        self._by_underlying_expiry: dict[tuple[str, str], dict[tuple[float, str], dict[str, Any]]] = {}
        self._expiries_by_underlying: dict[str, list[date]] = {}
        self._ambiguous_contracts: set[tuple[str, str, float, str]] = set()
        self._futures_by_underlying: dict[str, dict[date, dict[str, Any]]] = {}
        self._ambiguous_futures: set[tuple[str, date]] = set()
        self._source_path: Path | None = Path(instruments_data) if isinstance(instruments_data, (str, Path)) else None
        self._load_error: str | None = None
        self._payload_sha256: str | None = None

        if instruments_data is not None:
            if self._source_path is not None and not self._source_path.exists():
                # Keep the source pointer so a later instrument-master download
                # can be picked up by _ensure_loaded(); boot order must not
                # convert a temporary missing file into a permanent empty lane.
                return
            self.load_instruments(instruments_data)

    @property
    def payload_sha256(self) -> str | None:
        """Returns the cryptographic SHA-256 digest of the ingested instrument master."""
        return self._payload_sha256

    def _ensure_loaded(self) -> None:
        """Dynamically reload instrument master if initially unavailable at boot."""
        if not self._by_underlying_expiry and self._source_path is not None and self._source_path.exists():
            try:
                self.load_instruments(self._source_path)
            except (OSError, ValueError, TypeError) as exc:
                self._load_error = f"{type(exc).__name__}: {exc}"

    def load_instruments(self, source: Mapping[str, Any] | Sequence[Mapping[str, Any]] | Path | str) -> None:
        """Indexes all active NFO-OPT contracts by underlying, expiry, strike, and option_type."""
        raw_list: Sequence[Mapping[str, Any]]

        if isinstance(source, (str, Path)):
            path = Path(source)
            self._source_path = path
            raw_bytes = path.read_bytes()
            self._payload_sha256 = hashlib.sha256(raw_bytes).hexdigest()
            payload = json.loads(raw_bytes.decode("utf-8"))
            raw_list = payload.get("raw", []) if isinstance(payload, Mapping) else payload
        elif isinstance(source, Mapping):
            raw_list = source.get("raw", [])
            if "payload_sha256" in source:
                self._payload_sha256 = str(source["payload_sha256"])
            elif "sha256" in source:
                self._payload_sha256 = str(source["sha256"])
            else:
                self._payload_sha256 = hashlib.sha256(
                    json.dumps(list(raw_list) if isinstance(raw_list, Sequence) else [], sort_keys=True).encode("utf-8")
                ).hexdigest()
        else:
            raw_list = source
            if isinstance(raw_list, Sequence) and not isinstance(raw_list, (str, bytes)):
                self._payload_sha256 = hashlib.sha256(
                    json.dumps(list(raw_list), sort_keys=True).encode("utf-8")
                ).hexdigest()
            else:
                self._payload_sha256 = None

        if isinstance(raw_list, (str, bytes)) or not isinstance(raw_list, Sequence):
            raise ValueError("instrument master raw payload must be a sequence")

        self._by_underlying_expiry.clear()
        self._expiries_by_underlying.clear()
        self._ambiguous_contracts.clear()
        self._futures_by_underlying.clear()
        self._ambiguous_futures.clear()
        expiries_set: dict[str, set[date]] = {}
        candidates: dict[tuple[str, str, float, str], list[dict[str, Any]]] = {}
        future_candidates: dict[tuple[str, date], list[dict[str, Any]]] = {}

        for row in raw_list:
            if not isinstance(row, Mapping):
                continue
            segment = str(row.get("segment", "")).strip().upper()
            exchange = str(row.get("exchange", "")).strip().upper()
            name = str(row.get("name", "")).strip().upper()
            if name not in _OPTION_UNDERLYINGS:
                continue

            expiry_str = str(row.get("expiry", "")).strip()
            if not expiry_str:
                continue

            try:
                exp_date = date.fromisoformat(expiry_str)
            except ValueError as exc:
                _ = exc
                continue
            expiry_str = exp_date.isoformat()

            instrument_token = _positive_integral(row.get("instrument_token"))
            lot_size = _positive_integral(row.get("lot_size"))
            tick_size = _positive_finite(row.get("tick_size"))
            tradingsymbol = str(row.get("tradingsymbol", "")).strip()
            if segment in _FUTURE_SEGMENT_EXCHANGE:
                if (
                    exchange != _FUTURE_SEGMENT_EXCHANGE[segment]
                    or str(row.get("instrument_type", "")).strip().upper() != "FUT"
                    or instrument_token is None
                    or lot_size is None
                    or tick_size is None
                    or not tradingsymbol
                    or not _tradingsymbol_matches_underlying(tradingsymbol, name)
                    or not tradingsymbol.upper().endswith("FUT")
                ):
                    continue
                normalized_future = dict(row)
                normalized_future.update(
                    {
                        "segment": segment,
                        "exchange": exchange,
                        "name": name,
                        "expiry": exp_date.isoformat(),
                        "instrument_type": "FUT",
                        "instrument_token": instrument_token,
                        "lot_size": lot_size,
                        "tick_size": tick_size,
                        "tradingsymbol": tradingsymbol,
                    }
                )
                future_candidates.setdefault((name, exp_date), []).append(normalized_future)
                continue

            if segment not in _SEGMENT_EXCHANGE or exchange != _SEGMENT_EXCHANGE[segment]:
                continue

            try:
                raw_strike = row.get("strike")
                if isinstance(raw_strike, bool):
                    continue
                strike = float(raw_strike)
            except (ValueError, TypeError, OverflowError) as exc:
                _ = exc
                continue
            if not math.isfinite(strike) or strike <= 0.0:
                continue

            interval = self.get_strike_interval(name)
            strike_units = strike / interval
            if not math.isfinite(strike_units):
                continue
            nearest_units = round(strike_units)
            if not math.isclose(
                strike_units, nearest_units, rel_tol=0.0, abs_tol=1e-9
            ):
                continue

            opt_type = str(row.get("instrument_type", "")).strip().upper()
            if opt_type not in {"CE", "PE"}:
                continue

            if (
                instrument_token is None
                or lot_size is None
                or tick_size is None
                or not tradingsymbol
                or not _tradingsymbol_matches_underlying(tradingsymbol, name)
                or not tradingsymbol.upper().endswith(opt_type)
            ):
                continue

            # Snapshot the row and normalize identity-bearing fields.  Keeping a
            # caller-owned dict by reference would allow a later mutation to turn
            # a resolved token into a different expiry/strike contract.
            normalized_row = dict(row)
            normalized_row.update(
                {
                    "segment": segment,
                    "exchange": exchange,
                    "name": name,
                    "expiry": expiry_str,
                    "strike": strike,
                    "instrument_type": opt_type,
                    "instrument_token": instrument_token,
                    "lot_size": lot_size,
                    "tick_size": tick_size,
                    "tradingsymbol": tradingsymbol,
                }
            )

            contract_key = (name, expiry_str, strike, opt_type)
            candidates.setdefault(contract_key, []).append(normalized_row)
            expiries_set.setdefault(name, set()).add(exp_date)

        selected: dict[tuple[str, str, float, str], dict[str, Any]] = {}
        for contract_key, rows in candidates.items():
            signatures = {
                (
                    row["segment"],
                    row["exchange"],
                    row["instrument_token"],
                    row["lot_size"],
                    row["tick_size"],
                    row["tradingsymbol"],
                )
                for row in rows
            }
            if len(signatures) != 1:
                # Conflicting master rows must never be resolved by input order.
                self._ambiguous_contracts.add(contract_key)
                continue
            selected[contract_key] = rows[0]

        selected_futures: dict[tuple[str, date], dict[str, Any]] = {}
        for future_key, rows in future_candidates.items():
            signatures = {
                (
                    row["segment"], row["exchange"], row["instrument_token"],
                    row["lot_size"], row["tick_size"], row["tradingsymbol"],
                )
                for row in rows
            }
            if len(signatures) != 1:
                # Conflicting master rows must never be resolved by input order.
                self._ambiguous_futures.add(future_key)
                continue
            selected_futures[future_key] = rows[0]

        # A broker identity must have one owner across every derivative lane.
        # Checking futures only within one expiry would allow a reused token or
        # symbol to silently change meaning during a rollover.
        identity_owners: dict[tuple[str, Any], set[tuple[str, Any]]] = {}
        for contract_key, row in selected.items():
            for identity in (
                ("token", row["instrument_token"]),
                ("symbol", row["tradingsymbol"].upper()),
            ):
                identity_owners.setdefault(identity, set()).add(("option", contract_key))
        for future_key, row in selected_futures.items():
            for identity in (
                ("token", row["instrument_token"]),
                ("symbol", row["tradingsymbol"].upper()),
            ):
                identity_owners.setdefault(identity, set()).add(("future", future_key))
        for owners in identity_owners.values():
            if len(owners) > 1:
                # Reused broker tokens/symbols across expiries or option sides
                # are rollover identity corruption; reject every affected key.
                for kind, key in owners:
                    if kind == "option":
                        self._ambiguous_contracts.add(key)
                    else:
                        self._ambiguous_futures.add(key)

        for (name, expiry_str, strike, opt_type), row in selected.items():
            contract_key = (name, expiry_str, strike, opt_type)
            if contract_key in self._ambiguous_contracts:
                continue
            key = (name, expiry_str)
            self._by_underlying_expiry.setdefault(key, {})[(strike, opt_type)] = row

        for name, exps in expiries_set.items():
            self._expiries_by_underlying[name] = sorted(list(exps))

        for future_key, row in selected_futures.items():
            if future_key in self._ambiguous_futures:
                continue
            name, expiry = future_key
            self._futures_by_underlying.setdefault(name, {})[expiry] = row

    @staticmethod
    def get_strike_interval(underlying: str) -> float:
        if not isinstance(underlying, str):
            return 50.0
        norm = underlying.upper().strip()
        return INDEX_STRIKE_INTERVALS.get(norm, 50.0)

    @classmethod
    def calculate_atm_strike(cls, underlying: str, spot_price: float) -> float:
        """Rounds spot_price to the nearest exchange strike interval."""
        if not isinstance(underlying, str) or isinstance(spot_price, bool) or not isinstance(spot_price, Real):
            raise ValueError("underlying and spot price must be finite real values")
        interval = cls.get_strike_interval(underlying)
        try:
            spot = float(spot_price)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("underlying and spot price must be finite real values") from exc
        if interval <= 0 or not math.isfinite(spot) or spot <= 0.0:
            raise ValueError(f"Invalid spot price or interval: {spot_price}, {interval}")
        # Positive exchange strikes use decimal half-up selection.  Doing the
        # midpoint arithmetic in Decimal avoids a binary-float quotient such as
        # 1.4999999999999998 selecting the lower strike at an exact midpoint.
        try:
            units = Decimal(str(spot)) / Decimal(str(interval))
            rounded_units = (units + Decimal("0.5")).to_integral_value(rounding=ROUND_FLOOR)
            strike = float(rounded_units * Decimal(str(interval)))
            if not math.isfinite(strike) or strike <= 0.0:
                raise ValueError("rounded strike is not positive and finite")
            return strike
        except (InvalidOperation, ValueError, OverflowError) as exc:
            raise ValueError(f"Invalid spot price or interval: {spot_price}, {interval}") from exc

    def get_nearest_expiry(self, underlying: str, current_date: datetime | date | None = None) -> date | None:
        """Finds the nearest active expiry on or after current_date.

        Never falls back to expired historical contracts if current_date is past all expiries.
        If current_date is a datetime on expiry day and time is >= 15:30 IST (contract expiry cutoff),
        today's contracts are expired and rolls forward to the next active weekly expiry.
        """
        self._ensure_loaded()
        if not isinstance(underlying, str):
            return None
        canonical = INDEX_CANONICAL_NAME.get(underlying.upper().strip(), underlying.upper().strip())
        available = self._expiries_by_underlying.get(canonical, [])
        if not available:
            return None

        try:
            today = trading_date(current_date)
        except (TypeError, ValueError) as exc:
            _ = exc
            return None
        if not isinstance(today, date):
            return None

        is_past_expiry_cutoff = False
        if isinstance(current_date, datetime):
            if current_date.hour > 15 or (current_date.hour == 15 and current_date.minute >= 30):
                is_past_expiry_cutoff = True

        for exp in available:
            if exp == today and is_past_expiry_cutoff:
                continue
            if exp >= today:
                return exp
        return None

    def get_expiry_cycle(self, underlying: str, expiry: date | str | None = None) -> str:
        """Determines if the contract expiry for underlying is MONTHLY or WEEKLY.

        Regulatory & Microstructure Invariant:
        - Post-Sep 2025 SEBI single-weekly-index directive:
          BANKNIFTY, FINNIFTY, MIDCPNIFTY have NO weekly options -> strictly 'MONTHLY'.
        - For NIFTY / SENSEX:
          1. Explicit row metadata (expiry_cycle / contract_cycle / cycle) if present.
          2. Tradingsymbol parsing (NIFTY26NOV... has 3-letter month without day digits -> 'MONTHLY';
             NIFTY26D01... has 1-letter month + 2-digit day -> 'WEEKLY').
          3. Last-Tuesday (NSE) / Last-Thursday (BSE) monthly calendar calculation.
        """
        self._ensure_loaded()
        if not isinstance(underlying, str) or not underlying.strip():
            return "WEEKLY"
        canonical = INDEX_CANONICAL_NAME.get(underlying.upper().strip(), underlying.upper().strip())
        if canonical in {"BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "BANKEX"}:
            return "MONTHLY"

        if expiry is None:
            expiry = self.get_nearest_expiry(canonical)
            if expiry is None:
                return "WEEKLY"

        if isinstance(expiry, str):
            try:
                exp_d = date.fromisoformat(expiry.strip())
            except (ValueError, TypeError):
                exp_d = None
        elif isinstance(expiry, datetime):
            exp_d = trading_date(expiry)
        else:
            exp_d = expiry

        if not isinstance(exp_d, date):
            return "WEEKLY"

        exp_str = exp_d.isoformat()
        contracts_map = self._by_underlying_expiry.get((canonical, exp_str))
        if contracts_map:
            for row in contracts_map.values():
                if isinstance(row, Mapping):
                    for k in ("expiry_cycle", "contract_cycle", "cycle", "expiry_type"):
                        val = row.get(k)
                        if isinstance(val, str) and val.strip():
                            norm = val.strip().upper()
                            if "MONTH" in norm:
                                return "MONTHLY"
                            if "WEEK" in norm:
                                return "WEEKLY"
                    tsym = str(row.get("tradingsymbol", "")).upper().strip()
                    strike = row.get("strike")
                    if tsym:
                        core = tsym
                        if core.endswith("CE") or core.endswith("PE"):
                            core = core[:-2]
                        if strike is not None:
                            try:
                                strike_int_str = str(int(float(strike)))
                                if core.endswith(strike_int_str):
                                    core = core[:-len(strike_int_str)]
                            except (ValueError, TypeError):
                                pass
                        else:
                            m_stk = re.search(r"(\d{4,5})$", core)
                            if m_stk:
                                core = core[:-len(m_stk.group(1))]
                        if re.search(r"\d{2}$", core):
                            return "WEEKLY"
                        if re.search(r"[A-Z]{3}$", core):
                            return "MONTHLY"
            # If contracts map exists for this expiry but tradingsymbol was not monthly, it's non-monthly
            return "WEEKLY"

        # Fallback to monthly expiry calendar logic only when no contract rows exist
        from src.core.expiry_regime import ExpiryRegimeManager
        if ExpiryRegimeManager.is_monthly_expiry(exp_d, canonical):
            return "MONTHLY"

        return "WEEKLY"

    get_expiry_type = get_expiry_cycle

    def resolve_near_index_future(
        self,
        underlying: str,
        *,
        current_time: datetime | date | None = None,
    ) -> ResolvedIndexFuture | None:
        """Return the unique current index future, never an expired or ambiguous row."""
        self._ensure_loaded()
        if not isinstance(underlying, str) or not underlying.strip():
            return None
        canonical = INDEX_CANONICAL_NAME.get(underlying.upper().strip(), underlying.upper().strip())
        if canonical not in _OPTION_UNDERLYINGS:
            return None
        try:
            today = trading_date(current_time)
        except (TypeError, ValueError) as exc:
            logging.debug("Failed resolving trading_date for index future: %s", exc)
            return None
        futures = self._futures_by_underlying.get(canonical, {})
        # Include omitted ambiguous expiries in the search order.  Otherwise a
        # corrupt near-month row could disappear during ingestion and let the
        # resolver silently fall through to a farther future contract.
        candidate_expiries = set(futures)
        candidate_expiries.update(
            expiry
            for name, expiry in self._ambiguous_futures
            if name == canonical
        )
        for expiry in sorted(candidate_expiries):
            if expiry < today:
                continue
            # The first active expiry is the near-month contract.  If its
            # identity is ambiguous, selecting a farther month would hide a
            # rollover/data-integrity failure behind a valid-looking future.
            if (canonical, expiry) in self._ambiguous_futures:
                return None
            row = futures.get(expiry)
            if row is None:
                return None
            token = _positive_integral(row.get("instrument_token"))
            lot_size = _positive_integral(row.get("lot_size"))
            tick_size = _positive_finite(row.get("tick_size"))
            tradingsymbol = str(row.get("tradingsymbol", "")).strip()
            if token is None or lot_size is None or tick_size is None or not tradingsymbol:
                return None
            return ResolvedIndexFuture(
                underlying=canonical,
                tradingsymbol=tradingsymbol,
                instrument_token=token,
                expiry=expiry,
                lot_size=lot_size,
                tick_size=tick_size,
            )
        return None

    def validate_quote(
        self,
        quote: Mapping[str, Any],
        max_spread_pct: float = 0.05,
        min_top_depth_qty: int = 1,
    ) -> tuple[bool, str]:
        """Validates market quote for bid-ask crossing, spread ceiling, and depth presence."""
        if not isinstance(quote, Mapping):
            return False, "INVALID_QUOTE_MAPPING"
        try:
            spread_ceiling = float(max_spread_pct)
        except (TypeError, ValueError, OverflowError):
            spread_ceiling = float("nan")
        if (
            isinstance(max_spread_pct, bool)
            or not isinstance(max_spread_pct, Real)
            or not math.isfinite(spread_ceiling)
            or not 0.0 <= spread_ceiling <= 1.0
        ):
            return False, "INVALID_SPREAD_CEILING"
        try:
            minimum_depth = int(min_top_depth_qty)
        except (TypeError, ValueError, OverflowError):
            minimum_depth = 0
        if (
            isinstance(min_top_depth_qty, bool)
            or not isinstance(min_top_depth_qty, Integral)
            or minimum_depth <= 0
        ):
            return False, "INVALID_MINIMUM_DEPTH"
        try:
            raw_values = (
                quote.get("bid", 0.0),
                quote.get("ask", 0.0),
                quote.get("bid_qty", 0.0),
                quote.get("ask_qty", 0.0),
            )
            if any(isinstance(value, bool) or not isinstance(value, Real) for value in raw_values):
                return False, "INVALID_QUOTE_NUMERICS"
            bid, ask, bid_qty, ask_qty = (float(value) for value in raw_values)
        except (TypeError, ValueError, OverflowError):
            return False, "INVALID_QUOTE_NUMERICS"

        if not all(math.isfinite(value) for value in (bid, ask, bid_qty, ask_qty)):
            return False, "NON_FINITE_QUOTE_VALUES"
        if not (bid > 0.0 and ask > 0.0):
            return False, "NON_POSITIVE_QUOTE_PRICES"
        if ask <= bid:
            return False, f"CROSSED_OR_LOCKED_BOOK: bid={bid} ask={ask}"
        spread = ask - bid
        spread_pct = spread / ask
        if spread_pct > spread_ceiling:
            return False, f"SPREAD_EXCEEDS_CEILING: spread_pct={spread_pct:.4f} > max={spread_ceiling:.4f}"
        if bid_qty <= 0.0 or ask_qty <= 0.0:
            return False, f"INSUFFICIENT_DISPLAYED_LIQUIDITY: bid_qty={bid_qty} ask_qty={ask_qty}"
        if not bid_qty.is_integer() or not ask_qty.is_integer():
            return False, f"INVALID_QUOTE_DEPTH: bid_qty={bid_qty} ask_qty={ask_qty}"
        if bid_qty < minimum_depth or ask_qty < minimum_depth:
            return False, f"INSUFFICIENT_DISPLAYED_LIQUIDITY: bid_qty={bid_qty} ask_qty={ask_qty}"
        return True, "VALID_QUOTE"

    @staticmethod
    def _contract_from_row(
        row: Mapping[str, Any],
        underlying: str,
        expiry: date,
        expected_strike: float,
        option_type: str,
    ) -> ResolvedOptionContract | None:
        """Build a contract only when every identity-bearing field agrees."""
        if not isinstance(row, Mapping):
            return None
        try:
            row_name = str(row.get("name", "")).strip().upper()
            row_expiry = date.fromisoformat(str(row.get("expiry", "")).strip())
            row_strike = float(row.get("strike"))
            row_type = str(row.get("instrument_type", "")).strip().upper()
            row_segment = str(row.get("segment", "")).strip().upper()
            row_exchange = str(row.get("exchange", "")).strip().upper()
        except (TypeError, ValueError, OverflowError) as exc:
            _err = str(exc)
            return None

        token = _positive_integral(row.get("instrument_token"))
        lot_size = _positive_integral(row.get("lot_size"))
        tick_size = _positive_finite(row.get("tick_size"))
        tradingsymbol = str(row.get("tradingsymbol", "")).strip()
        if (
            row_name != underlying
            or row_expiry != expiry
            or row_type != option_type
            or row_segment not in _SEGMENT_EXCHANGE
            or row_exchange != _SEGMENT_EXCHANGE[row_segment]
            or not math.isfinite(row_strike)
            or not math.isclose(row_strike, expected_strike, rel_tol=0.0, abs_tol=1e-9)
            or token is None
            or lot_size is None
            or tick_size is None
            or not tradingsymbol
            or not _tradingsymbol_matches_underlying(tradingsymbol, underlying)
            or not tradingsymbol.upper().endswith(option_type)
        ):
            return None
        return ResolvedOptionContract(
            underlying=underlying,
            tradingsymbol=tradingsymbol,
            instrument_token=token,
            expiry=expiry,
            strike=expected_strike,
            option_type=option_type,
            lot_size=lot_size,
            tick_size=tick_size,
        )

    def resolve_contract(
        self,
        underlying: str,
        expiry: date,
        strike: float,
        option_type: str,
    ) -> ResolvedOptionContract | None:
        """Resolves a single option contract for an underlying, expiry, strike, and type."""
        self._ensure_loaded()
        if not isinstance(underlying, str) or not isinstance(option_type, str):
            return None
        canonical = INDEX_CANONICAL_NAME.get(underlying.upper().strip(), underlying.upper().strip())
        exp_str = expiry.isoformat() if isinstance(expiry, date) else str(expiry)
        contracts_map = self._by_underlying_expiry.get((canonical, exp_str))
        if not contracts_map:
            return None
        try:
            k = float(strike)
        except (TypeError, ValueError, OverflowError) as exc:
            _err = str(exc)
            return None
        opt_t = option_type.upper().strip()
        row = contracts_map.get((k, opt_t))
        if row is None:
            return None
        return self._contract_from_row(row, canonical, expiry, k, opt_t)

    def resolve_contracts(
        self,
        underlying: str,
        spot_price: float,
        *,
        current_time: datetime | date | None = None,
        strike_mode: str = "ATM",
    ) -> ResolvedOptionPair | None:
        """Resolves the Call and Put contracts for the specified underlying and spot price.

        strike_mode options:
        - 'ATM': Exactly at-the-money
        - 'ITM_1': 1 strike in-the-money (delta ~0.60)
        - 'ITM_2': 2 strikes in-the-money (delta ~0.70-0.80)
        - 'OTM_1' / 'NTM_GAMMA': 1 strike out-of-the-money (high gamma burst on expiry)
        - 'OTM_2': 2 strikes out-of-the-money (convexity play)
        """
        self._ensure_loaded()
        if not isinstance(underlying, str) or not underlying.strip():
            return None
        if isinstance(spot_price, bool) or not isinstance(spot_price, Real):
            return None
        try:
            spot = float(spot_price)
        except (TypeError, ValueError, OverflowError) as exc:
            _err = str(exc)
            return None
        if not math.isfinite(spot) or spot <= 0.0:
            return None
        valid_modes = {
            "ATM",
            "ITM_1", "ITM_2", "ITM_3", "ITM_4", "ITM_5",
            "OTM_1", "OTM_2", "OTM_3", "OTM_4", "OTM_5",
            "NTM_GAMMA",
        }
        if strike_mode not in valid_modes:
            return None
        canonical = INDEX_CANONICAL_NAME.get(underlying.upper().strip(), underlying.upper().strip())
        if canonical not in {"NIFTY", "BANKNIFTY", "FINNIFTY", "SENSEX"}:
            return None
        try:
            d = trading_date(current_time)
        except (TypeError, ValueError) as exc:
            _ = exc
            return None
        expiry = self.get_nearest_expiry(canonical, current_date=current_time or d)
        if expiry is None or expiry < d:
            return None

        try:
            atm_strike = self.calculate_atm_strike(canonical, spot)
        except (TypeError, ValueError, OverflowError) as exc:
            _err = str(exc)
            return None
        interval = self.get_strike_interval(canonical)

        if strike_mode in {"OTM_1", "NTM_GAMMA"}:
            call_strike = atm_strike + interval
            put_strike = atm_strike - interval
        elif strike_mode == "OTM_2":
            call_strike = atm_strike + 2.0 * interval
            put_strike = atm_strike - 2.0 * interval
        elif strike_mode == "OTM_3":
            call_strike = atm_strike + 3.0 * interval
            put_strike = atm_strike - 3.0 * interval
        elif strike_mode == "OTM_4":
            call_strike = atm_strike + 4.0 * interval
            put_strike = atm_strike - 4.0 * interval
        elif strike_mode == "OTM_5":
            call_strike = atm_strike + 5.0 * interval
            put_strike = atm_strike - 5.0 * interval
        elif strike_mode == "ITM_1":
            call_strike = atm_strike - interval
            put_strike = atm_strike + interval
        elif strike_mode == "ITM_2":
            call_strike = atm_strike - 2.0 * interval
            put_strike = atm_strike + 2.0 * interval
        elif strike_mode == "ITM_3":
            call_strike = atm_strike - 3.0 * interval
            put_strike = atm_strike + 3.0 * interval
        elif strike_mode == "ITM_4":
            call_strike = atm_strike - 4.0 * interval
            put_strike = atm_strike + 4.0 * interval
        elif strike_mode == "ITM_5":
            call_strike = atm_strike - 5.0 * interval
            put_strike = atm_strike + 5.0 * interval
        else:  # "ATM"
            call_strike = atm_strike
            put_strike = atm_strike

        exp_str = expiry.isoformat()
        contracts_map = self._by_underlying_expiry.get((canonical, exp_str))
        if not contracts_map:
            return None

        call_row = contracts_map.get((call_strike, "CE"))
        put_row = contracts_map.get((put_strike, "PE"))

        if call_row is None or put_row is None:
            return None

        call_contract = self._contract_from_row(
            call_row, canonical, expiry, call_strike, "CE"
        )
        put_contract = self._contract_from_row(
            put_row, canonical, expiry, put_strike, "PE"
        )
        if call_contract is None or put_contract is None:
            return None
        if (
            call_contract.instrument_token == put_contract.instrument_token
            or call_contract.tradingsymbol.upper() == put_contract.tradingsymbol.upper()
            or call_contract.lot_size != put_contract.lot_size
            or not math.isclose(
                call_contract.tick_size,
                put_contract.tick_size,
                rel_tol=1e-12,
                abs_tol=1e-12,
            )
        ):
            return None

        return ResolvedOptionPair(
            underlying=canonical,
            expiry=expiry,
            atm_strike=atm_strike,
            call=call_contract,
            put=put_contract,
        )
