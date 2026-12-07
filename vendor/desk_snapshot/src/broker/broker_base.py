"""Broker abstraction layer based on OpenAlgo patterns.

Every execution path (live Kite, paper, backtest) implements ``BrokerBase`` so
the rest of the system never imports a broker SDK directly. This is what makes
paper/live swap-in safe.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Optional


class BrokerError(Exception):
    """Raised for recoverable broker/API failures."""


class BrokerBase(ABC):
    """Minimal order + account surface the engine depends on."""

    name: str = "base"

    @abstractmethod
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
    ) -> str:
        """Place an order using a caller-generated tag. Returns status: CONFIRMED, REJECTED, or AMBIGUOUS."""
        pass

    @abstractmethod
    def modify_sl(self, trade_tag: str, new_sl: float, old_sl: float = 0.0) -> str:
        """Modify open stop loss to break-even or trailing level. Returns status."""
        pass

    @abstractmethod
    def place_catastrophe_sl(self, ticker: str, direction: str, qty: int, trigger_price: float, trade_id: str) -> str:
        """Place an SL-M order on the exchange as a last-resort circuit breaker."""
        pass

    @abstractmethod
    def modify_catastrophe_sl(self, catastrophe_id: str, new_trigger_price: float) -> bool:
        """Ratchet the exchange-level catastrophe stop."""
        pass

    @abstractmethod
    def cancel_order(self, trade_id: str) -> bool:
        """Cancel a pending order."""
        pass

    @abstractmethod
    def get_ltp(self, ticker: str) -> float:
        """Last traded price, or 0.0 if unavailable."""
        pass
        
    @abstractmethod
    def reconcile_state(self) -> None:
        """Bi-directional state reconciliation. Check local tags vs venue."""
        pass
        
    @abstractmethod
    def get_daily_pnl(self) -> float:
        """Return the net realized PnL for the current day."""
        pass
        
    @abstractmethod
    def get_open_positions(self) -> list[dict]:
        """Return a list of open positions/trades.
        Each dict must contain:
        - trade_id: str
        - symbol: str
        - direction: str
        - entry_price: float
        - sl: float
        - target: float
        - quantity: int
        """
        pass
        
    @abstractmethod
    def close_position(
        self,
        trade_id: str,
        *,
        quantity: Optional[int] = None,
        exit_reason: Optional[str] = None,
    ) -> int:
        """Exit an open position at market price. Returns remaining quantity (0 if fully closed)."""
        pass

    def close_position_with_context(
        self,
        trade_id: str,
        *,
        ltp: Optional[float] = None,
        depth_buy: Optional[list] = None,
        depth_sell: Optional[list] = None,
        exit_reason: Optional[str] = None,
        quantity: Optional[int] = None,
    ) -> int:
        """Close while optionally carrying the triggering market snapshot.

        Live brokers may ignore simulator-only context, but retaining this
        fallback keeps Wicket-Keeper's risk exit path broker-agnostic.
        """
        return self.close_position(trade_id, quantity=quantity, exit_reason=exit_reason)

    @abstractmethod
    def mark_stranded_eod(self, trade_tag: str, ltp: float) -> bool:
        """Mark a position as stranded at end-of-day with MTM PNL."""
        pass

    @abstractmethod
    def exit_via_catastrophe_sl(self, trade_id: str, catastrophe_id: str) -> bool:
        """Exit by modifying the existing Catastrophe SL to a MARKET order."""
        pass

    def healthy(self) -> bool:
        """Lightweight connectivity probe used by the API kill switch."""
        return True
