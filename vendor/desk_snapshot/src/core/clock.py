"""Single time authority for the SCALPING engine.

HARD RULE (enforced across the SQLite WAL border):
    SQLite stores **UTC**. Nothing else. IST exists only at the display edge.

Why this module exists
----------------------
The ledger previously carried three timestamp dialects in one table:

    '2026-09-26T17:21:43.788820'   naive, IST-local   (legacy test / manual insert)
    '2026-09-26 17:21:43'          bare,    IST       (mark_stranded_eod)
    '2026-09-26T20:56:00.123+05:30' aware,  IST       (record_paper_trade)
    '2026-09-26 11:51:43'          bare,    UTC       (ticker_daemon -> ltp_cache)

while ``ltp_cache`` age was measured against SQLite's ``julianday('now')`` (UTC).
Localising a UTC-stored string as IST fabricates +5h30m of age, which tripped the
"NAKED POSITION" alarm and force-liquidated healthy positions.

Contract
--------
* Writers call :func:`utc_now_iso` -- never ``datetime.now()``, never ``CURRENT_TIMESTAMP``
  for ledger rows.
* Readers call :func:`parse_db_timestamp` / :func:`age_seconds` -- never
  ``datetime.fromisoformat`` followed by an ad-hoc ``tzinfo`` fixup.
* ``ltp_cache.last_update`` is the one exception: the tick hot-path uses SQL
  ``CURRENT_TIMESTAMP`` (already UTC, zero Python overhead) and SQLite's own
  ``julianday()`` reads it back. A bare timestamp is UTC *by SQLite contract*,
  so that pair is already correct and is deliberately left alone.

The on-disk format is fixed-width, so lexicographic string order equals
chronological order -- which is what lets SQLite range-scan a trading day
without parsing a single timestamp.
"""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone
from typing import Final, Optional

#: NSE never observes DST, so a fixed offset is exact and far cheaper than pytz.
IST: Final[timezone] = timezone(timedelta(hours=5, minutes=30))
UTC: Final[timezone] = timezone.utc

#: Canonical on-disk representation. ``%f`` is microseconds, ``Z`` is a literal that both
#: SQLite >= 3.38 and ``datetime.fromisoformat`` (Py >= 3.11) parse as UTC.
DB_TS_FORMAT: Final[str] = "%Y-%m-%dT%H:%M:%S.%fZ"

#: Legacy ledger rows were written from a naive IST clock. This is applied **only** when a
#: stored ``paper_trades`` value carries no offset. It is never applied to ``ltp_cache``,
#: whose bare timestamps are UTC by SQLite contract -- guessing there would re-create the
#: very bug this module exists to kill.
LEGACY_NAIVE_ZONE: Final[timezone] = IST


class _LiveClock:
    """Wall-clock authority backed by the operating system."""

    def time_ms(self) -> int:
        return int(time.time() * 1000)

    def utc_now(self) -> datetime:
        return datetime.now(tz=UTC)

    def ist_now(self) -> datetime:
        return datetime.now(tz=IST)


class _FrozenClock:
    """Deterministic clock used by tests and simulators."""

    def __init__(self, at_ms: int):
        self._at_ms = int(at_ms)

    def time_ms(self) -> int:
        return self._at_ms

    def utc_now(self) -> datetime:
        return datetime.fromtimestamp(self._at_ms / 1000.0, tz=UTC)

    def ist_now(self) -> datetime:
        return datetime.fromtimestamp(self._at_ms / 1000.0, tz=IST)


clock: _LiveClock | _FrozenClock = _LiveClock()


def freeze(at_ms: int) -> None:
    """Pin the engine clock to an epoch-millisecond instant."""
    global clock
    clock = _FrozenClock(at_ms)


def unfreeze() -> None:
    """Restore the live wall clock."""
    global clock
    clock = _LiveClock()


def time_ms() -> int:
    return clock.time_ms()


def utc_now() -> datetime:
    """Current instant, aware, UTC."""
    return clock.utc_now()


def ist_now() -> datetime:
    """Current instant, aware, IST. For display and session scheduling only."""
    return clock.ist_now()


def utc_now_iso() -> str:
    """Canonical timestamp for every ledger write."""
    return clock.utc_now().strftime(DB_TS_FORMAT)


def to_ist(moment: datetime) -> datetime:
    """Convert any instant to IST for human consumption."""
    return moment.astimezone(IST)


def ist_str(moment: Optional[datetime] = None, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    """Format an instant (default: now) as IST text, for logs and reports only."""
    return to_ist(moment or clock.utc_now()).strftime(fmt)


def ist_time_hhmm(moment: Optional[datetime] = None) -> str:
    """Current IST ``HH:MM``. Used by the wicket-keeper's force-exit deadline check."""
    return to_ist(moment or clock.utc_now()).strftime("%H:%M")


def parse_db_timestamp(value: object) -> datetime:
    """Parse *any* timestamp dialect ever written to the ledger into aware UTC.

    Accepts an aware ``datetime``, a naive ``datetime``, an epoch second/ms number, or a
    string in any of the historical formats. Naive input is interpreted in
    :data:`LEGACY_NAIVE_ZONE` because the pre-fix ledger writers used a naive IST clock.

    Raises:
        ValueError: if the value is empty or is not a recognisable timestamp.
    """
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, (int, float)):
        moment = datetime.fromtimestamp(float(value), tz=UTC)
    else:
        text = str(value).strip()
        if not text:
            raise ValueError("empty timestamp")
        # Python 3.12's fromisoformat already understands 'Z', but normalising keeps this
        # correct on 3.11-era interpreters too.
        if text[-1] in ("Z", "z"):
            text = f"{text[:-1]}+00:00"
        moment = datetime.fromisoformat(text)

    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=LEGACY_NAIVE_ZONE)
    return moment.astimezone(UTC)


def age_seconds(value: object, reference: Optional[datetime] = None) -> float:
    """Age of a stored timestamp, in seconds, measured entirely in UTC.

    A negative result means the stored instant is in the future (clock drift or a
    counterfeit tick); callers that guard on staleness must treat that as suspect.
    """
    basis = reference or clock.utc_now()
    if basis.tzinfo is None:
        basis = basis.replace(tzinfo=UTC)
    return (basis.astimezone(UTC) - parse_db_timestamp(value)).total_seconds()


def trading_day_utc_bounds(moment: Optional[datetime] = None) -> tuple[str, str]:
    """Half-open ``[start, end)`` UTC bounds of the IST calendar day containing *moment*.

    The NSE trading day is defined in IST. Filtering a UTC-stored column with an IST
    ``LIKE 'YYYY-MM-DD%'`` prefix silently drops every row written after 18:30 IST, which
    previously orphaned open positions so they were never trailed and never exited.
    Returning UTC bounds instead makes the range scan both correct and index-friendly.
    """
    ist_moment = to_ist(moment or clock.utc_now())
    # NOTE: the module-level ``time`` is the stdlib clock used by ``_LiveClock``; the
    # midnight boundary comes from ``datetime``. Do not conflate the two.
    midnight = datetime.min.time()
    start_ist = datetime.combine(ist_moment.date(), midnight, tzinfo=IST)
    end_ist = start_ist + timedelta(days=1)
    return (
        start_ist.astimezone(UTC).strftime(DB_TS_FORMAT),
        end_ist.astimezone(UTC).strftime(DB_TS_FORMAT),
    )


def ist_trading_date(moment: Optional[datetime] = None) -> date:
    """The IST calendar date used to bucket trades into a trading day."""
    return to_ist(moment or clock.utc_now()).date()
