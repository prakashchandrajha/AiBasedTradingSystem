"""
Spring Boot-style Dual-Mode Execution Broker Architecture for AI-Trading.
Provides a unified abstraction for order execution and position management:
- Mode "PAPER": Simulated fills at genuine real-time market marks, tracked in SQLite ledger.
- Mode "LIVE" : Real exchange orders submitted via Zerodha KiteConnect NFO API with dual-journaling.
Toggled seamlessly via strategy.yaml: external_cio_authority.target_venue = "PAPER" | "LIVE".
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import re
import threading
import time
from abc import ABC, abstractmethod
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:  # pragma: no cover
    IST = timezone.utc

from execution.analytics.greeks_gex import FrontierAnalyticsEngine, effective_dte_days
from execution.analytics.position_math import adverse_option_move_pts
from execution.data.live_kite_feed import LiveKiteFeed
from execution.trade.paper_ledger import AIPaperLedger
from execution.analytics.technical_lens import TechnicalLensEngine
from execution.core.trading_policy import TradingPolicy, get_trading_policy


def round_nse_tick(price: float, tick: float = 0.05) -> float:
    """Rounds a price to the nearest NSE NFO ₹0.05 option tick."""
    if price <= 0:
        return 0.05
    return max(0.05, round(round(price / tick) * tick, 2))


_TRADE_ACTION_LOCKS: Dict[str, threading.RLock] = {}
_TRADE_ACTION_LOCKS_GUARD = threading.Lock()
_TRADE_ACTION_LOCAL = threading.local()


@contextmanager
def trade_action_lock(db_path: Path | str, trade_id: Optional[int] = None) -> Iterator[None]:
    """Reentrant thread + cross-process lock per ledger DB (serializes Guardian, UI, monitor_resting_sl_l)."""
    del trade_id
    key = str(Path(db_path).resolve())
    with _TRADE_ACTION_LOCKS_GUARD:
        tlock = _TRADE_ACTION_LOCKS.get(key)
        if tlock is None:
            tlock = threading.RLock()
            _TRADE_ACTION_LOCKS[key] = tlock
    depths = getattr(_TRADE_ACTION_LOCAL, "depths", None)
    if depths is None:
        depths = {}
        _TRADE_ACTION_LOCAL.depths = depths
    lock_path = Path(f"{key}.trade.lock")
    with tlock:
        depth = int(depths.get(key, 0))
        if depth > 0:
            depths[key] = depth + 1
            try:
                yield
            finally:
                depths[key] = depth
            return
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            depths[key] = 1
            try:
                yield
            finally:
                depths.pop(key, None)
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def parse_option_strike(tradingsymbol: str) -> float:
    """Extracts numeric strike price from an NSE weekly/monthly option tradingsymbol."""
    sym = str(tradingsymbol or "").upper().strip()
    if not sym:
        return 0.0
    m_wk = re.search(
        r"^(?:NIFTYNXT50|SENSEX50|[A-Z0-9&-]*?[A-Z&-])\d{2}[1-9OND]\d{2}(\d+(?:\.\d+)?)(?:CE|PE)$",
        sym,
    )
    if m_wk:
        return float(m_wk.group(1))
    m_mo = re.search(
        r"^(?:NIFTYNXT50|SENSEX50|[A-Z0-9&-]*?[A-Z&-])\d{2}(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(\d+(?:\.\d+)?)(?:CE|PE)$",
        sym,
    )
    if m_mo:
        return float(m_mo.group(1))
    m_fall = re.search(r"(\d+(?:\.\d+)?)(?:CE|PE)$", sym)
    return float(m_fall.group(1)) if m_fall else 0.0


def _leg_spread_width(quote: Optional[Dict[str, Any]]) -> float:
    """Returns coherent bid-ask spread width for a single contract quote, else 0.0."""
    if not quote:
        return 0.0
    bid = float(quote.get("bid") or 0.0)
    ask = float(quote.get("ask") or 0.0)
    if ask >= bid > 0:
        return round(ask - bid, 2)
    return 0.0


def _spread_net_mark_from_quotes(
    long_q: Optional[Dict[str, Any]],
    short_q: Optional[Dict[str, Any]],
    fallback_net: float,
    fallback_short: float,
) -> Tuple[float, float]:
    """Computes live spread liquidation value (long_bid - short_ask) and short exit mark."""
    if not long_q or not short_q:
        return max(0.05, round(fallback_net, 2)), round(fallback_short, 2)

    long_bid = float(long_q.get("bid") or 0.0)
    long_ltp = float(long_q.get("ltp") or 0.0)
    long_exit = long_bid if long_bid > 0 else (float(long_q.get("mark") or 0.0) or long_ltp)

    short_ask = float(short_q.get("ask") or 0.0)
    short_ltp = float(short_q.get("ltp") or 0.0)
    short_exit = short_ask if short_ask > 0 else (float(short_q.get("mark") or 0.0) or short_ltp)

    # Non-empty exchange quotes with zero values reflect collapsed contracts, not feed loss.
    short_cost = short_exit if short_exit > 0 else 0.05
    return max(0.05, round(long_exit - short_cost, 2)), round(short_cost, 2)


def resolve_trade_mark_from_quotes(
    trade: Dict[str, Any],
    quotes: Optional[Dict[str, Dict[str, Any]]],
    last_known_marks: Optional[Dict[int, Tuple[float, Optional[float]]]] = None,
) -> Tuple[float, Optional[float]]:
    """
    Single source of truth for valuing an open single-leg or vertical-spread trade from quotes.
    Distinguishes missing/disconnected quotes (fallback to last known mark then entry) from present 0-bid quotes (₹0.05 floor).
    """
    q_map = quotes or {}
    entry_px = float(trade["entry_price"])
    tid = int(trade.get("trade_id") or 0)
    cached = (last_known_marks or {}).get(tid)
    fb_net = float(cached[0]) if (cached and float(cached[0]) > 0) else entry_px
    fb_short = (
        float(cached[1])
        if (cached and len(cached) > 1 and cached[1] is not None and float(cached[1]) > 0)
        else float(trade.get("short_entry_price") or 0.0)
    )
    long_sym = str(trade["symbol"])
    short_sym = trade.get("short_contract")
    if short_sym:
        return _spread_net_mark_from_quotes(
            q_map.get(long_sym),
            q_map.get(str(short_sym)),
            fallback_net=fb_net,
            fallback_short=fb_short,
        )
    q = q_map.get(long_sym)
    if q:
        raw_mark = float(q.get("mark") or q.get("bid") or q.get("ltp") or 0.0)
        return round(raw_mark if raw_mark > 0.0 else 0.05, 2), None
    return round(fb_net, 2), None


def emit_live_order_rejected_alert(
    broker_name: str,
    contract: str,
    error: Any,
    *,
    clock: Optional[Dict[str, Any]] = None,
    stage: str = "entry",
) -> None:
    """Appends a LIVE_ORDER_REJECTED alert to alerts.jsonl (fail-soft) for rejection-streak tracking."""
    now_ts: Optional[float] = None
    raw_ist = (clock or {}).get("now_ist") if isinstance(clock, dict) else None
    if raw_ist:
        try:
            dt = datetime.fromisoformat(str(raw_ist))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=IST)
            now_ts = dt.timestamp()
        except (TypeError, ValueError):
            now_ts = None
    try:
        from execution.cockpit.trader_cockpit import append_alert

        append_alert(
            "ERROR",
            "LIVE_ORDER_REJECTED",
            f"{broker_name} {stage} rejected for {contract}: {error}",
            {"broker": broker_name, "contract": contract, "stage": stage, "error": str(error)},
            now_ts=now_ts,
        )
    except Exception:
        pass


class BaseExecutionBroker(ABC):
    """Abstract Base Execution Broker (Spring Boot Service Interface equivalent)."""

    ledger: AIPaperLedger
    feed: LiveKiteFeed
    policy: TradingPolicy

    @abstractmethod
    def get_mode(self) -> str:
        """Returns the execution mode ('PAPER' or 'LIVE')."""
        raise NotImplementedError

    @abstractmethod
    def execute_entry(
        self,
        symbol: str,
        direction: str,
        contract: str,
        lots: int,
        lot_size: int,
        exec_px: float,
        sl: float,
        target: float,
        thesis: str,
        clock: Dict[str, Any],
        max_risk: float,
        ticket: float,
        spot_stop_loss: Optional[float] = None,
        short_contract: Optional[str] = None,
        short_exec_px: Optional[float] = None,
        prefetched_quotes: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Executes trade entry (1-leg naked or 2-leg vertical debit spread) and logs decision."""
        raise NotImplementedError

    @abstractmethod
    def execute_exit(
        self,
        trade: Dict[str, Any],
        mark: float,
        action: str,
        reason: str,
        regime: str,
        exit_lots: Optional[int] = None,
        new_sl: Optional[float] = None,
        short_mark: Optional[float] = None,
        new_spot_sl: Optional[float] = None,
        exit_ts: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Manages active position: exit, book profit, partial book, or trail SL."""
        raise NotImplementedError

    @abstractmethod
    def square_off_all(
        self,
        open_trades: List[Dict[str, Any]],
        live_quotes: Dict[str, Any],
        reason: str,
        exit_ts: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Executes mandatory EOD square-off across all open positions."""
        raise NotImplementedError

    # ------------------------------------------------------------------
    # Shared ATR-Scaled, Microstructure & Graduated Trailing Validation
    # ------------------------------------------------------------------
    def _resolve_spot_and_atr_15m(self, underlying: str) -> Tuple[float, float]:
        """Resolves live underlying spot price and genuine 15-minute ATR from feed/history."""
        sym = str(underlying or "").upper().strip()
        if hasattr(self.feed, "fetch_spot_atr_15m"):
            try:
                spot_px, atr_15m = self.feed.fetch_spot_atr_15m(sym)
                if atr_15m > 0:
                    return float(spot_px), float(atr_15m)
            except Exception:
                pass

        spot_px = 0.0
        try:
            spot_map = self.feed.fetch_spot_ltps([sym]) or {}
            spot_px = float(spot_map.get(sym) or 0.0)
        except Exception:
            spot_px = 0.0

        atr_15m = 0.0
        if hasattr(self.feed, "fetch_historical_5m_bars"):
            try:
                bars = self.feed.fetch_historical_5m_bars(sym, days=5) or []
                if bars:
                    closes = [float(b["close"]) for b in bars if b.get("close")]
                    highs = [float(b.get("high") or b["close"]) for b in bars if b.get("close")]
                    lows = [float(b.get("low") or b["close"]) for b in bars if b.get("close")]
                    timestamps = [str(b.get("date") or b.get("timestamp") or "") for b in bars if b.get("close")]
                    atr_15m = TechnicalLensEngine.calculate_atr_15m(
                        closes=closes, highs=highs, lows=lows, timestamps=timestamps, period=14
                    )
                    if spot_px <= 0 and closes:
                        spot_px = float(closes[-1])
            except Exception:
                atr_15m = 0.0

        if atr_15m <= 0 and spot_px > 0:
            atr_15m = round(spot_px * 0.0025, 2)
        return round(spot_px, 2), round(atr_15m, 2)

    def _estimate_effective_greeks(
        self,
        trade: Dict[str, Any],
        spot_px: float,
        quotes: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Live-IV Black-Scholes greeks for the position: |delta| of the net structure plus net gamma.

        Gamma matters for stop sizing, not just delta: 0.5 * Gamma * dS^2 is the same order as
        Delta * dS for an ATM or short-dated strike, so a delta-only "option ATR" understates the
        premium swing the stop has to survive.
        """
        long_sym = str(trade.get("symbol") or "").upper()
        short_sym = str(trade.get("short_contract") or "").upper() or None
        is_ce = "PE" not in str(trade.get("direction") or "CE").upper()
        opt_type = "CE" if is_ce else "PE"
        strike_long = parse_option_strike(long_sym)

        if spot_px <= 0 or strike_long <= 0:
            return {
                "delta_abs": 0.20 if short_sym else 0.50,
                "gamma": 0.0,
                "iv_long": 0.0,
                "strike_long": strike_long,
                "strike_short": None,
                "iv_short": 0.0,
                "dte_days": 2.0,
                "opt_type": opt_type,
            }

        dte_days = effective_dte_days(2.0)
        if hasattr(self.feed, "get_symbol_meta"):
            try:
                meta = self.feed.get_symbol_meta(str(trade.get("underlying") or "")) or {}
                if meta.get("dte_days") is not None:
                    dte_days = effective_dte_days(float(meta["dte_days"]))
            except Exception:
                pass

        q_map = quotes or {}
        lq = q_map.get(long_sym) or {}
        long_px = float(lq.get("mark") or lq.get("ltp") or lq.get("bid") or 0.0)
        if long_px <= 0.0 and not short_sym:
            long_px = float(trade.get("entry_price") or 0.0)
        iv_long = FrontierAnalyticsEngine.solve_effective_iv(
            market_price=long_px,
            spot=spot_px,
            strike=strike_long,
            dte=dte_days,
            option_type=opt_type,
            default_iv=0.14,
        )

        greeks_long = FrontierAnalyticsEngine.calculate_greeks(
            spot=spot_px, strike=strike_long, dte=dte_days, iv=iv_long
        )
        delta_long = abs(greeks_long.delta_call if is_ce else greeks_long.delta_put)

        if short_sym:
            strike_short = parse_option_strike(short_sym)
            if strike_short > 0:
                sq = q_map.get(short_sym) or {}
                short_px = float(sq.get("mark") or sq.get("ltp") or sq.get("ask") or trade.get("short_entry_price") or 0.0)
                iv_short = FrontierAnalyticsEngine.solve_effective_iv(
                    market_price=short_px,
                    spot=spot_px,
                    strike=strike_short,
                    dte=dte_days,
                    option_type=opt_type,
                    default_iv=iv_long,
                )
                greeks_short = FrontierAnalyticsEngine.calculate_greeks(
                    spot=spot_px, strike=strike_short, dte=dte_days, iv=iv_short
                )
                delta_short = abs(greeks_short.delta_call if is_ce else greeks_short.delta_put)
                return {
                    "delta_abs": round(max(0.05, min(0.95, abs(delta_long - delta_short))), 3),
                    "gamma": float(greeks_long.gamma - greeks_short.gamma),
                    "iv_long": float(iv_long),
                    "strike_long": strike_long,
                    "strike_short": strike_short,
                    "iv_short": float(iv_short),
                    "dte_days": float(dte_days),
                    "opt_type": opt_type,
                }
            return {
                "delta_abs": 0.20,
                "gamma": 0.0,
                "iv_long": float(iv_long),
                "strike_long": strike_long,
                "strike_short": None,
                "iv_short": 0.0,
                "dte_days": float(dte_days),
                "opt_type": opt_type,
            }

        return {
            "delta_abs": round(max(0.15, min(0.95, delta_long)), 3),
            "gamma": float(greeks_long.gamma),
            "iv_long": float(iv_long),
            "strike_long": strike_long,
            "strike_short": None,
            "iv_short": 0.0,
            "dte_days": float(dte_days),
            "opt_type": opt_type,
        }

    def _estimate_effective_delta(
        self,
        trade: Dict[str, Any],
        spot_px: float,
        quotes: Optional[Dict[str, Any]] = None,
    ) -> float:
        """Scalar |delta| kept for callers that only need the first-order exposure."""
        return float(self._estimate_effective_greeks(trade, spot_px, quotes=quotes).get("delta_abs", 0.5))

    def compute_trail_context(
        self,
        trade: Dict[str, Any],
        mark: float,
        quotes: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Computes live ATR cushion, bid-ask microstructure buffer, and 50% graduated trail bounds."""
        policy = getattr(self, "policy", None) or get_trading_policy()
        atr_mult = float(getattr(policy, "atr_trail_multiple", 1.25))
        step_frac = float(getattr(policy, "graduated_trail_max_step_pct", 0.50))
        spread_mult = float(getattr(policy, "microstructure_spread_multiple", 2.0))
        entry_floor_pct = float(getattr(policy, "microstructure_entry_floor_pct", 0.005))

        long_sym = str(trade.get("symbol") or "")
        short_sym = trade.get("short_contract")
        q_map = quotes
        if q_map is None and hasattr(self.feed, "fetch_contract_quotes"):
            try:
                syms = [long_sym] + ([short_sym] if short_sym else [])
                q_map = self.feed.fetch_contract_quotes(syms) or {}
            except Exception:
                q_map = {}
        q_map = q_map or {}

        spread_width = _leg_spread_width(q_map.get(long_sym))
        if short_sym:
            spread_width = round(spread_width + _leg_spread_width(q_map.get(short_sym)), 2)

        entry_px = float(trade.get("entry_price") or 0.0)
        current_sl = float(trade.get("stop_loss") or 0.0)
        underlying = str(trade.get("underlying") or "")

        spot_px, atr_15m = self._resolve_spot_and_atr_15m(underlying)
        greeks_ctx = self._estimate_effective_greeks(trade, spot_px, quotes=q_map)
        delta_eff = float(greeks_ctx.get("delta_abs", 0.5))
        gamma_eff = float(greeks_ctx.get("gamma") or 0.0)
        gamma_term = 0.0

        if atr_15m > 0:
            opt_move = adverse_option_move_pts(
                spot=spot_px,
                strike=float(greeks_ctx.get("strike_long") or 0.0),
                t_years=max(0.02, float(greeks_ctx.get("dte_days") or 2.0)) / 365.0,
                iv=float(greeks_ctx.get("iv_long") or 0.0),
                spot_move_pts=atr_15m,
                option_type=str(greeks_ctx.get("opt_type") or "CE"),
                delta_fallback=delta_eff,
                short_strike=greeks_ctx.get("strike_short"),
                short_iv=greeks_ctx.get("iv_short"),
            )
            gamma_term = opt_move - (atr_15m * delta_eff)
            option_atr_15m = round(max(spread_width, opt_move), 2)
        else:
            option_atr_15m = round(max(spread_width, entry_px * 0.05), 2)

        atr_cushion = round(max(atr_mult * option_atr_15m, spread_width * spread_mult), 2)
        raw_micro_buf = max(spread_width * spread_mult, entry_px * entry_floor_pct, 0.10)
        # Bound microstructure zone at 5% of entry so wide synthetic/vertical spreads do not deadlock
        min_breakeven_buffer = round(min(raw_micro_buf, max(0.10, entry_px * 0.05)), 2) if entry_px > 0 else 0.10

        if mark > current_sl:
            raw_step = current_sl + (mark - current_sl) * step_frac
            max_trail_step = round_nse_tick(raw_step)
        else:
            raw_step = current_sl
            max_trail_step = current_sl

        chandelier_max_sl = round_nse_tick(max(0.05, mark - atr_cushion)) if mark > atr_cushion else 0.05
        entry_zone_low = round_nse_tick(max(0.05, entry_px - min_breakeven_buffer)) if entry_px > 0 else 0.0
        entry_zone_high = round_nse_tick(entry_px + min_breakeven_buffer) if entry_px > 0 else 0.0
        breakeven_unlocked = bool(entry_px > 0 and (mark - entry_px) >= atr_cushion)

        safe_max_trail_sl: Optional[float] = None
        if mark > current_sl and chandelier_max_sl > current_sl and max_trail_step > current_sl:
            cand = round_nse_tick(min(chandelier_max_sl, max_trail_step))
            if entry_px > 0 and not breakeven_unlocked and cand >= entry_zone_low:
                cand = round_nse_tick(max(0.05, entry_zone_low - 0.05))
            if entry_px > 0 and entry_zone_low <= cand < entry_zone_high:
                cand = round_nse_tick(max(0.05, entry_zone_low - 0.05))
            if current_sl < cand < mark:
                safe_max_trail_sl = cand

        is_ce_ctx = "PE" not in str(trade.get("direction") or "CE").upper()
        spot_atr_floor = round(0.75 * atr_15m, 2) if atr_15m > 0 else 0.0
        safe_max_spot_sl: Optional[float] = None
        if spot_px > 0 and spot_atr_floor > 0:
            raw_spot_safe = (spot_px - spot_atr_floor) if is_ce_ctx else (spot_px + spot_atr_floor)
            if raw_spot_safe > 0:
                safe_max_spot_sl = round(raw_spot_safe, 2)

        return {
            "spot_price": spot_px,
            "atr_15m": atr_15m,
            "atr_trail_multiple": atr_mult,
            "graduated_step_pct": step_frac,
            "delta_eff": delta_eff,
            "gamma_eff": round(gamma_eff, 6),
            "gamma_contribution_pts": round(gamma_term, 3),
            "spread_width": spread_width,
            "option_atr_15m": option_atr_15m,
            "atr_cushion": atr_cushion,
            "min_breakeven_buffer": min_breakeven_buffer,
            "entry_avoid_band": [entry_zone_low, entry_zone_high],
            "raw_max_trail_step": round(raw_step, 4),
            "max_trail_step": max_trail_step,
            "chandelier_max_sl": chandelier_max_sl,
            "safe_max_trail_sl": safe_max_trail_sl,
            "spot_atr_floor": spot_atr_floor,
            "safe_max_spot_sl": safe_max_spot_sl,
            "breakeven_unlocked": breakeven_unlocked,
            "required_breakeven_mark": round_nse_tick(entry_px + atr_cushion) if entry_px > 0 else None,
        }

    def _validate_and_execute_trail(
        self,
        trade: Dict[str, Any],
        mark: float,
        reason: str,
        regime: str,
        venue_label: str,
        new_sl: Optional[float] = None,
        new_spot_sl: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Unified TRAIL_SL validator & executor shared identically across PAPER and LIVE brokers."""
        if new_sl is None and new_spot_sl is None:
            return {"status": "REJECTED", "reason": "INVALID_TRAIL_SL: must provide new_sl or new_spot_sl"}

        trade_id = int(trade["trade_id"])
        contract = str(trade["symbol"])
        underlying = str(trade["underlying"]).upper()
        entry_px = float(trade.get("entry_price") or 0.0)
        current_sl = float(trade.get("stop_loss") or 0.0)
        old_spot_sl = trade.get("spot_stop_loss")
        is_ce = "PE" not in str(trade.get("direction") or "CE").upper()
        force_override = "FORCE" in str(reason or "").upper()

        ctx = self.compute_trail_context(trade, mark)

        if new_spot_sl is not None:
            s_new = float(new_spot_sl)
            spot_px = float(ctx.get("spot_price") or 0.0)
            if spot_px > 0:
                if is_ce and s_new >= spot_px:
                    return {"status": "REJECTED", "reason": f"INVALID_SPOT_SL: CE spot SL ₹{s_new:.2f} >= live spot ₹{spot_px:.2f}"}
                if (not is_ce) and s_new <= spot_px:
                    return {"status": "REJECTED", "reason": f"INVALID_SPOT_SL: PE spot SL ₹{s_new:.2f} <= live spot ₹{spot_px:.2f}"}
            if old_spot_sl is not None and not force_override:
                s_old = float(old_spot_sl)
                if is_ce and s_new <= s_old:
                    return {"status": "REJECTED", "reason": f"INVALID_SPOT_SL: CE spot SL ₹{s_new:.2f} <= current ₹{s_old:.2f} (must tighten upward)"}
                if (not is_ce) and s_new >= s_old:
                    return {"status": "REJECTED", "reason": f"INVALID_SPOT_SL: PE spot SL ₹{s_new:.2f} >= current ₹{s_old:.2f} (must tighten downward)"}
            # Guard spot SL against choking inside 0.75x 15m spot noise before +15% / ATR-cushion unlock (#24 MFSL prevention).
            spot_floor = float(ctx.get("spot_atr_floor") or 0.0)
            profit_unlocked = bool(ctx.get("breakeven_unlocked") or (entry_px > 0 and mark >= entry_px * 1.15))
            if (not force_override) and (not profit_unlocked) and spot_px > 0 and spot_floor > 0:
                spot_gap = abs(spot_px - s_new)
                if spot_gap < (spot_floor - 0.025):
                    safe_spot = ctx.get("safe_max_spot_sl")
                    spot_hint = f" Safe max spot SL right now is ₹{safe_spot:.2f}." if safe_spot is not None else ""
                    return {
                        "status": "REJECTED",
                        "reason": (
                            f"ATR_CHANDELIER_VETO: Spot SL gap (₹{spot_gap:.2f}) is inside "
                            f"0.75× 15m Spot ATR noise floor (₹{spot_floor:.2f}; 15m_ATR={ctx['atr_15m']:.2f}).{spot_hint}"
                        ),
                        "trail_context": ctx,
                    }

        if new_sl is not None:
            sl_req = float(new_sl)
            if sl_req <= current_sl:
                return {"status": "REJECTED", "reason": f"INVALID_TRAIL_SL:{sl_req:.2f} <= {current_sl:.2f}"}
            if mark > 0 and sl_req >= mark:
                return {"status": "REJECTED", "reason": f"INVALID_TRAIL_SL:₹{sl_req:.2f} >= live mark ₹{mark:.2f} (instant stop-out)"}

            if not force_override:
                atr_cushion = float(ctx["atr_cushion"])
                atr_mult = float(ctx["atr_trail_multiple"])
                step_pct_label = int(round(float(ctx["graduated_step_pct"]) * 100))
                min_buf = float(ctx["min_breakeven_buffer"])
                low_b, high_b = float(ctx["entry_avoid_band"][0]), float(ctx["entry_avoid_band"][1])
                safe_max = ctx["safe_max_trail_sl"]
                safe_hint = f" Max safe option SL right now is ₹{safe_max:.2f}." if safe_max is not None else " Trail 'new_spot_sl' instead."

                # 1. ATR-scaled breakeven unlock (replaces fixed 20% threshold)
                if entry_px > 0 and sl_req >= (low_b - 1e-6) and not ctx["breakeven_unlocked"]:
                    return {
                        "status": "REJECTED",
                        "reason": (
                            f"ATR_BREAKEVEN_VETO: Option profit ₹{max(0.0, mark - entry_px):.2f} is below "
                            f"{atr_mult:.2f}× 15m Option ATR cushion (₹{atr_cushion:.2f}; 15m_ATR={ctx['atr_15m']:.2f}, Δ={ctx['delta_eff']:.2f}). "
                            f"Wait until mark >= ₹{ctx['required_breakeven_mark']:.2f} before moving SL into entry zone.{safe_hint}"
                        ),
                        "trail_context": ctx,
                    }

                # 2. ATR Chandelier cushion below live mark
                if (mark - sl_req) < (atr_cushion - 0.025):
                    return {
                        "status": "REJECTED",
                        "reason": (
                            f"ATR_CHANDELIER_VETO: Gap below mark (₹{mark - sl_req:.2f}) is inside "
                            f"{atr_mult:.2f}× 15m Option ATR noise floor (₹{atr_cushion:.2f}; 15m_ATR={ctx['atr_15m']:.2f}, Δ={ctx['delta_eff']:.2f})."
                            f"{safe_hint}"
                        ),
                        "trail_context": ctx,
                    }

                # 3. Graduated trailing (at most 50% of current_SL -> mark gap in one step)
                if mark > current_sl and sl_req > (float(ctx["raw_max_trail_step"]) + 0.025):
                    return {
                        "status": "REJECTED",
                        "reason": (
                            f"GRADUATED_TRAIL_VETO: Proposed SL ₹{sl_req:.2f} closes >{step_pct_label}% of (mark ₹{mark:.2f} - SL ₹{current_sl:.2f}) "
                            f"in one jump (max step ₹{ctx['max_trail_step']:.2f}).{safe_hint}"
                        ),
                        "trail_context": ctx,
                    }

                # 4. Microstructure exact-entry dead-zone guard
                if entry_px > 0 and (low_b - 1e-6) <= sl_req < (high_b - 1e-6):
                    pre_entry = round_nse_tick(max(0.05, low_b - 0.05))
                    return {
                        "status": "REJECTED",
                        "reason": (
                            f"MICROSTRUCTURE_ENTRY_VETO: Trailing SL ₹{sl_req:.2f} lands in exact-entry spread/bounce zone "
                            f"[₹{low_b:.2f}, ₹{high_b:.2f}) (buffer=₹{min_buf:.2f}, spread=₹{ctx['spread_width']:.2f}). "
                            f"Keep SL <= ₹{pre_entry:.2f} or lock net profit >= ₹{high_b:.2f}."
                        ),
                        "trail_context": ctx,
                    }

        ok = self.ledger.update_stop_loss(
            trade_id,
            new_stop_loss=round(float(new_sl), 2) if new_sl is not None else None,
            new_spot_stop_loss=round(float(new_spot_sl), 2) if new_spot_sl is not None else None,
        )
        if not ok:
            return {"status": "ERROR", "reason": "TRAIL_UPDATE_FAILED"}

        trail_desc = []
        if new_sl is not None:
            trail_desc.append(f"Option SL ₹{current_sl} -> ₹{float(new_sl):.2f}")
        if new_spot_sl is not None:
            trail_desc.append(f"Spot SL ₹{old_spot_sl} -> ₹{float(new_spot_sl):.2f}")
        self.ledger.log_cio_decision(
            action="TRAIL_SL",
            trade_id=trade_id,
            underlying=underlying,
            contract=contract,
            regime=regime,
            reasoning=f"Trailed {', '.join(trail_desc)}: {reason}",
            context={
                "old_sl": current_sl,
                "new_sl": new_sl,
                "old_spot_sl": old_spot_sl,
                "new_spot_sl": new_spot_sl,
                "mark": mark,
                "venue": venue_label,
                "force_override": force_override,
                "atr_15m": ctx["atr_15m"],
                "option_atr_15m": ctx["option_atr_15m"],
                "spread_width": ctx["spread_width"],
                "max_trail_step": ctx["max_trail_step"],
            },
        )
        out: Dict[str, Any] = {
            "status": "SL_UPDATED",
            "trade_id": trade_id,
            "new_sl": round(float(new_sl), 2) if new_sl is not None else None,
            "new_spot_sl": round(float(new_spot_sl), 2) if new_spot_sl is not None else None,
            "mark": mark,
            "trail_context": ctx,
        }
        if venue_label == "LIVE":
            out["venue"] = "LIVE"
        return out

    def _apply_partial_runner_sl(
        self,
        trade: Dict[str, Any],
        res: Dict[str, Any],
        new_sl: Optional[float],
        new_spot_sl: Optional[float],
    ) -> None:
        """Updates remaining runner stop loss (option and/or spot) cleanly after a partial book."""
        trade_id = int(trade["trade_id"])
        sl_upd = (
            round_nse_tick(float(new_sl))
            if (new_sl is not None and round_nse_tick(float(new_sl)) > float(trade["stop_loss"]))
            else None
        )
        spot_upd: Optional[float] = None
        if new_spot_sl is not None:
            cand_spot = round(float(new_spot_sl), 2)
            old_spot = trade.get("spot_stop_loss")
            d_str = str(trade.get("direction") or "").upper()
            is_pe = "PE" in d_str
            if old_spot is None or float(old_spot) <= 0.0:
                spot_upd = cand_spot
            elif (not is_pe and cand_spot > float(old_spot)) or (is_pe and cand_spot < float(old_spot)):
                spot_upd = cand_spot
        if sl_upd is not None or spot_upd is not None:
            self.ledger.update_stop_loss(trade_id, new_stop_loss=sl_upd, new_spot_stop_loss=spot_upd)
            if sl_upd is not None:
                res["runner_new_sl"] = sl_upd
            if spot_upd is not None:
                res["runner_new_spot_sl"] = spot_upd


def _simulate_depth_walk_px(
    quote_row: Optional[Dict[str, Any]],
    side: str,
    quantity: int,
    fallback_px: float,
) -> float:
    """Computes book-walked fill VWAP when 5/20-level order depth is available."""
    if not isinstance(quote_row, dict) or quantity <= 0:
        return round(float(fallback_px), 2)
    is_buy = str(side or "").upper().startswith("BUY")
    levels: List[Any] = []
    depth = quote_row.get("depth")
    if isinstance(depth, dict):
        levels = list(depth.get("sell" if is_buy else "buy") or [])
    if not levels:
        levels = list(quote_row.get("asks" if is_buy else "bids") or [])
    if not levels:
        levels = list(quote_row.get("ask_depth" if is_buy else "bid_depth") or [])
    valid: List[Tuple[float, int]] = []
    for lv in levels:
        if isinstance(lv, dict):
            px = float(lv.get("price") or lv.get("px") or 0.0)
            q = int(lv.get("quantity") or lv.get("qty") or 0)
        elif isinstance(lv, (list, tuple)) and len(lv) >= 2:
            px = float(lv[0] or 0.0)
            q = int(lv[1] or 0)
        else:
            continue
        if px > 0.0 and q > 0:
            valid.append((px, q))
    if not valid or len(valid) <= 1 or quantity <= valid[0][1]:
        return round(float(fallback_px), 2)
    rem = int(quantity)
    cost = 0.0
    filled = 0
    last_px = valid[-1][0]
    for px, q in valid:
        take = min(rem, q)
        cost += take * px
        filled += take
        rem -= take
        last_px = px
        if rem <= 0:
            break
    if rem > 0:
        cost += rem * last_px
        filled += rem
    return round_nse_tick(cost / max(1, filled))


class PaperExecutionBroker(BaseExecutionBroker):
    """
    Paper Trading Broker Implementation.
    Fills at genuine live market quotes (walking L2/20-level depth when attached), tracking PnL and statutory taxes in SQLite.
    """

    is_paper_broker: bool = True

    def __init__(
        self,
        ledger: Optional[AIPaperLedger] = None,
        feed: Optional[LiveKiteFeed] = None,
        policy: Optional[TradingPolicy] = None,
    ) -> None:
        self.ledger = ledger or AIPaperLedger()
        self.feed = feed or LiveKiteFeed()
        self.policy = policy or get_trading_policy()

    def get_mode(self) -> str:
        return "PAPER"

    def execute_entry(
        self,
        symbol: str,
        direction: str,
        contract: str,
        lots: int,
        lot_size: int,
        exec_px: float,
        sl: float,
        target: float,
        thesis: str,
        clock: Dict[str, Any],
        max_risk: float,
        ticket: float,
        spot_stop_loss: Optional[float] = None,
        short_contract: Optional[str] = None,
        short_exec_px: Optional[float] = None,
        prefetched_quotes: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        qty = lots * lot_size
        fill_px = float(exec_px)
        short_entry = round(float(short_exec_px), 2) if (short_contract and short_exec_px is not None) else None
        syms = [contract] + ([short_contract] if short_contract else [])
        has_prefetched = bool(prefetched_quotes and all(s in prefetched_quotes for s in syms))
        if has_prefetched or hasattr(self.feed, "fetch_contract_quotes"):
            try:
                qmap = (
                    prefetched_quotes
                    if (has_prefetched and prefetched_quotes is not None)
                    else (self.feed.fetch_contract_quotes(syms) or {})
                )
                if short_contract and short_entry is not None:
                    long_base = float(exec_px) + short_entry
                    long_fill = _simulate_depth_walk_px(qmap.get(contract), "BUY", qty, long_base)
                    short_fill = _simulate_depth_walk_px(qmap.get(short_contract), "SELL", qty, short_entry)
                    fill_px = max(0.05, round(long_fill - short_fill, 2))
                    short_entry = round(short_fill, 2)
                else:
                    fill_px = _simulate_depth_walk_px(qmap.get(contract), "BUY", qty, exec_px)
            except Exception:
                fill_px = float(exec_px)
        exec_px = fill_px
        tid = self.ledger.open_trade(
            underlying=symbol,
            symbol=contract,
            direction=direction,
            entry_price=round(exec_px, 2),
            stop_loss=round(sl, 2),
            target=round(target, 2),
            lots=lots,
            lot_size=lot_size,
            thesis=thesis,
            source_tag="LIVE_KITE",
            spot_stop_loss=spot_stop_loss,
            short_contract=short_contract,
            short_entry_price=short_entry,
            # The session clock, not the machine clock: the 2-loss 30-min cooldown and
            # the EOD review group trades by the session calendar (replay-safe).
            entry_ts=(clock or {}).get("now_ist"),
        )
        self.ledger.log_cio_decision(
            action="ENTER",
            trade_id=tid,
            underlying=symbol,
            contract=contract,
            regime=clock.get("expiry_regime", "NORMAL_DAY"),
            reasoning=thesis,
            context={
                "venue": "PAPER",
                "entry": round(exec_px, 2),
                "sl": round(sl, 2),
                "target": round(target, 2),
                "spot_stop_loss": spot_stop_loss,
                "short_contract": short_contract,
                "short_entry_price": short_entry,
                "lots": lots,
                "qty": qty,
                "risk_inr": round(max_risk, 2),
            },
        )
        out: Dict[str, Any] = {
            "status": "OPENED_TRADE",
            "venue": "PAPER",
            "trade_id": tid,
            "contract": contract,
            "entry_price": round(exec_px, 2),
            "sl": round(sl, 2),
            "target": round(target, 2),
            "lots": lots,
            "quantity": qty,
            "ticket_inr": round(ticket, 2),
            "max_risk_inr": round(max_risk, 2),
        }
        if short_contract:
            out["short_contract"] = short_contract
            out["short_entry_price"] = short_entry
        if spot_stop_loss is not None:
            out["spot_stop_loss"] = spot_stop_loss
        return out

    def execute_exit(
        self,
        trade: Dict[str, Any],
        mark: float,
        action: str,
        reason: str,
        regime: str,
        exit_lots: Optional[int] = None,
        new_sl: Optional[float] = None,
        short_mark: Optional[float] = None,
        new_spot_sl: Optional[float] = None,
        exit_ts: Optional[str] = None,
    ) -> Dict[str, Any]:
        trade_id = int(trade["trade_id"])
        act = action.upper()
        with trade_action_lock(self.ledger.db_path, trade_id):
            if hasattr(self.ledger, "get_open_trades"):
                open_now = next(
                    (t for t in self.ledger.get_open_trades() if int(t["trade_id"]) == trade_id),
                    None,
                )
                if not open_now:
                    return {"status": "ERROR", "reason": "OPEN_TRADE_NOT_FOUND"}
                trade = dict(open_now)
            contract = trade["symbol"]

            if act == "TRAIL_SL":
                return self._validate_and_execute_trail(
                    trade=trade,
                    mark=mark,
                    reason=reason,
                    regime=regime,
                    venue_label="PAPER",
                    new_sl=new_sl,
                    new_spot_sl=new_spot_sl,
                )

            if act == "PARTIAL_BOOK":
                open_lots = max(1, int(trade["lots"]))
                book_lots = int(exit_lots or max(1, open_lots // 2))
                is_full_close = book_lots >= open_lots
                res = self.ledger.partial_close_trade(
                    trade_id,
                    book_lots,
                    mark,
                    exit_reason=f"CIO_PARTIAL_BOOK:{reason[:40]}",
                    short_exit_price=short_mark,
                    exit_ts=exit_ts,
                )
                if res and not is_full_close and (new_sl is not None or new_spot_sl is not None):
                    self._apply_partial_runner_sl(trade, res, new_sl, new_spot_sl)
                if res:
                    self.ledger.log_cio_decision(
                        action="EXIT" if is_full_close else "PARTIAL_BOOK",
                        trade_id=trade_id,
                        underlying=trade["underlying"],
                        contract=contract,
                        regime=regime,
                        reasoning=reason,
                        context={**res, "venue": "PAPER"},
                    )
                if not res:
                    return {"status": "ERROR", "reason": "PARTIAL_BOOK_FAILED"}
                return {"status": "CLOSED" if is_full_close else "PARTIAL_BOOKED", "venue": "PAPER", **res}

            if act in ("BOOK_PROFIT", "EXIT"):
                reason_tag = reason if reason.startswith(("GUARDIAN_", "HARD_EOD_", "HARD_E5_", "STOP_LOSS_")) else f"CIO_{act}"
                res = self.ledger.close_trade(
                    trade_id,
                    mark,
                    exit_reason=reason_tag,
                    short_exit_price=short_mark,
                    exit_ts=exit_ts,
                )
                if res:
                    self.ledger.log_cio_decision(
                        action=act, trade_id=trade_id, underlying=trade["underlying"],
                        contract=contract, regime=regime, reasoning=reason, context={**res, "venue": "PAPER"},
                    )
                return {"status": "CLOSED", "venue": "PAPER", "reason": reason, **res} if res else {"status": "ERROR", "reason": "CLOSE_FAILED"}

            return {"status": "ERROR", "reason": f"UNSUPPORTED_ACTION:{act}"}

    def square_off_all(
        self,
        open_trades: List[Dict[str, Any]],
        live_quotes: Dict[str, Any],
        reason: str,
        last_known_marks: Optional[Dict[int, Tuple[float, Optional[float]]]] = None,
        exit_ts: Optional[str] = None,
    ) -> Dict[str, Any]:
        closed_count = 0
        total_realized_net = 0.0
        total_friction = 0.0
        fallback_trades: List[int] = []

        for t in open_trades:
            tid = t["trade_id"]
            sym = t["symbol"]
            mark, short_exit = resolve_trade_mark_from_quotes(t, live_quotes, last_known_marks=last_known_marks)
            if not live_quotes.get(sym):
                fallback_trades.append(int(tid))
                print(f" ⚠️ [PAPER RESILIENCE] Live quote missing for #{tid} ({sym}); squaring off at fallback mark ₹{mark:.2f}.")
            res = self.ledger.close_trade(tid, mark, reason, short_exit_price=short_exit, exit_ts=exit_ts)

            total_friction += res.get("friction", 0.0)
            total_realized_net += res.get("net_pnl", 0.0)
            closed_count += 1

        return {
            "status": "ALL_SQUARED_OFF",
            "venue": "PAPER",
            "closed_count": closed_count,
            "failed_count": 0,
            "total_realized_net": total_realized_net,
            "total_friction": total_friction,
            "fallback_trades": fallback_trades,
        }


_LPP_ERR_PAT = re.compile(r"(17070|2231|\bLPP\b|LIMIT PRICE PROTECTION|PRICE\s+BAND|OUTSIDE\s+.*RANGE)", re.I)


class ComplianceGuard:
    """
    NSE / SEBI retail execution guardrails:
      1. Rate limiter capped safely below 10 orders/sec (default 8.0 OPS sliding 1s window).
      2. Dynamic Limit Price Protection (LPP) band clamping around reference price.
      3. Error 17070 / LPP rejection detection for one-shot emergency exit recovery.
    """

    def __init__(
        self,
        max_ops_per_sec: float = 8.0,
        lpp_pct: float = 0.20,
        lpp_min_pts: float = 20.0,
        clock_fn: Optional[Callable[[], float]] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
    ) -> None:
        self.max_ops_per_sec = max(1, int(max_ops_per_sec))
        self.lpp_pct = max(0.01, float(lpp_pct))
        self.lpp_min_pts = max(1.0, float(lpp_min_pts))
        self._clock = clock_fn or time.monotonic
        self._sleep = sleep_fn or time.sleep
        self._lock = threading.Lock()
        self._timestamps: deque = deque()
        self.total_orders: int = 0
        self.throttled_count: int = 0
        self.lpp_clamps: int = 0
        self.lpp_recoveries: int = 0

    def acquire(self) -> float:
        """Reserve one order slot in the 1s sliding window; returns seconds waited."""
        waited = 0.0
        with self._lock:
            while True:
                now = float(self._clock())
                cutoff = now - 1.0
                while self._timestamps and self._timestamps[0] <= cutoff:
                    self._timestamps.popleft()
                if len(self._timestamps) < self.max_ops_per_sec:
                    self._timestamps.append(now)
                    self.total_orders += 1
                    return waited
                wait_s = max(0.005, (self._timestamps[0] + 1.001) - now)
                self.throttled_count += 1
                self._sleep(wait_s)
                waited += wait_s

    def nse_lpp_band(self, ref_price: float) -> Tuple[float, float]:
        """Conservative NSE option LPP protection band around `ref_price`."""
        ref = float(ref_price or 0.0)
        if ref <= 0.0:
            return (0.05, 0.05)
        width = max(ref * self.lpp_pct, self.lpp_min_pts)
        low = round_nse_tick(max(0.05, ref - width))
        high = round_nse_tick(ref + width)
        return (low, high)

    @staticmethod
    def nse_option_lpp_band(ref_30s: float) -> Tuple[float, float]:
        """Exchange-exact NSE F&O option LPP band (±₹20 if Ref <= ₹50, else ±40% of Ref_30s)."""
        ref = float(ref_30s or 0.0)
        if ref <= 0.0:
            return (0.05, 0.05)
        width = 20.0 if ref <= 50.0 else (ref * 0.40)
        low = round_nse_tick(max(0.05, ref - width))
        high = round_nse_tick(ref + width)
        return (low, high)

    def clamp_limit_price(self, limit_px: float, ref_price: float, trans_type: str) -> float:
        """Clamp limit order price inside the NSE LPP band."""
        px = round_nse_tick(limit_px)
        if float(ref_price or 0.0) <= 0.0:
            return px
        low, high = self.nse_lpp_band(ref_price)
        clamped = min(high, max(low, px))
        if abs(clamped - px) > 1e-6:
            self.lpp_clamps += 1
        return clamped

    @staticmethod
    def is_lpp_rejection(message: Any) -> bool:
        return bool(_LPP_ERR_PAT.search(str(message or "")))


class LiveKiteExecutionBroker(BaseExecutionBroker):
    """
    Live Real-Money Execution Broker via Zerodha KiteConnect NFO API.
    - Uses SEBI hedge-first sequencing on 2-leg vertical spreads (BUY long -> SELL short on entry;
      BUY short -> SELL long on exit) so ₹50k capital receives full hedge margin benefit.
    - Places Marketable Limit orders with 2% protection rounded to ₹0.05 tick instead of raw MARKET orders.
    - Enforces <10 OPS throttling, LPP band clamping, Error 17070 exit recovery, and anti-short safety lock.
    - WARNING: Does NOT place resting exchange `SL-L` catastrophe stop orders (`supports_exchange_sl_l=False`);
      single-leg stops rely on software Guardian polling unless `LiveDhanExecutionBroker` is used.
    """

    supports_exchange_sl_l: bool = False

    def __init__(
        self,
        ledger: Optional[AIPaperLedger] = None,
        feed: Optional[LiveKiteFeed] = None,
        policy: Optional[TradingPolicy] = None,
        compliance: Optional[ComplianceGuard] = None,
    ) -> None:
        self.ledger = ledger or AIPaperLedger()
        self.feed = feed or LiveKiteFeed()
        self.policy = policy or get_trading_policy()
        self.compliance = compliance or ComplianceGuard(
            max_ops_per_sec=float(getattr(self.policy, "max_ops_per_sec", 8.0))
        )

    def get_mode(self) -> str:
        return "LIVE"

    def _get_kite(self):
        kite = self.feed._ensure_kite()
        if not kite:
            raise RuntimeError(f"Live KiteConnect initialization failed: {self.feed._kite_init_error or 'No active session'}")
        return kite

    def _resolve_product(self, kite: Any) -> Any:
        pref = getattr(self.policy, "exchange_product", "NRML").upper()
        if pref == "NRML":
            return getattr(kite, "PRODUCT_NRML", getattr(kite, "PRODUCT_MIS", "NRML"))
        return getattr(kite, "PRODUCT_MIS", "MIS")

    def _submit_and_confirm(
        self, kite: Any, kwargs: Dict[str, Any], ref_price: float
    ) -> Tuple[str, Optional[float]]:
        """Rate-limit, submit one exchange order, and poll order_history for confirmation."""
        self.compliance.acquire()
        order_id = str(kite.place_order(**kwargs))
        fill_px: Optional[float] = round(ref_price, 2) if ref_price > 0 else None
        if hasattr(kite, "order_history"):
            for _ in range(3):
                try:
                    hist = kite.order_history(order_id) or []
                    latest = hist[-1] if hist else {}
                    status = str(latest.get("status") or "").upper()
                    avg_p = float(latest.get("average_price") or 0.0)
                    if status == "COMPLETE" and avg_p > 0:
                        fill_px = round(avg_p, 2)
                        break
                    if status in ("REJECTED", "CANCELLED"):
                        reason = latest.get("status_message") or status
                        raise RuntimeError(f"Exchange order {order_id} {status}: {reason}")
                except RuntimeError:
                    raise
                except Exception:
                    pass
                time.sleep(0.15)
        return order_id, fill_px

    def _place_protected_order(
        self,
        kite: Any,
        tradingsymbol: str,
        trans_type: str,
        quantity: int,
        ref_price: float = 0.0,
        slippage_pct: float = 0.02,
        allow_market_exit_recovery: bool = True,
    ) -> Tuple[str, Optional[float]]:
        """
        Places an LPP-clamped Marketable Limit order (rounded to ₹0.05 NSE tick) when
        ref_price is known, falling back to MARKET when ref_price <= 0 or when a SELL exit
        encounters an NSE Error 17070 / LPP band rejection.
        """
        product = self._resolve_product(kite)
        kwargs: Dict[str, Any] = {
            "variety": kite.VARIETY_REGULAR,
            "exchange": kite.EXCHANGE_NFO,
            "tradingsymbol": tradingsymbol,
            "transaction_type": trans_type,
            "quantity": int(quantity),
            "product": product,
        }
        has_limit = ref_price > 0 and hasattr(kite, "ORDER_TYPE_LIMIT")
        if has_limit:
            if trans_type == "BUY":
                raw_limit = round_nse_tick(ref_price * (1.0 + slippage_pct))
            else:
                raw_limit = round_nse_tick(max(0.05, ref_price * (1.0 - slippage_pct)))
            kwargs["order_type"] = kite.ORDER_TYPE_LIMIT
            kwargs["price"] = self.compliance.clamp_limit_price(raw_limit, ref_price, trans_type)
        else:
            kwargs["order_type"] = kite.ORDER_TYPE_MARKET

        try:
            return self._submit_and_confirm(kite, kwargs, ref_price)
        except Exception as exc:
            can_recover = (
                has_limit
                and str(trans_type).upper() == "SELL"
                and allow_market_exit_recovery
                and hasattr(kite, "ORDER_TYPE_MARKET")
                and self.compliance.is_lpp_rejection(exc)
            )
            if not can_recover:
                raise
            self.compliance.lpp_recoveries += 1
            mkt_kwargs = {k: v for k, v in kwargs.items() if k != "price"}
            mkt_kwargs["order_type"] = kite.ORDER_TYPE_MARKET
            return self._submit_and_confirm(kite, mkt_kwargs, ref_price)

    @staticmethod
    def _clamp_live_exit_qty(kite: Any, contract: str, desired_qty: int, expected_side: str = "LONG") -> int:
        """Prevents accidental reverse short/long positions by checking live net holdings when available."""
        if not hasattr(kite, "positions"):
            return desired_qty
        try:
            pos_payload = kite.positions() or {}
            net_rows = pos_payload.get("net") or []
            total_q = 0
            matched = False
            for row in net_rows:
                if str(row.get("tradingsymbol") or "").upper() == contract.upper():
                    matched = True
                    total_q += int(row.get("quantity") or 0)
            if matched:
                if expected_side == "LONG":
                    return max(0, min(desired_qty, total_q)) if total_q > 0 else 0
                return max(0, min(desired_qty, abs(total_q))) if total_q < 0 else 0
        except Exception:
            pass
        return desired_qty

    def execute_entry(
        self,
        symbol: str,
        direction: str,
        contract: str,
        lots: int,
        lot_size: int,
        exec_px: float,
        sl: float,
        target: float,
        thesis: str,
        clock: Dict[str, Any],
        max_risk: float,
        ticket: float,
        spot_stop_loss: Optional[float] = None,
        short_contract: Optional[str] = None,
        short_exec_px: Optional[float] = None,
        prefetched_quotes: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        # ------------------------------------------------------------------
        # Spread legging protocol (ai-docs/04_execution_failures.md)
        #  1. The long protective leg is ALWAYS first (never the short leg).
        #  2. The hedge leg is a marketable limit inside the LPP band, re-priced at most
        #     `spread_legging_chase_steps` times inside `spread_legging_window_seconds`.
        #  3. Not fully filled in that window: cancel the remainder, unwind the first leg,
        #     and require reconciliation before any new entry.
        #  4. A partial hedge is matched by unwinding the unmatched long quantity.
        # ------------------------------------------------------------------
        kite = self._get_kite()
        qty = lots * lot_size
        d_norm = str(direction or "").upper().strip()
        trans_type = "SELL" if d_norm.startswith("SELL") or d_norm == "SHORT" else "BUY"

        if short_contract:
            short_ref = float(short_exec_px or 0.0)
            long_ref = round(exec_px + short_ref, 2) if short_ref > 0 else exec_px
            # Step 1: BUY protective Long leg FIRST so SEBI grants hedge margin on Step 2
            try:
                long_oid, filled_long = self._place_protected_order(
                    kite, contract, "BUY", qty, ref_price=long_ref,
                )
            except Exception as exc:
                emit_live_order_rejected_alert("kite", contract, exc, clock=clock, stage="spread_long")
                return {"status": "LIVE_ORDER_REJECTED", "venue": "LIVE", "error": str(exc)}

            long_px = filled_long or long_ref

            # Step 2: SELL the hedge (OTM short) leg SECOND, under the legging protocol.
            leg2 = self._place_second_leg_with_chase(
                kite,
                short_tsym=short_contract,
                contract=contract,
                qty=qty,
                ref_price=short_ref,
                long_fill_px=long_px,
            )
            if leg2.get("status") != "OK":
                return leg2
            short_oid = leg2["order_id"]
            short_px = leg2["fill_px"]
            filled_short = short_px
            net_entry = round(max(0.05, long_px - short_px), 2)
            order_tag = f"{long_oid}/{short_oid}"
        else:
            try:
                order_tag, filled_px = self._place_protected_order(
                    kite, contract, trans_type, qty, ref_price=exec_px,
                )
            except Exception as exc:
                emit_live_order_rejected_alert("kite", contract, exc, clock=clock, stage="entry")
                return {"status": "LIVE_ORDER_REJECTED", "venue": "LIVE", "error": str(exc)}
            net_entry = round(filled_px or exec_px, 2)
            short_px = None

        tid = self.ledger.open_trade(
            underlying=symbol,
            symbol=contract,
            direction=direction,
            entry_price=net_entry,
            stop_loss=round(sl, 2),
            target=round(target, 2),
            lots=lots,
            lot_size=lot_size,
            thesis=thesis,
            source_tag=f"LIVE_EXCHANGE:{order_tag}",
            spot_stop_loss=spot_stop_loss,
            short_contract=short_contract,
            short_entry_price=round(short_px, 2) if short_px is not None else None,
            entry_ts=(clock or {}).get("now_ist"),
        )
        self.ledger.log_cio_decision(
            action="ENTER",
            trade_id=tid,
            underlying=symbol,
            contract=contract,
            regime=clock.get("expiry_regime", "NORMAL_DAY"),
            reasoning=thesis,
            context={
                "venue": "LIVE",
                "exchange_order_id": order_tag,
                "entry": net_entry,
                "sl": round(sl, 2),
                "target": round(target, 2),
                "spot_stop_loss": spot_stop_loss,
                "short_contract": short_contract,
                "short_entry_price": short_px,
                "lots": lots,
                "qty": qty,
                "risk_inr": round(max_risk, 2),
            },
        )
        if not short_contract:
            try:
                from execution.cockpit.trader_cockpit import append_alert

                append_alert(
                    "WARN",
                    "LIVE_SL_L_UNPROTECTED",
                    (
                        f"Kite LIVE entry {tid} ({contract}) has no resting exchange SL-L; "
                        "stop protection depends solely on local Guardian polling."
                    ),
                    {
                        "trade_id": tid,
                        "broker": "kite",
                        "contract": contract,
                        "sl": round(sl, 2),
                        "supports_exchange_sl_l": False,
                    },
                )
            except Exception:
                pass
        out: Dict[str, Any] = {
            "status": "OPENED_TRADE",
            "venue": "LIVE",
            "exchange_order_id": order_tag,
            "trade_id": tid,
            "contract": contract,
            "entry_price": net_entry,
            "sl": round(sl, 2),
            "target": round(target, 2),
            "lots": lots,
            "quantity": qty,
            "ticket_inr": round(net_entry * qty, 2),
            "max_risk_inr": round(max_risk, 2),
        }
        if short_contract:
            out["short_contract"] = short_contract
            out["short_entry_price"] = round(short_px, 2) if short_px is not None else None
        else:
            out["sl_protection_mode"] = "POLL_ONLY_KITE"
        if spot_stop_loss is not None:
            out["spot_stop_loss"] = spot_stop_loss
        return out

    def _exit_live_position(
        self,
        kite: Any,
        trade: Dict[str, Any],
        exit_qty: int,
        net_mark: float,
        short_mark: Optional[float],
        is_partial: bool,
    ) -> Tuple[Optional[str], float, Optional[float], Optional[str]]:
        """
        Executes single-leg or spread exit on Kite using anti-short lock and reverse hedge sequencing:
        For spreads: BUY short leg FIRST -> SELL long leg SECOND.
        Returns (order_tag, actual_net_mark, actual_short_mark, error_reason).
        """
        trade_id = int(trade["trade_id"])
        contract = trade["symbol"]
        short_sym = trade.get("short_contract")

        if short_sym:
            short_ref = float(short_mark if short_mark is not None else (trade.get("short_entry_price") or 0.0))
            long_ref = round(net_mark + short_ref, 2) if short_ref > 0 else net_mark

            short_qty = self._clamp_live_exit_qty(kite, short_sym, exit_qty, expected_side="SHORT")
            long_qty = self._clamp_live_exit_qty(kite, contract, exit_qty, expected_side="LONG")
            if short_qty <= 0 and long_qty <= 0:
                return None, net_mark, short_mark, "ANTI_SHORT_LOCK:ZERO_LIVE_POSITION"

            short_oid = "SKIPPED_ZERO"
            actual_short_ex = short_ref
            if short_qty > 0:
                try:
                    short_oid, filled_s = self._place_protected_order(
                        kite, short_sym, "BUY", short_qty, ref_price=short_ref,
                    )
                    if filled_s is not None:
                        actual_short_ex = filled_s
                except Exception as exc:
                    return None, net_mark, short_mark, str(exc)

            long_oid = "SKIPPED_ZERO"
            actual_long_ex = long_ref
            if long_qty > 0:
                try:
                    long_oid, filled_l = self._place_protected_order(
                        kite, contract, "SELL", long_qty, ref_price=long_ref,
                    )
                    if filled_l is not None:
                        actual_long_ex = filled_l
                except Exception as exc:
                    # Short leg already closed cleanly! Update full trade to reflect remaining naked Long leg if not partial
                    if not is_partial and long_qty == int(trade["quantity"]):
                        old_short_in = float(trade.get("short_entry_price") or 0.0)
                        long_in = round(float(trade["entry_price"]) + old_short_in, 2)
                        spread_stop_dist = max(0.05, float(trade["entry_price"]) - float(trade["stop_loss"]))
                        self.ledger.detach_short_leg(
                            trade_id,
                            new_entry_price=long_in,
                            new_stop_loss=round(max(0.05, long_in - spread_stop_dist), 2),
                            actual_short_exit_price=round(actual_short_ex, 2),
                        )
                    return None, net_mark, actual_short_ex, f"LONG_LEG_EXIT_FAILED_AFTER_SHORT_CLOSE:{exc}"

            actual_net = max(0.05, round(actual_long_ex - actual_short_ex, 2))
            return f"{short_oid}/{long_oid}", actual_net, round(actual_short_ex, 2), None

        # Single-leg long exit
        clamped_qty = self._clamp_live_exit_qty(kite, contract, exit_qty, expected_side="LONG")
        if clamped_qty <= 0:
            return None, net_mark, None, "ANTI_SHORT_LOCK:ZERO_LIVE_LONG_POSITION"
        try:
            oid, filled_px = self._place_protected_order(kite, contract, "SELL", clamped_qty, ref_price=net_mark)
        except Exception as exc:
            return None, net_mark, None, str(exc)
        return oid, round(filled_px or net_mark, 2), None, None

    def execute_exit(
        self,
        trade: Dict[str, Any],
        mark: float,
        action: str,
        reason: str,
        regime: str,
        exit_lots: Optional[int] = None,
        new_sl: Optional[float] = None,
        short_mark: Optional[float] = None,
        new_spot_sl: Optional[float] = None,
        exit_ts: Optional[str] = None,
    ) -> Dict[str, Any]:
        trade_id = int(trade["trade_id"])
        act = action.upper()
        with trade_action_lock(self.ledger.db_path, trade_id):
            if hasattr(self.ledger, "get_open_trades"):
                open_now = next(
                    (t for t in self.ledger.get_open_trades() if int(t["trade_id"]) == trade_id),
                    None,
                )
                if not open_now:
                    return {"status": "ERROR", "reason": "OPEN_TRADE_NOT_FOUND"}
                trade = dict(open_now)
            contract = trade["symbol"]

            if act == "TRAIL_SL":
                return self._validate_and_execute_trail(
                    trade=trade,
                    mark=mark,
                    reason=reason,
                    regime=regime,
                    venue_label="LIVE",
                    new_sl=new_sl,
                    new_spot_sl=new_spot_sl,
                )

            if act in ("BOOK_PROFIT", "EXIT"):
                kite = self._get_kite()
                qty = int(trade["quantity"])
                order_id, fill_net, fill_short, err = self._exit_live_position(
                    kite, trade, qty, mark, short_mark, is_partial=False,
                )
                if err:
                    return {"status": "LIVE_EXIT_REJECTED", "venue": "LIVE", "error": err}

                reason_prefix = reason if reason.startswith(("GUARDIAN_", "HARD_EOD_", "HARD_E5_", "STOP_LOSS_")) else "LIVE_EXCHANGE_EXIT"
                res = self.ledger.close_trade(
                    trade_id, fill_net, exit_reason=f"{reason_prefix}:{order_id}", short_exit_price=fill_short, exit_ts=exit_ts,
                )
                if res:
                    self.ledger.log_cio_decision(
                        action=act, trade_id=trade_id, underlying=trade["underlying"],
                        contract=contract, regime=regime, reasoning=reason,
                        context={**res, "venue": "LIVE", "exchange_order_id": order_id},
                    )
                return {"status": "CLOSED", "venue": "LIVE", "reason": reason, "exchange_order_id": order_id, **res} if res else {"status": "ERROR", "reason": "CLOSE_FAILED"}

            if act == "PARTIAL_BOOK":
                open_lots = int(trade["lots"])
                book_lots = int(exit_lots or max(1, open_lots // 2))
                if book_lots >= open_lots:
                    return self.execute_exit(trade, mark, "EXIT", reason, regime, exit_lots=None, new_sl=new_sl, short_mark=short_mark, new_spot_sl=new_spot_sl, exit_ts=exit_ts)

                kite = self._get_kite()
                lot_size = max(1, int(trade["quantity"]) // max(1, open_lots))
                exit_qty = book_lots * lot_size
                order_id, fill_net, fill_short, err = self._exit_live_position(
                    kite, trade, exit_qty, mark, short_mark, is_partial=True,
                )
                if err:
                    return {"status": "LIVE_PARTIAL_REJECTED", "venue": "LIVE", "error": err}

                res = self.ledger.partial_close_trade(
                    trade_id, book_lots, fill_net,
                    exit_reason=f"LIVE_EXCHANGE_PARTIAL:{order_id}",
                    short_exit_price=fill_short,
                    exit_ts=exit_ts,
                )
                if res and (new_sl is not None or new_spot_sl is not None):
                    self._apply_partial_runner_sl(trade, res, new_sl, new_spot_sl)
                if res:
                    self.ledger.log_cio_decision(
                        action="PARTIAL_BOOK", trade_id=trade_id, underlying=trade["underlying"],
                        contract=contract, regime=regime, reasoning=reason,
                        context={**res, "venue": "LIVE", "exchange_order_id": order_id},
                    )
                return {"status": "PARTIAL_BOOKED", "venue": "LIVE", "exchange_order_id": order_id, **res} if res else {"status": "ERROR", "reason": "PARTIAL_BOOK_FAILED"}

            return {"status": "ERROR", "reason": f"UNSUPPORTED_ACTION:{act}"}

    def square_off_all(
        self,
        open_trades: List[Dict[str, Any]],
        live_quotes: Dict[str, Any],
        reason: str,
        last_known_marks: Optional[Dict[int, Tuple[float, Optional[float]]]] = None,
        exit_ts: Optional[str] = None,
    ) -> Dict[str, Any]:
        kite = self._get_kite()
        closed_count = 0
        failed_count = 0
        total_realized_net = 0.0
        total_friction = 0.0

        for t in open_trades:
            tid = t["trade_id"]
            sym = t["symbol"]
            qty = int(t["quantity"])
            net_mark, short_mark = resolve_trade_mark_from_quotes(
                t, live_quotes, last_known_marks=last_known_marks
            )

            order_id, fill_net, fill_short, err = self._exit_live_position(
                kite, t, qty, net_mark, short_mark, is_partial=False,
            )
            if err:
                # CRITICAL FAIL-CLOSED: Do NOT close SQLite row when exchange square-off fails!
                print(f"🛑 [LIVE EOD ERROR] Could not square off #{tid} ({sym}): {err}. Keeping OPEN for retry.")
                failed_count += 1
                continue

            res = self.ledger.close_trade(tid, fill_net, f"{reason}:{order_id}", short_exit_price=fill_short, exit_ts=exit_ts)
            total_friction += res.get("friction", 0.0)
            total_realized_net += res.get("net_pnl", 0.0)
            closed_count += 1

        return {
            "status": "ALL_SQUARED_OFF" if failed_count == 0 else "PARTIAL_SQUAREOFF_RETRY_NEEDED",
            "venue": "LIVE",
            "closed_count": closed_count,
            "failed_count": failed_count,
            "total_realized_net": total_realized_net,
            "total_friction": total_friction,
        }


    # -- Spread legging protocol -------------------------------------------
    @staticmethod
    def _poll_order_fill(
        kite: Any, order_id: str, timeout_seconds: float = 2.0
    ) -> Tuple[str, float, float]:
        """Returns (status, average_price, filled_quantity). Never raises."""
        status, avg_px, filled = "UNKNOWN", 0.0, 0.0
        deadline = time.monotonic() + max(0.2, float(timeout_seconds))
        while time.monotonic() < deadline:
            try:
                hist = kite.order_history(order_id) or []
                latest = hist[-1] if hist else {}
                status = str(latest.get("status") or "UNKNOWN").upper()
                avg_px = float(latest.get("average_price") or 0.0)
                filled = float(latest.get("filled_quantity") or 0.0)
                if status in ("COMPLETE", "REJECTED", "CANCELLED"):
                    break
            except Exception:
                pass
            time.sleep(0.15)
        return status, avg_px, filled

    @staticmethod
    def _write_reconciliation_required(reason_code: str, context: Dict[str, Any]) -> None:
        """Latches RECONCILIATION_REQUIRED on disk. Only a human/agent clears it."""
        try:
            # Share the latch the cockpit reads, so the block applies to the next entry.
            from execution.cockpit.trader_cockpit import RECONCILIATION_REQUIRED_PATH as _latch

            target = _latch
            target.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "reason_code": str(reason_code).upper(),
                "context": context,
                "entered_at": time.time(),
                "entered_at_ist": datetime.now(IST).isoformat(),
            }
            tmp = target.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False, default=str)
            tmp.replace(target)
        except Exception:
            pass

    @staticmethod
    def _cancel_remainder(kite: Any, order_id: str) -> bool:
        """Cancels an unfilled remainder. A canceller that is absent is not an error."""
        cancel = getattr(kite, "cancel_order", None)
        if not callable(cancel) or not order_id:
            return False
        try:
            cancel(getattr(kite, "VARIETY_REGULAR", "regular"), order_id)
            return True
        except Exception:
            return False

    def _unwind_first_leg(
        self, kite: Any, contract: str, qty: int, ref_price: float
    ) -> Tuple[bool, str]:
        """Sells back an unmatched long quantity as a reduce-only marketable limit."""
        if qty <= 0:
            return True, ""
        try:
            oid, _ = self._place_protected_order(
                kite, contract, "SELL", int(qty), ref_price=ref_price,
            )
            return True, oid
        except Exception as exc:
            return False, str(exc)

    def _place_second_leg_with_chase(
        self,
        kite: Any,
        short_tsym: str,
        contract: str,
        qty: int,
        ref_price: float,
        long_fill_px: float,
    ) -> Dict[str, Any]:
        """Places the hedge (short) leg under the legging protocol.

        Returns status OK (order_id / fill_px / filled_qty) or a terminal failure status that has
        already unwound the first leg where it could.
        """
        chase_steps = int(getattr(self.policy, "spread_legging_chase_steps", 2))
        window = float(getattr(self.policy, "spread_legging_window_seconds", 10.0))
        deadline = time.monotonic() + max(1.0, window)
        price = float(ref_price)
        remaining = int(qty)
        filled_total = 0.0
        fill_px = 0.0
        last_oid = ""
        last_error = ""
        attempts = 0

        while remaining > 0 and attempts <= chase_steps:
            attempts += 1
            if time.monotonic() > deadline:
                last_error = "LEG2_CHASE_WINDOW_EXPIRED"
                break
            try:
                oid, _ = self._place_protected_order(
                    kite, short_tsym, "SELL", remaining, ref_price=price,
                )
            except Exception as exc:
                last_error = str(exc)
                break
            last_oid = oid
            status, avg_px, filled = self._poll_order_fill(kite, oid)
            if status == "COMPLETE":
                filled_total += remaining
                remaining = 0
                fill_px = avg_px or price
                break
            done = int(max(0.0, filled))
            if done > 0:
                filled_total += done
                remaining -= done
                fill_px = avg_px or price
            self._cancel_remainder(kite, oid)
            if time.monotonic() > deadline:
                last_error = "LEG2_CHASE_WINDOW_EXPIRED"
                break
            # Chase one ₹0.05 tick lower per attempt (never a market order in options).
            price = round_nse_tick(max(0.05, price - 0.05))

        if remaining <= 0 and filled_total > 0:
            return {
                "status": "OK",
                "order_id": last_oid,
                "fill_px": fill_px,
                "filled_qty": int(filled_total),
            }

        # Not fully hedged. Partial: unwind only the unmatched long quantity so legs stay equal.
        if filled_total > 0:
            unwound, unwind_ref = self._unwind_first_leg(
                kite, contract, int(remaining), long_fill_px
            )
            if unwound:
                return {
                    "status": "LEG2_PARTIAL_UNWOUND",
                    "venue": "LIVE",
                    "order_id": last_oid,
                    "fill_px": fill_px,
                    "filled_qty": int(filled_total),
                    "unwound_qty": int(remaining),
                    "unwind_order_id": unwind_ref,
                    "error": last_error,
                }
            self._write_reconciliation_required(
                "LEG2_PARTIAL_UNWIND_FAILED",
                {"contract": contract, "short": short_tsym, "unmatched": int(remaining)},
            )
            return {
                "status": "LEG2_RECONCILIATION_REQUIRED",
                "venue": "LIVE",
                "error": f"partial hedge could not be unwound: {unwind_ref}",
            }

        # Nothing filled on the hedge leg: unwind the whole first leg.
        unwound, unwind_ref = self._unwind_first_leg(kite, contract, int(qty), long_fill_px)
        if unwound:
            return {
                "status": "LEG2_REJECTED_UNWOUND",
                "venue": "LIVE",
                "unwind_order_id": unwind_ref,
                "error": last_error or "LEG2_NOT_FILLED",
            }
        self._write_reconciliation_required(
            "LEG2_UNWIND_FAILED", {"contract": contract, "short": short_tsym, "qty": int(qty)}
        )
        return {
            "status": "LEG2_RECONCILIATION_REQUIRED",
            "venue": "LIVE",
            "error": f"hedge leg failed and the long leg could not be unwound: {unwind_ref}",
        }


def get_execution_broker(
    policy: Optional[TradingPolicy] = None,
    ledger: Optional[AIPaperLedger] = None,
    feed: Optional[LiveKiteFeed] = None,
    force_paper: bool = False,
    dhan_feed: Optional[Any] = None,
) -> BaseExecutionBroker:
    """
    Factory creating the configured execution broker (Spring Boot @Profile equivalent).
    Reads policy.target_venue ('PAPER' or 'LIVE') and policy.live_broker ('dhan' or 'kite').
    Always returns PAPER if force_paper=True.
    """
    if force_paper:
        return PaperExecutionBroker(ledger=ledger, feed=feed, policy=policy)
    active_policy = policy or get_trading_policy()
    target_venue = getattr(active_policy, "target_venue", "PAPER").upper()

    if target_venue == "LIVE":
        live_broker = str(getattr(active_policy, "live_broker", "dhan") or "dhan").strip().lower()
        if live_broker == "dhan":
            from execution.trade.dhan_execution import LiveDhanExecutionBroker

            return LiveDhanExecutionBroker(
                ledger=ledger,
                feed=feed,
                dhan_feed=dhan_feed,
                policy=active_policy,
            )
        return LiveKiteExecutionBroker(ledger=ledger, feed=feed, policy=active_policy)
    return PaperExecutionBroker(ledger=ledger, feed=feed, policy=active_policy)
