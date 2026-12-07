"""test_desk_contract.py — the SmartTrading seam.

Two guarantees, both ours to keep:

1. **Code is pinned.** Desk math (`src.*`) is imported from `vendor/desk_snapshot`, never
   from SmartTrading's live working tree, and the snapshot matches its recorded tree hash.
   Desk can be refactored freely; we only move when we re-vendor deliberately.
2. **We never write into SmartTrading.** Their project is read-only for us.

Plus a small data-key contract: the JSON keys and table/columns we read are asserted, so a
rename there fails the suite instead of silently zeroing OFI / breadth / collision guard.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT), str(ROOT / "execution"), str(ROOT.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import desk_pin  # noqa: E402

SMART_TRADING = ROOT.parent / "SmartTrading"
DESK_DATA = SMART_TRADING / "data"


@pytest.fixture(scope="module", autouse=True)
def _sealed():
    desk_pin.seal()
    yield


# ---------------------------------------------------------------------------
# 1. Code pin
# ---------------------------------------------------------------------------

def test_src_modules_come_from_the_snapshot():
    desk_pin.verify()
    snapshot = desk_pin.SNAPSHOT_DIR.resolve()
    loaded = [n for n in sys.modules if n == "src" or n.startswith("src.")]
    assert loaded, "no desk modules loaded — the pin did not run"
    for name in loaded:
        origin = getattr(sys.modules[name], "__file__", None)
        if origin:
            assert snapshot in Path(origin).resolve().parents, f"{name} escaped the pin: {origin}"


def test_live_desk_root_is_not_on_sys_path():
    live = [p for p in sys.path if p and Path(p).name == "desk" and Path(p).parent.name == "SmartTrading"]
    assert live == [], f"live desk root still on sys.path: {live}"


def test_snapshot_matches_recorded_tree_hash():
    import hashlib

    snap = desk_pin.SNAPSHOT_DIR
    files = sorted(p for p in snap.rglob("*") if p.is_file() and "__pycache__" not in p.parts)
    lines = [f"{p.relative_to(snap).as_posix()} {hashlib.sha256(p.read_bytes()).hexdigest()}" for p in files]
    tree = hashlib.sha256("\n".join(lines).encode()).hexdigest()
    stamp = desk_pin.stamp()
    assert stamp["files"] == len(files), "file count changed — regenerate VENDOR_STAMP.json"
    assert stamp["tree_sha256"] == tree, "snapshot edited in place — re-vendor instead"


def test_required_surface_is_present():
    for module_name, attrs in desk_pin.REQUIRED_SURFACE.items():
        module = __import__(module_name, fromlist=["_"])
        missing = [a for a in attrs if not hasattr(module, a)]
        assert missing == [], f"{module_name} lost {missing}"


def test_desk_math_goldens_are_frozen():
    """Friction and Greeks must not move with desk's live edits."""
    from common.connector.desk_engine import DeskEngine
    from src.math.greeks import GreeksCalculator

    friction = DeskEngine().analyze_friction(100.0, 110.0, 75)
    assert (
        friction.total_friction,
        friction.breakeven_points,
        friction.brokerage,
        friction.stt,
        friction.exchange_charges,
        friction.sebi_charges,
        friction.stamp_duty,
        friction.gst,
    ) == (66.42, 0.87, 40.0, 12.38, 5.6, 0.02, 0.23, 8.21)

    greeks = GreeksCalculator().calculate_greeks(25000.0, 25000.0, 0.02, 0.15, 0.065)
    assert round(greeks.price, 4) == 133.8192
    assert round(greeks.delta, 6) == 0.62966
    assert round(greeks.theta_per_min, 8) == -0.03295726


def test_desk_dotenv_never_reaches_our_environment():
    import os

    assert os.environ.get("_SMART_TRADING_NO_DOTENV") == "1"
    assert "KITE_API_SECRET" not in os.environ, "desk .env leaked Kite credentials into our process"


# ---------------------------------------------------------------------------
# 2. Read-only guarantee (our side of the seam)
# ---------------------------------------------------------------------------

_WRITE_PATTERNS = re.compile(
    r"write_text|write_bytes|json\.dump|\.unlink\(|\.mkdir\(|INSERT\s+INTO|DELETE\s+FROM|"
    r"UPDATE\s+\w+\s+SET|\.to_sql\(|shutil\.(copy|move|rmtree)|open\([^)]*['\"][wa]b?['\"]",
)
_SMART_TRADING_REF = re.compile(r"SmartTrading|DESK_DATA_DIR|SMART_TRADING_DIR|by_date|desk_pulse")


def test_our_code_never_writes_into_smarttrading():
    offenders = []
    for path in list((ROOT / "execution").rglob("*.py")) + list((ROOT / "modules").rglob("*.py")) + \
            list((ROOT / "stock_scanner").rglob("*.py")):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _SMART_TRADING_REF.search(line) and _WRITE_PATTERNS.search(line):
                offenders.append(f"{path.relative_to(ROOT)}:{lineno}: {line.strip()[:110]}")
    assert offenders == [], "write into SmartTrading found:\n" + "\n".join(offenders)


def test_collision_mutex_reads_sqlite_read_only():
    source = (ROOT.parent / "common" / "connector" / "desk_reader.py").read_text(encoding="utf-8")
    assert "mode=ro" in source


# ---------------------------------------------------------------------------
# 3. Data-key contract (skipped when today's artifact is absent)
# ---------------------------------------------------------------------------

def _load_json(name: str):
    path = DESK_DATA / name
    if not path.is_file():
        pytest.skip(f"{name} not present (desk not running)")
    return json.loads(path.read_text(encoding="utf-8"))


def test_frontier_policy_keys_we_read():
    data = _load_json("frontier_policy.json")
    for key in ("underlying_policies", "regime", "global_risk_scalar"):
        assert key in data, f"frontier_policy.json lost '{key}'"
    policies = data["underlying_policies"]
    assert "NIFTY" in policies, "frontier_policy.json lost NIFTY policy"
    assert "macro" in policies["NIFTY"], "NIFTY policy lost 'macro'"


def test_daily_regime_is_an_object():
    data = _load_json("daily_regime.json")
    assert isinstance(data, dict) and data


def test_instruments_master_is_still_where_we_look():
    instrument_files = [
        SMART_TRADING / "data" / "instruments.json",
        ROOT.parent / "common" / "data" / "instruments.json",
    ]
    found = [p for p in instrument_files if p.is_file() and p.stat().st_size > 1_000_000]
    assert found, "no instruments.json over 1 MB — expiry/lot-size resolution would fail"


def test_desk_db_still_has_the_columns_the_mutex_queries():
    import sqlite3

    db = DESK_DATA / "database" / "smart_trading.db"
    if not db.is_file():
        pytest.skip("smart_trading.db not present")
    with sqlite3.connect(f"file:{db.resolve()}?mode=ro", uri=True) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ("paper_trades", "live_trades"):
            if table not in tables:
                continue
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            assert {"ticker", "status"} <= cols, f"{table} lost ticker/status"
