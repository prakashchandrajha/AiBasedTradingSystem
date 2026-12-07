import math
from typing import List, Tuple

def friction_buy(price: float, qty: int, instrument_type: str = "OPT") -> float:
    from src.math.trading_calcy import TradingCalcy
    fees = TradingCalcy.calculate_fo_leg_fees(price, qty, side="BUY", instrument_type=instrument_type)
    return float(fees["total_friction"])

def friction_sell(price: float, qty: int, instrument_type: str = "OPT") -> float:
    from src.math.trading_calcy import TradingCalcy
    fees = TradingCalcy.calculate_fo_leg_fees(price, qty, side="SELL", instrument_type=instrument_type)
    return float(fees["total_friction"])

def round_to_tick(price: float, tick_size: float = 0.05, up: bool | None = None) -> float:
    """Round to a tick without injecting a systematic trader bias.

    When `up` is None, round to the nearest tick (neutral fill model). Passing
    `True`/`False` preserves the old explicit ceiling/floor behaviour for
    special-case calculations such as breakeven guards.
    """
    if up is None:
        return round(price / tick_size) * tick_size
    if up:
        return math.ceil(price / tick_size) * tick_size
    return math.floor(price / tick_size) * tick_size

def breakeven_px(
    entry_price: float,
    qty: int,
    direction: str,
    tick_size: float = 0.05,
    instrument_type: str = "OPT",
) -> float:
    """
    Calculates exact closed-form breakeven price including all statutory exit friction.
    Solves NetPnL(entry_price, P*, qty) == 0 with zero approximation error.
    """
    from src.core.config import (
        FO_BROKERAGE_PER_LEG,
        GST_RATE,
        FO_OPTIONS_STT_SELL_RATE,
        FO_FUTURES_STT_SELL_RATE,
        FO_STAMP_DUTY_BUY_RATE,
        NSE_OPT_TRANSACTION_CHARGE_RATE,
        NSE_FUT_TRANSACTION_CHARGE_RATE,
        SEBI_TURNOVER_CHARGE_RATE,
    )
    is_fut = str(instrument_type).upper() == "FUT"
    stt_rate = FO_FUTURES_STT_SELL_RATE if is_fut else FO_OPTIONS_STT_SELL_RATE
    stamp_rate = FO_STAMP_DUTY_BUY_RATE
    txn_rate = NSE_FUT_TRANSACTION_CHARGE_RATE if is_fut else NSE_OPT_TRANSACTION_CHARGE_RATE
    sebi_rate = SEBI_TURNOVER_CHARGE_RATE
    r = (1.0 + GST_RATE) * (txn_rate + sebi_rate)
    fixed_brok_gst = 2.0 * FO_BROKERAGE_PER_LEG * (1.0 + GST_RATE)

    dir_clean = direction.upper()
    if dir_clean == "BUY":
        denom = qty * (1.0 - r - stt_rate)
        if denom <= 0:
            return round_to_tick(entry_price, tick_size, up=True)
        be_px = (fixed_brok_gst + qty * entry_price * (1.0 + r + stamp_rate)) / denom
        return round_to_tick(be_px, tick_size, up=True)
    elif dir_clean == "SELL":
        denom = qty * (1.0 + r + stamp_rate)
        if denom <= 0:
            return round_to_tick(entry_price, tick_size, up=False)
        be_px = (qty * entry_price * (1.0 - r - stt_rate) - fixed_brok_gst) / denom
        return round_to_tick(be_px, tick_size, up=False)
    else:
        raise ValueError("Direction must be BUY or SELL")

def breakeven_delta_pts(
    entry_price: float,
    qty: int,
    direction: str = "BUY",
    instrument_type: str = "OPT",
) -> float:
    """Exact unrounded breakeven displacement in index points (Delta P_BE)."""
    be_raw = breakeven_px(entry_price, qty, direction, tick_size=0.00001, instrument_type=instrument_type)
    return abs(be_raw - entry_price)

def get_liquidation_vwap(qty: int, book_side: List[Tuple[float, int]]) -> Tuple[float, int]:
    """
    Calculates the discrete VWAP for a given quantity across the visible book.
    book_side: list of (price, available_qty) tuples, sorted best to worst.
    Returns: (vwap_price, available_qty). If book is shallower than qty, returns VWAP
    of all available visible quantity and the actual available quantity filled.
    """
    if not book_side:
        return 0.0, 0
    
    filled_qty = 0
    total_cost = 0.0
    
    for px, q in book_side:
        fill_q = min(q, qty - filled_qty)
        total_cost += px * fill_q
        filled_qty += fill_q
        if filled_qty == qty:
            break
            
    if filled_qty == 0:
        return 0.0, 0
    return total_cost / filled_qty, filled_qty
