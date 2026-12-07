from dataclasses import dataclass
from typing import Tuple, Optional

@dataclass(slots=True, frozen=True)
class DepthLevel:
    quantity: int
    price_paise: int
    orders: int

@dataclass(slots=True, frozen=True)
class MarketDepth:
    buy: Tuple[DepthLevel, ...]
    sell: Tuple[DepthLevel, ...]

@dataclass(slots=True, frozen=True)
class TickEvent:
    token: int
    exchange_ts_ns: int
    receive_ts_ns: int
    ltp_paise: int
    volume: int
    bid_paise: int  # best bid
    ask_paise: int  # best ask
    close_paise: int # previous day close
    depth: Optional[MarketDepth] = None
