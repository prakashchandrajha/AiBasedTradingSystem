"""Small explicit IST trading-calendar policy.

The repository does not contain an authoritative exchange holiday feed.  This
module therefore makes the policy explicit instead of pretending every weekday
is tradable: weekends are closed and additional holidays must be supplied via
``SMART_TRADING_HOLIDAYS`` as comma-separated ISO dates or a newline-delimited
``contract/trading_holidays.txt`` file.
"""
from __future__ import annotations

import os
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


class CalendarConfigError(ValueError):
    """Raised when the explicit holiday configuration is malformed."""


def _parse_dates(values: str) -> frozenset[date]:
    parsed: set[date] = set()
    for raw in values.replace(",", "\n").splitlines():
        value = raw.split("#", 1)[0].strip()
        if not value:
            continue
        try:
            parsed.add(date.fromisoformat(value))
        except ValueError as exc:
            raise CalendarConfigError(f"invalid holiday date: {value!r}") from exc
    return frozenset(parsed)


def configured_holidays(base_dir: str | Path | None = None) -> frozenset[date]:
    values = os.environ.get("SMART_TRADING_HOLIDAYS", "")
    holidays = set(_parse_dates(values))
    root = Path(base_dir).resolve() if base_dir is not None else Path.cwd()
    path = root / "contract" / "trading_holidays.txt"
    try:
        if path.is_file():
            holidays.update(_parse_dates(path.read_text(encoding="utf-8")))
    except OSError as exc:
        raise CalendarConfigError(f"cannot read holiday file {path}") from exc
    return frozenset(holidays)


def trading_date(value: datetime | date | None = None) -> date:
    if value is None:
        return datetime.now(IST).date()
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=IST)
        return value.astimezone(IST).date()
    return value


def is_trading_day(
    value: datetime | date | None = None,
    *,
    base_dir: str | Path | None = None,
) -> bool:
    day = trading_date(value)
    return day.weekday() < 5 and day not in configured_holidays(base_dir)


def explain(
    value: datetime | date | None = None,
    *,
    base_dir: str | Path | None = None,
) -> str | None:
    day = trading_date(value)
    if day.weekday() >= 5:
        return f"{day.isoformat()} is a weekend"
    if day in configured_holidays(base_dir):
        return f"{day.isoformat()} is configured as an exchange holiday"
    return None


__all__ = [
    "CalendarConfigError",
    "IST",
    "configured_holidays",
    "explain",
    "is_trading_day",
    "trading_date",
]
