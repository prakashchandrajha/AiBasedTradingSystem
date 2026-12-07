import sqlite3
import datetime
import os
import json
import pytz
import math
from numbers import Integral, Real
from typing import Dict, Any, Tuple
from pathlib import Path

from src.execution.risk_manager import RiskManager
from src.execution.nse_guard import NSEGuard
from src.core.config import DEFAULT_PRODUCT_TYPE, MASTER_DB
from src.math.trading_calcy import TradingCalcy

from src.database.schema import setup_database

from src.core.config import DATA_DIR, ROOT_DIR

_LOT_SIZES = {}
try:
    with open(ROOT_DIR / "config" / "lot_sizes.json", "r") as f:
        _LOT_SIZES = json.load(f)
except Exception as e:
    import logging; logging.warning(f"Could not load lot_sizes.json: {e}")


def classify_instrument_ticker(ticker: str) -> str:
    """Return EQ/FUT/OPT based on the actual instrument shape, not suffix heuristics."""
    symbol = str(ticker or "").strip().upper()
    if len(symbol) > 10 and (symbol.endswith("CE") or symbol.endswith("PE")):
        return "OPT"
    if symbol.endswith("FUT"):
        return "FUT"
    return "EQ"


_ZERODHA_INSTRUMENTS_MAP: dict[str, int] = {}

def _load_zerodha_catalog_lot_size(tradingsymbol: str) -> int | None:
    global _ZERODHA_INSTRUMENTS_MAP
    if not _ZERODHA_INSTRUMENTS_MAP:
        inst_path = DATA_DIR / "instruments.json"
        if inst_path.exists():
            try:
                with open(inst_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                raw_list = data.get("raw", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
                for row in raw_list:
                    if isinstance(row, dict) and "tradingsymbol" in row and "lot_size" in row:
                        sym = str(row["tradingsymbol"]).strip().upper()
                        ls = row.get("lot_size")
                        if isinstance(ls, int) and ls > 0:
                            _ZERODHA_INSTRUMENTS_MAP[sym] = ls
            except (OSError, json.JSONDecodeError, KeyError, ValueError) as exc:
                import logging
                logging.getLogger(__name__).debug("Zerodha catalog lot size load failed: %s", exc)
    return _ZERODHA_INSTRUMENTS_MAP.get(tradingsymbol)


def get_lot_size(ticker: str) -> int:
    normalized_ticker = str(ticker or "").strip().upper()
    # 1. Authoritative Zerodha Kite instruments catalog lookup
    catalog_lot = _load_zerodha_catalog_lot_size(normalized_ticker)
    if catalog_lot is not None and catalog_lot > 0:
        return catalog_lot

    if normalized_ticker in _LOT_SIZES:
        value = _LOT_SIZES[normalized_ticker]
        if isinstance(value, bool) or not isinstance(value, Integral) or value <= 0:
            return 0
        return int(value)
    # Try stripping suffix numbers like BANKNIFTY24OCT51000CE -> BANKNIFTY
    import re
    match = re.match(r"^([A-Z]+)", normalized_ticker)
    if match:
        base = match.group(1)
        if base in _LOT_SIZES:
            value = _LOT_SIZES[base]
            if not isinstance(value, bool) and isinstance(value, Integral) and value > 0:
                return int(value)
        index_defaults = {
            "BANKNIFTY": 30,
            "NIFTY": 65,
            "FINNIFTY": 60,
            "MIDCPNIFTY": 120,
            "SENSEX": 20,
            "BANKEX": 30,
            "SYNTHETIC": 65,
        }
        for idx_name, idx_lot in index_defaults.items():
            if base.startswith(idx_name):
                return idx_lot
    return 0


def get_active_ledger() -> Tuple[sqlite3.Connection, str]:
    setup_database()
    conn = sqlite3.connect(MASTER_DB, timeout=10.0)
    return conn, "paper_trades"

def check_daily_circuit_breaker(current_net_pnl: float = 0.0) -> Tuple[bool, str]:
    risk_manager = RiskManager()
    return risk_manager.check_daily_circuit_breaker(current_net_pnl)

def evaluate_trade_permission(
    ticker: str,
    entry_price: float,
    atr: float,
    direction: str,
    depth: Dict[str, Any] = None,
    current_net_pnl: float = 0.0,
    current_open_positions: int = 0,
    product_type: str = DEFAULT_PRODUCT_TYPE,
    lot_size: int = None,
    option_plan: Dict[str, Any] | None = None,
    open_executable_risk: float = 0.0,
    today_trade_count: int = 0,
) -> Dict[str, Any]:
    """Pure scalping trade evaluator with a dedicated option-plan path."""

    instrument_type = classify_instrument_ticker(ticker)

    # INVARIANT: 0% Equity Architecture - Non-option instruments strictly rejected
    if instrument_type != "OPT":
        return {"allowed": False, "reason": "REJECTED_NON_OPTION_INSTRUMENT", "quantity": 0, "risk_amount": 0.0}

    if lot_size is None:
        lot_size = get_lot_size(ticker)
    if isinstance(lot_size, bool) or not isinstance(lot_size, Integral) or lot_size <= 0:
        return {"allowed": False, "reason": "REJECTED_INVALID_LOT_SIZE", "quantity": 0, "risk_amount": 0.0}

    # --- PLAYER 14: NSE GUARD ---
    if depth:
        is_circuit, c_reason = NSEGuard.check_circuit_limits(ticker, entry_price, depth)
        if is_circuit:
            return {"allowed": False, "reason": c_reason, "quantity": 0, "risk_amount": 0.0}
            
        is_spoof, s_reason = NSEGuard.check_institutional_spoofing(ticker, depth)
        if is_spoof:
            return {"allowed": False, "reason": s_reason, "quantity": 0, "risk_amount": 0.0}
            
    is_ban, b_reason = NSEGuard.check_sebi_fno_ban(ticker)
    if is_ban:
        return {"allowed": False, "reason": b_reason, "quantity": 0, "risk_amount": 0.0}
        
    # --- PLAYER 10: RISK MANAGER ---
    risk_manager = RiskManager()
    
    if option_plan is not None:
        if not isinstance(option_plan, dict):
            return {
                "allowed": False,
                "reason": "REJECTED_INVALID_OPTION_PLAN",
                "quantity": 0,
                "risk_amount": 0.0,
            }
        decision = risk_manager.evaluate_option_plan(
            ticker=ticker,
            entry=entry_price,
            stop_loss=option_plan.get("expected_stop_price"),
            target=option_plan.get("expected_target_price"),
            quantity=option_plan.get("contracts") or option_plan.get("contract_units") or option_plan.get("quantity") or option_plan.get("sizing_shares"),
            lot_size=lot_size,
            direction=direction,
            current_open_positions=current_open_positions,
            current_net_pnl=current_net_pnl,
            depth=depth,
            today_trade_count=today_trade_count,
            open_executable_risk=open_executable_risk,
        )
    else:
        return {
            "allowed": False,
            "reason": "REJECTED_OPTION_PLAN_REQUIRED",
            "quantity": 0,
            "risk_amount": 0.0,
        }

    return {
        "allowed": decision.approved,
        "reason": decision.reason,
        "quantity": decision.quantity,
        "risk_amount": decision.risk_amount,
        "sl": decision.sl,
        "target": decision.target
    }

def record_paper_trade(
    trade_tag: str,
    ticker: str,
    direction: str,
    entry_price: float,
    sl: float,
    target: float,
    quantity: int,
    product_type: str = "MIS",
    atr: float = 0.0,
    anchor_price: float = 0.0,
    sl_trigger: float = 0.0,
    stranded: bool = False
) -> str:
    if not isinstance(trade_tag, str) or not trade_tag.strip() or not isinstance(ticker, str) or not ticker.strip():
        raise ValueError("trade_tag and ticker must be non-empty strings")
    if isinstance(direction, bool) or not isinstance(direction, str):
        raise ValueError("direction must be BUY or SELL")
    direction = direction.strip().upper()
    if direction not in {"BUY", "SELL"}:
        raise ValueError("direction must be BUY or SELL")
    if isinstance(quantity, bool) or not isinstance(quantity, Integral) or quantity <= 0:
        raise ValueError("quantity must be a positive integer")
    try:
        entry_price = float(entry_price)
        sl = float(sl)
        target = float(target)
        atr = float(atr)
        anchor_price = float(anchor_price)
        sl_trigger = float(sl_trigger)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("trade prices and telemetry must be numeric") from None
    if not all(math.isfinite(value) for value in (entry_price, sl, target, atr, anchor_price, sl_trigger)):
        raise ValueError("trade prices and telemetry must be finite")
    if (
        entry_price <= 0.0
        or sl <= 0.0
        or target <= 0.0
        or atr < 0.0
        or anchor_price < 0.0
        or sl_trigger < 0.0
        or (direction == "BUY" and (sl >= entry_price or target <= entry_price))
        or (direction == "SELL" and (sl <= entry_price or target >= entry_price))
    ):
        raise ValueError("invalid directional trade geometry")
    product_type = str(product_type).upper()
    if product_type not in {"CO", "MIS"}:
        raise ValueError("product_type must be CO or MIS")
    if not isinstance(stranded, bool):
        raise ValueError("stranded must be boolean")

    if product_type == "CO" and not TradingCalcy.validate_cover_order_stop(
        entry=entry_price,
        stop_loss=sl,
        direction=direction,
        qty=quantity,
        product_type=product_type,
    ):
        raise ValueError("REJECTED_CO_STOP_RANGE")

    from src.core.clock import utc_now_iso
    conn, table = get_active_ledger()
    cursor = conn.cursor()
    utc_now = utc_now_iso()
    
    cursor.execute(f"""
        INSERT INTO {table} (
            trade_tag, ticker, direction, entry_price, stop_loss, target, quantity, 
            entry_timestamp, stranded, product_type, atr, anchor_price, sl_trigger
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (trade_tag, ticker, direction, entry_price, sl, target, int(quantity), utc_now, 1 if stranded else 0, product_type, atr, anchor_price, sl_trigger))
    
    conn.commit()
    conn.close()
    return trade_tag
