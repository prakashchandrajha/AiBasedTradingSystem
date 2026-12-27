#!/usr/bin/env python3
"""
Slim MCP Server for Antigravity / Codex / Any Connected AI Trader Agent.

Gives the IDE Agent direct Master/Trader command over the entire F&O system:
- Intelligence: `get_trading_authority`, `get_morning_prep`, `get_briefing`,
  `inspect_symbol`, `query_screener`
- Discretionary Orders & Barriers: `authorize_entry`, `arm_trigger`,
  `cancel_trigger`, `list_triggers`, `manage_position`, `log_stand_aside`
- Book & Guardian Monitoring: `get_portfolio`, `check_alerts`
"""
from __future__ import annotations

import contextlib
import json
import sys
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from fastmcp import FastMCP

PROJECT_ROOT = Path(__file__).resolve().parent
REPO_ROOT = PROJECT_ROOT.parent

for _p in (str(REPO_ROOT), str(PROJECT_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import execution.trade.armed_exits as armed_exits  # noqa: E402
import execution.trade.armed_triggers as armed_triggers  # noqa: E402
import execution.cockpit.cio_helper as cio_helper  # noqa: E402
import execution.data.screener_bridge as screener_bridge  # noqa: E402
import execution.cockpit.session_context as session_context  # noqa: E402
from execution.cockpit.trader_cockpit import TraderCockpit, check_alerts as _check_alerts_impl, get_cockpit  # noqa: E402

_TRADER_INSTRUCTIONS = (
    "You are the Sole AI Trader and Master Decision-Maker for Indian F&O (Nifty, BankNifty, "
    "and liquid F&O stocks). ONE GOAL: find where money is flowing now and where it will flow "
    "in the next seconds or minutes — which sector, which name. The Python backend (Cockpit + "
    "Guardian + Telemetry + Varuma + Coiled EMA + Sensibull + Nuvama/GEX + NSE MCP + Screener "
    ":8776) is strictly your execution hand: it NEVER takes autonomous entries or profit-taking "
    "exits. Do the internet jobs yourself (news, sector catalyst, global cues, why a name moved) "
    "per `ai-docs/AGENT_DO_THIS.md`; do not wait for code to do them. Follow the playbooks per "
    "phase: `ai-docs/01_pre_market.md` (boot/morning prep), `ai-docs/02_trade_selection.md` "
    "(money flow, setup audit, SL calibration, entry), and `ai-docs/03_trade_management.md` "
    "(active trades: Scenario 1/2/3, patience vs exit, trailing guardrails). Use fast compact "
    "shortcuts (`get_compact_radar`, `audit_sl_sizing`, `get_trade_pulse`, `get_eod_review`) "
    "in-session to avoid heavy JSON overhead, `inspect_symbol` for deep chain/walls/GEX/friction, "
    "and `authorize_entry` / `arm_trigger` / `manage_position` / `log_stand_aside` for all execution."
)

mcp = FastMCP(name="ai-trader", instructions=_TRADER_INSTRUCTIONS)

_COCKPIT_OVERRIDE: Optional[TraderCockpit] = None


def set_cockpit(cockpit: Optional[TraderCockpit]) -> None:
    """Allows tests or embedding harnesses to override the active TraderCockpit instance."""
    global _COCKPIT_OVERRIDE
    _COCKPIT_OVERRIDE = cockpit


def _active_cockpit() -> TraderCockpit:
    return _COCKPIT_OVERRIDE if _COCKPIT_OVERRIDE is not None else get_cockpit()


def _run_silent(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> str:
    """Protects stdio JSON-RPC stdout from accidental print() calls in underlying libraries."""
    with contextlib.redirect_stdout(sys.stderr):
        res = fn(*args, **kwargs)
    return json.dumps(res, indent=2, ensure_ascii=False, default=str)


@mcp.tool
def get_session_context() -> str:
    """
    Phase router. Call this FIRST, and again after any phase change.
    Returns the one `ai-docs` phase doc to read, the mode, the allowed/forbidden actions,
    and the live safety state (safe mode, reconciliation, Guardian/watchdog heartbeats,
    venue vs running broker mismatch, spread & autonomous flags, IVR cache status, entry
    cooldown, derived minutes to entry cutoff / EOD flat / 0-DTE 14:55 cutoff & flat).
    Honouring `forbidden_actions` is a hard requirement.
    """
    return _run_silent(session_context.collect_session_context, cockpit=_active_cockpit())


@mcp.tool
def get_state_card() -> str:
    """
    One-call wake sync: returns phase/mode/forbidden, target_venue vs running_broker,
    open trades (mark/SL/trail), armed triggers, exact derived clock minutes, unread
    alert count + top 5 (ERROR/CRITICAL first), freshness flags (ofi_status, briefing_age_s,
    iv_last_date), journal path, and last 3 decisions.
    """
    return _run_silent(session_context.collect_state_card, cockpit=_active_cockpit())


@mcp.tool
def get_trading_authority() -> str:
    """Returns authority contract, PAPER/LIVE venue, capital/risk caps, session clock, and Guardian rules."""
    return _run_silent(_active_cockpit().get_trading_authority)


@mcp.tool
def get_morning_prep(force_refresh_nse: bool = False) -> str:
    """Fetches Telemetry morning_intel + daily_regime, Varuma pre-market delivery leaders, NSE Open Bell, and Screener cache."""
    return _run_silent(_active_cockpit().build_morning_prep, force_refresh_nse=force_refresh_nse)


@mcp.tool
def get_briefing(top_n: int = 8, force_refresh: bool = False) -> str:
    """
    Fast pre-move & intraday market briefing (~80ms Kite F&O breadth + cached NSE sectors +
    deep Coiled EMA / Sensibull / GEX / Desk scoring on top finalists).
    """
    return _run_silent(_active_cockpit().build_briefing, top_n=top_n, force_refresh=force_refresh)


@mcp.tool
def inspect_symbol(symbol: str, query_screener_live: bool = False, query_nse_mcp: bool = True) -> str:
    """
    Deep single-symbol setup audit: 5m Coiled EMA barriers, ATR, VWAP, full option chain strikes
    with April 2026 friction hurdle, Sensibull walls/headroom, Net GEX, NSE MCP & Screener flags.
    """
    return _run_silent(
        _active_cockpit().inspect_symbol,
        symbol=symbol,
        query_screener_live=query_screener_live,
        query_nse_mcp=query_nse_mcp,
    )


@mcp.tool
def query_screener(mode: str = "cached", symbol: str = "", query: str = "") -> str:
    """
    Queries Screener.in Chrome Extension (:8776) or returns scored cache.
    mode: 'cached' | 'company' (requires symbol) | 'screen' (optional Screener query string).
    """
    m = str(mode or "cached").lower().strip()
    if m == "company":
        return _run_silent(screener_bridge.query_company, symbol=symbol)
    if m == "screen":
        return _run_silent(
            screener_bridge.run_screen,
            query=query or screener_bridge.DEFAULT_SCREENER_QUERY,
        )
    return _run_silent(screener_bridge.load_latest_screener_intel, symbol=symbol or None)


@mcp.tool
def authorize_entry(
    symbol: str,
    direction: str,
    contract: str,
    lots: int,
    stop_loss_option: float,
    spot_stop_loss: Optional[float] = None,
    target_option: Optional[float] = None,
    short_contract: Optional[str] = None,
    arm_target_exit: bool = False,
    exit_giveback_activate_inr: Optional[float] = None,
    exit_giveback_pct: float = 0.40,
    exit_giveback_floor_inr: Optional[float] = None,
    exit_spot_condition: Optional[str] = None,
    exit_spot_target: Optional[float] = None,
    thesis: str = "",
) -> str:
    """
    Executes a Master-authorized single-leg or vertical debit-spread option trade.
    Validates session clock, drawdown halt, Telemetry collision, E-4 delivery ban, live ask/spread, and risk cap.
    Optionally arms Guardian 4s exit rules atomically upon fill (`arm_target_exit`, `exit_giveback_activate_inr`,
    `exit_giveback_pct`, `exit_giveback_floor_inr`, `exit_spot_condition`, `exit_spot_target`).
    """
    return _run_silent(
        _active_cockpit().authorize_entry,
        symbol=symbol,
        direction=direction,
        contract=contract,
        lots=lots,
        stop_loss_option=stop_loss_option,
        spot_stop_loss=spot_stop_loss,
        target_option=target_option,
        short_contract=short_contract,
        arm_target_exit=arm_target_exit,
        exit_giveback_activate_inr=exit_giveback_activate_inr,
        exit_giveback_pct=exit_giveback_pct,
        exit_giveback_floor_inr=exit_giveback_floor_inr,
        exit_spot_condition=exit_spot_condition,
        exit_spot_target=exit_spot_target,
        thesis=thesis,
    )


@mcp.tool
def arm_trigger(
    symbol: str,
    direction: str,
    spot_condition: str,
    spot_trigger: float,
    contract: str,
    lots: int = 1,
    stop_loss_option: Optional[float] = None,
    spot_stop_loss: Optional[float] = None,
    target_option: Optional[float] = None,
    short_contract: str = "",
    max_ask_price: Optional[float] = None,
    max_short_bid: Optional[float] = None,
    ttl_minutes: float = 45.0,
    confirm_polls: int = 2,
    max_2m_rank: Optional[float] = None,
    reclaim_from_spot: Optional[float] = None,
    arm_target_exit: bool = False,
    exit_giveback_activate_inr: Optional[float] = None,
    exit_giveback_pct: float = 0.40,
    exit_giveback_floor_inr: Optional[float] = None,
    exit_spot_condition: Optional[str] = None,
    exit_spot_target: Optional[float] = None,
    thesis: str = "",
) -> str:
    """
    Arms a persistent Guardian spot-barrier trigger ('GTE' or 'LTE'). Fires via authorize_entry
    ONLY when spot holds beyond spot_trigger across `confirm_polls` consecutive polls (default 2 = ~8s)
    within max_ask_price / max_short_bid / optional max_2m_rank bounds before TTL expires.
    When reclaim_from_spot is set (e.g. GTE bounce: spot must first touch <= reclaim_from_spot before
    crossing >= spot_trigger), avoids falling-knife catches and fires on confirmed dip reclaims.
    Optionally auto-arms an `arm_exit` rule immediately upon fill (`arm_target_exit`, `exit_giveback_activate_inr`,
    `exit_giveback_pct`, `exit_giveback_floor_inr`, `exit_spot_condition`, `exit_spot_target`).
    """
    return _run_silent(
        armed_triggers.arm_trigger,
        symbol=symbol,
        direction=direction,
        spot_condition=spot_condition,
        spot_trigger=spot_trigger,
        contract=contract,
        short_contract=short_contract,
        lots=lots,
        max_ask_price=max_ask_price,
        max_short_bid=max_short_bid,
        stop_loss_option=stop_loss_option,
        spot_stop_loss=spot_stop_loss,
        target_option=target_option,
        ttl_minutes=ttl_minutes,
        confirm_polls=confirm_polls,
        max_2m_rank=max_2m_rank,
        reclaim_from_spot=reclaim_from_spot,
        arm_target_exit=arm_target_exit,
        exit_giveback_activate_inr=exit_giveback_activate_inr,
        exit_giveback_pct=exit_giveback_pct,
        exit_giveback_floor_inr=exit_giveback_floor_inr,
        exit_spot_condition=exit_spot_condition,
        exit_spot_target=exit_spot_target,
        thesis=thesis,
    )


@mcp.tool
def cancel_trigger(trigger_id: Optional[str] = None, symbol: Optional[str] = None) -> str:
    """Cancels matching ARMED triggers by trigger_id and/or symbol (or all armed triggers if both omitted)."""
    return _run_silent(armed_triggers.cancel_trigger, trigger_id=trigger_id, symbol=symbol)


@mcp.tool
def list_triggers(active_only: bool = True) -> str:
    """Lists persisted armed triggers (default active ARMED triggers only)."""
    return _run_silent(armed_triggers.list_triggers, active_only=active_only)


@mcp.tool
def manage_position(
    trade_id: int,
    action: str,
    new_sl: Optional[float] = None,
    exit_lots: Optional[int] = None,
    reason: str = "",
    new_spot_sl: Optional[float] = None,
) -> str:
    """
    Manages an open trade on Master discretion.
    action: 'TRAIL_SL' (needs new_sl and/or new_spot_sl) | 'PARTIAL_BOOK' (needs exit_lots) | 'BOOK_PROFIT' | 'EXIT'.
    For TRAIL_SL, new_sl enforces 1.25x 15m option ATR cushion, exact-entry microstructure buffer,
    and max 50% graduated step closure unless reason explicitly contains 'FORCE'.
    """
    return _run_silent(
        _active_cockpit().manage_position,
        trade_id=trade_id,
        action=action,
        new_sl=new_sl,
        exit_lots=exit_lots,
        reason=reason,
        new_spot_sl=new_spot_sl,
    )


@mcp.tool
def arm_exit(
    trade_id: int,
    action: str = "BOOK_PROFIT",
    target_option: Optional[float] = None,
    spot_condition: Optional[str] = None,
    spot_target: Optional[float] = None,
    activate_profit_inr: Optional[float] = None,
    giveback_pct: float = 0.40,
    floor_profit_inr: Optional[float] = None,
    exit_lots: Optional[int] = None,
    new_sl: Optional[float] = None,
    new_spot_sl: Optional[float] = None,
    confirm_polls: int = 1,
    ttl_minutes: float = 360.0,
    reason: str = "",
) -> str:
    """
    Arms a deterministic Guardian exit/trail rule on an open position so targets, spot walls,
    or post-profit giveback locks execute at Guardian 4s cadence without waiting for AI polling.
    Conditions within one rule fire first-condition-met (OR): target_option (mark >= target_option),
    spot_condition+spot_target ('GTE'/'LTE'), and/or post-threshold giveback lock
    (arms once peak profit >= activate_profit_inr, exits if profit drops to <= peak*(1-giveback_pct)).
    """
    return _run_silent(
        armed_exits.arm_exit,
        trade_id=trade_id,
        action=action,
        target_option=target_option,
        spot_condition=spot_condition,
        spot_target=spot_target,
        activate_profit_inr=activate_profit_inr,
        giveback_pct=giveback_pct,
        floor_profit_inr=floor_profit_inr,
        exit_lots=exit_lots,
        new_sl=new_sl,
        new_spot_sl=new_spot_sl,
        confirm_polls=confirm_polls,
        ttl_minutes=ttl_minutes,
        reason=reason,
        ledger=_active_cockpit().ledger,
    )


@mcp.tool
def cancel_exit(exit_id: Optional[str] = None, trade_id: Optional[int] = None) -> str:
    """Cancels matching ARMED exit rules by exit_id and/or trade_id (or all active if both omitted)."""
    return _run_silent(armed_exits.cancel_exit, exit_id=exit_id, trade_id=trade_id)


@mcp.tool
def list_exits(active_only: bool = True) -> str:
    """Lists persisted armed exit rules (pruning already-closed trades and expired TTLs)."""
    open_ids = {int(t["trade_id"]) for t in _active_cockpit().ledger.get_open_trades() if t.get("trade_id")}
    return _run_silent(armed_exits.list_exits, active_only=active_only, open_trade_ids=open_ids)


@mcp.tool
def log_stand_aside(reason: str, symbol: str = "") -> str:
    """Journals an explicit Master decision to stand aside (avoid forced overtrading)."""
    return _run_silent(_active_cockpit().log_stand_aside, reason=reason, symbol=symbol)


@mcp.tool
def get_portfolio() -> str:
    """Returns live MTM open trades, unrealized/realized P&L, remaining capital, triggers, and recent decisions."""
    return _run_silent(_active_cockpit().get_portfolio_status)


@mcp.tool
def check_alerts(mark_read: bool = False, limit: int = 25) -> str:
    """Reads recent Guardian/execution alerts (hard SL, spot SL, delivery exits, EOD square-off, triggers)."""
    return _run_silent(_check_alerts_impl, mark_read=mark_read, limit=limit)


@mcp.tool
def nse_query(
    tool_name: str,
    arguments: Optional[Dict[str, Any]] = None,
    server: str = "auto",
) -> str:
    """
    Direct passthrough to official NSE MCP servers (cmmkt live + bhavcopy history).
    Examples: 'cm_get_live_gainers', 'cm_get_index_quote', 'get_stock_history',
    'compare_stocks', 'get_index_valuation', 'get_market_breadth', 'get_top_by_volume'.
    """
    return _run_silent(
        _active_cockpit().nse_mcp.call_any_tool,
        tool_name=tool_name,
        arguments=arguments or {},
        server=server,
    )


def _run_shortcut(fn: Callable[..., Dict[str, Any]], as_json: bool = False, **kwargs: Any) -> str:
    """Runs a read-only cio_helper shortcut on the hot in-memory cockpit."""
    with contextlib.redirect_stdout(sys.stderr):
        res = fn(cockpit=_active_cockpit(), **kwargs)
    if as_json:
        clean = {k: v for k, v in res.items() if k != "formatted_text"}
        return json.dumps(clean, indent=2, ensure_ascii=False, default=str)
    return str(res.get("formatted_text") or json.dumps(res, indent=2, ensure_ascii=False, default=str))


@mcp.tool
def get_compact_radar(top_n: int = 8, force_refresh: bool = False, as_json: bool = False) -> str:
    """Compact ~20-line live money-flow & candidate radar (reuses <=25s Guardian cache by default; force_refresh=True forces rescan)."""
    return _run_shortcut(cio_helper.run_radar, as_json=as_json, top_n=top_n, force_briefing=force_refresh)


@mcp.tool
def get_trade_pulse(force_refresh: bool = False, mark_read: bool = False, as_json: bool = False) -> str:
    """Compact active-trade monitoring pulse: live MTM bid mark, minutes_open, combined PnL, trailing_guidance & cached flow."""
    return _run_shortcut(cio_helper.run_pulse, as_json=as_json, mark_read=mark_read, force_briefing=force_refresh)


@mcp.tool
def audit_sl_sizing(
    symbol: str,
    direction: str,
    spot_sl: Optional[float] = None,
    strike: Optional[float] = None,
    lots: int = 1,
    as_json: bool = False,
) -> str:
    """Pre-entry ATR-synced Option SL, single-trade risk cap (strategy.yaml), and vertical debit spread hurdle calculator."""
    return _run_shortcut(
        cio_helper.run_sl_audit,
        as_json=as_json,
        symbol=symbol,
        direction=direction,
        spot_sl=spot_sl,
        strike=strike,
        lots=lots,
    )


@mcp.tool
def get_eod_review(target_date: Optional[str] = None, as_json: bool = False) -> str:
    """Read-only post-market review of session trades, statutory friction, hold times, decisions & triggers."""
    return _run_shortcut(cio_helper.run_eod_review, as_json=as_json, target_date=target_date)


if __name__ == "__main__":  # pragma: no cover
    mcp.run(transport="stdio", show_banner=False)
