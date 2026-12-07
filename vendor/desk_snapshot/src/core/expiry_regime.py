"""Dynamic expiry-backed market regime classification for Indian derivatives.

The expiry date and contract cycle are evidence supplied by an
:class:`OptionResolver`-compatible object.  Calendar rules remain available
through the legacy :meth:`ExpiryRegimeManager.is_monthly_expiry` helper, but
they are never a substitute for resolver evidence in a regime profile.
"""
from __future__ import annotations

import calendar
import json
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol

from src.core.trading_calendar import IST, configured_holidays

logger = logging.getLogger(__name__)

ResolutionStatus = Literal["RESOLVED", "DATA_UNAVAILABLE", "INVALID"]


class ExpiryResolver(Protocol):
    """Minimal interface required by :class:`ExpiryRegimeManager`.

    ``OptionResolver`` implements this interface.  Keeping the protocol small
    also lets tests and other validated instrument sources provide a resolver
    without importing the concrete scanner implementation.
    """

    def get_nearest_expiry(self, underlying: str, current_date: date | None = None) -> date | None:
        """Return the nearest active expiry on or after ``current_date``."""


_MISSING = object()
_STALE_STATUSES = {
    "STALE",
    "INVALID",
    "DATA_UNAVAILABLE",
    "UNAVAILABLE",
    "MISSING",
    "ERROR",
}
_UNDERLYING_ALIASES = {
    "NIFTY 50": "NIFTY",
    "NIFTY BANK": "BANKNIFTY",
}

# A path-backed OptionResolver does not retain the artifact lineage after it
# has loaded rows.  Cache the small lineage inspection result by file version
# so profile calls do not repeatedly parse a multi-megabyte instrument file.
_SOURCE_METADATA_CACHE: dict[tuple[str, int, int, date], bool] = {}


def _safe_getattr(obj: Any, name: str) -> Any:
    """Read optional resolver metadata without allowing a bad property to leak."""
    try:
        return getattr(obj, name)
    except Exception:  # pragma: no cover - defensive for third-party adapters
        return _MISSING


def _normalise_underlying(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().upper()
    if not cleaned:
        return None
    return _UNDERLYING_ALIASES.get(cleaned, cleaned)


def _coerce_date(value: Any) -> date | None:
    """Coerce only date-like values accepted by the resolver contract."""
    if isinstance(value, datetime):
        try:
            aware = value if value.tzinfo is not None else value.replace(tzinfo=IST)
            return aware.astimezone(IST).date()
        except (TypeError, ValueError, OverflowError) as exc:
            _err = str(exc)
            return None
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except (ValueError, TypeError) as exc:
            _err = str(exc)
            return None
    return None


def _coerce_current_date(value: date | datetime | None) -> date:
    if value is None:
        return datetime.now(IST).date()
    coerced = _coerce_date(value)
    if coerced is None:
        raise TypeError("current_date must be a date or datetime")
    return coerced


def _coerce_ist_datetime(value: datetime | date | None) -> datetime:
    if value is None:
        return datetime.now(IST)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=IST)
        return value.astimezone(IST)
    if isinstance(value, date):
        return datetime.combine(value, time(10, 0), tzinfo=IST)
    raise TypeError("current_time must be a date or datetime")


def _cycle_value(value: Any) -> bool | None:
    """Translate explicit cycle metadata into ``monthly``/``non-monthly``."""
    if isinstance(value, bool):
        return value
    if not isinstance(value, str):
        return None
    normalised = value.strip().upper().replace("-", "_").replace(" ", "_")
    if "MONTH" in normalised:
        return True
    if "WEEK" in normalised:
        return False
    return None


def _lineage_is_unavailable(path: Path, current_date: date) -> bool:
    """Reject malformed or stale sealed artifacts when lineage is available.

    Older raw fixture files contain only a list (or ``{"raw": [...]}``) and
    remain valid resolver inputs.  A file that advertises a lineage object is
    held to the stricter freshness contract instead of silently trusting it.
    """
    try:
        stat = path.stat()
    except OSError as exc:
        _err = str(exc)
        return True

    cache_key = (str(path), stat.st_mtime_ns, stat.st_size, current_date)
    cached = _SOURCE_METADATA_CACHE.get(cache_key)
    if cached is not None:
        return cached

    unavailable = False
    try:
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if isinstance(payload, Mapping) and "lineage" in payload:
            lineage = payload.get("lineage")
            raw = payload.get("raw")
            if not isinstance(lineage, Mapping) or not isinstance(raw, list) or not raw:
                unavailable = True
            else:
                artifact_date = _coerce_date(lineage.get("trading_date"))
                stored_hash = lineage.get("payload_sha256")
                if (
                    artifact_date is None
                    or artifact_date != current_date
                    or not isinstance(stored_hash, str)
                    or not stored_hash.strip()
                ):
                    unavailable = True
                else:
                    received_at = lineage.get("received_at")
                    if not isinstance(received_at, str):
                        unavailable = True
                    else:
                        try:
                            received = datetime.fromisoformat(received_at)
                            if received.tzinfo is None or received.astimezone(IST).date() != current_date:
                                unavailable = True
                        except (TypeError, ValueError, OverflowError):
                            unavailable = True
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        unavailable = True

    _SOURCE_METADATA_CACHE[cache_key] = unavailable
    # Keep a malformed/rotating source from growing this process-local cache
    # without bound during a long-running session.
    if len(_SOURCE_METADATA_CACHE) > 64:
        _SOURCE_METADATA_CACHE.pop(next(iter(_SOURCE_METADATA_CACHE)))
    return unavailable


def _resolver_is_unavailable(resolver: Any, current_date: date) -> bool:
    """Evaluate optional freshness/validity metadata conservatively."""
    if resolver is None:
        return True

    for name in ("is_stale", "stale"):
        value = _safe_getattr(resolver, name)
        if value is _MISSING:
            continue
        try:
            value = value() if callable(value) else value
        except Exception as exc:
            _err = str(exc)
            return True
        if isinstance(value, bool) and value:
            return True

    for name in ("is_fresh", "fresh"):
        value = _safe_getattr(resolver, name)
        if value is _MISSING:
            continue
        try:
            value = value() if callable(value) else value
        except Exception as exc:
            _err = str(exc)
            return True
        if isinstance(value, bool) and not value:
            return True

    for name in ("status", "freshness_status", "artifact_status", "load_status"):
        value = _safe_getattr(resolver, name)
        if isinstance(value, str) and value.strip().upper() in _STALE_STATUSES:
            return True

    load_error = _safe_getattr(resolver, "_load_error")
    if load_error is not _MISSING and load_error not in (None, ""):
        return True

    # A path that disappeared after resolver construction is not evidence of a
    # current expiry, even if the resolver still has old rows in memory.
    source_path = _safe_getattr(resolver, "_source_path")
    if source_path is not _MISSING and source_path is not None:
        try:
            path = Path(source_path)
        except (TypeError, ValueError, OSError) as exc:
            _err = str(exc)
            return True
        if not path.is_file() or _lineage_is_unavailable(path, current_date):
            return True

    # Adapters may expose freshness as an explicit artifact date.  Do not infer
    # freshness from an arbitrary object timestamp; only these named markers
    # are part of the optional compatibility surface.
    for name in ("trading_date", "artifact_date", "instrument_date", "as_of_date"):
        value = _safe_getattr(resolver, name)
        if value is _MISSING or value is None:
            continue
        try:
            value = value() if callable(value) else value
        except Exception as exc:
            _err = str(exc)
            return True
        marker_date = _coerce_date(value)
        if marker_date is None or marker_date != current_date:
            return True

    return False


@dataclass(frozen=True, slots=True)
class ExpiryResolution:
    """Explicit resolver-backed resolution record certifying expiry provenance."""

    underlying: str
    current_date: date
    nearest_expiry: date | None
    dte_days: int | None
    source: str                 # instrument-master path or fixture identifier
    payload_sha256: str | None
    status: ResolutionStatus


@dataclass(frozen=True)
class ExpiryRegimeProfile:
    """Microstructural trading constraints conditioned on dynamic DTE and time-of-day."""

    trading_date: date
    day_name: str
    regime: str
    active_expiries: tuple[str, ...]
    is_monthly_expiry: bool
    target_multiplier: float
    stop_multiplier: float
    max_hold_seconds: int
    eod_lockout_time: str
    strike_mode: str  # "ATM" or "NTM_GAMMA"
    min_ofi_z_threshold: float
    gamma_boost_active: bool
    dte_days: int | None = None
    resolution: ExpiryResolution | None = None


class ExpiryRegimeManager:
    """Manages dynamic microstructural trading adaptations for Indian expiry regimes."""

    @staticmethod
    def is_monthly_expiry(d: date | datetime | None = None, underlying: str | None = None) -> bool:
        """Returns True if d is the monthly derivative expiry day.

        In India post-September 2025:
        - NSE index derivatives (NIFTY, BANKNIFTY) expire on the last Tuesday of the month.
        - BSE index derivatives (SENSEX, BANKEX) expire on the last Thursday of the month.
        If that day is a designated trading holiday, the expiry shifts to the preceding trading day.

        Backwards compatibility: If underlying is None, checks both Tuesday (NSE) and Thursday (BSE).
        """
        try:
            current_d = _coerce_current_date(d)
            holidays = configured_holidays()
        except (TypeError, ValueError, OSError) as exc:
            _err = str(exc)
            # A malformed optional holiday configuration must not turn an
            # expiry profile into an exception path. Resolver evidence still
            # governs the DTE decision and the profile remains fail-closed if
            # that evidence is unavailable.
            return False

        year = current_d.year
        month = current_d.month
        num_days = calendar.monthrange(year, month)[1]

        # Determine target weekdays to check:
        # Tuesday (1) for NSE, Thursday (3) for BSE.
        if underlying is not None:
            is_bse = any(x in str(underlying).upper() for x in ("SENSEX", "BANKEX", "BSE"))
            target_weekdays = (3,) if is_bse else (1,)
        else:
            # Fallback checks both Tuesday (NSE) and Thursday (BSE / legacy test fixture)
            target_weekdays = (1, 3)

        for target_wd in target_weekdays:
            last_target_day = None
            for day_num in range(num_days, 0, -1):
                cand = date(year, month, day_num)
                if cand.weekday() == target_wd:
                    last_target_day = cand
                    break

            if last_target_day is not None:
                effective = last_target_day
                while effective in holidays or effective.weekday() >= 5:
                    effective -= timedelta(days=1)
                if current_d == effective:
                    return True

        return False

    @classmethod
    def resolve_expiry(
        cls,
        resolver: ExpiryResolver | None,
        underlying: str,
        current_date: date | datetime | None = None,
    ) -> ExpiryResolution:
        """Dynamically queries the OptionResolver to discover nearest active contract expiry."""
        try:
            curr_d = _coerce_current_date(current_date)
        except (TypeError, ValueError, OverflowError):
            curr_d = datetime.now(IST).date()
            return ExpiryResolution(
                underlying=str(underlying or ""),
                current_date=curr_d,
                nearest_expiry=None,
                dte_days=None,
                source="none",
                payload_sha256=None,
                status="INVALID",
            )

        canonical_underlying = _normalise_underlying(underlying)
        if canonical_underlying is None:
            return ExpiryResolution(
                underlying=str(underlying or ""),
                current_date=curr_d,
                nearest_expiry=None,
                dte_days=None,
                source="none",
                payload_sha256=None,
                status="INVALID",
            )

        if resolver is None:
            return ExpiryResolution(
                underlying=canonical_underlying,
                current_date=curr_d,
                nearest_expiry=None,
                dte_days=None,
                source="none",
                payload_sha256=None,
                status="DATA_UNAVAILABLE",
            )

        source_value = _safe_getattr(resolver, "_source_path")
        if source_value in (_MISSING, None, ""):
            source_value = _safe_getattr(resolver, "source")
        source_path = str(source_value) if source_value not in (_MISSING, None, "") else "resolver"
        payload_value = _safe_getattr(resolver, "payload_sha256")
        if payload_value in (_MISSING, None, ""):
            payload_value = _safe_getattr(resolver, "_payload_sha256")
        payload_sha256 = payload_value if isinstance(payload_value, str) else None

        if _resolver_is_unavailable(resolver, curr_d):
            return ExpiryResolution(
                underlying=canonical_underlying,
                current_date=curr_d,
                nearest_expiry=None,
                dte_days=None,
                source=source_path,
                payload_sha256=payload_sha256,
                status="DATA_UNAVAILABLE",
            )

        query = _safe_getattr(resolver, "get_nearest_expiry")
        if not callable(query):
            return ExpiryResolution(
                underlying=canonical_underlying,
                current_date=curr_d,
                nearest_expiry=None,
                dte_days=None,
                source=source_path,
                payload_sha256=payload_sha256,
                status="DATA_UNAVAILABLE",
            )

        try:
            nearest_raw = query(canonical_underlying, current_date=curr_d)
        except Exception as exc:  # resolver failures are a safety veto
            logger.warning(
                "Nearest expiry lookup failed for %s on %s: %s",
                canonical_underlying,
                curr_d,
                exc,
            )
            return ExpiryResolution(
                underlying=canonical_underlying,
                current_date=curr_d,
                nearest_expiry=None,
                dte_days=None,
                source=source_path,
                payload_sha256=payload_sha256,
                status="DATA_UNAVAILABLE",
            )

        if nearest_raw is None:
            return ExpiryResolution(
                underlying=canonical_underlying,
                current_date=curr_d,
                nearest_expiry=None,
                dte_days=None,
                source=source_path,
                payload_sha256=payload_sha256,
                status="DATA_UNAVAILABLE",
            )

        nearest = _coerce_date(nearest_raw)
        if nearest is None:
            return ExpiryResolution(
                underlying=canonical_underlying,
                current_date=curr_d,
                nearest_expiry=None,
                dte_days=None,
                source=source_path,
                payload_sha256=payload_sha256,
                status="INVALID",
            )

        dte = (nearest - curr_d).days
        if dte < 0:
            return ExpiryResolution(
                underlying=canonical_underlying,
                current_date=curr_d,
                nearest_expiry=nearest,
                dte_days=dte,
                source=source_path,
                payload_sha256=payload_sha256,
                status="INVALID",
            )

        return ExpiryResolution(
            underlying=canonical_underlying,
            current_date=curr_d,
            nearest_expiry=nearest,
            dte_days=dte,
            source=source_path,
            payload_sha256=payload_sha256,
            status="RESOLVED",
        )

    @classmethod
    def _monthly_evidence(
        cls,
        resolver: ExpiryResolver | None,
        underlying: str,
        nearest_expiry: date,
    ) -> bool:
        """Return the monthly flag only when the resolver supplies evidence.

        A resolver may optionally expose explicit cycle metadata.  Existing
        ``OptionResolver`` versions retain those labels on their raw rows, so
        the concrete resolver path can still provide them without a second
        expiry algorithm.  Absence of a label is treated as unknown rather than
        inferred from a weekday or static calendar rule.
        """
        if resolver is not None:
            for name in ("get_expiry_cycle", "get_expiry_type"):
                method = _safe_getattr(resolver, name)
                if callable(method):
                    for args in (
                        (underlying, nearest_expiry),
                        (underlying, nearest_expiry.isoformat()),
                        (nearest_expiry,),
                    ):
                        try:
                            cycle = _cycle_value(method(*args))
                        except TypeError as exc:
                            _err = str(exc)
                            continue
                        except Exception:
                            cycle = None
                        if cycle is not None:
                            return cycle

            for name in ("expiry_cycle", "contract_cycle", "expiry_type", "cycle"):
                value = _safe_getattr(resolver, name)
                if value is _MISSING:
                    continue
                if isinstance(value, Mapping):
                    candidates = (
                        (underlying, nearest_expiry),
                        (underlying, nearest_expiry.isoformat()),
                        nearest_expiry,
                        nearest_expiry.isoformat(),
                        underlying,
                    )
                    for key in candidates:
                        try:
                            candidate = value.get(key, _MISSING)
                        except (AttributeError, TypeError):
                            candidate = _MISSING
                        if candidate is not _MISSING:
                            cycle = _cycle_value(candidate)
                            if cycle is not None:
                                return cycle
                else:
                    cycle = _cycle_value(value)
                    if cycle is not None:
                        return cycle

            # The concrete resolver retains its raw rows in this private index.
            # Reading an explicit row label is evidence; absence of a label is
            # deliberately not treated as a guessed weekly/monthly cycle.
            rows_by_expiry = _safe_getattr(resolver, "_by_underlying_expiry")
            if isinstance(rows_by_expiry, Mapping):
                rows = rows_by_expiry.get((underlying, nearest_expiry.isoformat()))
                if isinstance(rows, Mapping):
                    labels: set[bool] = set()
                    for row in rows.values():
                        if not isinstance(row, Mapping):
                            continue
                        for key in ("expiry_cycle", "contract_cycle", "expiry_type", "cycle"):
                            cycle = _cycle_value(row.get(key))
                            if cycle is not None:
                                labels.add(cycle)
                    if len(labels) == 1:
                        return labels.pop()

        # A calendar predicate is not authoritative instrument evidence.  Keep
        # the public helper for callers that explicitly request that legacy
        # calculation, but never use it to classify a resolver-backed profile.
        return False

    @classmethod
    def get_regime_profile(
        cls,
        current_time: datetime | date | None = None,
        *,
        india_vix_delta: float = 0.0,
        vix_delta: float | None = None,
        resolver: ExpiryResolver | None = None,
        underlying: str | None = None,
    ) -> ExpiryRegimeProfile:
        """Classifies the market regime using dynamic resolver-backed DTE calculations."""
        actual_vix_delta = india_vix_delta if vix_delta is None else vix_delta
        try:
            now_dt = _coerce_ist_datetime(current_time)
        except (TypeError, ValueError, OverflowError):
            # Preserve a typed, fail-closed result for malformed time input
            # rather than allowing an adapter exception to become an entry path.
            now_dt = datetime.now(IST)

        curr_date = now_dt.date()
        curr_time = now_dt.time()
        weekday = curr_date.weekday()
        day_name = calendar.day_name[weekday]

        # Resolve DTE dynamically
        target_underlying = _normalise_underlying("NIFTY" if underlying is None else underlying)
        if target_underlying is None:
            target_underlying = str(underlying or "")
        resolution = cls.resolve_expiry(resolver, target_underlying, curr_date)

        # Fail-closed when resolver data is missing or invalid
        if resolution.status != "RESOLVED":
            logger.warning(
                "Expiry resolution unavailable for %s on %s (status=%s). Enforcing fail-closed DATA_UNAVAILABLE.",
                target_underlying,
                curr_date,
                resolution.status,
            )
            return ExpiryRegimeProfile(
                trading_date=curr_date,
                day_name=day_name,
                regime="DATA_UNAVAILABLE",
                active_expiries=(),
                is_monthly_expiry=False,
                target_multiplier=0.0,
                stop_multiplier=0.0,
                max_hold_seconds=0,
                eod_lockout_time="00:00",
                strike_mode="ATM",
                min_ofi_z_threshold=999.0,
                gamma_boost_active=False,
                dte_days=None,
                resolution=resolution,
            )

        dte_days = resolution.dte_days
        if dte_days is None or dte_days < 0 or resolution.nearest_expiry is None:
            # This should be unreachable for a RESOLVED record, but retaining
            # the guard makes the profile safe if a third-party dataclass-like
            # adapter returns an inconsistent resolution in future.
            unavailable = ExpiryResolution(
                underlying=resolution.underlying,
                current_date=resolution.current_date,
                nearest_expiry=resolution.nearest_expiry,
                dte_days=resolution.dte_days,
                source=resolution.source,
                payload_sha256=resolution.payload_sha256,
                status="INVALID",
            )
            return ExpiryRegimeProfile(
                trading_date=curr_date,
                day_name=day_name,
                regime="DATA_UNAVAILABLE",
                active_expiries=(),
                is_monthly_expiry=False,
                target_multiplier=0.0,
                stop_multiplier=0.0,
                max_hold_seconds=0,
                eod_lockout_time="00:00",
                strike_mode="ATM",
                min_ofi_z_threshold=999.0,
                gamma_boost_active=False,
                dte_days=None,
                resolution=unavailable,
            )

        is_monthly = cls._monthly_evidence(
            resolver,
            resolution.underlying,
            resolution.nearest_expiry,
        )

        env_lockout = os.environ.get("SMART_TRADING_ZERO_DTE_LOCKOUT")
        if env_lockout:
            try:
                lh, lm = map(int, env_lockout.strip().split(":"))
                zero_dte_lockout = time(lh, lm)
            except Exception:
                zero_dte_lockout = time(14, 0) if is_monthly else time(14, 45)
        else:
            zero_dte_lockout = time(14, 0) if is_monthly else time(14, 45)

        lockout_time = zero_dte_lockout if dte_days == 0 else time(15, 10)
        is_lockout = curr_time >= lockout_time

        # Operational state transitions
        is_pre_open = curr_time < time(9, 15)
        is_afternoon_gamma_window = time(12, 30) <= curr_time < min(time(14, 15), zero_dte_lockout)
        is_final_gamma_window = (
            time(14, 15) <= curr_time < zero_dte_lockout
            if zero_dte_lockout > time(14, 15)
            else False
        )

        env_min_ofi = os.environ.get("SMART_TRADING_0DTE_MIN_OFI_Z")
        parsed_min_z = None
        if env_min_ofi is not None:
            try:
                parsed_min_z = float(env_min_ofi.strip())
            except ValueError:
                parsed_min_z = None

        active_expiries: tuple[str, ...] = (target_underlying,) if dte_days == 0 else ()

        if is_pre_open:
            regime = "PRE_OPEN_PRIMING"
            target_mult = 1.0
            stop_mult = 1.0
            max_hold = 120
            lockout = lockout_time.strftime("%H:%M")
            strike_mode = "ATM"
            min_ofi_z = 3.5
            gamma_boost = False

        elif is_lockout:
            regime = "EOD_ENTRY_LOCKOUT"
            target_mult = 0.0
            stop_mult = 0.0
            max_hold = 0
            lockout = lockout_time.strftime("%H:%M")
            strike_mode = "ATM"
            min_ofi_z = 999.0
            gamma_boost = False

        elif dte_days == 0:
            if is_final_gamma_window:
                regime = "ZERO_DTE_FINAL_GAMMA"
                target_mult = 2.0
                stop_mult = 0.70
                max_hold = 45
                lockout = zero_dte_lockout.strftime("%H:%M")
                strike_mode = "NTM_GAMMA"
                min_ofi_z = parsed_min_z if parsed_min_z is not None else 4.5
                gamma_boost = True
            elif is_afternoon_gamma_window:
                regime = "ZERO_DTE_AFTERNOON"
                target_mult = 1.8
                stop_mult = 0.75
                max_hold = 60
                lockout = zero_dte_lockout.strftime("%H:%M")
                strike_mode = "NTM_GAMMA"
                min_ofi_z = parsed_min_z if parsed_min_z is not None else 4.5
                gamma_boost = True
            else:
                regime = "ZERO_DTE_MORNING"
                target_mult = 1.2
                stop_mult = 0.90
                max_hold = 90
                lockout = zero_dte_lockout.strftime("%H:%M")
                strike_mode = "ATM"
                min_ofi_z = parsed_min_z if parsed_min_z is not None else 3.5
                gamma_boost = False

        else:
            # NON_0DTE_NORMAL
            regime = "NON_0DTE_NORMAL"
            target_mult = 1.0
            stop_mult = 1.0
            max_hold = 120
            lockout = "15:10"
            if target_underlying == "BANKNIFTY":
                strike_mode = (
                    os.environ.get("SMART_TRADING_BANKNIFTY_STRIKE_MODE", "ATM")
                )
                min_ofi_z = 2.0
            else:
                strike_mode = (
                    os.environ.get("SMART_TRADING_NON_0DTE_STRIKE_MODE", "ITM_1")
                )
                min_ofi_z = 2.2
            gamma_boost = False

        if is_monthly and dte_days == 0 and not is_lockout:
            lockout = zero_dte_lockout.strftime("%H:%M")
            min_ofi_z = parsed_min_z if parsed_min_z is not None else 5.0

        # India VIX expansion booster
        try:
            numeric_vix_delta = float(actual_vix_delta)
        except (TypeError, ValueError, OverflowError):
            numeric_vix_delta = 0.0
        if numeric_vix_delta != numeric_vix_delta or numeric_vix_delta in (float("inf"), float("-inf")):
            numeric_vix_delta = 0.0
        vix_fraction = numeric_vix_delta / 100.0 if numeric_vix_delta > 1.0 else numeric_vix_delta
        if vix_fraction >= 0.03 and target_mult > 0.0:
            target_mult *= 1.2

        return ExpiryRegimeProfile(
            trading_date=curr_date,
            day_name=day_name,
            regime=regime,
            active_expiries=active_expiries,
            is_monthly_expiry=is_monthly,
            target_multiplier=round(target_mult, 2),
            stop_multiplier=round(stop_mult, 2),
            max_hold_seconds=max_hold,
            eod_lockout_time=lockout,
            strike_mode=strike_mode,
            min_ofi_z_threshold=min_ofi_z,
            gamma_boost_active=gamma_boost,
            dte_days=dte_days,
            resolution=resolution,
        )
