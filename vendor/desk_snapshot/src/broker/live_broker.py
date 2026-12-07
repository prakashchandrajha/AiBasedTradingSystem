"""Fail-closed Zerodha broker adapter.

The factory deliberately keeps this adapter unreachable while LIVE trading is
disabled.  It is nevertheless written as an exchange-facing safety boundary:
all Kite REST calls go through :meth:`LiveZerodhaBroker._kite_call`, order
submissions carry a stable tag, and local state is only promoted from
``EXIT_PENDING`` to ``CLOSED`` after the order book confirms a complete fill.
"""

from __future__ import annotations

import json
import logging
import math
import random
import re
import socket
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Optional

try:  # requests is a Kite dependency, but keep module importable in test shells.
    from requests.exceptions import Timeout as RequestsTimeout
except ImportError:  # pragma: no cover - only relevant without requests installed
    RequestsTimeout = ()  # type: ignore[assignment]

from src.broker.broker_base import BrokerBase
from src.core.clock import utc_now_iso
from src.core.config import (
    CO_FALLBACK_TO_MIS,
    MASTER_DB,
    get_db_connection,
    get_ltp_db_connection,
)
from src.math.trading_calcy import TradingCalcy

logger = logging.getLogger("LiveBroker")

# These are intentionally module constants so the retry contract is auditable
# and deterministic tests can patch the clock/sleeper without touching Kite.
KITE_MAX_ATTEMPTS = 4
KITE_BACKOFF_BASE_SECONDS = 0.25
KITE_BACKOFF_MAX_SECONDS = 8.0
KITE_JITTER_MAX_SECONDS = 0.25

_STATUS_RE = re.compile(r"\b([45]\d\d)\b")
_TIMEOUT_TYPES: tuple[type[BaseException], ...]
if isinstance(RequestsTimeout, type):
    _TIMEOUT_TYPES = (TimeoutError, socket.timeout, RequestsTimeout)
else:  # pragma: no cover - requests is installed in the supported runtime
    _TIMEOUT_TYPES = (TimeoutError, socket.timeout)


class KiteCallError(RuntimeError):
    """A bounded Kite request failure with reconciliation context."""

    def __init__(
        self,
        operation: str,
        error: Exception,
        *,
        ambiguous: bool = False,
        status_code: int | None = None,
    ) -> None:
        super().__init__(f"{operation}: {error}")
        self.operation = operation
        self.error = error
        self.ambiguous = ambiguous
        self.status_code = status_code


class LiveZerodhaBroker(BrokerBase):
    """Kite implementation kept behind the :class:`BrokerFactory` LIVE block."""

    name: str = "zerodha_live"

    def __init__(
        self,
        api_key: str | None = None,
        access_token: str | None = None,
        *,
        kite_client: Any = None,
    ) -> None:
        self._trade_locks: dict[str, threading.RLock] = {}
        self._trade_locks_guard = threading.Lock()
        self._exit_order_ids: dict[str, str] = {}

        if kite_client is not None:
            self.api_key = api_key or "test"
            self.access_token = access_token or "test"
            self.kite = kite_client
            return

        # Unified credential loading: .kite_session (daily ephemeral) first,
        # then ~/.zerodha/credentials.json fallback — same pattern as KiteDataAdapter.
        session_file = Path(__file__).resolve().parent.parent.parent / ".kite_session"
        cred_file = Path.home() / ".zerodha" / "credentials.json"

        if not api_key or not access_token:
            # Priority 1: .kite_session (generated daily by scripts/kite_login.py)
            if session_file.exists():
                try:
                    with open(session_file, "r", encoding="utf-8") as handle:
                        session_data = json.load(handle)
                    api_key = api_key or session_data.get("api_key")
                    access_token = access_token or session_data.get("access_token")
                except (json.JSONDecodeError, OSError) as exc:
                    logger.warning("Failed to read .kite_session: %s", exc)

            # Priority 2: ~/.zerodha/credentials.json (static fallback)
            if not api_key or not access_token:
                if cred_file.exists():
                    with open(cred_file, "r", encoding="utf-8") as handle:
                        creds = json.load(handle)
                    api_key = api_key or creds.get("api_key")
                    access_token = access_token or creds.get("access_token")

        if not api_key or not access_token:
            raise FileNotFoundError(
                f"Missing live credentials: checked {session_file} and {cred_file}"
            )

        self.api_key = api_key
        self.access_token = access_token

        try:
            from kiteconnect import KiteConnect

            self.kite = KiteConnect(api_key=self.api_key)
            # Authentication setup is local SDK configuration, but keeping it
            # inside the same boundary avoids an un-audited Kite method call.
            self._kite_call(
                self._kite_method("set_access_token"),
                self.access_token,
                idempotency_key=None,
            )
        except ImportError:
            logger.error("kiteconnect not installed")
            raise

    # ------------------------------------------------------------------
    # Kite call boundary
    # ------------------------------------------------------------------
    @staticmethod
    def _status_code(error: Exception) -> int | None:
        response = getattr(error, "response", None)
        status = getattr(response, "status_code", None)
        if status is None:
            status = getattr(error, "status_code", None)
        if isinstance(status, int) and not isinstance(status, bool):
            return status
        if isinstance(status, str) and status.strip().isdigit():
            return int(status.strip())

        match = _STATUS_RE.search(str(error))
        return int(match.group(1)) if match else None

    @staticmethod
    def _is_timeout(error: Exception) -> bool:
        text = str(error).lower()
        return isinstance(error, _TIMEOUT_TYPES) or "timed out" in text or "timeout" in text

    @staticmethod
    def _retry_after_seconds(error: Exception) -> float | None:
        response = getattr(error, "response", None)
        headers = getattr(response, "headers", None) or {}
        value: Any = None
        try:
            for key, candidate in headers.items():
                if str(key).lower() == "retry-after":
                    value = candidate
                    break
        except (AttributeError, TypeError) as exc:
            logger.debug("Suppressed %s in fallback: %s", type(exc).__name__, exc)
            return None
        if value is None:
            return None
        if isinstance(value, bool):
            return None

        try:
            seconds = float(value)
            return seconds if math.isfinite(seconds) and seconds >= 0.0 else None
        except (TypeError, ValueError):
            seconds = None

        try:
            retry_at = parsedate_to_datetime(str(value))
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            seconds = (retry_at - datetime.now(timezone.utc)).total_seconds()
            return max(0.0, seconds) if math.isfinite(seconds) else None
        except (AttributeError, TypeError, ValueError, OverflowError) as exc:
            logger.debug("Suppressed %s in fallback: %s", type(exc).__name__, exc)
            return None

    @classmethod
    def _backoff_seconds(cls, error: Exception, attempt: int) -> float:
        retry_after = cls._retry_after_seconds(error)
        if retry_after is not None:
            # Retry-After is authoritative.  The caller decides whether the
            # value fits its local wait budget; never retry earlier by capping
            # the server's requested delay here.
            return retry_after
        attempt = max(1, attempt)
        exponential = min(
            KITE_BACKOFF_MAX_SECONDS,
            KITE_BACKOFF_BASE_SECONDS * (2 ** (attempt - 1)),
        )
        jitter = random.uniform(0.0, KITE_JITTER_MAX_SECONDS)
        return max(0.0, min(KITE_BACKOFF_MAX_SECONDS, exponential + jitter))

    def _kite_method(self, name: str) -> Callable[..., Any]:
        """Resolve a Kite method without creating a second call path."""
        try:
            method = getattr(self.kite, name)
        except AttributeError as error:
            raise KiteCallError(name, error) from error
        if not callable(method):
            error = TypeError(f"Kite attribute {name!r} is not callable")
            raise KiteCallError(name, error) from error
        return method

    def _kite_call(
        self,
        fn: Callable[..., Any] | str,
        *args: Any,
        idempotency_key: str | None = None,
        **kwargs: Any,
    ) -> Any:
        """Invoke one Kite method with bounded, classified retries.

        ``idempotency_key`` marks a mutation.  A mutation that times out, gets
        a 5xx, or fails without a usable status is first reconciled against the
        order book by tag, then surfaced as ambiguous regardless of whether
        that snapshot is empty.  Reads may retry bounded timeout/429/5xx
        failures; a mutation only retries a confirmed 429 rejection.

        The small legacy ``("operation", callable, ...)`` form is accepted for
        old callers, but all production call sites use the required callable-
        first form.
        """
        operation: str
        if isinstance(fn, str):
            operation = fn
            if not args or not callable(args[0]):
                error = TypeError("legacy _kite_call requires operation and callable")
                raise KiteCallError(operation, error) from error
            fn, args = args[0], args[1:]
            # The old implementation used this flag to distinguish mutation
            # timeouts.  Stable idempotency keys now carry that information.
            kwargs.pop("retry_mutation", None)
        else:
            operation = getattr(fn, "__name__", fn.__class__.__name__)

        if not callable(fn):
            error = TypeError(f"Kite operation {operation!r} is not callable")
            raise KiteCallError(operation, error) from error

        for attempt in range(1, KITE_MAX_ATTEMPTS + 1):
            try:
                result = fn(*args, **kwargs)
                logger.info("Kite call ok | op=%s attempt=%d", operation, attempt)
                return result
            except Exception as error:  # SDK exceptions are not uniform across versions.
                status = self._status_code(error)
                status_known = status is not None and 100 <= status <= 599
                timed_out = self._is_timeout(error)
                # Any explicit 4xx response is authoritative over a misleading
                # exception message such as ``"400 request timeout"``.  429
                # remains a rejected request and is intentionally retryable.
                if status_known and 400 <= status < 500:
                    timed_out = False
                retryable = timed_out or status == 429 or (status_known and 500 <= status < 600)
                ambiguous = False

                # A timeout, 5xx, or status-less connection failure can mean
                # that the exchange accepted a mutation.  Reconcile once, but
                # never treat an empty/invalid/lagging snapshot as rejection.
                mutation_uncertain = idempotency_key is not None and (
                    timed_out
                    or not status_known
                    or (status_known and 500 <= status < 600)
                )
                if mutation_uncertain:
                    try:
                        checked, found = self._find_order_for_key(idempotency_key)
                    except Exception as reconcile_error:
                        checked, found = False, None
                        logger.error(
                            "Order-book reconciliation raised for %s: %s",
                            idempotency_key,
                            reconcile_error,
                        )
                    logger.error(
                        "Ambiguous Kite mutation; order-book reconciliation required | "
                        "op=%s key=%s checked=%s found=%s",
                        operation,
                        idempotency_key,
                        checked,
                        found is not None,
                    )
                    raise KiteCallError(
                        operation,
                        error,
                        ambiguous=True,
                        status_code=status,
                    ) from error

                logger.warning(
                    "Kite call failed | op=%s attempt=%d status=%s retryable=%s "
                    "ambiguous=%s error=%s",
                    operation,
                    attempt,
                    status,
                    retryable,
                    ambiguous,
                    error,
                )

                if ambiguous or not retryable or attempt == KITE_MAX_ATTEMPTS:
                    raise KiteCallError(
                        operation,
                        error,
                        ambiguous=ambiguous or (timed_out and idempotency_key is not None),
                        status_code=status,
                    ) from error

                delay = self._backoff_seconds(error, attempt)
                if not math.isfinite(delay) or delay > KITE_BACKOFF_MAX_SECONDS:
                    # A valid Retry-After above the local budget must be
                    # surfaced/deferred, never truncated into an early retry.
                    logger.warning(
                        "Kite retry deferred beyond local wait budget | op=%s "
                        "delay=%.3fs budget=%.3fs",
                        operation,
                        delay,
                        KITE_BACKOFF_MAX_SECONDS,
                    )
                    raise KiteCallError(
                        operation,
                        error,
                        status_code=status,
                    ) from error
                logger.info("Kite retry scheduled | op=%s delay=%.3fs", operation, delay)
                time.sleep(delay)

        raise AssertionError("unreachable")

    # ------------------------------------------------------------------
    # Stable tags, locks, and exchange snapshots
    # ------------------------------------------------------------------
    @staticmethod
    def _idempotency_key(trade_tag: str, action: str) -> str:
        return f"{trade_tag}:{action}"

    @staticmethod
    def _trade_tag_from_key(key: str) -> str:
        for marker in (":protective_stop:", ":entry", ":exit", ":cancel", ":fallback"):
            if marker in key:
                return key.split(marker, 1)[0]
        return key

    @staticmethod
    def _order_matches_tag(order: dict[str, Any], trade_tag: str) -> bool:
        tag = str(order.get("tag") or "")
        return tag == trade_tag or tag.startswith(f"{trade_tag}:")

    @classmethod
    def _order_matches_key(cls, order: dict[str, Any], idempotency_key: str) -> bool:
        """Match an entry by tag and later actions by tag or target order id."""
        trade_tag = cls._trade_tag_from_key(idempotency_key)
        if idempotency_key.endswith(":entry"):
            # Older Kite responses expose the caller's trade tag rather than
            # the action-qualified key, so accept both representations.
            return cls._order_matches_tag(order, trade_tag)

        for marker in (":exit:", ":cancel:"):
            if marker in idempotency_key:
                target_order_id = idempotency_key.rsplit(":", 1)[-1]
                tag = str(order.get("tag") or "")
                return (
                    str(order.get("order_id")) == target_order_id
                    or tag == idempotency_key
                    or tag.startswith(f"{idempotency_key}:")
                )

        tag = str(order.get("tag") or "")
        return tag == idempotency_key or tag.startswith(f"{idempotency_key}:")

    def _trade_lock(self, trade_tag: str) -> threading.RLock:
        # A few historical tests instantiate the object with __init__ patched;
        # lazy initialization keeps those tests safe without weakening locking.
        if not hasattr(self, "_trade_locks"):
            self._trade_locks = {}
            self._trade_locks_guard = threading.Lock()
        if not hasattr(self, "_exit_order_ids"):
            self._exit_order_ids = {}
        with self._trade_locks_guard:
            lock = self._trade_locks.get(trade_tag)
            if lock is None:
                lock = threading.RLock()
                self._trade_locks[trade_tag] = lock
            return lock

    def _kite_constant(self, name: str, default: Any) -> Any:
        return getattr(self.kite, name, default)

    @staticmethod
    def _snapshot_has_identifier(row: dict[str, Any], keys: tuple[str, ...]) -> bool:
        for key in keys:
            value = row.get(key)
            if isinstance(value, str):
                if value.strip():
                    return True
            elif isinstance(value, int) and not isinstance(value, bool):
                return True
        return False

    @classmethod
    def _validated_snapshot_rows(
        cls,
        operation: str,
        result: Any,
        *,
        envelopes: tuple[str, ...],
        identity_keys: tuple[str, ...],
        quantity_keys: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        """Validate an exchange snapshot before using it as reconciliation evidence."""
        if isinstance(result, list):
            rows = result
        elif isinstance(result, dict):
            envelope = next((key for key in envelopes if key in result), None)
            if envelope is None or not isinstance(result[envelope], list):
                raise KiteCallError(
                    operation,
                    ValueError(f"malformed {operation} response envelope"),
                )
            rows = result[envelope]
        else:
            raise KiteCallError(
                operation,
                ValueError(f"malformed {operation} response: expected list"),
            )

        validated: list[dict[str, Any]] = []
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                raise KiteCallError(
                    operation,
                    ValueError(f"malformed {operation} row {index}: expected dict"),
                )
            if not cls._snapshot_has_identifier(row, identity_keys):
                raise KiteCallError(
                    operation,
                    ValueError(f"malformed {operation} row {index}: missing identifier"),
                )
            if quantity_keys:
                has_quantity = False
                for key in quantity_keys:
                    if key not in row or isinstance(row[key], bool):
                        continue
                    try:
                        int(row[key])
                    except (TypeError, ValueError, OverflowError) as exc:
                        logger.debug("Suppressed %s in fallback: %s", type(exc).__name__, exc)
                        continue
                    has_quantity = True
                    break
                if not has_quantity:
                    raise KiteCallError(
                        operation,
                        ValueError(f"malformed {operation} row {index}: missing quantity"),
                    )
            validated.append(row)
        return validated

    def _orders_snapshot(self) -> list[dict[str, Any]]:
        result = self._kite_call(self._kite_method("orders"), idempotency_key=None)
        return self._validated_snapshot_rows(
            "orders",
            result,
            envelopes=("data", "orders"),
            identity_keys=("order_id", "tag"),
        )

    def _positions_snapshot(self) -> list[dict[str, Any]]:
        result = self._kite_call(self._kite_method("positions"), idempotency_key=None)
        return self._validated_snapshot_rows(
            "positions",
            result,
            envelopes=("net",),
            identity_keys=("tradingsymbol", "symbol"),
            quantity_keys=("quantity", "net_quantity"),
        )

    def _find_order_for_key(self, idempotency_key: str) -> tuple[bool, dict[str, Any] | None]:
        """Return ``(exchange_checked, matching_order)`` for a mutation key."""
        try:
            orders = self._orders_snapshot()
        except Exception as error:
            logger.error("Order-book reconciliation failed for %s: %s", idempotency_key, error)
            return False, None

        for order in orders:
            if self._order_matches_key(order, idempotency_key):
                return True, order
        return True, None

    # ------------------------------------------------------------------
    # Fill validation and reconciliation
    # ------------------------------------------------------------------
    @staticmethod
    def _positive_price(order: dict[str, Any] | None) -> float | None:
        if not order:
            return None
        if isinstance(order.get("average_price"), bool):
            return None
        try:
            price = float(order.get("average_price", 0.0) or 0.0)
        except (TypeError, ValueError, OverflowError) as exc:
            logger.debug("Suppressed %s in fallback: %s", type(exc).__name__, exc)
            return None
        return price if price > 0 and math.isfinite(price) else None

    @staticmethod
    def _integral_quantity(value: Any, *, positive: bool = False) -> int | None:
        """Parse an exchange quantity without rounding or accepting booleans."""
        if value is None or isinstance(value, bool):
            return None
        try:
            parsed = Decimal(str(value).strip())
        except (InvalidOperation, TypeError, ValueError) as exc:
            logger.debug("Suppressed %s in fallback: %s", type(exc).__name__, exc)
            return None
        if not parsed.is_finite() or parsed != parsed.to_integral_value():
            return None
        quantity = int(parsed)
        if quantity < 0 or (positive and quantity <= 0):
            return None
        return quantity

    @classmethod
    def _quantity_field(
        cls,
        order: dict[str, Any],
        names: tuple[str, ...],
    ) -> tuple[bool, int | None]:
        """Read aliases while treating conflicting aliases as invalid evidence."""
        present = [name for name in names if name in order]
        if not present:
            return False, None
        values: list[int] = []
        for name in present:
            value = cls._integral_quantity(order.get(name))
            if value is None:
                return True, None
            values.append(value)
        if len(set(values)) != 1:
            return True, None
        return True, values[0]

    @classmethod
    def _fill_quantity(cls, order: dict[str, Any] | None, *, complete: bool) -> int | None:
        """Return a validated reported fill quantity, preserving partial evidence."""
        if not order:
            return None

        has_filled, filled = cls._quantity_field(order, ("filled_quantity", "filled_qty"))
        if not has_filled or filled is None:
            return None

        has_total, total = cls._quantity_field(
            order,
            ("quantity", "total_quantity", "requested_quantity", "order_quantity"),
        )
        has_pending, pending = cls._quantity_field(
            order,
            ("pending_quantity", "pending_qty", "unfilled_quantity"),
        )
        has_cancelled, cancelled = cls._quantity_field(
            order,
            ("cancelled_quantity", "cancelled_qty"),
        )
        if (has_total and total is None) or (has_pending and pending is None) or (
            has_cancelled and cancelled is None
        ):
            return None

        if total is not None:
            if filled > total:
                return None
            if pending is not None and filled + pending > total:
                return None
            if cancelled is not None and filled + cancelled > total:
                return None
            if (
                pending is not None
                and cancelled is not None
                and filled + pending + cancelled != total
            ):
                return None

        if complete:
            if filled <= 0:
                return None
            if total is not None and filled != total:
                return None
            if pending is not None and pending != 0:
                return None
            if cancelled is not None and cancelled != 0:
                return None

        return filled

    @classmethod
    def _terminal_entry_is_flat(cls, order: dict[str, Any] | None) -> bool:
        """Only classify a terminal entry as flat with explicit zero-fill evidence."""
        if not order or cls._fill_quantity(order, complete=False) != 0:
            return False

        has_pending, pending = cls._quantity_field(
            order,
            ("pending_quantity", "pending_qty", "unfilled_quantity"),
        )
        if has_pending and pending != 0:
            return False

        has_total, total = cls._quantity_field(
            order,
            ("quantity", "total_quantity", "requested_quantity", "order_quantity"),
        )
        has_cancelled, cancelled = cls._quantity_field(
            order,
            ("cancelled_quantity", "cancelled_qty"),
        )
        if (has_total and total is None) or (has_cancelled and cancelled is None):
            return False
        if total is not None and cancelled is not None and cancelled not in (0, total):
            return False

        raw_price = order.get("average_price")
        if raw_price not in (None, ""):
            if isinstance(raw_price, bool):
                return False
            try:
                price = float(raw_price)
            except (TypeError, ValueError, OverflowError) as exc:
                logger.debug("Suppressed %s in fallback: %s", type(exc).__name__, exc)
                return False
            if not math.isfinite(price) or price != 0.0:
                return False
        return True

    @classmethod
    def _reported_quantity_matches(cls, order: dict[str, Any] | None, expected: int) -> bool:
        if not order:
            return False
        has_total, total = cls._quantity_field(
            order,
            ("quantity", "total_quantity", "requested_quantity", "order_quantity"),
        )
        return not has_total or total == expected

    @classmethod
    def _confirmed_fill(
        cls,
        order: dict[str, Any] | None,
        expected_quantity: Any = None,
    ) -> tuple[float, int] | None:
        """Accept only a complete, positive-price, positive-quantity fill."""
        if not order or str(order.get("status", "")).strip().upper() != "COMPLETE":
            return None
        price = cls._positive_price(order)
        if price is None:
            return None
        quantity = cls._fill_quantity(order, complete=True)
        if quantity is None:
            return None
        if expected_quantity is not None:
            expected = cls._integral_quantity(expected_quantity, positive=True)
            if expected is None or quantity != expected:
                return None
        return price, quantity

    @classmethod
    def _entry_fill(cls, order: dict[str, Any] | None, expected_quantity: Any = None) -> float | None:
        confirmed = cls._confirmed_fill(order, expected_quantity=expected_quantity)
        return confirmed[0] if confirmed is not None else None

    @staticmethod
    def _status(order: dict[str, Any] | None) -> str:
        return str((order or {}).get("status", "")).strip().upper().replace("_", " ")

    @staticmethod
    def _is_protective_status(order: dict[str, Any] | None) -> bool:
        return LiveZerodhaBroker._status(order) in {"TRIGGER PENDING", "OPEN"}

    @staticmethod
    def _is_terminal_without_fill(order: dict[str, Any] | None) -> bool:
        return LiveZerodhaBroker._status(order) in {"CANCELLED", "REJECTED"}

    def _close_with_confirmed_fill(
        self,
        conn: Any,
        trade_tag: str,
        entry_order: dict[str, Any] | None,
        exit_order: dict[str, Any] | None,
        quantity: int,
        direction: str,
        instrument_ticker: str = "",
        *,
        open_quantity: int | None = None,
        expected_exit_quantity: int | None = None,
    ) -> bool:
        """Close exactly once from confirmed exchange fills."""
        entry_quantity = self._integral_quantity(quantity, positive=True)
        open_quantity = self._integral_quantity(open_quantity, positive=True) or entry_quantity
        expected_exit_quantity = self._integral_quantity(expected_exit_quantity, positive=True) or open_quantity
        entry_price = (
            self._entry_fill(entry_order, expected_quantity=entry_quantity)
            if entry_quantity is not None
            else None
        )
        exit_fill = (
            self._confirmed_fill(exit_order, expected_quantity=expected_exit_quantity)
            if expected_exit_quantity is not None
            else None
        )
        if entry_price is None or exit_fill is None:
            conn.execute(
                "UPDATE live_trades SET status='EXIT_PENDING' "
                "WHERE trade_tag=? AND status IN ('OPEN', 'EXIT_PENDING', 'PENDING_CONFIRMATION')",
                (trade_tag,),
            )
            logger.warning(
                "Confirmed fill missing for %s; retaining EXIT_PENDING (entry=%s exit=%s)",
                trade_tag,
                entry_price,
                exit_fill,
            )
            return False

        exit_price, filled_quantity = exit_fill
        if filled_quantity != expected_exit_quantity:
            conn.execute(
                "UPDATE live_trades SET status='EXIT_PENDING' WHERE trade_tag=? "
                "AND status IN ('OPEN', 'EXIT_PENDING')",
                (trade_tag,),
            )
            logger.warning(
                "Unmatched exit quantity for %s (%d/%d); retaining EXIT_PENDING",
                trade_tag,
                filled_quantity,
                expected_exit_quantity,
            )
            return False

        gross = (
            (exit_price - entry_price) * filled_quantity
            if direction.upper() == "BUY"
            else (entry_price - exit_price) * filled_quantity
        )
        tradingsymbol = (entry_order or {}).get("tradingsymbol", "")
        from src.execution.paper_umpire import classify_instrument_ticker
        instrument_type = classify_instrument_ticker(tradingsymbol or instrument_ticker)
        is_opt = instrument_type == "OPT"
        entry_friction = TradingCalcy.calculate_fo_stt_and_friction(
            entry_price=entry_price,
            exit_price=entry_price,
            qty=entry_quantity,
            instrument_type="OPT" if is_opt else "FUT",
            direction=direction,
        )["total_friction"]
        round_trip_friction = TradingCalcy.calculate_fo_stt_and_friction(
            entry_price=entry_price,
            exit_price=exit_price,
            qty=filled_quantity,
            instrument_type="OPT" if is_opt else "FUT",
            direction=direction,
        )["total_friction"]
        # The compatibility fee function is a round-trip model.  Allocate the
        # original entry-side component across slices and retain only the
        # current slice's exit-side component, avoiding double brokerage.
        exit_friction = max(0.0, round_trip_friction - entry_friction * (filled_quantity / entry_quantity))
        friction = entry_friction * (filled_quantity / entry_quantity) + exit_friction
        net_pnl = gross - friction
        is_partial = filled_quantity < open_quantity
        if not is_partial:
            # Preserve the established full-close accounting contract exactly.
            friction = round_trip_friction
            net_pnl = gross - friction
        ledger_columns = {row[1] for row in conn.execute("PRAGMA table_info(live_trades)")}
        has_partial_columns = "pending_exit_qty" in ledger_columns and "t1_exit_qty" in ledger_columns
        if is_partial:
            if not has_partial_columns:
                logger.warning("Partial fill evidence retained as EXIT_PENDING; legacy ledger lacks tranche columns | tag=%s", trade_tag)
                return False
            updated = conn.execute(
                "UPDATE live_trades SET status='OPEN', quantity=?, pending_exit_qty=NULL, "
                "entry_price=?, exit_price=?, pnl_rupees=COALESCE(pnl_rupees, 0) + ?, "
                "t1_exit_qty=COALESCE(t1_exit_qty, 0) + CASE WHEN UPPER(COALESCE(exit_reason,'')) LIKE '%T1%' THEN ? ELSE 0 END "
                "WHERE trade_tag=? AND status='EXIT_PENDING'",
                (open_quantity - filled_quantity, entry_price, exit_price, net_pnl, filled_quantity, trade_tag),
            ).rowcount
        else:
            if has_partial_columns:
                updated = conn.execute(
                    "UPDATE live_trades SET status='CLOSED', pending_exit_qty=NULL, entry_price=?, exit_price=?, pnl_rupees=COALESCE(pnl_rupees, 0) + ? "
                    "WHERE trade_tag=? AND status='EXIT_PENDING'",
                    (entry_price, exit_price, net_pnl, trade_tag),
                ).rowcount
            else:
                updated = conn.execute(
                    "UPDATE live_trades SET status='CLOSED', entry_price=?, exit_price=?, pnl_rupees=? "
                    "WHERE trade_tag=? AND status='EXIT_PENDING'",
                    (entry_price, exit_price, net_pnl, trade_tag),
                ).rowcount
        if updated != 1:
            # A concurrent reconciler won the transition.  It is safe to read
            # the ledger later; never overwrite its result.
            return False
        logger.info(
            "Confirmed close | tag=%s avg_exit=%.4f filled=%d pnl=%.4f",
            trade_tag,
            exit_price,
            filled_quantity,
            net_pnl,
        )
        return True

    def _entry_order_for_trade(
        self,
        trade_tag: str,
        entry_order_id: Any,
        orders: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        def is_entry_candidate(order: dict[str, Any]) -> bool:
            tag = str(order.get("tag") or "")
            if tag and tag not in {trade_tag, f"{trade_tag}:entry"} and not tag.startswith(
                f"{trade_tag}:entry:"
            ):
                return False
            # A parent-linked order is a child, even when an exchange echoes
            # the parent trade tag on it.
            return order.get("parent_order_id") in (None, "")

        if entry_order_id is not None:
            wanted = str(entry_order_id)
            for order in orders:
                if str(order.get("order_id")) == wanted and is_entry_candidate(order):
                    return order
        return next((order for order in orders if is_entry_candidate(order) and (
            str(order.get("tag") or "") in {trade_tag, f"{trade_tag}:entry"}
            or str(order.get("tag") or "").startswith(f"{trade_tag}:entry:")
        )), None)

    @staticmethod
    def _child_order(
        entry_order: dict[str, Any] | None,
        orders: list[dict[str, Any]],
        sl_order_id: Any = None,
    ) -> dict[str, Any] | None:
        if not entry_order:
            return None
        raw_entry_id = entry_order.get("order_id")
        if raw_entry_id is None or isinstance(raw_entry_id, bool) or not str(raw_entry_id).strip():
            return None
        entry_id = str(raw_entry_id)
        children = [
            order
            for order in orders
            if str(order.get("parent_order_id")) == entry_id
            and order.get("order_id") is not None
            and not isinstance(order.get("order_id"), bool)
            and bool(str(order.get("order_id")).strip())
        ]
        if sl_order_id is not None:
            wanted = str(sl_order_id)
            found = next((order for order in children if str(order.get("order_id")) == wanted), None)
            if found is not None:
                return found
        return children[0] if children else None

    def reconcile_state(self) -> None:
        """Reconcile local trades against one wrapper-mediated order snapshot."""
        orders = self._orders_snapshot()

        with get_db_connection(MASTER_DB) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(live_trades)")}
            requested_col = "requested_qty" if "requested_qty" in columns else "quantity"
            pending_col = "pending_exit_qty" if "pending_exit_qty" in columns else "NULL"
            rows = conn.execute(
                f"SELECT trade_tag, order_id, sl_order_id, status, quantity, direction, {requested_col}, {pending_col} "
                "FROM live_trades WHERE status IN "
                "('NEW', 'PENDING_CONFIRMATION', 'OPEN', 'EXIT_PENDING')"
            ).fetchall()

        for trade_tag, entry_order_id, sl_order_id, status, quantity, direction, requested_qty, pending_exit_qty in rows:
            with self._trade_lock(trade_tag):
                with get_db_connection(MASTER_DB) as conn:
                    inner_requested_col = "requested_qty" if "requested_qty" in columns else "quantity"
                    inner_pending_col = "pending_exit_qty" if "pending_exit_qty" in columns else "NULL"
                    row = conn.execute(
                        f"SELECT order_id, sl_order_id, status, quantity, direction, product_type, ticker, {inner_requested_col}, {inner_pending_col} "
                        "FROM live_trades WHERE trade_tag=?",
                        (trade_tag,),
                    ).fetchone()
                    if not row:
                        continue
                    entry_order_id, sl_order_id, status, quantity, direction, product_type, ticker, requested_qty, pending_exit_qty = row
                    open_quantity = self._integral_quantity(quantity, positive=True)
                    requested_quantity = self._integral_quantity(requested_qty, positive=True) or open_quantity
                    pending_exit_quantity = self._integral_quantity(pending_exit_qty, positive=True)
                    if requested_quantity is None or open_quantity is None:
                        logger.critical(
                            "durable quantity unconfirmed | tag=%s reconciliation_state=%s "
                            "quantity=%r",
                            trade_tag,
                            status,
                            quantity,
                        )
                        continue

                    entry_order = self._entry_order_for_trade(trade_tag, entry_order_id, orders)
                    if entry_order is None:
                        logger.critical(
                            "entry reconciliation unconfirmed | tag=%s reconciliation_state=%s "
                            "stored_entry_order_id=%s",
                            trade_tag,
                            status,
                            entry_order_id,
                        )
                        continue

                    if status == "NEW":
                        conn.execute(
                            "UPDATE live_trades SET status='PENDING_CONFIRMATION' "
                            "WHERE trade_tag=? AND status='NEW'",
                            (trade_tag,),
                        )
                        status = "PENDING_CONFIRMATION"

                    entry_status = self._status(entry_order)
                    if status == "PENDING_CONFIRMATION":
                        if entry_status in {"REJECTED", "CANCELLED"}:
                            if self._terminal_entry_is_flat(entry_order):
                                conn.execute(
                                    "UPDATE live_trades SET status='REJECTED' "
                                    "WHERE trade_tag=? AND status='PENDING_CONFIRMATION'",
                                    (trade_tag,),
                                )
                            else:
                                conn.execute(
                                    "UPDATE live_trades SET status='EXIT_PENDING' "
                                    "WHERE trade_tag=? AND status='PENDING_CONFIRMATION'",
                                    (trade_tag,),
                                )
                                logger.critical(
                                    "entry exposure unconfirmed | tag=%s "
                                    "reconciliation_state=EXIT_PENDING terminal_status=%s",
                                    trade_tag,
                                    entry_status,
                                )
                            continue

                        entry_price = self._entry_fill(entry_order, requested_quantity)
                        if entry_price is None:
                            if entry_status == "COMPLETE":
                                logger.critical(
                                    "entry fill unconfirmed | tag=%s "
                                    "reconciliation_state=PENDING_CONFIRMATION requested_quantity=%s",
                                    trade_tag,
                                    requested_quantity,
                                )
                            continue

                        is_mis_trade = str(product_type or "").upper() == "MIS"
                        sl_order = self._child_order(entry_order, orders, sl_order_id)
                        child_id = sl_order.get("order_id") if sl_order else None
                        child_id_valid = (
                            child_id is not None
                            and not isinstance(child_id, bool)
                            and bool(str(child_id).strip())
                        )
                        if (
                            self._is_protective_status(sl_order)
                            and child_id_valid
                            and self._reported_quantity_matches(sl_order, requested_quantity)
                        ):
                            conn.execute(
                                "UPDATE live_trades SET status='OPEN', order_id=?, sl_order_id=?, entry_price=? "
                                "WHERE trade_tag=? AND status='PENDING_CONFIRMATION'",
                                (
                                    entry_order.get("order_id"),
                                    child_id,
                                    entry_price,
                                    trade_tag,
                                ),
                            )
                            logger.info("Trade promoted to OPEN with protective CO leg | tag=%s", trade_tag)
                            continue
                        elif is_mis_trade and entry_status == "COMPLETE":
                            conn.execute(
                                "UPDATE live_trades SET status='OPEN', order_id=?, entry_price=? "
                                "WHERE trade_tag=? AND status='PENDING_CONFIRMATION'",
                                (
                                    entry_order.get("order_id"),
                                    entry_price,
                                    trade_tag,
                                ),
                            )
                            logger.info("MIS trade promoted to OPEN on confirmed entry fill | tag=%s", trade_tag)
                            continue

                        if self._status(sl_order) == "COMPLETE" and child_id_valid:
                            # The protective leg fired before local promotion.
                            conn.execute(
                                "UPDATE live_trades SET status='EXIT_PENDING', order_id=?, sl_order_id=?, entry_price=? "
                                "WHERE trade_tag=? AND status='PENDING_CONFIRMATION'",
                                (
                                    entry_order.get("order_id"),
                                    sl_order.get("order_id") if sl_order else sl_order_id,
                                    entry_price,
                                    trade_tag,
                                ),
                            )
                            closed = self._close_with_confirmed_fill(
                                conn,
                                trade_tag,
                                entry_order,
                                sl_order,
                                requested_quantity,
                                str(direction),
                                ticker,
                                open_quantity=open_quantity,
                                expected_exit_quantity=open_quantity,
                            )
                            if not closed:
                                logger.critical(
                                    "protection unconfirmed | tag=%s "
                                    "reconciliation_state=EXIT_PENDING entry_order_id=%s "
                                    "child_order_id=%s child_status=COMPLETE",
                                    trade_tag,
                                    entry_order.get("order_id"),
                                    child_id,
                                )
                        else:
                            if self._is_terminal_without_fill(sl_order):
                                # Entry may have filled while its protection was
                                # cancelled/rejected.  Preserve possible exposure;
                                # never invent a successful close.
                                conn.execute(
                                    "UPDATE live_trades SET status='EXIT_PENDING' "
                                    "WHERE trade_tag=? AND status='PENDING_CONFIRMATION'",
                                    (trade_tag,),
                                )
                                reconciliation_state = "EXIT_PENDING"
                            else:
                                reconciliation_state = "PENDING_CONFIRMATION"
                            logger.critical(
                                "protection unconfirmed | tag=%s reconciliation_state=%s "
                                "entry_order_id=%s child_order_id=%s child_status=%s",
                                trade_tag,
                                reconciliation_state,
                                entry_order.get("order_id"),
                                child_id,
                                self._status(sl_order),
                            )
                        continue

                    if status not in {"OPEN", "EXIT_PENDING"}:
                        continue

                    entry_price = self._entry_fill(entry_order, requested_quantity)
                    if entry_price is None:
                        if status == "OPEN":
                            conn.execute(
                                "UPDATE live_trades SET status='EXIT_PENDING' "
                                "WHERE trade_tag=? AND status='OPEN'",
                                (trade_tag,),
                            )
                        logger.critical(
                            "entry fill unconfirmed | tag=%s reconciliation_state=%s "
                            "requested_quantity=%s",
                            trade_tag,
                            "EXIT_PENDING" if status == "OPEN" else status,
                            requested_quantity,
                        )
                        continue

                    exit_hint_id = getattr(self, "_exit_order_ids", {}).get(trade_tag) or sl_order_id
                    exit_order = next(
                        (order for order in orders if exit_hint_id is not None and str(order.get("order_id")) == str(exit_hint_id)),
                        None,
                    )
                    if exit_order is None:
                        exit_order = self._child_order(
                            entry_order,
                            orders,
                            exit_hint_id,
                        )
                    if exit_order is None:
                        logger.critical(
                            "protection unconfirmed | tag=%s reconciliation_state=%s "
                            "entry_order_id=%s stored_child_order_id=%s",
                            trade_tag,
                            status,
                            entry_order.get("order_id"),
                            sl_order_id,
                        )
                        continue

                    exit_order_id = exit_order.get("order_id")
                    exit_order_id_valid = (
                        exit_order_id is not None
                        and not isinstance(exit_order_id, bool)
                        and bool(str(exit_order_id).strip())
                    )
                    if self._status(exit_order) == "COMPLETE" and exit_order_id_valid:
                        if status == "OPEN":
                            conn.execute(
                                "UPDATE live_trades SET status='EXIT_PENDING' "
                                "WHERE trade_tag=? AND status='OPEN'",
                                (trade_tag,),
                            )
                        closed = self._close_with_confirmed_fill(
                            conn,
                            trade_tag,
                            entry_order,
                            exit_order,
                            requested_quantity,
                            str(direction),
                            ticker,
                            open_quantity=open_quantity,
                            expected_exit_quantity=pending_exit_quantity or open_quantity,
                        )
                        if not closed:
                            logger.critical(
                                "protection unconfirmed | tag=%s "
                                "reconciliation_state=EXIT_PENDING entry_order_id=%s "
                                "child_order_id=%s child_status=COMPLETE",
                                trade_tag,
                                entry_order.get("order_id"),
                                exit_order_id,
                            )
                    elif (
                        self._is_protective_status(exit_order)
                        and exit_order_id_valid
                        and self._reported_quantity_matches(exit_order, requested_quantity)
                    ):
                        # A live child is direct protection evidence.  The
                        # local state alone is never treated as that evidence.
                        continue
                    else:
                        if self._is_terminal_without_fill(exit_order) and status == "OPEN":
                            conn.execute(
                                "UPDATE live_trades SET status='EXIT_PENDING' "
                                "WHERE trade_tag=? AND status='OPEN'",
                                (trade_tag,),
                            )
                            reconciliation_state = "EXIT_PENDING"
                        else:
                            reconciliation_state = status
                        logger.critical(
                            "protection unconfirmed | tag=%s reconciliation_state=%s "
                            "entry_order_id=%s child_order_id=%s child_status=%s",
                            trade_tag,
                            reconciliation_state,
                            entry_order.get("order_id"),
                            exit_order.get("order_id"),
                            self._status(exit_order),
                        )

    # ------------------------------------------------------------------
    # Entry and CO safety
    # ------------------------------------------------------------------
    @staticmethod
    def _valid_entry_params(entry: float, sl: float, direction: str, qty: int, product_type: str) -> bool:
        """Validate entry parameters locally before touching the venue.

        For CO orders, delegates to TradingCalcy CO range checks.
        For MIS orders (options), validates basic sanity: positive prices,
        correct SL side, valid quantity.
        """
        direction = str(direction).strip().upper()
        if direction not in {"BUY", "SELL"}:
            return False
        if str(product_type).upper() == "CO":
            return TradingCalcy.validate_cover_order_stop(
                entry=entry,
                stop_loss=sl,
                direction=direction,
                qty=qty,
                product_type=product_type,
            )
        # MIS validation for options: basic sanity only
        import math
        try:
            entry = float(entry)
            sl = float(sl)
        except (TypeError, ValueError) as exc:
            logger.debug("MIS entry validation: non-numeric entry/sl: %s", exc)
            return False
        if not math.isfinite(entry) or not math.isfinite(sl):
            return False
        if entry <= 0 or sl <= 0 or qty <= 0:
            return False
        if direction == "BUY" and sl >= entry:
            return False
        if direction == "SELL" and sl <= entry:
            return False
        return True

    def _abort_co_fallback(self, trade_tag: str, reason: str) -> None:
        """Abort a non-atomic CO fallback; never submit a naked MIS order."""
        logger.critical(
            "CO fallback aborted | tag=%s reason=%s configured_mis_fallback=%s; "
            "no naked entry/stop will be submitted",
            trade_tag,
            reason,
            CO_FALLBACK_TO_MIS,
        )
        try:
            self.reconcile_state()
        except Exception as error:
            logger.error("CO fallback order reconciliation failed | tag=%s error=%s", trade_tag, error)
        try:
            positions = self._positions_snapshot()
        except Exception as error:
            logger.error("CO fallback position reconciliation failed | tag=%s error=%s", trade_tag, error)
            return

        exposure = [
            position
            for position in positions
            if self._position_quantity(position) != 0
            and (not position.get("tag") or self._order_matches_tag(position, trade_tag))
        ]
        if exposure:
            logger.critical("CO fallback found residual exposure | tag=%s positions=%s", trade_tag, exposure)

    @staticmethod
    def _position_quantity(position: dict[str, Any]) -> int:
        for key in ("quantity", "net_quantity"):
            try:
                return int(position.get(key) or 0)
            except (TypeError, ValueError) as exc:
                logger.debug("Suppressed %s in fallback: %s", type(exc).__name__, exc)
                continue
        return 0

    def place_order(
        self,
        trade_tag: str,
        ticker: str,
        entry: float,
        sl: float,
        target: float,
        direction: str,
        qty: int,
        *,
        decision_id: Optional[str] = None,
        product_type: str = "CO",
        increases_risk: bool = True,
        atr: float = 0.0,
        sl_trigger: float = 0.0,
        risk_amount: Optional[float] = None,
        max_hold_seconds: Optional[int] = None,
        expiry_regime: Optional[str] = None,
        **kwargs: Any,
    ) -> str:
        """Submit one entry intent; return ``CONFIRMED``, ``REJECTED`` or ``AMBIGUOUS``."""
        direction = str(direction).strip().upper()
        if not self._valid_entry_params(entry, sl, direction, qty, product_type):
            logger.error("Refusing invalid entry params | tag=%s product=%s", trade_tag, product_type)
            return "REJECTED"

        with self._trade_lock(trade_tag):
            try:
                with get_db_connection(MASTER_DB) as conn:
                    prior = conn.execute(
                        "SELECT status FROM live_trades WHERE trade_tag=?",
                        (trade_tag,),
                    ).fetchone()
                    if prior:
                        logger.warning(
                            "Duplicate entry tag %s (%s); reconciling without resubmission",
                            trade_tag,
                            prior[0],
                        )
                        prior_status = str(prior[0])
                    else:
                        cols = {r[1] for r in conn.execute("PRAGMA table_info(live_trades)")}
                        fields = [
                            "trade_tag", "ticker", "direction", "entry_price", "stop_loss", "target", "quantity",
                            "entry_timestamp", "product_type", "atr", "anchor_price", "sl_trigger", "risk_amount",
                        ]
                        values = [
                            trade_tag, ticker, direction, entry, sl, target, qty,
                            utc_now_iso(), product_type, atr, entry, sl_trigger or sl, risk_amount,
                        ]
                        if "trading_date" in cols:
                            from src.core.clock import ist_trading_date

                            fields.append("trading_date")
                            values.append(ist_trading_date().isoformat())
                        if "max_hold_seconds" in cols:
                            fields.append("max_hold_seconds")
                            values.append(max_hold_seconds)
                        if "expiry_regime" in cols:
                            fields.append("expiry_regime")
                            values.append(expiry_regime)
                        fields.append("status")
                        values.append("NEW")
                        placeholders = ", ".join("?" for _ in fields)
                        conn.execute(
                            f"INSERT INTO live_trades ({', '.join(fields)}) VALUES ({placeholders})",
                            tuple(values),
                        )
                        conn.execute(
                            "UPDATE live_trades SET status='PENDING_CONFIRMATION' "
                            "WHERE trade_tag=? AND status='NEW'",
                            (trade_tag,),
                        )
                        prior_status = None
            except Exception as error:
                logger.error("Cannot persist entry intent %s: %s", trade_tag, error)
                return "REJECTED"

            if prior_status is not None:
                try:
                    self.reconcile_state()
                except Exception as error:
                    logger.error("Duplicate-entry reconciliation failed | tag=%s error=%s", trade_tag, error)
                return "REJECTED" if prior_status == "REJECTED" else "AMBIGUOUS"

            try:
                is_opt = (
                    product_type == "MIS"
                    or (len(ticker) > 10 and (ticker.upper().endswith("CE") or ticker.upper().endswith("PE")))
                    or ticker.upper().endswith("FUT")
                )
                order_variety = (
                    self._kite_constant("VARIETY_REGULAR", "regular")
                    if is_opt
                    else self._kite_constant("VARIETY_CO", "co")
                )
                order_exchange = (
                    self._kite_constant("EXCHANGE_BFO", "BFO")
                    if ticker.upper().startswith("SENSEX")
                    else (
                        self._kite_constant("EXCHANGE_NFO", "NFO")
                        if is_opt
                        else self._kite_constant("EXCHANGE_NSE", "NSE")
                    )
                )
                order_product = (
                    self._kite_constant("PRODUCT_MIS", "MIS")
                    if is_opt
                    else self._kite_constant("PRODUCT_CO", "CO")
                )
                order_params: dict[str, Any] = {
                    "variety": order_variety,
                    "exchange": order_exchange,
                    "tradingsymbol": ticker,
                    "transaction_type": self._kite_constant(
                        "TRANSACTION_TYPE_BUY" if direction == "BUY" else "TRANSACTION_TYPE_SELL",
                        direction,
                    ),
                    "quantity": qty,
                    "product": order_product,
                    "order_type": self._kite_constant("ORDER_TYPE_LIMIT", "LIMIT"),
                    "price": entry,
                    "tag": trade_tag,
                    "idempotency_key": self._idempotency_key(trade_tag, "entry"),
                }
                if order_variety == self._kite_constant("VARIETY_CO", "co"):
                    order_params["trigger_price"] = sl

                order_id = self._kite_call(
                    self._kite_method("place_order"),
                    **order_params,
                )
                if not order_id:
                    raise KiteCallError(
                        "place_order",
                        RuntimeError("Kite returned no order id"),
                        ambiguous=True,
                    )
                with get_db_connection(MASTER_DB) as conn:
                    conn.execute(
                        "UPDATE live_trades SET order_id=? WHERE trade_tag=? "
                        "AND status='PENDING_CONFIRMATION'",
                        (str(order_id), trade_tag),
                    )
                logger.info("CO entry dispatched | tag=%s order_id=%s", trade_tag, order_id)
                return "CONFIRMED"
            except KiteCallError as error:
                if error.ambiguous:
                    logger.error("Ambiguous CO entry | tag=%s error=%s", trade_tag, error)
                    try:
                        self.reconcile_state()
                    except Exception as reconcile_error:
                        logger.error("Entry reconciliation failed | tag=%s error=%s", trade_tag, reconcile_error)
                    return "AMBIGUOUS"

                # Reconcile while the intent is still live.  A nominally
                # non-retryable response must not hide an order that the venue
                # accepted just before returning the error.
                self._abort_co_fallback(trade_tag, str(error))
                with get_db_connection(MASTER_DB) as conn:
                    conn.execute(
                        "UPDATE live_trades SET status='REJECTED' "
                        "WHERE trade_tag=? AND status='PENDING_CONFIRMATION'",
                        (trade_tag,),
                    )
                logger.error("CO entry rejected | tag=%s error=%s", trade_tag, error)
                return "REJECTED"
            except Exception as error:
                # Any unexpected adapter/serialization failure occurs after
                # the durable intent exists. Keep it unresolved until venue
                # reconciliation; never leave a stale intent that looks like
                # a new actionable position to the next process.
                logger.error("Entry outcome unresolved | tag=%s error=%s", trade_tag, error)
                try:
                    self.reconcile_state()
                except Exception as reconcile_error:
                    logger.error("Entry reconciliation failed | tag=%s error=%s", trade_tag, reconcile_error)
                return "AMBIGUOUS"

    # ------------------------------------------------------------------
    # Protective stop, cancellation, and reads
    # ------------------------------------------------------------------
    def modify_sl(self, trade_tag: str, new_sl: float, old_sl: float = 0.0) -> str:
        """Modify only the existing CO child; never rotate into a naked MIS stop."""
        with self._trade_lock(trade_tag):
            with get_db_connection(MASTER_DB) as conn:
                row = conn.execute(
                    "SELECT sl_order_id, modify_count, status, stop_loss "
                    "FROM live_trades WHERE trade_tag=?",
                    (trade_tag,),
                ).fetchone()
                if not row or not row[0] or row[2] != "OPEN":
                    logger.warning("Cannot modify stop without an OPEN CO leg | tag=%s", trade_tag)
                    return "REJECTED"
                sl_order_id, modify_count, status, current_sl = row
                if int(modify_count or 0) >= 24:
                    logger.error(
                        "CO modification cap reached for %s; preserving existing protective stop",
                        trade_tag,
                    )
                    return "REJECTED"
                if old_sl and current_sl is not None and float(current_sl) != float(old_sl):
                    logger.warning("Stop update race detected before Kite call | tag=%s", trade_tag)
                    return "REJECTED"

            action_key = self._idempotency_key(
                trade_tag,
                f"protective_stop:{float(new_sl):.8f}",
            )
            try:
                self._kite_call(
                    self._kite_method("modify_order"),
                    variety=self._kite_constant("VARIETY_CO", "co"),
                    order_id=sl_order_id,
                    trigger_price=new_sl,
                    idempotency_key=action_key,
                )
            except KiteCallError as error:
                logger.error("CO stop modification failed | tag=%s error=%s", trade_tag, error)
                if error.ambiguous:
                    try:
                        self.reconcile_state()
                    except Exception as reconcile_error:
                        logger.error("Stop reconciliation failed | tag=%s error=%s", trade_tag, reconcile_error)
                    return "AMBIGUOUS"
                return "REJECTED"

            with get_db_connection(MASTER_DB) as conn:
                updated = conn.execute(
                    "UPDATE live_trades SET stop_loss=?, modify_count=modify_count+1 "
                    "WHERE trade_tag=? AND status='OPEN' AND sl_order_id=?",
                    (new_sl, trade_tag, sl_order_id),
                ).rowcount
            if updated != 1:
                logger.error("Stop ledger race after successful Kite call | tag=%s", trade_tag)
                return "AMBIGUOUS"
            logger.info("Modified CO stop | tag=%s sl=%s", trade_tag, new_sl)
            return "CONFIRMED"

    def place_catastrophe_sl(
        self,
        ticker: str,
        direction: str,
        qty: int,
        trigger_price: float,
        trade_id: str,
    ) -> str:
        """Place a resting SL-M (Stop-Loss Market) order as catastrophe safety net.

        For options (MIS), places a regular SL-M trigger order on NFO.
        Returns the Kite order_id string, or 'REJECTED' on failure.
        """
        exit_direction = "SELL" if direction.upper() == "BUY" else "BUY"
        is_bfo = ticker.upper().startswith("SENSEX")
        # SEBI & NSE discontinued SL-M orders for options in Sep 2021 (NSE circular 49742).
        # Options catastrophe stops must be placed as SL-L (Stop-Loss Limit) with execution buffer.
        tick_sz = 0.05
        if exit_direction == "SELL":
            limit_price = max(tick_sz, round(math.floor((trigger_price * 0.90) / tick_sz) * tick_sz, 2))
        else:
            limit_price = round(math.ceil((trigger_price * 1.10) / tick_sz) * tick_sz, 2)
        try:
            order_id = self._kite_call(
                self._kite_method("place_order"),
                variety=self._kite_constant("VARIETY_REGULAR", "regular"),
                exchange=self._kite_constant("EXCHANGE_BFO", "BFO") if is_bfo
                    else self._kite_constant("EXCHANGE_NFO", "NFO"),
                tradingsymbol=ticker,
                transaction_type=self._kite_constant(
                    "TRANSACTION_TYPE_BUY" if exit_direction == "BUY" else "TRANSACTION_TYPE_SELL",
                    exit_direction,
                ),
                quantity=qty,
                product=self._kite_constant("PRODUCT_MIS", "MIS"),
                order_type=self._kite_constant("ORDER_TYPE_SL", "SL"),
                price=limit_price,
                trigger_price=trigger_price,
                idempotency_key=self._idempotency_key(trade_id, f"cat_sl:{trigger_price:.2f}"),
            )
            logger.info(
                "Catastrophe SL-L placed | tag=%s trigger=%.2f limit=%.2f order=%s",
                trade_id, trigger_price, limit_price, order_id,
            )
            return str(order_id) if order_id else "REJECTED"
        except KiteCallError as error:
            logger.error("Catastrophe SL-L failed | tag=%s error=%s", trade_id, error)
            return "REJECTED"

    def modify_catastrophe_sl(self, catastrophe_id: str, new_trigger_price: float) -> bool:
        """Modify the trigger price and limit price of a resting catastrophe SL order."""
        if not catastrophe_id or catastrophe_id in ("CAT_STUB", "REJECTED"):
            return False
        tick_sz = 0.05
        new_limit_price = max(tick_sz, round(math.floor((new_trigger_price * 0.90) / tick_sz) * tick_sz, 2))
        try:
            self._kite_call(
                self._kite_method("modify_order"),
                variety=self._kite_constant("VARIETY_REGULAR", "regular"),
                order_id=catastrophe_id,
                trigger_price=new_trigger_price,
                price=new_limit_price,
            )
            logger.info("Catastrophe SL modified | order=%s trigger=%.2f limit=%.2f", catastrophe_id, new_trigger_price, new_limit_price)
            return True
        except KiteCallError as error:
            logger.error("Catastrophe SL modify failed | order=%s error=%s", catastrophe_id, error)
            return False

    def cancel_order(self, trade_tag: str) -> bool:
        with self._trade_lock(trade_tag):
            with get_db_connection(MASTER_DB) as conn:
                row = conn.execute(
                    "SELECT order_id, product_type FROM live_trades WHERE trade_tag=?",
                    (trade_tag,),
                ).fetchone()
            if not row or not row[0]:
                return False

            order_id, product_type = row
            variety = (
                self._kite_constant("VARIETY_CO", "co")
                if product_type == "CO"
                else self._kite_constant("VARIETY_REGULAR", "regular")
            )
            try:
                self._kite_call(
                    self._kite_method("cancel_order"),
                    variety=variety,
                    order_id=order_id,
                    idempotency_key=self._idempotency_key(trade_tag, f"cancel:{order_id}"),
                )
                logger.info("Cancelled order | tag=%s order_id=%s", trade_tag, order_id)
                return True
            except KiteCallError as error:
                logger.error("Cancel failed | tag=%s error=%s", trade_tag, error)
                if error.ambiguous:
                    try:
                        self.reconcile_state()
                    except Exception as reconcile_error:
                        logger.error("Cancel reconciliation failed | tag=%s error=%s", trade_tag, reconcile_error)
                return False

    def get_ltp(self, ticker: str) -> float:
        with get_ltp_db_connection() as conn:
            row = conn.execute(
                "SELECT last_price FROM ltp_cache WHERE symbol=?",
                (ticker,),
            ).fetchone()
        return float(row[0]) if row else 0.0

    def get_daily_pnl(self) -> float:
        from src.core.clock import ist_trading_date
        trading_day = ist_trading_date().isoformat()
        with get_db_connection(MASTER_DB) as conn:
            row = conn.execute(
                "SELECT SUM(pnl_rupees) FROM live_trades "
                "WHERE status != 'OPEN' AND trading_date = ?",
                (trading_day,),
            ).fetchone()
        return float(row[0]) if row and row[0] is not None else 0.0

    def get_open_positions(self) -> list[dict[str, Any]]:
        with get_db_connection(MASTER_DB) as conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(live_trades)")}
            has_hold = "max_hold_seconds" in cols and "expiry_regime" in cols
            requested_col = "requested_qty" if "requested_qty" in cols else "quantity"
            t1_col = "t1_exit_qty" if "t1_exit_qty" in cols else "0"
            has_tranche = "requested_qty" in cols or "t1_exit_qty" in cols
            select_cols = (
                "trade_tag, ticker, direction, entry_price, stop_loss, target, quantity, "
                f"entry_timestamp, atr, risk_amount, status, {requested_col}, {t1_col}, "
                + ("max_hold_seconds, expiry_regime" if has_hold else "NULL, NULL")
            )
            rows = conn.execute(
                f"SELECT {select_cols} FROM live_trades "
                "WHERE status IN ('OPEN', 'NEW', 'PENDING_CONFIRMATION', 'EXIT_PENDING')"
            ).fetchall()
        positions = []
        for row in rows:
            pos = {
                "trade_id": row[0],
                "symbol": row[1],
                "direction": row[2],
                "entry_price": row[3],
                "sl": row[4],
                "target": row[5],
                "quantity": row[6],
                "entry_timestamp": row[7],
                "atr": row[8],
                "risk_amount": row[9],
                "status": row[10],
            }
            if has_tranche:
                pos["requested_qty"] = row[11]
                pos["t1_exit_qty"] = row[12] or 0
            if has_hold:
                pos["max_hold_seconds"] = row[13]
                pos["expiry_regime"] = row[14]
            positions.append(pos)
        return positions

    # ------------------------------------------------------------------
    # Exit state machine
    # ------------------------------------------------------------------
    @staticmethod
    def _co_exit_error(error: Exception) -> bool:
        text = str(error).lower()
        return any(marker in text for marker in ("not a co order", "invalid variety", "not found", "co order"))

    def close_position(
        self,
        trade_tag: str,
        *,
        quantity: int | None = None,
        exit_reason: str | None = None,
    ) -> int:
        """Move ``OPEN -> EXIT_PENDING`` once and close only on confirmed fill.

        Supports two exit paths:
        - CO: exits via child stop-order modification (legacy cash equity).
        - MIS: places an opposing regular MARKET order on Kite (options).
        """
        with self._trade_lock(trade_tag):
            with get_db_connection(MASTER_DB) as conn:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(live_trades)")}
                has_cat = "catastrophe_id" in cols
                has_partial = "pending_exit_qty" in cols and "t1_exit_qty" in cols
                partial_cols = "pending_exit_qty, t1_exit_qty" if has_partial else "NULL, NULL"
                cat_col = "catastrophe_id" if has_cat else "NULL"
                select_sql = (
                    "SELECT order_id, sl_order_id, quantity, status, product_type, ticker, direction, "
                    f"{cat_col}, {partial_cols} FROM live_trades WHERE trade_tag=?"
                )
                row = conn.execute(select_sql, (trade_tag,)).fetchone()
                if not row:
                    fallback_sql = (
                        "SELECT order_id, sl_order_id, quantity, status, product_type, ticker, direction, "
                        f"{cat_col}, {partial_cols}, trade_tag FROM live_trades WHERE ticker=? AND status='OPEN' ORDER BY rowid DESC LIMIT 1"
                    )
                    fb_row = conn.execute(fallback_sql, (trade_tag,)).fetchone()
                    if fb_row:
                        trade_tag = fb_row[-1]
                        row = fb_row[:-1]
                    else:
                        logger.error("close_position failed: tag or ticker %s not found", trade_tag)
                        return 1
                entry_order_id, sl_order_id, raw_quantity, status, product_type, ticker, direction, catastrophe_id, raw_pending_exit_qty, raw_t1_exit_qty = row
                if status == "CLOSED":
                    return 0
                known_quantity = self._integral_quantity(raw_quantity, positive=True)
                open_quantity = known_quantity or 1
                if known_quantity is None:
                    logger.critical(
                        "durable quantity unconfirmed | tag=%s reconciliation_state=%s quantity=%r",
                        trade_tag,
                        status,
                        raw_quantity,
                    )
                pending_quantity = self._integral_quantity(raw_pending_exit_qty, positive=True)
                if status == "EXIT_PENDING":
                    requested_exit_quantity = pending_quantity or open_quantity
                elif quantity is None:
                    requested_exit_quantity = open_quantity
                else:
                    requested_exit_quantity = self._integral_quantity(quantity, positive=True)
                    if requested_exit_quantity is None or requested_exit_quantity > open_quantity:
                        logger.error(
                            "Refusing invalid partial exit | tag=%s requested=%r open=%r",
                            trade_tag, quantity, open_quantity,
                        )
                        return open_quantity
                    if requested_exit_quantity < open_quantity and str(product_type or "").upper() != "MIS":
                        # Partial MIS exits require a tranche-aware venue
                        # state machine (disjoint protective legs plus fill
                        # reconciliation). Do not send an unprotected live
                        # order from the generic full-close path.
                        logger.error(
                            "Live partial exit is fail-closed until tranche legs are venue-confirmed | tag=%s qty=%s open=%s",
                            trade_tag,
                            requested_exit_quantity,
                            open_quantity,
                        )
                        return open_quantity
                changed = 0
                if known_quantity is not None and status == "OPEN":
                    if has_partial:
                        changed = conn.execute(
                            "UPDATE live_trades SET status='EXIT_PENDING', pending_exit_qty=?, exit_reason=COALESCE(?, exit_reason) "
                            "WHERE trade_tag=? AND status='OPEN'",
                            (requested_exit_quantity, exit_reason, trade_tag),
                        ).rowcount
                    else:
                        # Older isolated ledgers predate tranche metadata. Keep
                        # their full-close behavior operational; production
                        # schema setup always supplies the durable columns.
                        changed = conn.execute(
                            "UPDATE live_trades SET status='EXIT_PENDING' WHERE trade_tag=? AND status='OPEN'",
                            (trade_tag,),
                        ).rowcount

            # ---- MIS EXIT PATH (options) ----
            is_mis = str(product_type or "").upper() == "MIS"
            if is_mis:
                if changed != 1:
                    try:
                        self.reconcile_state()
                    except Exception as error:
                        logger.error("MIS exit reconciliation failed | tag=%s error=%s", trade_tag, error)
                    return self._remaining_quantity(trade_tag, open_quantity)

                # Place opposing market order to square off the MIS position
                exit_direction = "SELL" if str(direction).upper() == "BUY" else "BUY"
                is_bfo = str(ticker).upper().startswith("SENSEX")
                try:
                    exit_order_id = self._kite_call(
                        self._kite_method("place_order"),
                        variety=self._kite_constant("VARIETY_REGULAR", "regular"),
                        exchange=self._kite_constant("EXCHANGE_BFO", "BFO") if is_bfo
                            else self._kite_constant("EXCHANGE_NFO", "NFO"),
                        tradingsymbol=ticker,
                        transaction_type=self._kite_constant(
                            "TRANSACTION_TYPE_BUY" if exit_direction == "BUY" else "TRANSACTION_TYPE_SELL",
                            exit_direction,
                        ),
                        quantity=requested_exit_quantity,
                        product=self._kite_constant("PRODUCT_MIS", "MIS"),
                        order_type=self._kite_constant("ORDER_TYPE_MARKET", "MARKET"),
                        # Kite Connect regulatory rule: MARKET orders via API require market_protection
                        # (-1 enables automatic exchange-defined protection bands, preventing OMS rejection).
                        market_protection=-1,
                        idempotency_key=self._idempotency_key(trade_tag, f"mis_exit:{entry_order_id}"),
                    )
                    if exit_order_id:
                        self._exit_order_ids[trade_tag] = str(exit_order_id)
                        logger.info("MIS exit order placed | tag=%s exit_order=%s", trade_tag, exit_order_id)
                    if catastrophe_id and str(catastrophe_id).strip() not in ("", "None", "CAT_STUB", "REJECTED"):
                        try:
                            self._kite_call(
                                self._kite_method("cancel_order"),
                                variety=self._kite_constant("VARIETY_REGULAR", "regular"),
                                order_id=str(catastrophe_id).strip(),
                            )
                            logger.info("Cancelled resting catastrophe SL %s on MIS exit | tag=%s", catastrophe_id, trade_tag)
                        except (KiteCallError, OSError, ValueError) as cancel_err:
                            logger.debug("Suppressed error cancelling catastrophe SL %s: %s", catastrophe_id, cancel_err)
                except KiteCallError as error:
                    logger.error("MIS exit order failed | tag=%s error=%s", trade_tag, error)
                    try:
                        self.reconcile_state()
                    except Exception as reconcile_error:
                        logger.error("MIS exit reconciliation failed | tag=%s error=%s", trade_tag, reconcile_error)
                    return self._remaining_quantity(trade_tag, open_quantity)

                try:
                    self.reconcile_state()
                except Exception as error:
                    logger.error("MIS exit accepted but reconciliation failed | tag=%s error=%s", trade_tag, error)
                return self._remaining_quantity(trade_tag, open_quantity)

            # ---- CO EXIT PATH (legacy cash equity) ----
            if changed == 1 and not sl_order_id:
                logger.critical(
                    "protection unconfirmed | tag=%s reconciliation_state=EXIT_PENDING "
                    "stored_entry_order_id=%s stored_child_order_id=%s",
                    trade_tag,
                    entry_order_id,
                    sl_order_id,
                )

            if changed != 1 or not sl_order_id:
                # Commit any claimed exit intent before reconciliation.  A
                # restart/repeated caller reconciles once and never resubmits.
                try:
                    self.reconcile_state()
                except Exception as error:
                    logger.error("Pending-exit reconciliation failed | tag=%s error=%s", trade_tag, error)
                return self._remaining_quantity(trade_tag, open_quantity)

            try:
                # Real Kite clients expose modify_order for CO child exits;
                # test doubles and older adapters may expose exit_order.
                exit_method_name = "exit_order"
                try:
                    exit_method = self._kite_method(exit_method_name)
                    exit_kwargs = {
                        "variety": self._kite_constant("VARIETY_CO", "co"),
                        "order_id": sl_order_id,
                    }
                except KiteCallError:
                    exit_method_name = "modify_order"
                    exit_method = self._kite_method(exit_method_name)
                    exit_kwargs = {
                        "variety": self._kite_constant("VARIETY_CO", "co"),
                        "order_id": sl_order_id,
                        "order_type": self._kite_constant("ORDER_TYPE_MARKET", "MARKET"),
                    }
                exit_order_id = self._kite_call(
                    exit_method,
                    **exit_kwargs,
                    idempotency_key=self._idempotency_key(trade_tag, f"exit:{sl_order_id}"),
                )
                if exit_order_id:
                    self._exit_order_ids[trade_tag] = str(exit_order_id)
            except KiteCallError as error:
                logger.error("CO exit failed; reconciling without resubmission | tag=%s error=%s", trade_tag, error)
                if self._co_exit_error(error.error) or error.ambiguous:
                    # The old implementation cancelled the child and placed a
                    # regular MIS order here.  That sequence is not atomic and
                    # can create naked exposure, so it is deliberately aborted.
                    self._abort_co_fallback(trade_tag, str(error))
                else:
                    try:
                        self.reconcile_state()
                    except Exception as reconcile_error:
                        logger.error("Exit reconciliation failed | tag=%s error=%s", trade_tag, reconcile_error)
                return self._remaining_quantity(trade_tag, open_quantity)

            try:
                self.reconcile_state()
            except Exception as error:
                logger.error("Exit order accepted but reconciliation failed | tag=%s error=%s", trade_tag, error)
            return self._remaining_quantity(trade_tag, open_quantity)

    def _remaining_quantity(self, trade_tag: str, default: int) -> int:
        with get_db_connection(MASTER_DB) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(live_trades)")}
            pending_col = "pending_exit_qty" if "pending_exit_qty" in columns else "NULL"
            row = conn.execute(
                f"SELECT status, quantity, order_id, sl_order_id, {pending_col} FROM live_trades WHERE trade_tag=?",
                (trade_tag,),
            ).fetchone()
        if not row:
            return default
        status, raw_quantity, entry_order_id, sl_order_id, raw_pending_exit_qty = row
        if status == "CLOSED":
            return 0

        quantity = self._integral_quantity(raw_quantity, positive=True)
        if quantity is None:
            fallback = self._integral_quantity(default, positive=True)
            logger.critical(
                "remaining quantity unconfirmed | tag=%s status=%s quantity=%r",
                trade_tag,
                status,
                raw_quantity,
            )
            return fallback or 1

        if status == "OPEN" and self._integral_quantity(raw_pending_exit_qty, positive=True) is None:
            return quantity

        try:
            orders = self._orders_snapshot()
        except Exception as error:
            logger.error("Remaining-quantity reconciliation failed | tag=%s error=%s", trade_tag, error)
            return quantity

        entry_order = self._entry_order_for_trade(trade_tag, entry_order_id, orders)
        if entry_order is None or self._entry_fill(entry_order, quantity) is None:
            return quantity

        exit_order = self._child_order(
            entry_order,
            orders,
            getattr(self, "_exit_order_ids", {}).get(trade_tag) or sl_order_id,
        )
        if exit_order is None:
            return quantity

        filled_quantity = self._fill_quantity(exit_order, complete=False)
        if filled_quantity is None or filled_quantity > quantity:
            return quantity

        has_total, total = self._quantity_field(
            exit_order,
            ("quantity", "total_quantity", "requested_quantity", "order_quantity"),
        )
        if has_total and (total is None or total != quantity):
            return quantity
        has_pending, pending = self._quantity_field(
            exit_order,
            ("pending_quantity", "pending_qty", "unfilled_quantity"),
        )
        has_cancelled, cancelled = self._quantity_field(
            exit_order,
            ("cancelled_quantity", "cancelled_qty"),
        )
        if has_pending and (pending is None or pending != quantity - filled_quantity):
            return quantity
        if has_cancelled and cancelled is None:
            return quantity
        if has_cancelled and filled_quantity + cancelled > quantity:
            return quantity
        if has_cancelled and has_pending and filled_quantity + pending + cancelled != quantity:
            return quantity
        return quantity - filled_quantity

    def mark_stranded_eod(self, trade_tag: str, ltp: float) -> bool:
        """Record an MTM stranded state without claiming a confirmed close."""
        with get_db_connection(MASTER_DB) as conn:
            row = conn.execute(
                "SELECT direction, entry_price, quantity FROM live_trades WHERE trade_tag=?",
                (trade_tag,),
            ).fetchone()
            if not row:
                logger.error("mark_stranded_eod failed: tag %s not found", trade_tag)
                return False
            direction, entry_price, quantity = row
            gross = (
                (ltp - entry_price) * quantity
                if direction == "BUY"
                else (entry_price - ltp) * quantity
            )
            updated = conn.execute(
                "UPDATE live_trades SET status='STRANDED_EOD', exit_price=?, pnl_rupees=? "
                "WHERE trade_tag=? AND status='OPEN'",
                (ltp, gross, trade_tag),
            ).rowcount
            if updated != 1:
                logger.warning("Did not mark stranded EOD; trade changed concurrently | tag=%s", trade_tag)
                return False
        logger.warning("Marked stranded EOD | tag=%s ltp=%.4f", trade_tag, ltp)
        return True

    def exit_via_catastrophe_sl(self, trade_tag: str, catastrophe_id: str) -> bool:
        return self.close_position(trade_tag) == 0
