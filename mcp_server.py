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
EXECUTION_DIR = PROJECT_ROOT / "execution"
REPO_ROOT = PROJECT_ROOT.parent

for _p in (str(REPO_ROOT), str(PROJECT_ROOT), str(EXECUTION_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import armed_triggers  # noqa: E402
import screener_bridge  # noqa: E402
from trader_cockpit import TraderCockpit, check_alerts as _check_alerts_impl, get_cockpit  # noqa: E402

_TRADER_INSTRUCTIONS = (
    "You are the Sole AI Trader and Master Decision-Maker for Indian F&O (Nifty, BankNifty, "
    "and liquid F&O stocks). The Python backend (Cockpit + Guardian + Desk + Varuma + Coiled EMA + "
    "Sensibull + Nuvama/GEX + NSE MCP + Screener :8776) is strictly your execution hand: it NEVER "
    "takes autonomous entries or profit-taking exits. Call `get_briefing` first during market hours "
    "to spot COILED_READY (pre-move compression near VWAP) and FLOW_BREAKOUT setups, use "
    "`inspect_symbol` to verify exact barriers/option chain/walls/GEX/friction, and use either "
    "`authorize_entry` (immediate fill with mandatory Option SL) or `arm_trigger` (wait for spot "
    "breakout with max_ask ceiling). Manage winners/losers actively via `manage_position` "
    "(TRAIL_SL, PARTIAL_BOOK, BOOK_PROFIT, EXIT) respecting ATR-scaled trailing cushions, "
    "exact-entry microstructure buffer, and 50% graduated SL steps (check `get_portfolio` trailing_guidance), "
    "or record discipline via `log_stand_aside`."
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
def get_trading_authority() -> str:
    """Returns authority contract, PAPER/LIVE venue, capital/risk caps, session clock, and Guardian rules."""
    return _run_silent(_active_cockpit().get_trading_authority)


@mcp.tool
def get_morning_prep(force_refresh_nse: bool = False) -> str:
    """Fetches Desk morning_intel + daily_regime, Varuma pre-market delivery leaders, NSE Open Bell, and Screener cache."""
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
    thesis: str = "",
) -> str:
    """
    Executes a Master-authorized single-leg or vertical debit-spread option trade.
    Validates session clock, drawdown halt, Desk collision, E-4 delivery ban, live ask/spread, and risk cap.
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
    thesis: str = "",
) -> str:
    """
    Arms a persistent Guardian spot-barrier trigger ('GTE' or 'LTE'). Fires via authorize_entry
    ONLY when spot crosses spot_trigger within max_ask_price / max_short_bid bounds before TTL expires.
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


if __name__ == "__main__":  # pragma: no cover
    mcp.run(transport="stdio", show_banner=False)
