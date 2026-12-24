"""nse_bhavcopy.py — local NSE delivery data for Varuma.

Varuma needs two facts that Kite does not give:
  * delivery quantity and delivery percentage for the previous session;
  * the pre-open call-auction book (IEP and ATO quantities).

The call auction comes from the official NSE MCP client. Delivery data comes from the
official NSE bhavcopy CSV. This module downloads that CSV once per date and caches it in
`data/by_date/<date>/nse/sec_bhavdata_full.csv`, so a scan does not hit NSE again.

It is read-only and fails closed: a missing file or a parse error returns an empty map.
"""
from __future__ import annotations

import csv
import datetime as _dt
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CACHE_ROOT = PROJECT_ROOT / "data" / "by_date"
NSE_URL = "https://archives.nseindia.com/products/content/sec_bhavdata_full_{ddmmyyyy}.csv"
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36",
    "Accept": "text/csv,application/octet-stream,*/*",
}


def _date_text(value: Any) -> str:
    if isinstance(value, _dt.date):
        return value.isoformat()
    return str(value or "").strip()[:10]


def cache_path(date: Any) -> Path:
    return CACHE_ROOT / _date_text(date) / "nse" / "sec_bhavdata_full.csv"


def fetch_bhavcopy(date: Any, timeout_s: float = 8.0, force: bool = False) -> Optional[Path]:
    """Downloads and caches the official bhavcopy CSV for one date."""
    path = cache_path(date)
    if path.exists() and not force:
        return path
    day = _date_text(date)
    try:
        d = _dt.date.fromisoformat(day)
    except ValueError:
        return None
    url = NSE_URL.format(ddmmyyyy=d.strftime("%d%m%Y"))
    try:
        req = urllib.request.Request(url, headers=_HEADERS)
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read()
        if not raw:
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        return path
    except Exception:
        return None


def parse_bhavcopy(path: Path) -> Dict[str, Dict[str, Any]]:
    """Parses `sec_bhavdata_full.csv` into Varuma's delivery map."""
    out: Dict[str, Dict[str, Any]] = {}
    try:
        with path.open("r", encoding="utf-8", errors="ignore", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                clean = {str(k).strip().upper(): v for k, v in row.items() if k}
                if str(clean.get("SERIES") or "").strip().upper() != "EQ":
                    continue
                sym = str(clean.get("SYMBOL") or "").strip().upper()
                if not sym:
                    continue
                try:
                    close = float(str(clean.get("CLOSE_PRICE") or 0).replace(",", ""))
                    deliv_qty = int(float(str(clean.get("DELIV_QTY") or 0).replace(",", "")))
                    deliv_pct = float(str(clean.get("DELIV_PER") or 0).replace(",", ""))
                except ValueError:
                    continue
                if close <= 0:
                    continue
                quality = "HIGH" if deliv_pct >= 65.0 else ("NORMAL" if deliv_pct >= 50.0 else "LOW")
                out[sym] = {
                    "close_price": close,
                    "deliverable_qty": deliv_qty,
                    "delivery_pct": deliv_pct,
                    "delivery_quality": quality,
                }
    except Exception:
        return {}
    return out


def load_delivery_map(date: Any, fetch: bool = True) -> Dict[str, Dict[str, Any]]:
    """Returns the delivery map for a date, from cache first, then NSE."""
    path = cache_path(date)
    if not path.exists() and fetch:
        path = fetch_bhavcopy(date) or path
    if not path.exists():
        return {}
    return parse_bhavcopy(path)


def build_intel(date: Any, fetch: bool = True) -> Dict[str, Any]:
    """Returns the `institutional_intel.json` shape Varuma already reads."""
    return {"all_delivery_data": load_delivery_map(date, fetch=fetch), "fno_ban_list": []}


__all__ = ["build_intel", "cache_path", "fetch_bhavcopy", "load_delivery_map", "parse_bhavcopy"]
