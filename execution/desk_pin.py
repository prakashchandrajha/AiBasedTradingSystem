"""desk_pin.py — Seal our desk math to the vendored SmartTrading snapshot.

Why this exists
---------------
`common/connector/desk_engine.py` inserts `SmartTrading/desk` on `sys.path` and then
imports `src.math.*`, `src.scanner.*`, `src.microstructure.*` and `src.execution.ledger`
straight out of the SmartTrading working tree. That tree is shared with live desk
development, so a file moved or renamed there killed our desk at import time — before
any entry logic ran.

We import the same modules from `vendor/desk_snapshot/` instead (a frozen copy, stamped
in `vendor/VENDOR_STAMP.json`) and refuse to run on the live copy. Nothing is written
into SmartTrading; their tree is only ever read, and only for data files.

Re-vendoring is deliberate: see `vendor/README.md`.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Dict, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SNAPSHOT_DIR = PROJECT_ROOT / "vendor" / "desk_snapshot"
STAMP_PATH = PROJECT_ROOT / "vendor" / "VENDOR_STAMP.json"

# Modules (and the names we actually use) that `common/connector/desk_engine.py` imports.
# A snapshot that cannot satisfy this surface is not vendorable.
REQUIRED_SURFACE: Dict[str, Tuple[str, ...]] = {
    "src.math.trading_calcy": ("TradingCalcy",),
    "src.math.greeks": ("GreeksCalculator", "OptionGreeks"),
    "src.scanner.option_resolver": ("OptionResolver", "ResolvedOptionContract"),
    "src.scanner.friction_aware_contract_selector": (
        "FrictionAwareContractSelector",
        "ContractEvaluationResult",
        "OptionContractSpec",
    ),
    "src.math.tiered_ratchet_engine": (
        "TieredProfitRatchetEngine",
        "px_to_ticks",
        "ticks_to_px",
    ),
    "src.microstructure.toxic_flow_early_cut": ("ToxicFlowEarlyCutGuardQ7",),
    "src.microstructure.dual_book_lead_lag": ("DualBookLeadLagGuardQ4",),
    "src.execution.ledger": ("Ledger", "to_u", "u_to_inr"),
}

# The one connector module that reaches into `src.*`; imported under our control so the
# desk root never stays on `sys.path` afterwards.
_CONNECTOR_MODULE = "common.connector.desk_engine"


class DeskPinError(RuntimeError):
    """Raised when desk math would come from anywhere but the vendored snapshot."""


def _is_inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except (ValueError, OSError):
        return False


def stamp() -> Dict[str, object]:
    """Returns the frozen snapshot stamp (source commit, tree hash, file count)."""
    if not STAMP_PATH.is_file():
        raise DeskPinError(f"vendor stamp missing: {STAMP_PATH}")
    try:
        return json.loads(STAMP_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DeskPinError(f"vendor stamp unreadable: {STAMP_PATH}: {exc}") from exc


def _require_snapshot() -> None:
    if not (SNAPSHOT_DIR / "src" / "__init__.py").is_file():
        raise DeskPinError(
            f"vendored desk snapshot missing at {SNAPSHOT_DIR}. "
            "Re-vendor it (see vendor/README.md); do not fall back to the live desk tree."
        )


def _purge_live_desk_paths() -> None:
    """Drops SmartTrading/desk* entries from sys.path once `src` is cached."""
    removed = []
    for entry in list(sys.path):
        if not entry:
            continue
        p = Path(entry)
        if p.name == "desk" and p.parent.name == "SmartTrading":
            sys.path.remove(entry)
            removed.append(entry)
    if removed:
        os.environ.setdefault("DESK_PIN_PURGED", ",".join(removed))


def seal(force: bool = False) -> Dict[str, object]:
    """Imports our desk math from the snapshot and keeps it there.

    Idempotent. Raises `DeskPinError` if any `src.*` module would resolve outside the
    snapshot — fail closed: a mispinned desk is worse than a dead desk.
    """
    _require_snapshot()
    # Never let the desk's own .env (Kite API key/secret) load into our process.
    os.environ.setdefault("_SMART_TRADING_NO_DOTENV", "1")

    snapshot = str(SNAPSHOT_DIR)
    if force:
        for name in [n for n in sys.modules if n == "src" or n.startswith("src.")]:
            del sys.modules[name]
        for name in [n for n in sys.modules if n.startswith(_CONNECTOR_MODULE)]:
            del sys.modules[name]

    if snapshot not in sys.path:
        sys.path.insert(0, snapshot)

    for module_name, attrs in REQUIRED_SURFACE.items():
        try:
            module = __import__(module_name, fromlist=["_"])
        except Exception as exc:  # noqa: BLE001 - surfaced as a pin error on purpose
            raise DeskPinError(f"vendored desk module {module_name} failed to import: {exc}") from exc
        missing = [a for a in attrs if not hasattr(module, a)]
        if missing:
            raise DeskPinError(f"vendored desk module {module_name} is missing {missing}")

    # Import the connector module ourselves, then take the live desk root back off the path.
    try:
        __import__(_CONNECTOR_MODULE, fromlist=["_"])
    except Exception as exc:  # noqa: BLE001
        raise DeskPinError(f"{_CONNECTOR_MODULE} failed to import under the pin: {exc}") from exc
    _purge_live_desk_paths()

    verify()

    data = stamp()
    return {
        "snapshot": str(SNAPSHOT_DIR),
        "source_commit": data.get("source_commit"),
        "tree_sha256": data.get("tree_sha256"),
        "files": data.get("files"),
        "sealed_at": data.get("captured_at"),
    }


def verify() -> None:
    """Raises `DeskPinError` if any loaded `src.*` module came from outside the snapshot."""
    offenders = []
    for name, module in list(sys.modules.items()):
        if name != "src" and not name.startswith("src."):
            continue
        origin = getattr(module, "__file__", None)
        if origin and not _is_inside(Path(origin), SNAPSHOT_DIR):
            offenders.append(f"{name} -> {origin}")
    if offenders:
        raise DeskPinError(
            "desk math is NOT pinned to vendor/desk_snapshot: " + "; ".join(sorted(offenders)[:5])
        )


def assert_sealed() -> None:
    """Cheap guard for call sites that must never run unpinned."""
    if "src" not in sys.modules:
        seal()
        return
    verify()


__all__ = [
    "DeskPinError",
    "SNAPSHOT_DIR",
    "STAMP_PATH",
    "assert_sealed",
    "seal",
    "stamp",
    "verify",
]
