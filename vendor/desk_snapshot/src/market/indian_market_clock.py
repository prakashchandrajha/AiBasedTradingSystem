#!/usr/bin/env python3
"""
indian_market_clock.py — Unified Asia/Kolkata Trading Day, Session Window & Expiry Clock.

Controls when the desk can log in, fetch instruments, record data, warm up, emit shadow
signals, enter paper/live trades, trigger WebSocket watchdog checks, force-close intraday
positions, and shut down.

Safety & Integrity Guarantees:
  - Always operates in timezone-aware `Asia/Kolkata` (`ZoneInfo("Asia/Kolkata")`).
  - Never hardcodes weekly expiry weekday; infers nearest NIFTY expiry strictly from
    `instruments.json` via `OptionResolver`.
  - Reads `desk/config/market_calendar.json` (merged with `trading_calendar.configured_holidays`);
    if the calendar file is missing/malformed or the date lies outside the verified calendar
    coverage, fails SAFE (`is_trading_day=False`, `entry_allowed=False`, record-only context).
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import date, datetime, time
from enum import Enum
import json
import os
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from src.core.trading_calendar import configured_holidays
from src.scanner.option_resolver import OptionResolver

IST = ZoneInfo("Asia/Kolkata")
DESK_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CALENDAR_PATH = DESK_ROOT / "config" / "market_calendar.json"
DEFAULT_INSTRUMENTS_PATH = DESK_ROOT / "data" / "instruments.json"


class MarketSessionState(str, Enum):
    PREP_LOGIN = "PREP_LOGIN"
    INSTRUMENT_REFRESH = "INSTRUMENT_REFRESH"
    PRE_MARKET_STARTUP = "PRE_MARKET_STARTUP"
    PREOPEN_RECORD_ONLY = "PREOPEN_RECORD_ONLY"
    OPEN_DISCOVERY = "OPEN_DISCOVERY"
    MORNING_TRADE_WINDOW = "MORNING_TRADE_WINDOW"
    LUNCH_DRIFT = "LUNCH_DRIFT"
    POSITIONING_WINDOW = "POSITIONING_WINDOW"
    MOMENTUM_CLOSE = "MOMENTUM_CLOSE"
    NO_NEW_ENTRY_MANAGE_ONLY = "NO_NEW_ENTRY_MANAGE_ONLY"
    FORCE_FLAT_WINDOW = "FORCE_FLAT_WINDOW"
    BROKER_SQUAREOFF_RISK = "BROKER_SQUAREOFF_RISK"
    MARKET_CLOSED = "MARKET_CLOSED"


@dataclass(frozen=True)
class MarketClockSnapshot:
    """Point-in-time IST session status, permissions, and inferred NIFTY expiry state."""

    trading_date: str
    now_ist: datetime
    now_ist_iso: str
    is_trading_day: bool
    calendar_known: bool
    is_special_session: bool
    session_state: MarketSessionState
    nearest_nifty_expiry: str | None
    dte: int | None
    expiry_day: bool
    can_login: bool
    can_fetch_instruments: bool
    can_record_data: bool
    can_warmup: bool
    can_generate_shadow_signals: bool
    can_generate_entries: bool
    entry_allowed: bool
    must_force_close: bool
    should_stop_desk: bool
    watchdog_active: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["now_ist"] = self.now_ist_iso
        d["session_state"] = self.session_state.value
        return d


def _parse_hhmm(raw: str, default: time) -> time:
    try:
        parts = str(raw).strip().split(":")
        return time(int(parts[0]), int(parts[1]))
    except (ValueError, IndexError, TypeError):
        return default


def to_ist(value: datetime | float | int | None = None) -> datetime:
    """Convert any timestamp/datetime strictly to timezone-aware Asia/Kolkata."""
    if value is None:
        return datetime.now(IST)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=IST)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=IST)
        return value.astimezone(IST)
    raise TypeError(f"Unsupported timestamp type for IST conversion: {type(value)!r}")


class IndianMarketClock:
    """Single source of truth for Indian NSE/Zerodha market phases & fail-safe calendar gating."""

    def __init__(
        self,
        *,
        calendar_path: str | Path | None = None,
        instruments_path: str | Path | None = None,
        base_dir: str | Path | None = None,
        expiry_last_new_entry_hhmm: str | None = None,
    ) -> None:
        self.calendar_path = Path(calendar_path) if calendar_path is not None else DEFAULT_CALENDAR_PATH
        self.instruments_path = Path(instruments_path) if instruments_path is not None else DEFAULT_INSTRUMENTS_PATH
        self.base_dir = Path(base_dir) if base_dir is not None else DESK_ROOT
        self.expiry_last_new_entry_override = (
            expiry_last_new_entry_hhmm
            or os.environ.get("SMART_TRADING_EXPIRY_LAST_NEW_ENTRY_IST", "").strip()
            or None
        )
        self._resolver_cache: tuple[float, OptionResolver] | None = None

    def _load_calendar(self) -> tuple[bool, dict[str, Any], str]:
        if not self.calendar_path.is_file():
            return False, {}, f"MISSING_CALENDAR:{self.calendar_path}"
        try:
            data = json.loads(self.calendar_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return False, {}, f"INVALID_CALENDAR_JSON:{exc}"
        if not isinstance(data, dict) or data.get("schema") != "indian_market_calendar/v1":
            return False, {}, "UNRECOGNIZED_CALENDAR_SCHEMA"
        return True, data, "OK"

    def _get_resolver(self) -> OptionResolver | None:
        if not self.instruments_path.is_file():
            return None
        try:
            mtime = self.instruments_path.stat().st_mtime
        except OSError:
            return None
        if self._resolver_cache is not None and self._resolver_cache[0] == mtime:
            return self._resolver_cache[1]
        resolver = OptionResolver(self.instruments_path)
        self._resolver_cache = (mtime, resolver)
        return resolver

    def infer_nearest_nifty_expiry(self, now_ist: datetime) -> date | None:
        resolver = self._get_resolver()
        if resolver is None:
            return None
        try:
            return resolver.get_nearest_expiry("NIFTY", current_date=now_ist)
        except Exception:
            return None

    def evaluate(
        self,
        at_time: datetime | float | int | None = None,
        *,
        allow_morning_entries: bool = True,
    ) -> MarketClockSnapshot:
        """Compute full IST session state, permissions, watchdog status, and expiry info."""
        now_ist = to_ist(at_time)
        day = now_ist.date()
        day_iso = day.isoformat()
        now_t = now_ist.time()

        cal_ok, cal, cal_err = self._load_calendar()
        timings = cal.get("timings_ist", {}) if isinstance(cal, dict) else {}

        t_prep = _parse_hhmm(timings.get("prep_login", "08:30"), time(8, 30))
        t_inst = _parse_hhmm(timings.get("instrument_refresh", "08:45"), time(8, 45))
        t_startup = _parse_hhmm(timings.get("pre_market_startup", "08:55"), time(8, 55))
        t_preopen = _parse_hhmm(timings.get("preopen_start", "09:00"), time(9, 0))
        t_open = _parse_hhmm(timings.get("market_open", "09:15"), time(9, 15))
        t_disc_end = _parse_hhmm(timings.get("open_discovery_end", "09:30"), time(9, 30))
        t_morn_end = _parse_hhmm(timings.get("morning_end", "11:15"), time(11, 15))
        t_lunch_end = _parse_hhmm(timings.get("lunch_end", "13:45"), time(13, 45))
        t_pos_end = _parse_hhmm(timings.get("positioning_end", "14:30"), time(14, 30))
        t_last_entry_cfg = _parse_hhmm(timings.get("last_new_entry", "15:15"), time(15, 15))
        t_exp_last_entry = _parse_hhmm(
            self.expiry_last_new_entry_override or timings.get("expiry_last_new_entry", "15:15"),
            t_last_entry_cfg,
        )
        t_force_flat = _parse_hhmm(timings.get("force_flat", "15:20"), time(15, 20))
        t_sqoff = _parse_hhmm(timings.get("broker_squareoff_risk", "15:25"), time(15, 25))
        t_close = _parse_hhmm(timings.get("market_close", "15:30"), time(15, 30))

        # Check calendar coverage, holidays, weekends, and special sessions
        calendar_known = False
        is_special = False
        is_trading_day = False
        day_reason = cal_err

        if cal_ok:
            holidays_map = cal.get("holidays", {}) if isinstance(cal.get("holidays"), dict) else {}
            special_map = cal.get("special_sessions", {}) if isinstance(cal.get("special_sessions"), dict) else {}
            extra_holidays = configured_holidays(self.base_dir)

            known_from = cal.get("calendar_known_from")
            known_until = cal.get("calendar_known_until")
            in_range = True
            if known_from:
                in_range = in_range and (day >= date.fromisoformat(str(known_from)))
            if known_until:
                in_range = in_range and (day <= date.fromisoformat(str(known_until)))

            if day_iso in special_map:
                sp_info = special_map[day_iso] if isinstance(special_map[day_iso], dict) else {}
                calendar_known = True
                is_special = True
                is_trading_day = True
                t_open = _parse_hhmm(sp_info.get("market_open", "09:15"), t_open)
                t_last_entry_cfg = _parse_hhmm(sp_info.get("last_new_entry", "15:15"), t_last_entry_cfg)
                t_force_flat = _parse_hhmm(sp_info.get("force_flat", "15:20"), t_force_flat)
                t_close = _parse_hhmm(sp_info.get("market_close", "15:30"), t_close)
                day_reason = f"SPECIAL_SESSION:{sp_info.get('name', day_iso)}"
            elif not in_range:
                calendar_known = False
                is_trading_day = False
                day_reason = f"UNKNOWN_CALENDAR_OUTSIDE_RANGE ({known_from}..{known_until})"
            elif day_iso in holidays_map or day in extra_holidays:
                calendar_known = True
                is_trading_day = False
                hol_name = holidays_map.get(day_iso) or "CONFIGURED_HOLIDAY"
                day_reason = f"EXCHANGE_HOLIDAY:{hol_name}"
            elif day.weekday() >= 5:
                calendar_known = True
                is_trading_day = False
                day_reason = "WEEKEND_CLOSED"
            else:
                calendar_known = True
                is_trading_day = True
                day_reason = "NORMAL_TRADING_DAY"

        near_exp = self.infer_nearest_nifty_expiry(now_ist)
        dte = (near_exp - day).days if near_exp is not None else None
        expiry_day = bool(dte == 0)
        effective_last_entry = min(t_last_entry_cfg, t_exp_last_entry) if expiry_day else t_last_entry_cfg

        # Classify time window strictly in IST
        if now_t < t_prep:
            state = MarketSessionState.MARKET_CLOSED
        elif now_t < t_inst:
            state = MarketSessionState.PREP_LOGIN
        elif now_t < t_startup:
            state = MarketSessionState.INSTRUMENT_REFRESH
        elif now_t < t_preopen:
            state = MarketSessionState.PRE_MARKET_STARTUP
        elif now_t < t_open:
            state = MarketSessionState.PREOPEN_RECORD_ONLY
        elif now_t < t_disc_end:
            state = MarketSessionState.OPEN_DISCOVERY
        elif now_t < t_morn_end:
            state = MarketSessionState.MORNING_TRADE_WINDOW
        elif now_t < t_lunch_end:
            state = MarketSessionState.LUNCH_DRIFT
        elif now_t < t_pos_end:
            state = MarketSessionState.POSITIONING_WINDOW
        elif now_t < effective_last_entry:
            state = MarketSessionState.MOMENTUM_CLOSE
        elif now_t < t_force_flat:
            state = MarketSessionState.NO_NEW_ENTRY_MANAGE_ONLY
        elif now_t < t_sqoff:
            state = MarketSessionState.FORCE_FLAT_WINDOW
        elif now_t < t_close:
            state = MarketSessionState.BROKER_SQUAREOFF_RISK
        else:
            state = MarketSessionState.MARKET_CLOSED

        # If holiday or weekend (known closed), desk stays closed/no-trade; if unknown calendar, fail-safe record-only
        if not calendar_known:
            can_login = now_t >= t_prep and now_t < t_close
            can_fetch = now_t >= t_inst and now_t < t_close
            can_record = (day.weekday() < 5) and (t_preopen <= now_t < t_close)
            can_warmup = can_record and (now_t >= t_open)
            can_shadow = can_record and (now_t >= t_open) and (near_exp is not None)
            entry_allowed = False
            must_force_close = now_t >= t_force_flat
            should_stop = now_t >= t_close
            watchdog_active = False
            reason = f"FAILSAFE_RECORD_ONLY:{day_reason}"
        elif not is_trading_day:
            can_login = False
            can_fetch = False
            can_record = False
            can_warmup = False
            can_shadow = False
            entry_allowed = False
            must_force_close = False
            should_stop = True
            watchdog_active = False
            reason = day_reason
        else:
            can_login = t_prep <= now_t < t_close
            can_fetch = t_inst <= now_t < t_close
            can_record = t_preopen <= now_t < t_close
            can_warmup = t_open <= now_t < t_close
            can_shadow = t_open <= now_t < effective_last_entry
            must_force_close = now_t >= t_force_flat
            should_stop = now_t >= t_close
            # Watchdog reconnect checks ONLY run during normal continuous market 09:15-15:30 IST (never pre-open!)
            watchdog_active = t_open <= now_t <= t_close

            trade_windows = {
                MarketSessionState.MORNING_TRADE_WINDOW,
                MarketSessionState.LUNCH_DRIFT,
                MarketSessionState.POSITIONING_WINDOW,
                MarketSessionState.MOMENTUM_CLOSE,
            }
            if state not in trade_windows:
                entry_allowed = False
                reason = f"STATE_NO_ENTRY:{state.value}"
            elif state == MarketSessionState.MORNING_TRADE_WINDOW and not allow_morning_entries:
                entry_allowed = False
                reason = "MORNING_DISABLED_BY_POLICY"
            elif near_exp is None:
                entry_allowed = False
                reason = "NO_NIFTY_EXPIRY_IN_INSTRUMENTS"
            else:
                entry_allowed = True
                reason = f"OK:{state.value}" + ("_EXPIRY_DAY" if expiry_day else "")

        return MarketClockSnapshot(
            trading_date=day_iso,
            now_ist=now_ist,
            now_ist_iso=now_ist.isoformat(),
            is_trading_day=is_trading_day,
            calendar_known=calendar_known,
            is_special_session=is_special,
            session_state=state,
            nearest_nifty_expiry=near_exp.isoformat() if near_exp is not None else None,
            dte=dte,
            expiry_day=expiry_day,
            can_login=can_login,
            can_fetch_instruments=can_fetch,
            can_record_data=can_record,
            can_warmup=can_warmup,
            can_generate_shadow_signals=can_shadow,
            can_generate_entries=entry_allowed,
            entry_allowed=entry_allowed,
            must_force_close=must_force_close,
            should_stop_desk=should_stop,
            watchdog_active=watchdog_active,
            reason=reason,
        )


def format_trading_mode_report(snap: MarketClockSnapshot) -> str:
    """Render concise human-readable IST market clock mode report."""
    return "\n".join([
        "=== Indian Market Clock Report (IST) ===",
        f"  trading_date:         {snap.trading_date}",
        f"  now_ist:              {snap.now_ist_iso}",
        f"  is_trading_day:       {snap.is_trading_day} (calendar_known={snap.calendar_known})",
        f"  session_state:        {snap.session_state.value}",
        f"  nearest_nifty_expiry: {snap.nearest_nifty_expiry}",
        f"  dte:                  {snap.dte}",
        f"  expiry_day:           {snap.expiry_day}",
        f"  entry_allowed:        {snap.entry_allowed}",
        f"  watchdog_active:      {snap.watchdog_active}",
        f"  must_force_close:     {snap.must_force_close}",
        f"  reason:               {snap.reason}",
    ])


def main() -> None:
    parser = argparse.ArgumentParser(description="Print inferred Indian Market Clock trading mode.")
    parser.add_argument("--at", dest="at_iso", default=None, help="Optional ISO datetime in IST (e.g. 2026-12-08T10:15:00+05:30)")
    parser.add_argument("--json", action="store_true", help="Output JSON instead of text report")
    args = parser.parse_args()
    at_dt = datetime.fromisoformat(args.at_iso) if args.at_iso else None
    snap = IndianMarketClock().evaluate(at_dt)
    if args.json:
        print(json.dumps(snap.to_dict(), indent=2))
    else:
        print(format_trading_mode_report(snap))


if __name__ == "__main__":
    main()
