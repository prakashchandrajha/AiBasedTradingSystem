#!/usr/bin/env python3
"""Position reconciler — the local ledger is a claim, the broker book is the fact.

An order can be accepted locally and never reach the exchange, or fill partially and be
missed. Reconciliation compares the two books at:

  1. `./run_trader.sh clear-safe-mode` (before the latch is cleared),
  2. Guardian startup (`run_guardian_loop`).

PAPER honesty: the paper broker book is derived from this same ledger, so `CONSISTENT`
proves local consistency only, never exchange execution. In LIVE the comparison is against
the broker's own position book.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:  # pragma: no cover
    IST = timezone.utc

EXECUTION_DIR = Path(__file__).resolve().parent.parent


def _net_book(rows: List[Dict[str, Any]]) -> Dict[str, int]:
    """Nets long and short legs per contract, so a spread cannot hide a naked leg."""
    net: Dict[str, int] = {}
    for row in rows or []:
        qty = int(row.get("quantity") or row.get("qty") or 0)
        if qty == 0:
            continue
        long_sym = str(row.get("symbol") or "").upper().strip()
        short_sym = str(row.get("short_contract") or "").upper().strip()
        if long_sym:
            net[long_sym] = net.get(long_sym, 0) + qty
        if short_sym:
            net[short_sym] = net.get(short_sym, 0) - qty
    return {sym: qty for sym, qty in net.items() if qty}


def _broker_rows(cockpit: Any) -> Tuple[List[Dict[str, Any]], str]:
    """Returns (rows, source). Never invents a broker book it cannot read."""
    broker = getattr(cockpit, "broker", None)
    ledger = getattr(cockpit, "ledger", None)
    # Only a paper broker derives its book from this ledger. Live brokers (Dhan/Kite) also hold a
    # ledger reference for local journaling, so they MUST query their live get_open_positions() feed.
    is_paper = bool(
        broker is not None
        and (getattr(broker, "is_paper_broker", False) or type(broker).__name__ == "PaperExecutionBroker")
    )
    if ledger is not None and is_paper and getattr(broker, "ledger", None) is ledger:
        return list(ledger.get_open_trades()), "PAPER_LEDGER_DERIVED"
    if broker is not None and hasattr(broker, "get_open_positions"):
        return list(broker.get_open_positions() or []), "BROKER_FEED"
    return [], "UNAVAILABLE"


def reconcile_positions(cockpit: Any) -> Dict[str, Any]:
    """Compares ledger open trades with the broker's book, per contract, net of both legs."""
    ledger = getattr(cockpit, "ledger", None)
    if ledger is None:
        return {
            "status": "UNAVAILABLE",
            "reason_code": "RECONCILE_NO_LEDGER",
            "mismatches": [],
            "note": "No ledger attached; the book cannot be reconciled.",
        }

    open_trades = list(ledger.get_open_trades() or [])
    broker_rows, source = _broker_rows(cockpit)
    ledger_net = _net_book(open_trades)
    broker_net = _net_book(broker_rows)
    checked_at = datetime.now(timezone.utc).astimezone(IST).isoformat()

    if source == "UNAVAILABLE":
        return {
            "status": "UNAVAILABLE",
            "reason_code": "BROKER_BOOK_UNAVAILABLE",
            "source": source,
            "checked_at_ist": checked_at,
            "open_trades": len(open_trades),
            "ledger_net": ledger_net,
            "broker_net": {},
            "mismatches": [],
            "note": (
                "No broker position book is readable. A local success is not exchange "
                "execution, so this is NOT a clean reconciliation."
            ),
        }

    mismatches: List[Dict[str, Any]] = []
    for contract in sorted(set(ledger_net) | set(broker_net)):
        l_qty = int(ledger_net.get(contract, 0))
        b_qty = int(broker_net.get(contract, 0))
        if l_qty != b_qty:
            mismatches.append({"contract": contract, "ledger_qty": l_qty, "broker_qty": b_qty})

    note = (
        "PAPER: the broker book is derived from this ledger, so CONSISTENT proves local "
        "consistency only, never exchange execution."
        if source == "PAPER_LEDGER_DERIVED"
        else "LIVE: compared against the broker's own position book."
    )
    return {
        "status": "MISMATCH" if mismatches else "CONSISTENT",
        "reason_code": "POSITIONS_MISMATCH" if mismatches else "POSITIONS_CONSISTENT",
        "source": source,
        "checked_at_ist": checked_at,
        "open_trades": len(open_trades),
        "ledger_net": ledger_net,
        "broker_net": broker_net,
        "mismatches": mismatches,
        "note": note,
    }
