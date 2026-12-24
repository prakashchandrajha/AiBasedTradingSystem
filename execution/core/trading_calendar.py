#!/usr/bin/env python3
"""NSE holiday and weekly-expiry calendar, loaded from a dated file.

`execution/strategy.yaml` used to carry `next_live_session` and a hand-written
`market_calendar` that nothing validated, so the dates aged silently. A calendar a few days
stale eventually flags the wrong expiry day: one normal Tuesday becomes a 0-DTE day (needless
14:55 flat and tighter risk) or a real expiry is missed.

The facts now live in `execution/market_calendar.yaml` with an `as_of` date, and `preflight`
reports a stale calendar. An unreadable calendar is treated as an expiry day (the stricter
side) instead of quietly answering "not an expiry".
"""
from __future__ import annotations

import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Union

try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:  # pragma: no cover
    IST = datetime.timezone.utc

import yaml

CALENDAR_PATH = Path(__file__).resolve().parent.parent / "market_calendar.yaml"
DEFAULT_MAX_AGE_DAYS = 30

_WEEKDAYS = {
    name: index
    for index, name in enumerate(
        ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
    )
}


class CalendarError(Exception):
    """The calendar file is missing, unreadable or invalid: it must be fixed, not guessed."""


def load(path: Optional[Path] = None) -> Dict[str, Any]:
    p = Path(path or CALENDAR_PATH)
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except OSError as exc:
        raise CalendarError(f"Cannot read market calendar: {p}") from exc
    except yaml.YAMLError as exc:
        raise CalendarError(f"Invalid YAML in market calendar: {exc}") from exc
    if not isinstance(raw, dict):
        raise CalendarError("Market calendar must be a mapping")
    for key in ("as_of", "weekly_expiry_weekday", "holidays"):
        if key not in raw:
            raise CalendarError(f"Market calendar is missing {key!r}")
    return raw


def _as_date(value: Any) -> datetime.date:
    if value is None:
        return datetime.datetime.now(IST).date()
    if isinstance(value, datetime.datetime):
        return value.astimezone(IST).date() if value.tzinfo else value.date()
    return value


def holidays(calendar: Optional[Dict[str, Any]] = None) -> frozenset:
    raw = calendar or load()
    days = set()
    for item in raw.get("holidays") or []:
        try:
            days.add(datetime.date.fromisoformat(str(item)))
        except ValueError as exc:
            raise CalendarError(f"Holiday {item!r} is not YYYY-MM-DD") from exc
    return frozenset(days)


def weekly_expiry_weekday(calendar: Optional[Dict[str, Any]] = None) -> int:
    raw = calendar or load()
    block = raw.get("weekly_expiry_weekday") or {}
    name = str((block if isinstance(block, dict) else {}).get("nifty_nse") or "").strip().lower()
    if name not in _WEEKDAYS:
        raise CalendarError(f"weekly_expiry_weekday.nifty_nse is not a weekday: {name!r}")
    return _WEEKDAYS[name]


def is_trading_day(
    target_date: Any = None, calendar: Optional[Dict[str, Any]] = None
) -> bool:
    raw = calendar or load()
    day = _as_date(target_date)
    return day.weekday() < 5 and day not in holidays(raw)


def is_expiry_day(
    target_date: Any = None, calendar: Optional[Dict[str, Any]] = None
) -> bool:
    """The weekly expiry day, or the last trading day before it when that day is a holiday."""
    raw = calendar or load()
    day = _as_date(target_date)
    # Find the expiry weekday of THIS week (forward, so Monday before an expiry is in the
    # same week), then walk back over holidays to the last trading day before it.
    candidate = day
    while candidate.weekday() != weekly_expiry_weekday(raw):
        candidate += datetime.timedelta(days=1)
    while not is_trading_day(candidate, raw):
        candidate -= datetime.timedelta(days=1)
    return day == candidate


def freshness(
    path: Optional[Union[Path, str]] = None,
    today: Any = None,
    max_age_days: Optional[int] = None,
) -> Dict[str, Any]:
    """Reports whether the dated calendar is still trustworthy. `preflight` uses this."""
    p = Path(path or CALENDAR_PATH)
    try:
        raw = load(p)
        as_of = datetime.date.fromisoformat(str(raw["as_of"]))
    except (CalendarError, ValueError) as exc:
        return {
            "path": str(p),
            "readable": False,
            "as_of": None,
            "age_days": None,
            "max_age_days": int(max_age_days or DEFAULT_MAX_AGE_DAYS),
            "stale": True,
            "reason": f"unreadable: {exc}",
        }
    limit = int(max_age_days or raw.get("max_age_days") or DEFAULT_MAX_AGE_DAYS)
    age_days = (_as_date(today) - as_of).days
    return {
        "path": str(p),
        "readable": True,
        "as_of": as_of.isoformat(),
        "age_days": age_days,
        "max_age_days": limit,
        "stale": age_days > limit,
        "reason": (
            f"as_of is {age_days} days old, older than {limit} days"
            if age_days > limit
            else f"as_of is {age_days} days old"
        ),
    }
