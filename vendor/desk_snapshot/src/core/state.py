from dataclasses import dataclass, field
from typing import Dict, Optional
import threading
from src.core.events import TickEvent

@dataclass
class MarketState:
    # A dictionary mapping instrument token to the latest TickEvent
    latest_ticks: Dict[int, TickEvent] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    
    def update_tick(self, tick: TickEvent) -> None:
        with self._lock:
            self.latest_ticks[tick.token] = tick

    def get_latest_tick(self, token: int) -> Optional[TickEvent]:
        with self._lock:
            return self.latest_ticks.get(token)

    def get_all_ticks(self) -> Dict[int, TickEvent]:
        # Return a shallow copy to prevent RuntimeError during iteration
        with self._lock:
            return self.latest_ticks.copy()

@dataclass
class Position:
    symbol: str
    quantity: int
    average_price_paise: int

@dataclass
class PortfolioState:
    # A dictionary mapping symbol to Position
    positions: Dict[str, Position] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    
    def update_position(self, symbol: str, quantity: int, average_price_paise: int) -> None:
        with self._lock:
            if quantity == 0:
                self.positions.pop(symbol, None)
            else:
                self.positions[symbol] = Position(symbol=symbol, quantity=quantity, average_price_paise=average_price_paise)

    def get_position(self, symbol: str) -> Optional[Position]:
        with self._lock:
            return self.positions.get(symbol)
            
    def get_all_positions(self) -> Dict[str, Position]:
        with self._lock:
            return self.positions.copy()
