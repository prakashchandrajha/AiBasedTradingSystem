"""Fail-closed loading of the external-CIO trading authority and risk policy."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Tuple

import execution.core.trading_calendar as trading_calendar
import yaml


POLICY_PATH = Path(__file__).resolve().parent.parent / "strategy.yaml"


class PolicyError(RuntimeError):
    """Raised when the trading authority policy is missing or unsafe."""


def _time_pair(raw: Any, field: str) -> Tuple[int, int]:
    try:
        hour, minute = (int(part) for part in str(raw).strip().split(":", 1))
    except (TypeError, ValueError) as exc:
        raise PolicyError(f"Invalid {field!r}; expected HH:MM") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise PolicyError(f"Invalid {field!r}; expected a valid 24-hour time")
    return hour, minute


_CAS_CUTOVER_YEAR, _CAS_CUTOVER_MONTH, _CAS_CUTOVER_DAY = 2026, 12, 7


def _flag_default_true(raw: Any) -> bool:
    """Reads a safety flag that must fail closed: ONLY an explicit false-like value disables it.

    A missing key (None), an empty string or a typo must never silently turn a safety rule off,
    so anything that is not an explicit false is treated as True.
    """
    if raw is None or raw == "":
        return True
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() not in ("false", "0", "no", "off", "disabled")


@dataclass(frozen=True)
class TradingPolicy:
    execution_mode: str
    authorized_decision_makers: Tuple[str, ...]
    require_written_thesis: bool
    decision_journal_required: bool
    demat_budget_inr: float
    max_position_deployment_inr: float
    max_concurrent_positions: int
    max_single_trade_risk_inr: float
    daily_loss_limit_inr: float
    entry_cutoff: Tuple[int, int]
    eod_square_off: Tuple[int, int]
    target_venue: str = "PAPER"
    live_broker: str = "dhan"
    exchange_product: str = "NRML"
    vertical_spreads_enabled: bool = True
    max_spread_net_debit_inr: float = 14000.0
    physical_delivery_t4_blackout: bool = True
    atr_trail_multiple: float = 1.25
    graduated_trail_max_step_pct: float = 0.50
    microstructure_spread_multiple: float = 2.0
    microstructure_entry_floor_pct: float = 0.005
    executor_poll_seconds: float = 4.0  # guardian.py --poll; drives the MC stop-fill overshoot model
    guardian_auto_trail_enabled: bool = True
    guardian_auto_trail_breakeven: bool = True
    guardian_auto_trail_friction_bps: float = 35.0
    guardian_auto_trail_chandelier: bool = True
    guardian_profit_lock_tiers: Tuple[Tuple[float, float], ...] = (
        (0.15, 0.04),
        (0.22, 0.10),
        (0.30, 0.18),
        (0.40, 0.28),
    )
    # Written-thesis contract. `require_written_thesis` fails CLOSED: a missing key means True.
    thesis_min_chars: int = 40
    thesis_requires_invalidation: bool = True
    # Spread legging protocol. Spread entries stay OFF until the protocol is verified live.
    spread_entry_enabled: bool = False
    spread_legging_chase_steps: int = 2
    spread_legging_window_seconds: float = 10.0
    # Price hierarchy. Kite is the authority for anything executable (orders, stops, marks);
    # NSE MCP and local telemetry are cross-checks only. A disagreement beyond this % is NO-TRADE.
    price_source_max_skew_pct: float = 0.05
    # On expiry day no NEW 0-DTE index entries after this IST time.
    zero_dte_new_entry_cutoff: Tuple[int, int] = (14, 30)
    # On expiry day all open 0-DTE positions are forcibly squared off by this IST time.
    zero_dte_mandatory_flat: Tuple[int, int] = (14, 55)
    # Account-wide entry cooldown that starts when SAFE MODE is cleared.
    safe_mode_exit_cooldown_minutes: float = 30.0
    # Low-premium / friction-drag guard (default shadow warning only; owner decides hard block).
    low_premium_hard_block: bool = False
    heuristic_flow_drift_enabled: bool = False
    low_premium_index_floor_inr: float = 25.0
    low_premium_stock_floor_inr: float = 30.0
    max_stagnation_minutes: float = 45.0
    mc_max_negative_ev_inr: float = 150.0
    mc_max_negative_ev_risk_frac: float = 0.15
    rangebound_pin_hard_block: bool = True

    @property
    def external_cio_only(self) -> bool:
        return self.execution_mode == "EXTERNAL_CIO_ONLY"

    @property
    def tier_1_super_setup_budget_inr(self) -> float:
        return self.max_position_deployment_inr

    @staticmethod
    def _coerce_ist_date(on_date: Any = None) -> "datetime.date":
        import datetime
        from zoneinfo import ZoneInfo

        d = on_date or datetime.datetime.now(ZoneInfo("Asia/Kolkata")).date()
        return d.date() if isinstance(d, datetime.datetime) else d

    @staticmethod
    def is_trading_day(target_date: Any = None) -> bool:
        """True iff `target_date` is a weekday not listed in `execution/market_calendar.yaml`."""
        d = TradingPolicy._coerce_ist_date(target_date)
        try:
            return trading_calendar.is_trading_day(d)
        except trading_calendar.CalendarError:
            return False

    @staticmethod
    def is_expiry_day(target_date: Any = None) -> bool:
        """
        Determines whether the given date is an NSE F&O expiry day.

        Reads `execution/market_calendar.yaml` (a DATED file) instead of assuming Tuesday:
        the weekly expiry weekday and the holiday list come from there, and an expiry
        weekday that falls on a holiday expires on the previous trading day. A hard-coded
        weekday cannot know about either, and a calendar a few days stale picks the wrong
        expiry silently.
        """
        d = TradingPolicy._coerce_ist_date(target_date)
        try:
            return trading_calendar.is_expiry_day(d)
        except trading_calendar.CalendarError:
            # Fail toward the stricter side: an unreadable calendar treats every day as an
            # expiry day (no news 0-DTE after 14:30, flat by 14:55), and preflight fails.
            return True

    def get_market_close(self, on_date: Any = None) -> Tuple[int, int]:
        """Returns regular NSE F&O market close time (15:30 pre-CAS, 15:45 post-CAS cutover)."""
        import datetime

        target_date = self._coerce_ist_date(on_date)
        if target_date >= datetime.date(_CAS_CUTOVER_YEAR, _CAS_CUTOVER_MONTH, _CAS_CUTOVER_DAY):
            return (15, 45)
        return (15, 30)

    def get_eod_square_off(self, on_date: Any = None, is_expiry: Any = None) -> Tuple[int, int]:
        """
        Determines the EOD square-off cutoff time.
        Before 2026-12-07 (SEBI CAS cutover): returns (15, 15) per current schedule.
        From 2026-12-07 onward: returns (15, 20) on expiry day, or (15, 25) on non-expiry day,
        aligning with regular cash close at 15:30 and F&O close at 15:45.
        Respects stricter user-configured limits in strategy.yaml if set earlier than 15:15.
        """
        import datetime

        target_date = self._coerce_ist_date(on_date)
        cas_cutover_date = datetime.date(_CAS_CUTOVER_YEAR, _CAS_CUTOVER_MONTH, _CAS_CUTOVER_DAY)
        if target_date >= cas_cutover_date:
            if is_expiry is None:
                is_expiry = self.is_expiry_day(target_date)
            cas_time = (15, 20) if is_expiry else (15, 25)
            # If user explicitly configured an earlier square-off in YAML (e.g. 15:10), respect it
            return min(self.eod_square_off, cas_time) if self.eod_square_off < (15, 15) else cas_time
        return self.eod_square_off

    def get_session_bars(self, on_date: Any = None, is_expiry: Any = None) -> int:
        """Regular 5-min bars per session: 75 pre-CAS or on expiry day (15:30), 78 post-CAS non-expiry (15:45)."""
        close_hh, close_mm = self.get_market_close(on_date)
        exp = self.is_expiry_day(on_date) if is_expiry is None else bool(is_expiry)
        if exp or (close_hh, close_mm) <= (15, 30):
            return 75
        total_min = (close_hh * 60 + close_mm) - (9 * 60 + 15)
        return max(75, total_min // 5)

    def get_session_minutes(self, on_date: Any = None, is_expiry: Any = None) -> float:
        """Regular session duration in minutes (375.0 pre-CAS / expiry, 390.0 post-CAS non-expiry)."""
        return float(self.get_session_bars(on_date=on_date, is_expiry=is_expiry) * 5)


def get_trading_policy() -> TradingPolicy:
    """Load the repository policy and reject any autonomous-execution configuration."""
    try:
        raw: Dict[str, Any] = yaml.safe_load(POLICY_PATH.read_text(encoding="utf-8")) or {}
    except OSError as exc:
        raise PolicyError(f"Cannot read trading policy: {POLICY_PATH}") from exc
    except yaml.YAMLError as exc:
        raise PolicyError(f"Invalid YAML in trading policy: {exc}") from exc

    authority = raw.get("external_cio_authority") or {}
    risk = raw.get("position_sizing_and_risk") or {}
    atm_cfg = raw.get("active_trade_management") or {}
    schedule = atm_cfg.get("eod_square_off_schedule") or {}
    trail_cfg = atm_cfg.get("scale_and_trail_engine") or {}
    sebi_rules = ((raw.get("three_trader_zero_collision") or {}).get("collision_firewall") or {}).get("sebi_april_2026_rules") or {}

    if authority.get("execution_mode") != "EXTERNAL_CIO_ONLY":
        raise PolicyError("Trading is disabled unless execution_mode is EXTERNAL_CIO_ONLY")
    if authority.get("autonomous_entry_enabled") is not False:
        raise PolicyError("Trading is disabled unless autonomous_entry_enabled is false")
    if authority.get("autonomous_management_enabled") is not False:
        raise PolicyError("Trading is disabled unless autonomous_management_enabled is false")
    if authority.get("direct_order_mcp_enabled") is not False:
        raise PolicyError("Trading is disabled unless direct_order_mcp_enabled is false")

    try:
        budget = float(risk["demat_budget_inr"])
        max_positions = int(risk["max_concurrent_positions"])
        max_position_deployment = float(risk["tier_1_super_setup_budget_inr"])
        max_trade_risk = float(risk["max_single_trade_risk_inr"])
        daily_drawdown = float(risk["daily_drawdown_hard_halt_pct"])
    except (KeyError, TypeError, ValueError) as exc:
        raise PolicyError("Trading policy is missing a required risk limit") from exc
    if budget <= 0 or max_positions < 1 or max_position_deployment <= 0 or max_trade_risk <= 0 or not 0 < daily_drawdown < 1:
        raise PolicyError("Trading policy contains an invalid risk limit")

    daily_loss_limit = round(budget * daily_drawdown, 2)
    if max_trade_risk > daily_loss_limit:
        raise PolicyError("max_single_trade_risk_inr cannot exceed the daily loss limit")
    if max_position_deployment > budget:
        raise PolicyError("tier_1_super_setup_budget_inr cannot exceed the Demat budget")

    thesis_min_chars = int(authority.get("thesis_min_chars", 40) or 40)
    if thesis_min_chars < 1:
        raise PolicyError("thesis_min_chars must be >= 1")

    spread_legging = risk.get("spread_legging") or {}
    spread_chase_steps = int(spread_legging.get("chase_steps", 2))
    if not 0 <= spread_chase_steps <= 5:
        raise PolicyError("spread_legging.chase_steps must be between 0 and 5")
    spread_chase_window = float(spread_legging.get("chase_window_seconds", 10.0))
    if not 0 < spread_chase_window <= 60:
        raise PolicyError("spread_legging.chase_window_seconds must be in (0, 60]")

    price_skew = float(risk.get("price_source_max_skew_pct", 0.05))
    if not 0.0 <= price_skew <= 5.0:
        raise PolicyError("price_source_max_skew_pct must be within 0..5")
    zero_dte_cutoff = _time_pair(
        authority.get("zero_dte_new_entry_cutoff", "14:30"), "zero_dte_new_entry_cutoff"
    )
    zero_dte_flat = _time_pair(
        schedule.get("expiry_0_dte_mandatory_flat", "14:55"), "expiry_0_dte_mandatory_flat"
    )
    safe_mode_cooldown = float(authority.get("safe_mode_exit_cooldown_minutes", 30.0))
    if not 0.0 <= safe_mode_cooldown <= 240.0:
        raise PolicyError("safe_mode_exit_cooldown_minutes must be within 0..240")

    max_spread_debit = float(risk.get("max_spread_net_debit_inr", 14000.0))
    if max_spread_debit <= 0:
        raise PolicyError("max_spread_net_debit_inr must be positive")

    atr_trail_mult = float(trail_cfg.get("atr_trail_multiple", 1.25))
    graduated_max_step = float(trail_cfg.get("graduated_trail_max_step_pct", 0.50))
    micro_spread_mult = float(trail_cfg.get("microstructure_spread_multiple", 2.0))
    micro_entry_pct = float(trail_cfg.get("microstructure_entry_floor_pct", 0.005))
    executor_poll = float(trail_cfg.get("executor_poll_seconds", 4.0))
    if atr_trail_mult <= 0 or not (0.0 < graduated_max_step <= 1.0) or micro_spread_mult < 0 or not (0.0 <= micro_entry_pct <= 0.10):
        raise PolicyError("Trading policy contains invalid trailing stop bounds")
    if not (0.5 <= executor_poll <= 300.0):
        raise PolicyError("executor_poll_seconds must be within 0.5..300 (guardian --poll interval)")

    target_venue = str(authority.get("target_venue") or "PAPER").strip().upper()
    if target_venue not in ("PAPER", "LIVE"):
        raise PolicyError(f"Invalid target_venue {target_venue!r}; expected 'PAPER' or 'LIVE'")

    live_broker = str(authority.get("live_broker") or "dhan").strip().lower()
    if live_broker not in ("dhan", "kite"):
        raise PolicyError(f"Invalid live_broker {live_broker!r}; expected 'dhan' or 'kite'")

    auto_trail = atm_cfg.get("guardian_auto_trail") or {}
    raw_tiers = auto_trail.get("profit_lock_tiers")
    parsed_tiers: Tuple[Tuple[float, float], ...]
    if isinstance(raw_tiers, list) and raw_tiers:
        tier_list = []
        for pair in raw_tiers:
            if isinstance(pair, (list, tuple)) and len(pair) == 2:
                trig, lock = float(pair[0]), float(pair[1])
                if trig > 0.0 and lock >= 0.0 and lock < trig:
                    tier_list.append((trig, lock))
        parsed_tiers = tuple(sorted(tier_list)) if tier_list else ((0.12, 0.03), (0.20, 0.08), (0.30, 0.18), (0.40, 0.28))
    else:
        parsed_tiers = ((0.12, 0.03), (0.20, 0.08), (0.30, 0.18), (0.40, 0.28))

    exchange_product = str(authority.get("exchange_product") or "NRML").strip().upper()
    if exchange_product not in ("NRML", "MIS"):
        raise PolicyError(f"Invalid exchange_product {exchange_product!r}; expected 'NRML' or 'MIS'")

    authorized = tuple(str(item).upper() for item in authority.get("authorized_decision_makers") or ())
    if not authorized:
        raise PolicyError("Trading policy must name at least one external decision maker")

    stag_cfg = atm_cfg.get("momentum_time_stop") or {}
    max_stag_min = float(stag_cfg.get("max_stagnation_minutes", 45.0))
    if not (5.0 <= max_stag_min <= 240.0):
        raise PolicyError("max_stagnation_minutes must be within 5..240")

    mc_max_neg_ev = float(risk.get("mc_max_negative_ev_inr", 150.0))
    mc_max_neg_frac = float(risk.get("mc_max_negative_ev_risk_frac", 0.15))
    if mc_max_neg_ev < 0.0 or not (0.0 <= mc_max_neg_frac <= 1.0):
        raise PolicyError("mc_max_negative_ev_inr must be >= 0 and risk frac in [0, 1]")
    rangebound_block = str(risk.get("rangebound_pin_hard_block", True)).strip().lower() not in ("false", "0", "no", "off")

    return TradingPolicy(
        execution_mode="EXTERNAL_CIO_ONLY",
        authorized_decision_makers=authorized,
        require_written_thesis=_flag_default_true(authority.get("require_written_thesis")),
        decision_journal_required=bool(authority.get("decision_journal_required")),
        demat_budget_inr=budget,
        max_position_deployment_inr=max_position_deployment,
        max_concurrent_positions=max_positions,
        max_single_trade_risk_inr=max_trade_risk,
        daily_loss_limit_inr=daily_loss_limit,
        entry_cutoff=_time_pair(schedule.get("cio_entry_cutoff"), "cio_entry_cutoff"),
        eod_square_off=_time_pair(schedule.get("hard_eod_square_off"), "hard_eod_square_off"),
        target_venue=target_venue,
        live_broker=live_broker,
        exchange_product=exchange_product,
        vertical_spreads_enabled=bool(risk.get("vertical_spreads_enabled", True)),
        max_spread_net_debit_inr=max_spread_debit,
        physical_delivery_t4_blackout=bool(sebi_rules.get("physical_delivery_t4_blackout", True)),
        atr_trail_multiple=atr_trail_mult,
        graduated_trail_max_step_pct=graduated_max_step,
        microstructure_spread_multiple=micro_spread_mult,
        microstructure_entry_floor_pct=micro_entry_pct,
        executor_poll_seconds=executor_poll,
        guardian_auto_trail_enabled=str(auto_trail.get("enabled", True)).strip().lower() not in ("false", "0", "no", "off"),
        guardian_auto_trail_breakeven=str(auto_trail.get("lock_breakeven_on_unlock", True)).strip().lower() not in ("false", "0", "no", "off"),
        guardian_auto_trail_friction_bps=max(0.0, float(auto_trail.get("friction_cushion_bps", 35.0))),
        guardian_auto_trail_chandelier=str(auto_trail.get("chandelier_trail_enabled", True)).strip().lower() not in ("false", "0", "no", "off"),
        guardian_profit_lock_tiers=parsed_tiers,
        thesis_min_chars=thesis_min_chars,
        thesis_requires_invalidation=_flag_default_true(authority.get("thesis_requires_invalidation")),
        spread_entry_enabled=str(risk.get("spread_entry_enabled", False)).strip().lower() in ("true", "1", "yes", "on"),
        spread_legging_chase_steps=spread_chase_steps,
        spread_legging_window_seconds=spread_chase_window,
        price_source_max_skew_pct=price_skew,
        zero_dte_new_entry_cutoff=zero_dte_cutoff,
        zero_dte_mandatory_flat=zero_dte_flat,
        safe_mode_exit_cooldown_minutes=safe_mode_cooldown,
        low_premium_hard_block=str(risk.get("low_premium_hard_block", False)).strip().lower() in ("true", "1", "yes", "on"),
        heuristic_flow_drift_enabled=str(risk.get("heuristic_flow_drift_enabled", False)).strip().lower() in ("true", "1", "yes", "on"),
        low_premium_index_floor_inr=max(0.0, float(risk.get("low_premium_index_floor_inr", 25.0))),
        low_premium_stock_floor_inr=max(0.0, float(risk.get("low_premium_stock_floor_inr", 30.0))),
        max_stagnation_minutes=max_stag_min,
        mc_max_negative_ev_inr=mc_max_neg_ev,
        mc_max_negative_ev_risk_frac=mc_max_neg_frac,
        rangebound_pin_hard_block=rangebound_block,
    )
