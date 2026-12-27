"""Read-Only DhanHQ v2 Market Data, Option Chain, Rolling IV & 20-Level Depth Feed.

Designed as an L1 data complement to `LiveKiteFeed` (Kite remains executable price
authority per `OPEN_QUESTIONS.md`):
- Reads credentials strictly read-only from env vars, `<repo>/.dhan_session`, or
  read-only fallback `../SmartTrading/desk/.dhan_session` (never writes outside repo).
- Maps Kite F&O symbols, NSE equities, NSE indices, and front-month index futures
  via `dhan_scrip_master.csv` (NSE prioritized over BSE).
- Supplies:
  1. `/v2/profile` segment & Data API plan verification (`activeSegment`, `dataPlan`).
  2. `/v2/optionchain` enrichment (exchange IV, Greeks, full-chain OI walls, true day
     `oi - previous_oi` change, plus read-only fallback when Kite is offline).
  3. `/v2/charts/rollingoption` & `/v2/charts/intraday` historical ATM IV cache (60+
     sessions for `regime_router.resolve_ivr_percentile`) and calibration CSV export.
  4. On-demand 20-level depth snapshot via `wss://depth-api-feed.dhan.co/twentydepth`.

Zero mandatory third-party imports at module load time; fails closed on any outage.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import datetime as dt
import json
import os
import re
import statistics
import struct
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from execution.analytics.options_analytics import OptionStrikeData
from execution.data.live_kite_feed import INDEX_SPOT_MAP, LiveMarketSnapshot

IST = ZoneInfo("Asia/Kolkata")
DATA_DIR = Path(__file__).resolve().parent
EXECUTION_DIR = DATA_DIR.parent
PROJECT_ROOT = EXECUTION_DIR.parent
REPO_ROOT = PROJECT_ROOT.parent

DEFAULT_SESSION_PATH = PROJECT_ROOT / ".dhan_session"
READONLY_SMARTTRADING_SESSION = REPO_ROOT / "SmartTrading" / "desk" / ".dhan_session"
DEFAULT_SCRIP_CACHE = PROJECT_ROOT / "data" / "dhan_scrip_master.csv"
READONLY_SMARTTRADING_SCRIP = REPO_ROOT / "SmartTrading" / "desk" / "data" / "dhan_scrip_master.csv"
DEFAULT_IV_CACHE_DIR = EXECUTION_DIR / "runtime" / "dhan_iv_cache"

DHAN_API_BASE = "https://api.dhan.co/v2"
DHAN_SCRIP_MASTER_URL = "https://images.dhan.co/api-data/api-scrip-master.csv"
DHAN_TWENTY_DEPTH_WSS = "wss://depth-api-feed.dhan.co/twentydepth"

# Built-in Dhan index security IDs (NSE segment "I" -> exchangeSegment "IDX_I")
DHAN_INDEX_MAP: Dict[str, Tuple[str, str]] = {
    "NIFTY": ("13", "IDX_I"),
    "NIFTY 50": ("13", "IDX_I"),
    "BANKNIFTY": ("25", "IDX_I"),
    "NIFTY BANK": ("25", "IDX_I"),
    "FINNIFTY": ("27", "IDX_I"),
    "MIDCPNIFTY": ("442", "IDX_I"),
    "INDIA VIX": ("21", "IDX_I"),
}

_MONTH_CODES = {
    "1": 1, "2": 2, "3": 3, "4": 4, "5": 5, "6": 6,
    "7": 7, "8": 8, "9": 9, "O": 10, "N": 11, "D": 12,
}
_MONTH_ABBR = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
_MON_ALT = "|".join(_MONTH_ABBR.keys())
_MONTHLY_OPT_RE = re.compile(rf"^(NIFTYNXT50|SENSEX50|[A-Z0-9&-]*?[A-Z&-])(\d{{2}})({_MON_ALT})([\d.]+)(CE|PE)$")
_MONTHLY_FUT_RE = re.compile(rf"^(NIFTYNXT50|SENSEX50|[A-Z0-9&-]*?[A-Z&-])(\d{{2}})({_MON_ALT})FUT$")
_WEEKLY_OPT_RE = re.compile(r"^(NIFTYNXT50|SENSEX50|[A-Z0-9&-]*?[A-Z&-])(\d{2})([1-9OND])(\d{2})([\d.]+)(CE|PE)$")
_DHAN_EXPIRY_SPLIT_RE = re.compile(rf"-(?:{_MON_ALT})\d{{4}}(?:-|$)", re.IGNORECASE)


def parse_kite_fno_symbol(ticker: str) -> Optional[Dict[str, Any]]:
    """Parse a Kite NSE/BSE F&O trading symbol into normalized contract fields."""
    sym = str(ticker).strip().upper()
    if not sym:
        return None
    if ":" in sym:
        sym = sym.split(":", 1)[1]

    m = _MONTHLY_OPT_RE.match(sym)
    if m:
        underlying, yy, mon, strike_str, opt_type = m.groups()
        return {
            "underlying": underlying,
            "expiry_date": None,
            "expiry_month": f"20{yy}-{_MONTH_ABBR[mon]:02d}",
            "strike": float(strike_str),
            "option_type": opt_type,
            "is_future": False,
        }

    m = _MONTHLY_FUT_RE.match(sym)
    if m:
        underlying, yy, mon = m.groups()
        return {
            "underlying": underlying,
            "expiry_date": None,
            "expiry_month": f"20{yy}-{_MONTH_ABBR[mon]:02d}",
            "strike": None,
            "option_type": None,
            "is_future": True,
        }

    m = _WEEKLY_OPT_RE.match(sym)
    if m:
        underlying, yy, m_code, dd, strike_str, opt_type = m.groups()
        day = int(dd)
        if 1 <= day <= 31:
            return {
                "underlying": underlying,
                "expiry_date": f"20{yy}-{_MONTH_CODES[m_code]:02d}-{day:02d}",
                "expiry_month": None,
                "strike": float(strike_str),
                "option_type": opt_type,
                "is_future": False,
            }
    return None


def infer_monthly_expiry_date(exp_month: str) -> Optional[str]:
    """Infers last NSE expiry date in YYYY-MM via market_calendar (with last-Tuesday fallback)."""
    import calendar
    try:
        y_s, m_s = str(exp_month or "").split("-", 1)
        year, month = int(y_s), int(m_s)
        last_dom = calendar.monthrange(year, month)[1]
    except Exception:
        return None
    try:
        from execution.core import market_calendar as trading_calendar
        for day in range(last_dom, 0, -1):
            d = dt.date(year, month, day)
            try:
                if trading_calendar.is_expiry_day(d):
                    return d.isoformat()
            except trading_calendar.CalendarError:
                break
    except Exception:
        pass
    for day in range(last_dom, 0, -1):
        d = dt.date(year, month, day)
        if d.weekday() == 1:
            return d.isoformat()
    return None


def _normalize_dhan_iv(raw_iv: Any) -> float:
    """Convert Dhan IV (reported in %, e.g. 12.95) to decimal (0.1295)."""
    try:
        val = float(raw_iv or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if val <= 0.0:
        return 0.0
    if val > 2.5:
        val /= 100.0
    if not (0.01 <= val <= 3.0):
        return 0.0
    return round(val, 4)


def _extract_underlying_from_dhan_sym(trading_sym: str, custom_sym: str) -> str:
    ts = str(trading_sym or "").strip().upper()
    if ts:
        parts = _DHAN_EXPIRY_SPLIT_RE.split(ts, maxsplit=1)
        if parts and parts[0]:
            return parts[0].strip()
    cs = str(custom_sym or "").strip().upper()
    return cs.split(" ", 1)[0] if cs else ""


def parse_20_depth_packet(data: bytes) -> Optional[Dict[str, Any]]:
    """Decode one Dhan 20-level binary depth frame (header + 20 levels of <dII)."""
    if not data or len(data) < 12:
        return None
    msg_length, msg_code, exch_seg, sec_id, extra_val = struct.unpack("<hBBiI", data[:12])
    if msg_length <= 0 or msg_length > len(data):
        return None
    remaining = data[msg_length:] if msg_length < len(data) else None
    if msg_code == 50:
        return {
            "type": "disconnect",
            "disconnect_code": extra_val,
            "exchange_segment": exch_seg,
            "security_id": sec_id,
            "remaining_data": remaining,
        }
    if msg_code not in (41, 51):
        return None

    body = data[12:msg_length]
    level_fmt = "<dII"
    level_sz = struct.calcsize(level_fmt)
    levels: List[Dict[str, Any]] = []
    for idx in range(20):
        start = idx * level_sz
        end = start + level_sz
        if end > len(body):
            break
        px, qty, orders = struct.unpack(level_fmt, body[start:end])
        if px > 0 and qty > 0:
            levels.append({"price": round(float(px), 2), "quantity": int(qty), "orders": int(orders)})

    return {
        "type": "bid" if msg_code == 41 else "ask",
        "exchange_segment": exch_seg,
        "security_id": sec_id,
        "levels": levels,
        "remaining_data": remaining,
    }


def summarize_depth_20(
    bids: Sequence[Dict[str, Any]],
    asks: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """Summarize 20-level bid/ask microstructure and hidden deep walls (levels 6-20)."""
    clean_bids = sorted(
        [b for b in bids if float(b.get("price") or 0) > 0 and int(b.get("quantity") or 0) > 0],
        key=lambda x: float(x["price"]),
        reverse=True,
    )[:20]
    clean_asks = sorted(
        [a for a in asks if float(a.get("price") or 0) > 0 and int(a.get("quantity") or 0) > 0],
        key=lambda x: float(x["price"]),
    )[:20]

    bid_tot = sum(int(x["quantity"]) for x in clean_bids)
    ask_tot = sum(int(x["quantity"]) for x in clean_asks)
    bid_top5 = sum(int(x["quantity"]) for x in clean_bids[:5])
    ask_top5 = sum(int(x["quantity"]) for x in clean_asks[:5])

    l2_imb_20 = round((bid_tot - ask_tot) / (bid_tot + ask_tot), 3) if (bid_tot > 0 and ask_tot > 0) else None
    l2_imb_5 = round((bid_top5 - ask_top5) / (bid_top5 + ask_top5), 3) if (bid_top5 > 0 and ask_top5 > 0) else None

    w_bid = sum(float(x["quantity"]) / (i + 1) for i, x in enumerate(clean_bids))
    w_ask = sum(float(x["quantity"]) / (i + 1) for i, x in enumerate(clean_asks))
    l2_decay_imb_20 = round((w_bid - w_ask) / (w_bid + w_ask), 3) if (w_bid > 0 and w_ask > 0) else None

    deep_bids = clean_bids[5:]
    deep_asks = clean_asks[5:]
    deep_bid_wall = max(deep_bids, key=lambda x: int(x["quantity"])) if deep_bids else None
    deep_ask_wall = max(deep_asks, key=lambda x: int(x["quantity"])) if deep_asks else None

    return {
        "levels_bid": len(clean_bids),
        "levels_ask": len(clean_asks),
        "best_bid": clean_bids[0]["price"] if clean_bids else None,
        "best_ask": clean_asks[0]["price"] if clean_asks else None,
        "bid_qty5": bid_top5,
        "ask_qty5": ask_top5,
        "bid_qty20": bid_tot,
        "ask_qty20": ask_tot,
        "l2_imb_5": l2_imb_5,
        "l2_imb_20": l2_imb_20,
        "l2_decay_imb_20": l2_decay_imb_20,
        "top5_bid_share_pct": round((bid_top5 / bid_tot) * 100.0, 1) if bid_tot > 0 else None,
        "top5_ask_share_pct": round((ask_top5 / ask_tot) * 100.0, 1) if ask_tot > 0 else None,
        "deep_bid_wall": deep_bid_wall,
        "deep_ask_wall": deep_ask_wall,
    }


class DhanFeed:
    """Fail-closed DhanHQ v2 data adapter (option chain, rolling IV history, 20-level depth)."""

    def __init__(
        self,
        client_id: Optional[str] = None,
        access_token: Optional[str] = None,
        *,
        session_path: Optional[Path] = None,
        scrip_cache_path: Optional[Path] = None,
        scrip_rows: Optional[List[Dict[str, str]]] = None,
        iv_cache_dir: Optional[Path] = None,
        http_client: Optional[Callable[[str, str, Optional[Dict[str, Any]], Dict[str, str]], Dict[str, Any]]] = None,
        depth_fetcher: Optional[Callable[[str, str, float], Optional[Dict[str, Any]]]] = None,
        min_option_chain_interval_s: float = 3.1,
    ) -> None:
        self._explicit_client_id = (client_id or "").strip() or None
        self._explicit_access_token = (access_token or "").strip() or None
        self.session_path = Path(session_path) if session_path else None
        self.scrip_cache_path = Path(scrip_cache_path) if scrip_cache_path else None
        self.iv_cache_dir = Path(iv_cache_dir) if iv_cache_dir else DEFAULT_IV_CACHE_DIR
        self._http_client = http_client or self._default_http_json
        self._depth_fetcher = depth_fetcher
        self._min_oc_interval_s = max(0.0, float(min_option_chain_interval_s))

        self._lock = threading.RLock()
        self._last_oc_call_ts = 0.0
        self._profile_cache: Optional[Tuple[float, Dict[str, Any]]] = None
        self._expiry_cache: Dict[Tuple[str, str], Tuple[float, List[str]]] = {}
        self._oc_cache: Dict[Tuple[str, str, str], Tuple[float, Dict[str, Any]]] = {}
        self._bars_cache: Dict[Tuple[str, int], Tuple[float, List[Dict[str, Any]]]] = {}
        self._depth20_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._movers_cache: Dict[Tuple[Any, ...], Tuple[float, List[Dict[str, Any]]]] = {}
        self._news_cache: Dict[Tuple[Any, ...], Tuple[float, List[Dict[str, Any]]]] = {}

        self._fno_index: Optional[Dict[Tuple[Any, ...], Tuple[str, str]]] = None
        self._eq_index: Dict[str, Tuple[str, str]] = {}
        self._idx_index: Dict[str, Tuple[str, str]] = dict(DHAN_INDEX_MAP)
        self._index_futures: Dict[str, Tuple[str, str, str]] = {}
        self._lot_sizes: Dict[str, int] = {}
        self._lot_sizes_by_expiry: Dict[Tuple[str, str], int] = {}
        self._lot_sizes_by_month: Dict[Tuple[str, str], int] = {}
        self._monthly_expiries: Dict[Tuple[str, str], str] = {}
        self._strike_steps: Dict[str, float] = {}
        self._secid_to_meta: Dict[str, Dict[str, Any]] = {}
        self._scrip_meta_loaded = False
        self._has_in_memory_scrip_rows = scrip_rows is not None
        self._last_scrip_refresh_attempt: Optional[float] = None
        self._oc_rate_lock = threading.Lock()

        if scrip_rows is not None:
            self._build_scrip_index(scrip_rows)

    # ------------------------------------------------------------------
    # Credentials & Session (Read-only; never touches SmartTrading files)
    # ------------------------------------------------------------------
    def _iter_sessions(self) -> List[Dict[str, Any]]:
        if self._explicit_client_id and self._explicit_access_token:
            return [{
                "client_id": self._explicit_client_id,
                "access_token": self._explicit_access_token,
                "source": "explicit",
                "is_today": True,
            }]

        env_cid = os.environ.get("DHAN_CLIENT_ID", "").strip()
        env_tok = os.environ.get("DHAN_ACCESS_TOKEN", "").strip()
        if env_cid and env_tok:
            return [{"client_id": env_cid, "access_token": env_tok, "source": "env", "is_today": True}]

        candidates: List[Path] = []
        if self.session_path is not None:
            candidates.append(self.session_path)
        else:
            candidates.append(DEFAULT_SESSION_PATH)
            if READONLY_SMARTTRADING_SESSION.exists():
                candidates.append(READONLY_SMARTTRADING_SESSION)

        today_str = dt.datetime.now(IST).strftime("%Y-%m-%d")
        parsed: List[Tuple[Tuple[int, str, float], Dict[str, Any]]] = []
        seen_tokens: set[str] = set()
        for path in candidates:
            if not path.exists():
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                mtime = path.stat().st_mtime
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(raw, dict):
                continue
            cid = str(raw.get("client_id") or "").strip()
            tok = str(raw.get("access_token") or "").strip()
            sess_date = str(raw.get("date") or "").strip()
            if not (cid and tok) or tok in seen_tokens:
                continue
            seen_tokens.add(tok)
            ts_str = str(raw.get("timestamp") or sess_date or "")
            is_today = sess_date == today_str
            parsed.append((
                (1 if is_today else 0, ts_str, mtime),
                {
                    "client_id": cid,
                    "access_token": tok,
                    "date": sess_date,
                    "expiry_time": raw.get("expiry_time"),
                    "is_today": is_today,
                    "source": str(path),
                },
            ))
        # Prefer today's newest login first so an invalidated earlier morning token never blocks.
        parsed.sort(key=lambda item: item[0], reverse=True)
        return [item[1] for item in parsed]

    def _resolve_session(self) -> Optional[Dict[str, Any]]:
        sessions = self._iter_sessions()
        return sessions[0] if sessions else None

    def is_configured(self, *, require_today: bool = False) -> bool:
        sess = self._resolve_session()
        if not sess:
            return False
        if require_today and not sess.get("is_today"):
            return False
        return True

    def session_status(self) -> Dict[str, Any]:
        sess = self._resolve_session()
        if not sess:
            return {"configured": False, "valid": False, "is_today": False, "date": None, "source": None}
        return {
            "configured": True,
            "valid": bool(sess.get("access_token") and sess.get("client_id")),
            "is_today": bool(sess.get("is_today")),
            "date": sess.get("date"),
            "expiry_time": sess.get("expiry_time"),
            "source": sess.get("source"),
        }

    # ------------------------------------------------------------------
    # HTTP helper
    # ------------------------------------------------------------------
    @staticmethod
    def _default_http_json(
        method: str,
        endpoint: str,
        payload: Optional[Dict[str, Any]],
        headers: Dict[str, str],
    ) -> Dict[str, Any]:
        url = f"{DHAN_API_BASE}{endpoint}"
        data_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
                return {"ok": True, "http_code": getattr(resp, "status", 200), "body": raw}
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(err_body)
            except Exception:
                parsed = {"errorMessage": err_body}
            return {"ok": False, "http_code": exc.code, "body": parsed}
        except Exception as exc:
            return {"ok": False, "http_code": 0, "body": {"errorMessage": str(exc)}}

    def _request_with_session(
        self,
        sess: Dict[str, Any],
        method: str,
        endpoint: str,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        headers = {
            "access-token": str(sess["access_token"]),
            "client-id": str(sess["client_id"]),
            "dhanClientId": str(sess["client_id"]),
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        body_payload = dict(payload) if payload is not None else None
        if body_payload is not None:
            body_payload.setdefault("dhanClientId", str(sess["client_id"]))
        return self._http_client(method, endpoint, body_payload, headers)

    @staticmethod
    def _is_invalid_token_resp(resp: Dict[str, Any]) -> bool:
        if resp.get("ok"):
            return False
        body = resp.get("body")
        code = str(body.get("errorCode") or "").upper() if isinstance(body, dict) else ""
        return resp.get("http_code") == 401 or code in ("DH-901", "DH-906")

    def _request(self, method: str, endpoint: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        sessions = self._iter_sessions()
        if not sessions:
            return {"ok": False, "http_code": 0, "body": {"errorMessage": "missing Dhan session"}}
        last_resp: Dict[str, Any] = {"ok": False, "http_code": 0, "body": {}}
        for sess in sessions:
            resp = self._request_with_session(sess, method, endpoint, payload)
            last_resp = resp
            if not self._is_invalid_token_resp(resp):
                return resp
        return last_resp

    @staticmethod
    def _unwrap_data_dict(resp: Dict[str, Any]) -> Dict[str, Any]:
        if not resp.get("ok"):
            return {}
        body = resp.get("body")
        if not isinstance(body, dict):
            return {}
        data = body.get("data", body)
        if isinstance(data, dict) and "data" in data and isinstance(data["data"], dict):
            return data["data"]
        return data if isinstance(data, dict) else {}

    def fetch_profile(self, *, cache_ttl_s: float = 300.0) -> Optional[Dict[str, Any]]:
        """Fetch /v2/profile to inspect activeSegment (E vs D) and Pro Data plan."""
        now = time.time()
        if self._profile_cache and (now - self._profile_cache[0]) <= cache_ttl_s:
            return self._profile_cache[1]
        resp = self._request("GET", "/profile")
        if not resp.get("ok") or not isinstance(resp.get("body"), dict):
            return None
        raw = resp["body"]
        seg_raw = str(raw.get("activeSegment") or "")
        segments = sorted({s.strip().upper() for s in seg_raw.split(",") if s.strip()})
        parsed = {
            "active_segment_raw": seg_raw,
            "segments": segments,
            "equity_active": "E" in segments or "EQ" in segments,
            "fno_active": "D" in segments or "FNO" in segments,
            "data_plan": raw.get("dataPlan"),
            "data_validity": raw.get("dataValidity"),
            "token_validity": raw.get("tokenValidity"),
        }
        self._profile_cache = (now, parsed)
        return parsed

    def fetch_fundlimit(self) -> Optional[Dict[str, Any]]:
        """Fetch /v2/fundlimit to inspect live withdrawable/available Dhan balance."""
        resp = self._request("GET", "/fundlimit")
        if not resp.get("ok") or not isinstance(resp.get("body"), dict):
            return None
        raw = resp["body"]
        avail = raw.get("availabelBalance", raw.get("availableBalance"))
        try:
            avail_f = round(float(avail), 2) if avail is not None else None
        except (TypeError, ValueError):
            avail_f = None
        return {
            "available_balance": avail_f,
            "withdrawable_balance": raw.get("withdrawableBalance"),
            "utilized_amount": raw.get("utilizedAmount"),
            "collateral_amount": raw.get("collateralAmount"),
        }

    # ------------------------------------------------------------------
    # Scrip Master Resolution (read-only fallback to SmartTrading cache)
    # ------------------------------------------------------------------
    @staticmethod
    def _is_fresh_csv(cand: Path, max_age_hours: float = 18.0) -> bool:
        try:
            if not cand.exists() or cand.stat().st_size <= 1024:
                return False
            return (time.time() - float(cand.stat().st_mtime)) <= float(max_age_hours) * 3600.0
        except OSError:
            return False

    def _download_scrip_master(self) -> Optional[Path]:
        target = self.scrip_cache_path or DEFAULT_SCRIP_CACHE
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
        try:
            urllib.request.urlretrieve(DHAN_SCRIP_MASTER_URL, tmp)
            if tmp.exists() and tmp.stat().st_size > 1024:
                os.replace(tmp, target)
                return target
            tmp.unlink(missing_ok=True)
            return None
        except Exception:
            tmp.unlink(missing_ok=True)
            return None

    def _resolve_scrip_master_path(
        self, *, allow_download: bool = False, max_age_hours: float = 18.0
    ) -> Optional[Path]:
        candidates: List[Path] = []
        if self.scrip_cache_path is not None:
            candidates.append(self.scrip_cache_path)
        else:
            candidates.append(DEFAULT_SCRIP_CACHE)
            if READONLY_SMARTTRADING_SCRIP.exists():
                candidates.append(READONLY_SMARTTRADING_SCRIP)

        # Prefer a fresh (<18h) CSV first; if all caches are stale and downloads are enabled, refresh first.
        for cand in candidates:
            if self._is_fresh_csv(cand, max_age_hours=max_age_hours):
                return cand

        if allow_download:
            downloaded = self._download_scrip_master()
            if downloaded is not None:
                return downloaded

        for cand in candidates:
            if cand.exists() and cand.stat().st_size > 1024:
                return cand
        return None

    @staticmethod
    def _csv_field(row: Dict[str, str], legacy: str, current: str) -> str:
        """Read legacy `SEM_*` or current short Dhan scrip-master column names."""
        for key in (legacy, current):
            val = row.get(key)
            if val is not None and str(val).strip():
                return str(val).strip()
        return ""

    def _build_scrip_index(self, rows: Sequence[Dict[str, str]]) -> None:
        today_str = dt.datetime.now(IST).strftime("%Y-%m-%d")
        fno_index: Dict[Tuple[Any, ...], Tuple[str, str]] = {}
        eq_index: Dict[str, Tuple[str, str]] = {}
        eq_series: Dict[str, str] = {}
        idx_index: Dict[str, Tuple[str, str]] = dict(DHAN_INDEX_MAP)
        idx_futs: Dict[str, Tuple[str, str, str]] = {}
        lot_sizes: Dict[str, int] = {}
        lot_expiries: Dict[str, str] = {}
        lot_sizes_by_expiry: Dict[Tuple[str, str], int] = {}
        lot_sizes_by_month: Dict[Tuple[str, str], int] = {}
        monthly_expiries: Dict[Tuple[str, str], str] = {}
        strikes_by_sym: Dict[str, set[float]] = {}
        secid_to_meta: Dict[str, Dict[str, Any]] = {}

        for row in rows:
            exch = self._csv_field(row, "SEM_EXM_EXCH_ID", "EXCH_ID").upper()
            seg = self._csv_field(row, "SEM_SEGMENT", "SEGMENT").upper()
            sec_id = self._csv_field(row, "SEM_SMST_SECURITY_ID", "SECURITY_ID")
            trading_sym = self._csv_field(row, "SEM_TRADING_SYMBOL", "SYMBOL_NAME").upper()
            custom_sym = self._csv_field(row, "SEM_CUSTOM_SYMBOL", "DISPLAY_NAME").upper()
            underlying_col = (row.get("UNDERLYING_SYMBOL") or "").strip().upper()
            inst = self._csv_field(row, "SEM_INSTRUMENT_NAME", "INSTRUMENT").upper()
            if not sec_id:
                continue

            if exch == "NSE" and seg == "I":
                for sym_alias in (trading_sym, custom_sym, underlying_col):
                    if sym_alias:
                        idx_index[sym_alias] = (sec_id, "IDX_I")
                continue

            if exch == "NSE" and seg == "E" and inst in ("EQUITY", "EQ", ""):
                # Prefer canonical EQ series over D1/BE rows (e.g. MOTHERSON).
                series_u = self._csv_field(row, "SEM_SERIES", "SERIES").upper()
                for sym_alias in (underlying_col, trading_sym):
                    if not sym_alias:
                        continue
                    prev_s = eq_series.get(sym_alias, "")
                    if sym_alias not in eq_index or (series_u == "EQ" and prev_s != "EQ"):
                        eq_index[sym_alias] = (sec_id, "NSE_EQ")
                        eq_series[sym_alias] = series_u
                continue

            if exch not in ("NSE", "BSE") or seg != "D":
                continue

            dhan_seg = "NSE_FNO" if exch == "NSE" else "BSE_FNO"
            exp_raw = self._csv_field(row, "SEM_EXPIRY_DATE", "SM_EXPIRY_DATE").split(" ")[0]
            if not exp_raw:
                continue
            underlying = underlying_col or _extract_underlying_from_dhan_sym(trading_sym, custom_sym)
            if not underlying:
                continue

            opt_type = self._csv_field(row, "SEM_OPTION_TYPE", "OPTION_TYPE").upper()
            strike_raw = self._csv_field(row, "SEM_STRIKE_PRICE", "STRIKE_PRICE")
            lot_raw = self._csv_field(row, "SEM_LOT_UNITS", "LOT_SIZE")
            exp_flag = (self._csv_field(row, "SEM_EXPIRY_FLAG", "EXPIRY_FLAG") or "M").upper()
            if exch == "NSE" and lot_raw:
                try:
                    lot_val = int(float(lot_raw))
                    if lot_val > 0:
                        lot_sizes_by_expiry[(underlying, exp_raw)] = lot_val
                        ym = exp_raw[:7]
                        if exp_flag == "M" or (underlying, ym) not in lot_sizes_by_month:
                            lot_sizes_by_month[(underlying, ym)] = lot_val
                        if exp_raw >= today_str:
                            prev_exp = lot_expiries.get(underlying)
                            if prev_exp is None or exp_raw < prev_exp:
                                lot_sizes[underlying] = lot_val
                                lot_expiries[underlying] = exp_raw
                        elif underlying not in lot_sizes:
                            lot_sizes[underlying] = lot_val
                except ValueError:
                    pass

            if exp_flag == "M" and exch == "NSE":
                monthly_expiries[(underlying, exp_raw[:7])] = exp_raw

            if opt_type in ("CE", "PE") and strike_raw:
                try:
                    strike = round(float(strike_raw), 2)
                except ValueError:
                    continue
                if exch == "NSE":
                    strikes_by_sym.setdefault(underlying, set()).add(strike)
                if sec_id not in secid_to_meta or dhan_seg == "NSE_FNO":
                    secid_to_meta[sec_id] = {
                        "underlying": underlying,
                        "expiry": exp_raw,
                        "strike": strike,
                        "option_type": opt_type,
                        "expiry_flag": exp_flag,
                        "trading_symbol": trading_sym,
                        "segment": dhan_seg,
                    }
                opt_keys = [(underlying, exp_raw, strike, opt_type)]
                # Only monthly contracts own the month alias; weekly rows must not overwrite it.
                if exp_flag == "M":
                    opt_keys.append((underlying, exp_raw[:7], strike, opt_type))
                for key in opt_keys:
                    # NSE_FNO always wins over BSE_FNO for identical keys
                    if key not in fno_index or dhan_seg == "NSE_FNO":
                        fno_index[key] = (sec_id, dhan_seg)
            elif "FUT" in inst:
                key = (underlying, exp_raw[:7], None, "FUT")
                if key not in fno_index or dhan_seg == "NSE_FNO":
                    fno_index[key] = (sec_id, dhan_seg)
                if sec_id not in secid_to_meta or dhan_seg == "NSE_FNO":
                    secid_to_meta[sec_id] = {
                        "underlying": underlying,
                        "expiry": exp_raw,
                        "strike": None,
                        "option_type": "FUT",
                        "trading_symbol": trading_sym,
                        "segment": dhan_seg,
                    }
                if exch == "NSE" and inst == "FUTIDX" and exp_raw >= today_str:
                    prev = idx_futs.get(underlying)
                    if prev is None or exp_raw < prev[0]:
                        idx_futs[underlying] = (exp_raw, sec_id, trading_sym)

        strike_steps: Dict[str, float] = {}
        for sym, kset in strikes_by_sym.items():
            ks = sorted(kset)
            if len(ks) >= 2:
                mid = len(ks) // 2
                diffs = [
                    round(ks[i + 1] - ks[i], 2)
                    for i in range(max(0, mid - 5), min(len(ks) - 1, mid + 5))
                    if ks[i + 1] > ks[i]
                ]
                if diffs:
                    strike_steps[sym] = min(diffs)

        self._fno_index = fno_index
        self._eq_index = eq_index
        self._idx_index = idx_index
        self._index_futures = idx_futs
        self._lot_sizes = lot_sizes
        self._lot_sizes_by_expiry = lot_sizes_by_expiry
        self._lot_sizes_by_month = lot_sizes_by_month
        self._monthly_expiries = monthly_expiries
        self._strike_steps = strike_steps
        self._secid_to_meta = secid_to_meta
        self._scrip_meta_loaded = True

    def get_lot_size(
        self,
        symbol: str,
        *,
        expiry: Optional[str] = None,
        contract: Optional[str] = None,
    ) -> Optional[int]:
        """Resolves NSE lot size for a specific expiry/contract, falling back to nearest active expiry."""
        self._ensure_scrip_index()
        und = str(symbol or "").upper().strip()
        if contract:
            parsed = parse_kite_fno_symbol(contract)
            if parsed:
                und = str(parsed["underlying"]).upper()
                if parsed["expiry_date"] and (und, parsed["expiry_date"]) in self._lot_sizes_by_expiry:
                    return int(self._lot_sizes_by_expiry[(und, parsed["expiry_date"])])
                if parsed["expiry_month"] and (und, parsed["expiry_month"]) in self._lot_sizes_by_month:
                    return int(self._lot_sizes_by_month[(und, parsed["expiry_month"])])
        if expiry:
            exp_s = str(expiry).strip()
            if (und, exp_s) in self._lot_sizes_by_expiry:
                return int(self._lot_sizes_by_expiry[(und, exp_s)])
            if (und, exp_s[:7]) in self._lot_sizes_by_month:
                return int(self._lot_sizes_by_month[(und, exp_s[:7])])
        val = self._lot_sizes.get(und)
        return int(val) if val else None

    def resolve_contract_expiry(self, ticker: str) -> Optional[str]:
        """Resolves a Kite weekly or monthly F&O symbol to its exact YYYY-MM-DD expiry date."""
        parsed = parse_kite_fno_symbol(ticker)
        if not parsed:
            return None
        if parsed["expiry_date"]:
            return str(parsed["expiry_date"])
        self._ensure_scrip_index()
        und = str(parsed["underlying"]).upper()
        ym = str(parsed["expiry_month"] or "")
        return self._monthly_expiries.get((und, ym))

    def _ensure_scrip_index(self, *, allow_download: bool = False, force_refresh: bool = False) -> bool:
        if self._fno_index is not None and not force_refresh:
            return True
        with self._lock:
            if self._fno_index is not None and not force_refresh:
                return True
            if force_refresh:
                if not allow_download:
                    return False
                downloaded = self._download_scrip_master()
                path = downloaded or self._resolve_scrip_master_path(allow_download=False)
            else:
                path = self._resolve_scrip_master_path(allow_download=allow_download)
            if path is None or not path.exists():
                return False
            try:
                with path.open("r", encoding="utf-8", errors="ignore", newline="") as fh:
                    rows = list(csv.DictReader(fh))
                if not rows:
                    return False
                self._build_scrip_index(rows)
                if not (self._fno_index or self._eq_index or self._idx_index):
                    self._fno_index = None
                    return False
                return True
            except OSError:
                return False

    def resolve_underlying_id(self, symbol: str) -> Optional[Tuple[str, str]]:
        """Resolve an underlying symbol to `(security_id, exchange_segment)` (`IDX_I` or `NSE_EQ`)."""
        sym = str(symbol or "").strip().upper()
        if not sym:
            return None
        if sym in self._idx_index:
            return self._idx_index[sym]
        if self._ensure_scrip_index():
            if sym in self._idx_index:
                return self._idx_index[sym]
            if sym in self._eq_index:
                return self._eq_index[sym]
        return None

    def resolve_index_future_id(self, symbol: str) -> Optional[Tuple[str, str]]:
        """Resolve a front-month NSE index future `(security_id, 'NSE_FNO')` for L2 depth."""
        sym = str(symbol or "").strip().upper()
        if sym.endswith("_FUT"):
            sym = sym[:-4]
        if not self._ensure_scrip_index():
            return None
        hit = self._index_futures.get(sym)
        return (hit[1], "NSE_FNO") if hit else None

    def resolve_contract(self, ticker: str) -> Tuple[str, str]:
        """Resolve a Kite F&O symbol (e.g. NIFTY26D2225550PE) to `(security_id, exchange_segment)`."""
        parsed = parse_kite_fno_symbol(ticker)
        if not parsed:
            raise ValueError(f"Unsupported F&O symbol format for Dhan mapping: {ticker}")
        if not self._ensure_scrip_index():
            raise RuntimeError("Dhan scrip master CSV unavailable")
        assert self._fno_index is not None

        underlying = parsed["underlying"]
        if parsed["is_future"]:
            key = (underlying, parsed["expiry_month"], None, "FUT")
        elif parsed["expiry_date"]:
            key = (underlying, parsed["expiry_date"], round(parsed["strike"], 2), parsed["option_type"])
        else:
            key = (underlying, parsed["expiry_month"], round(parsed["strike"], 2), parsed["option_type"])

        resolved = self._fno_index.get(key)
        if not resolved and not self._has_in_memory_scrip_rows and self.scrip_cache_path is None:
            now_m = time.monotonic()
            if self._last_scrip_refresh_attempt is None or (now_m - self._last_scrip_refresh_attempt) >= 600.0:
                self._last_scrip_refresh_attempt = now_m
                if self._ensure_scrip_index(allow_download=True, force_refresh=True):
                    resolved = (self._fno_index or {}).get(key)
        if not resolved:
            raise KeyError(f"Dhan securityId not found for {ticker} (lookup={key})")
        return resolved

    def resolve_security_id(self, ticker: str) -> str:
        """Resolve a Kite F&O symbol to Dhan `securityId` string."""
        sec_id, _ = self.resolve_contract(ticker)
        return sec_id

    def resolve_secid_meta(self, security_id: str) -> Optional[Dict[str, Any]]:
        """Reverse lookup from Dhan `securityId` to scrip master metadata."""
        sid = str(security_id or "").strip()
        if not sid or not self._ensure_scrip_index():
            return None
        meta = self._secid_to_meta.get(sid)
        return dict(meta) if meta else None

    # ------------------------------------------------------------------
    # Option Chain & Live Snapshot Enrichment
    # ------------------------------------------------------------------
    def fetch_expiry_list(self, symbol: str, *, cache_ttl_s: float = 300.0) -> List[str]:
        resolved = self.resolve_underlying_id(symbol)
        if not resolved:
            return []
        sec_id, seg = resolved
        ck = (sec_id, seg)
        now = time.time()
        hit = self._expiry_cache.get(ck)
        if hit and (now - hit[0]) <= cache_ttl_s:
            return list(hit[1])

        resp = self._request(
            "POST",
            "/optionchain/expirylist",
            {"UnderlyingScrip": int(sec_id), "UnderlyingSeg": seg},
        )
        if not resp.get("ok"):
            return []
        body = resp.get("body") or {}
        raw = body.get("data", [])
        if isinstance(raw, dict):
            raw = raw.get("data", [])
        if not isinstance(raw, list):
            return []
        today_str = dt.datetime.now(IST).strftime("%Y-%m-%d")
        exps = sorted({str(x).strip()[:10] for x in raw if str(x).strip()[:10] >= today_str})
        if exps:
            self._expiry_cache[ck] = (now, exps)
        return exps

    def fetch_option_chain(
        self,
        symbol: str,
        expiry: Optional[str] = None,
        *,
        cache_ttl_s: float = 15.0,
    ) -> Optional[Dict[str, Any]]:
        """Fetch full live option chain with IV, Greeks, and previous_oi from Dhan."""
        resolved = self.resolve_underlying_id(symbol)
        if not resolved or not self.is_configured():
            return None
        sec_id, seg = resolved
        target_exp = str(expiry or "").strip()[:10]
        if not target_exp:
            exps = self.fetch_expiry_list(symbol)
            if not exps:
                return None
            target_exp = exps[0]

        ck = (sec_id, seg, target_exp)
        with self._lock:
            now = time.time()
            hit = self._oc_cache.get(ck)
            if hit and (now - hit[0]) <= cache_ttl_s:
                return hit[1]

        with self._oc_rate_lock:
            with self._lock:
                now = time.time()
                hit = self._oc_cache.get(ck)
                if hit and (now - hit[0]) <= cache_ttl_s:
                    return hit[1]
            wait_s = self._min_oc_interval_s - (time.time() - self._last_oc_call_ts)
            if wait_s > 0:
                time.sleep(min(wait_s, 3.5))
            self._last_oc_call_ts = time.time()

            resp = self._request(
                "POST",
                "/optionchain",
                {"UnderlyingScrip": int(sec_id), "UnderlyingSeg": seg, "Expiry": target_exp},
            )
            data = self._unwrap_data_dict(resp)
            raw_oc = data.get("oc")
            if not isinstance(raw_oc, dict) or not raw_oc:
                return None

            spot_px = float(data.get("last_price") or 0.0)
            strikes: Dict[float, Dict[str, Any]] = {}
            for k_str, legs in raw_oc.items():
                if not isinstance(legs, dict):
                    continue
                try:
                    strike = round(float(k_str), 2)
                except (TypeError, ValueError):
                    continue
                parsed_legs: Dict[str, Any] = {"strike": strike}
                for side in ("ce", "pe"):
                    leg = legs.get(side)
                    if not isinstance(leg, dict):
                        continue
                    greeks = leg.get("greeks") if isinstance(leg.get("greeks"), dict) else {}
                    oi = int(leg.get("oi") or 0)
                    prev_oi = int(leg.get("previous_oi") or 0)
                    parsed_legs[side] = {
                        "security_id": str(leg.get("security_id") or ""),
                        "ltp": float(leg.get("last_price") or 0.0),
                        "bid": float(leg.get("top_bid_price") or 0.0),
                        "ask": float(leg.get("top_ask_price") or 0.0),
                        "bid_qty": int(leg.get("top_bid_quantity") or 0),
                        "ask_qty": int(leg.get("top_ask_quantity") or 0),
                        "oi": oi,
                        "previous_oi": prev_oi,
                        "change_oi": (oi - prev_oi) if prev_oi > 0 else 0,
                        "volume": int(leg.get("volume") or 0),
                        "prev_close": float(leg.get("previous_close_price") or 0.0),
                        "iv": _normalize_dhan_iv(leg.get("implied_volatility")),
                        "delta": float(greeks.get("delta") or 0.0),
                        "gamma": float(greeks.get("gamma") or 0.0),
                        "theta": float(greeks.get("theta") or 0.0),
                        "vega": float(greeks.get("vega") or 0.0),
                    }
                strikes[strike] = parsed_legs

            if not strikes:
                return None

            out = {
                "symbol": str(symbol).upper().strip(),
                "security_id": sec_id,
                "segment": seg,
                "expiry": target_exp,
                "spot_price": spot_px,
                "strikes": strikes,
                "fetched_at": time.time(),
            }
            with self._lock:
                self._oc_cache[ck] = (out["fetched_at"], out)
            return out

    def enrich_snapshot(self, snap: LiveMarketSnapshot) -> Dict[str, Any]:
        """Enrich an existing Kite snapshot with Dhan exchange IV, delta, and true day OI change.

        Kite's executable bid/ask/ltp and spot_price are never overwritten.
        """
        oc = self.fetch_option_chain(snap.symbol, expiry=snap.expiry or None)
        if not oc:
            return {"enriched": False}

        dhan_strikes = oc["strikes"]
        matched = 0
        oi_hydrated = 0
        for row in snap.chain:
            d_row = dhan_strikes.get(round(float(row.strike), 2))
            if not d_row:
                continue
            matched += 1
            ce = d_row.get("ce") or {}
            pe = d_row.get("pe") or {}
            if ce.get("iv", 0.0) > 0:
                row.call_iv = float(ce["iv"])
            if pe.get("iv", 0.0) > 0:
                row.put_iv = float(pe["iv"])
            if abs(float(ce.get("delta") or 0.0)) > 0:
                row.call_delta = round(float(ce["delta"]), 4)
            if abs(float(pe.get("delta") or 0.0)) > 0:
                row.put_delta = round(float(pe["delta"]), 4)
            if int(ce.get("previous_oi") or 0) > 0:
                row.call_change_oi = int(ce["change_oi"])
                oi_hydrated += 1
            if int(pe.get("previous_oi") or 0) > 0:
                row.put_change_oi = int(pe["change_oi"])
                oi_hydrated += 1
            if float(row.call_prev_close or 0.0) <= 0 and float(ce.get("prev_close") or 0.0) > 0:
                row.call_prev_close = float(ce["prev_close"])
            if float(row.put_prev_close or 0.0) <= 0 and float(pe.get("prev_close") or 0.0) > 0:
                row.put_prev_close = float(pe["prev_close"])

        dhan_spot = float(oc.get("spot_price") or 0.0)
        skew_pct = (
            round(abs(float(snap.spot_price) - dhan_spot) / float(snap.spot_price) * 100.0, 4)
            if (snap.spot_price > 0 and dhan_spot > 0)
            else None
        )
        calls_above = [s for k, s in dhan_strikes.items() if k >= (dhan_spot or snap.spot_price) and s.get("ce")]
        puts_below = [s for k, s in dhan_strikes.items() if k <= (dhan_spot or snap.spot_price) and s.get("pe")]
        dhan_call_wall = max(calls_above, key=lambda s: int(s["ce"]["oi"]))["strike"] if calls_above else None
        dhan_put_wall = max(puts_below, key=lambda s: int(s["pe"]["oi"]))["strike"] if puts_below else None

        return {
            "enriched": matched > 0,
            "dhan_expiry": oc.get("expiry"),
            "dhan_spot": dhan_spot if dhan_spot > 0 else None,
            "spot_skew_pct": skew_pct,
            "matched_strikes": matched,
            "total_dhan_strikes": len(dhan_strikes),
            "oi_change_hydrated": oi_hydrated,
            "dhan_call_wall": dhan_call_wall,
            "dhan_put_wall": dhan_put_wall,
        }

    # ------------------------------------------------------------------
    # Intraday 5m Bars & Read-Only Snapshot Fallback (when Kite offline)
    # ------------------------------------------------------------------
    def fetch_intraday_5m_bars(self, symbol: str, days: int = 5, *, cache_ttl_s: float = 60.0) -> List[Dict[str, Any]]:
        sym = str(symbol or "").upper().strip()
        resolved = self.resolve_underlying_id(sym)
        if not resolved or not self.is_configured():
            return []
        sec_id, seg = resolved
        ck = (sym, int(days))
        now = time.time()
        with self._lock:
            hit = self._bars_cache.get(ck)
        if hit and (now - hit[0]) <= cache_ttl_s:
            return list(hit[1])

        today_ist = dt.datetime.now(IST).date()
        start_date = today_ist - dt.timedelta(days=max(1, int(days)))
        instrument = "INDEX" if seg == "IDX_I" else "EQUITY"

        bars_by_ts: Dict[float, Dict[str, Any]] = {}
        cur_end = today_ist
        while cur_end > start_date:
            cur_start = max(start_date, cur_end - dt.timedelta(days=80))
            resp = self._request(
                "POST",
                "/charts/intraday",
                {
                    "securityId": sec_id,
                    "exchangeSegment": seg,
                    "instrument": instrument,
                    "interval": 5,
                    "oi": False,
                    "fromDate": cur_start.isoformat(),
                    "toDate": cur_end.isoformat(),
                },
            )
            data = self._unwrap_data_dict(resp)
            closes = data.get("close") or []
            opens = data.get("open") or []
            highs = data.get("high") or []
            lows = data.get("low") or []
            vols = data.get("volume") or []
            tss = data.get("timestamp") or []
            n = min(len(closes), len(tss))
            for i in range(n):
                c = float(closes[i] or 0.0)
                ts_val = float(tss[i] or 0.0)
                if c <= 0 or ts_val <= 0:
                    continue
                ts_iso = dt.datetime.fromtimestamp(ts_val, IST).isoformat()
                bars_by_ts[ts_val] = {
                    "date": ts_iso,
                    "open": float(opens[i] if i < len(opens) and opens[i] else c),
                    "high": float(highs[i] if i < len(highs) and highs[i] else c),
                    "low": float(lows[i] if i < len(lows) and lows[i] else c),
                    "close": c,
                    "volume": int(vols[i] if i < len(vols) and vols[i] else 0),
                }
            if cur_start <= start_date:
                break
            cur_end = cur_start - dt.timedelta(days=1)

        bars = [bars_by_ts[k] for k in sorted(bars_by_ts.keys())]
        if bars:
            with self._lock:
                self._bars_cache[ck] = (now, bars)
        return bars

    def fetch_market_movers(
        self,
        *,
        exchange_segment: str = "NSE_EQ",
        instrument: str = "EQUITY",
        category: str = "OI_GAINERS",
        universe: str = "FNO_STOCKS",
        limit: int = 15,
        expiry: Optional[str] = None,
        cache_ttl_s: float = 45.0,
    ) -> List[Dict[str, Any]]:
        """Fetch Dhan Pro Market Movers (/v2/data/marketmovers), fail-safe empty list."""
        if not self.is_configured():
            return []
        seg = str(exchange_segment).upper()
        inst_list = [str(instrument).upper()] if isinstance(instrument, str) else [str(x).upper() for x in instrument]
        cat = str(category).upper()
        lim = max(1, min(100, int(limit)))
        univ = str(universe).upper() if (universe and inst_list == ["EQUITY"]) else ""
        exp_s = str(expiry) if expiry else ""
        ttl = max(0.0, float(cache_ttl_s))
        ck = (seg, tuple(inst_list), cat, univ, lim, exp_s)
        if ttl > 0.0:
            now = time.time()
            with self._lock:
                hit = self._movers_cache.get(ck)
                if hit and (now - hit[0]) <= ttl:
                    return [dict(r) if isinstance(r, dict) else r for r in hit[1]]

        payload: Dict[str, Any] = {
            "exchangeSegment": seg,
            "instrument": inst_list,
            "category": cat,
            "limit": lim,
        }
        if univ:
            payload["universe"] = univ
        if exp_s:
            payload["expiry"] = exp_s
        resp = self._request("POST", "/data/marketmovers", payload)
        if not resp.get("ok"):
            return []
        body = resp.get("body") or {}
        rows = body.get("data") if isinstance(body, dict) else []
        out = [dict(r) if isinstance(r, dict) else r for r in rows] if isinstance(rows, list) else []
        if ttl > 0.0 and out:
            with self._lock:
                self._movers_cache[ck] = (time.time(), [dict(r) if isinstance(r, dict) else r for r in out])
        return out

    def fetch_news_headlines(
        self,
        *,
        categories: Sequence[str] = ("EQUITY_MARKETS", "INDIAN_ECONOMY", "GLOBAL_ECONOMY", "COMPANIES"),
        limit: int = 10,
        stock_security_ids: Optional[Sequence[str]] = None,
        cache_ttl_s: float = 120.0,
    ) -> List[Dict[str, Any]]:
        """Fetch latest Dhan Pro News Headlines (/v2/data/newsheadline), fail-safe empty list."""
        if not self.is_configured():
            return []
        cats = tuple(str(c).upper() for c in (categories or ("ALL",)))
        lim = max(1, min(50, int(limit)))
        sids = tuple(str(s) for s in (stock_security_ids or ()))
        ttl = max(0.0, float(cache_ttl_s))
        ck = (cats, lim, sids)
        if ttl > 0.0:
            now = time.time()
            with self._lock:
                hit = self._news_cache.get(ck)
                if hit and (now - hit[0]) <= ttl:
                    return [dict(r) if isinstance(r, dict) else r for r in hit[1]]

        payload: Dict[str, Any] = {
            "categories": list(cats),
            "limit": lim,
            "stockList": list(sids),
        }
        resp = self._request("POST", "/data/newsheadline", payload)
        if not resp.get("ok"):
            return []
        body = resp.get("body") or {}
        data = self._unwrap_data_dict(resp) if isinstance(body, dict) else {}
        latest = data.get("latestNews") or data.get("nextNews") or []
        out = [dict(r) if isinstance(r, dict) else r for r in latest] if isinstance(latest, list) else []
        if ttl > 0.0 and out:
            with self._lock:
                self._news_cache[ck] = (time.time(), [dict(r) if isinstance(r, dict) else r for r in out])
        return out

    def fetch_spot_and_option_chain_readonly(
        self,
        symbol: str,
        num_strikes: int = 6,
        target_expiry: Optional[str] = None,
    ) -> Optional[LiveMarketSnapshot]:
        """Read-only `LiveMarketSnapshot` fallback via Dhan when Kite is unavailable."""
        sym = str(symbol or "").upper().strip()
        oc = self.fetch_option_chain(sym, expiry=target_expiry)
        if not oc or float(oc.get("spot_price") or 0.0) <= 0:
            return None
        self._ensure_scrip_index()
        spot_price = float(oc["spot_price"])
        strikes_map = oc["strikes"]
        all_strikes = sorted(strikes_map.keys())
        nearest = sorted(all_strikes, key=lambda k: abs(k - spot_price))
        selected = sorted(nearest[: max(3, int(num_strikes) * 2 + 1)])

        bars = self.fetch_intraday_5m_bars(sym, days=5)
        closes = [float(b["close"]) for b in bars]
        highs = [float(b["high"]) for b in bars]
        lows = [float(b["low"]) for b in bars]
        vols = [int(b["volume"]) for b in bars]
        tss = [str(b["date"]) for b in bars]

        today_pfx = dt.datetime.now(IST).strftime("%Y-%m-%d")
        prev_day_closes = [float(b["close"]) for b in bars if not str(b["date"]).startswith(today_pfx)]
        prev_close = prev_day_closes[-1] if prev_day_closes else spot_price
        today_bars = [b for b in bars if str(b["date"]).startswith(today_pfx)]
        if today_bars and sum(b["volume"] for b in today_bars) > 0:
            tot_v = sum(b["volume"] for b in today_bars)
            vwap_live = round(
                sum(((b["high"] + b["low"] + b["close"]) / 3.0) * b["volume"] for b in today_bars) / tot_v,
                2,
            )
        else:
            vwap_live = spot_price

        exp_str = str(oc["expiry"])
        lot_size = int(self.get_lot_size(sym, expiry=exp_str) or self._lot_sizes.get(sym, 1))
        step = float(self._strike_steps.get(sym, 0.0))
        if step <= 0 and len(all_strikes) >= 2:
            diffs = [round(all_strikes[i + 1] - all_strikes[i], 2) for i in range(len(all_strikes) - 1)]
            step = min(d for d in diffs if d > 0) if any(d > 0 for d in diffs) else 50.0
        elif step <= 0:
            step = 50.0

        exp_dt = dt.date.fromisoformat(exp_str)
        monthly_exp = self._monthly_expiries.get((sym, exp_str[:7]))
        if monthly_exp and exp_str != monthly_exp:
            m_code = {10: "O", 11: "N", 12: "D"}.get(exp_dt.month, str(exp_dt.month))
            exp_tag = f"{exp_dt.strftime('%y')}{m_code}{exp_dt.day:02d}"
        else:
            exp_tag = exp_dt.strftime("%y%b").upper()
        chain: List[OptionStrikeData] = []
        contract_map: Dict[Tuple[float, str], str] = {}
        for k in selected:
            row = strikes_map[k]
            ce = row.get("ce") or {}
            pe = row.get("pe") or {}
            k_lbl = str(int(k)) if abs(k - round(k)) < 1e-6 else str(k)
            # Synthetic placeholder symbol strictly for read-only inspection display
            contract_map[(k, "CE")] = f"{sym}{exp_tag}{k_lbl}CE"
            contract_map[(k, "PE")] = f"{sym}{exp_tag}{k_lbl}PE"
            chain.append(
                OptionStrikeData(
                    strike=float(k),
                    call_oi=int(ce.get("oi") or 0),
                    put_oi=int(pe.get("oi") or 0),
                    call_ltp=float(ce.get("ltp") or 0.0),
                    put_ltp=float(pe.get("ltp") or 0.0),
                    call_change_oi=int(ce.get("change_oi") or 0),
                    put_change_oi=int(pe.get("change_oi") or 0),
                    call_volume=int(ce.get("volume") or 0),
                    put_volume=int(pe.get("volume") or 0),
                    call_bid=float(ce.get("bid") or 0.0),
                    call_ask=float(ce.get("ask") or 0.0),
                    put_bid=float(pe.get("bid") or 0.0),
                    put_ask=float(pe.get("ask") or 0.0),
                    call_prev_close=float(ce.get("prev_close") or 0.0),
                    put_prev_close=float(pe.get("prev_close") or 0.0),
                    call_iv=float(ce.get("iv") or 0.0),
                    put_iv=float(pe.get("iv") or 0.0),
                    call_delta=float(ce.get("delta") or 0.50),
                    put_delta=float(pe.get("delta") or -0.50),
                )
            )

        spot_sym = INDEX_SPOT_MAP[sym][0] if sym in INDEX_SPOT_MAP else f"NSE:{sym}"
        return LiveMarketSnapshot(
            symbol=sym,
            spot_symbol=spot_sym,
            spot_price=spot_price,
            vwap_live=vwap_live,
            prev_close=prev_close,
            lot_size=lot_size,
            strike_step=step,
            expiry=exp_str,
            chain=chain,
            contract_map=contract_map,
            price_history=closes,
            volume_history=vols,
            fetched_at=time.time(),
            high_history=highs,
            low_history=lows,
            bar_timestamps=tss,
            l1_source="dhan_readonly",
        )

    # ------------------------------------------------------------------
    # Rolling / Expired Options IV History (for regime_router IVR)
    # ------------------------------------------------------------------
    def _iv_cache_path(self, symbol: str) -> Path:
        safe = re.sub(r"[^A-Z0-9_-]", "_", str(symbol or "").upper().strip())
        return self.iv_cache_dir / f"{safe}_iv_history.json"

    def _read_iv_cache(self, symbol: str) -> Dict[str, float]:
        path = self._iv_cache_path(symbol)
        if not path.exists():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            daily = raw.get("daily_iv") if isinstance(raw, dict) else None
            if not isinstance(daily, dict):
                return {}
            out: Dict[str, float] = {}
            for d_str, val in daily.items():
                try:
                    fval = float(val)
                except (TypeError, ValueError):
                    continue
                if 0.01 <= fval <= 3.0:
                    out[str(d_str)[:10]] = round(fval, 4)
            return out
        except (OSError, json.JSONDecodeError):
            return {}

    def _write_iv_cache(self, symbol: str, daily_iv: Dict[str, float]) -> Path:
        path = self._iv_cache_path(symbol)
        payload = {
            "symbol": str(symbol).upper().strip(),
            "updated_at_ist": dt.datetime.now(IST).isoformat(),
            "sessions": len(daily_iv),
            "daily_iv": dict(sorted(daily_iv.items())),
        }
        body = json.dumps(payload, indent=2)
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
            tmp.write_text(body, encoding="utf-8")
            os.replace(tmp, path)
        return path

    def get_cached_iv_history(self, symbol: str, *, include_iv: Optional[float] = None) -> List[float]:
        """Fast disk-only read of cached daily ATM IV history (decimal) for IVR computation."""
        daily = self._read_iv_cache(symbol)
        ordered = [daily[k] for k in sorted(daily.keys())]
        if include_iv is not None and 0.01 <= float(include_iv) <= 3.0:
            ordered.append(round(float(include_iv), 4))
        return ordered

    def get_iv_cache_meta(
        self, symbol: str, *, today: Optional[dt.date] = None, max_age_days: int = 3
    ) -> Dict[str, Any]:
        """Returns cached IV history session count, last date, age in days, and staleness flag."""
        daily = self._read_iv_cache(symbol)
        keys = sorted(daily.keys())
        last_date = keys[-1] if keys else None
        age_days: Optional[int] = None
        stale = True
        if last_date:
            try:
                ref = today or dt.datetime.now(IST).date()
                age_days = max(0, (ref - dt.date.fromisoformat(last_date)).days)
                stale = age_days > int(max_age_days)
            except ValueError:
                age_days = None
                stale = True
        return {
            "symbol": str(symbol or "").upper().strip(),
            "sessions": len(keys),
            "last_date": last_date,
            "age_days": age_days,
            "stale": stale,
        }

    def fetch_rolling_iv_history(
        self,
        symbol: str,
        *,
        sessions: int = 65,
        throttle_seconds: float = 0.45,
        max_api_calls: int = 90,
        end_date: Optional[dt.date] = None,
    ) -> Dict[str, Any]:
        """Backfill daily ATM IV series via `/v2/charts/rollingoption` and cache to disk."""
        sym = str(symbol or "").upper().strip()
        resolved = self.resolve_underlying_id(sym)
        if not resolved or not self.is_configured():
            return {"ok": False, "symbol": sym, "sessions": 0, "error": "unconfigured_or_unknown_symbol"}

        sec_id, seg = resolved
        inst = "OPTIDX" if seg == "IDX_I" else "OPTSTK"
        expiry_flag = "WEEK" if sym == "NIFTY" else "MONTH"
        daily = self._read_iv_cache(sym)
        prev_last_cached = max(daily.keys()) if daily else ""
        cur_date = end_date or (dt.datetime.now(IST).date() - dt.timedelta(days=1))

        calls_made = 0
        rate_limited = False
        checked_days = 0
        max_lookback = max(int(sessions) * 2, 120)

        while (
            (len(daily) < int(sessions) or (prev_last_cached and cur_date.isoformat() > prev_last_cached))
            and checked_days < max_lookback
            and calls_made < max_api_calls
        ):
            if cur_date.weekday() < 5:
                d_str = cur_date.isoformat()
                if d_str not in daily:
                    if calls_made > 0 and throttle_seconds > 0:
                        time.sleep(float(throttle_seconds))
                    calls_made += 1
                    resp = self._request(
                        "POST",
                        "/charts/rollingoption",
                        {
                            "securityId": str(sec_id),
                            "exchangeSegment": "NSE_FNO",
                            "instrument": inst,
                            "expiryFlag": expiry_flag,
                            "expiryCode": 1,
                            "strike": "ATM",
                            "drvOptionType": "CALL",
                            "requiredData": ["iv", "close", "spot"],
                            "fromDate": d_str,
                            "toDate": d_str,
                            "interval": 60,
                        },
                    )
                    if not resp.get("ok"):
                        body = resp.get("body") or {}
                        if isinstance(body, dict) and body.get("errorCode") == "DH-904":
                            rate_limited = True
                            break
                    else:
                        data = self._unwrap_data_dict(resp)
                        ce = data.get("ce") if isinstance(data.get("ce"), dict) else {}
                        raw_ivs = ce.get("iv") or []
                        valid_ivs = [_normalize_dhan_iv(v) for v in raw_ivs]
                        valid_ivs = [v for v in valid_ivs if v > 0.0]
                        if valid_ivs:
                            daily[d_str] = round(float(statistics.median(valid_ivs)), 4)
            cur_date -= dt.timedelta(days=1)
            checked_days += 1

        cache_path = self._write_iv_cache(sym, daily) if daily else None
        return {
            "ok": True,
            "symbol": sym,
            "sessions": len(daily),
            "calls_made": calls_made,
            "rate_limited": rate_limited,
            "cache_path": str(cache_path) if cache_path else None,
        }

    def export_calibration_csv(
        self,
        symbol: str,
        out_path: Path,
        *,
        days: int = 5,
    ) -> Dict[str, Any]:
        """Export 5m spot bars (+ rolling ATM IV when available) for `simulator/desk_calibrate.py`."""
        sym = str(symbol or "").upper().strip()
        bars = self.fetch_intraday_5m_bars(sym, days=days, cache_ttl_s=0.0)
        if not bars:
            return {"ok": False, "rows": 0}
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        lines = ["datetime,open,high,low,close,volume"]
        for b in bars:
            ts_fmt = str(b["date"])[:19].replace("T", " ")
            lines.append(
                f"{ts_fmt},{b['open']:.2f},{b['high']:.2f},{b['low']:.2f},{b['close']:.2f},{int(b['volume'])}"
            )
        out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return {"ok": True, "rows": len(bars), "path": str(out_path)}

    # ------------------------------------------------------------------
    # 20-Level Depth WebSocket Snapshot
    # ------------------------------------------------------------------
    def _resolve_depth20_instrument(self, symbol_or_contract: str) -> Optional[Tuple[str, str]]:
        sym = str(symbol_or_contract or "").strip().upper()
        if not sym:
            return None
        parsed = parse_kite_fno_symbol(sym)
        if parsed:
            try:
                return self.resolve_contract(sym)
            except Exception:
                return None
        if sym in DHAN_INDEX_MAP or sym in INDEX_SPOT_MAP:
            return self.resolve_index_future_id(sym)
        resolved = self.resolve_underlying_id(sym)
        if resolved and resolved[1] == "NSE_EQ":
            return resolved
        return self.resolve_index_future_id(sym)

    def _ws_fetch_depth_20(self, sec_id: str, seg: str, timeout_s: float) -> Optional[Dict[str, Any]]:
        if self._depth_fetcher is not None:
            return self._depth_fetcher(sec_id, seg, timeout_s)
        sess = self._resolve_session()
        if not sess:
            return None
        try:
            import websockets
        except Exception:
            return None

        async def _pull() -> Optional[Dict[str, Any]]:
            url = (
                f"{DHAN_TWENTY_DEPTH_WSS}?token={sess['access_token']}"
                f"&clientId={sess['client_id']}&authType=2"
            )
            bids: Optional[List[Dict[str, Any]]] = None
            asks: Optional[List[Dict[str, Any]]] = None
            async with websockets.connect(url, open_timeout=timeout_s) as ws:
                sub = {
                    "RequestCode": 23,
                    "InstrumentCount": 1,
                    "InstrumentList": [{"ExchangeSegment": seg, "SecurityId": str(sec_id)}],
                }
                await ws.send(json.dumps(sub))
                deadline = time.monotonic() + float(timeout_s)
                while time.monotonic() < deadline and (bids is None or asks is None):
                    rem = max(0.1, deadline - time.monotonic())
                    try:
                        pkt = await asyncio.wait_for(ws.recv(), timeout=rem)
                    except asyncio.TimeoutError:
                        break
                    if not isinstance(pkt, (bytes, bytearray)):
                        continue
                    buf: Optional[bytes] = bytes(pkt)
                    while buf:
                        parsed = parse_20_depth_packet(buf)
                        if not parsed:
                            break
                        buf = parsed.get("remaining_data")
                        if parsed["type"] == "disconnect":
                            return None
                        if parsed["type"] == "bid":
                            bids = parsed["levels"]
                        elif parsed["type"] == "ask":
                            asks = parsed["levels"]
                try:
                    await ws.send(json.dumps({"RequestCode": 12}))
                except Exception:
                    pass
            if bids is None and asks is None:
                return None
            summary = summarize_depth_20(bids or [], asks or [])
            summary.update({"security_id": str(sec_id), "segment": seg, "fetched_at": time.time()})
            return summary

        try:
            try:
                asyncio.get_running_loop()
                # If already inside an event loop, run in a dedicated helper thread.
                holder: Dict[str, Any] = {}
                def _runner() -> None:
                    holder["res"] = asyncio.run(_pull())
                t = threading.Thread(target=_runner, daemon=True)
                t.start()
                t.join(timeout=float(timeout_s) + 1.0)
                return holder.get("res")
            except RuntimeError:
                return asyncio.run(_pull())
        except Exception:
            return None

    def fetch_depth_20_snapshot(
        self,
        symbol_or_contract: str,
        *,
        timeout_s: float = 2.0,
        cache_ttl_s: float = 10.0,
    ) -> Optional[Dict[str, Any]]:
        """Capture one 20-level bid/ask microstructure snapshot on demand (fail-closed)."""
        if not self.is_configured():
            return None
        resolved = self._resolve_depth20_instrument(symbol_or_contract)
        if not resolved:
            return None
        sec_id, seg = resolved
        ck = f"{seg}:{sec_id}"
        now = time.time()
        with self._lock:
            hit = self._depth20_cache.get(ck)
        if hit and (now - hit[0]) <= cache_ttl_s:
            return hit[1]
        snap = self._ws_fetch_depth_20(sec_id, seg, float(timeout_s))
        if snap:
            with self._lock:
                self._depth20_cache[ck] = (now, snap)
        return snap


def _main(argv: Optional[List[str]] = None) -> int:  # pragma: no cover
    parser = argparse.ArgumentParser(description="DhanHQ v2 Pro Data helper")
    parser.add_argument("--status", action="store_true", help="Show session + /v2/profile status")
    parser.add_argument("--backfill-iv", nargs="+", metavar="SYMBOL", help="Backfill daily ATM IV history")
    parser.add_argument("--sessions", type=int, default=65, help="Target sessions for IV backfill")
    parser.add_argument("--depth20", metavar="SYMBOL", help="Fetch one 20-level depth snapshot")
    parser.add_argument("--option-chain", metavar="SYMBOL", help="Fetch live Dhan option chain summary")
    parser.add_argument("--export-csv", nargs=2, metavar=("SYMBOL", "OUT_CSV"), help="Export 5m bars CSV")
    parser.add_argument("--days", type=int, default=5, help="Lookback days for --export-csv")
    args = parser.parse_args(argv)

    feed = DhanFeed()
    if args.status:
        print(json.dumps({"session": feed.session_status(), "profile": feed.fetch_profile()}, indent=2))
        return 0
    if args.backfill_iv:
        results = [feed.fetch_rolling_iv_history(sym, sessions=args.sessions) for sym in args.backfill_iv]
        print(json.dumps(results, indent=2))
        return 0
    if args.depth20:
        print(json.dumps(feed.fetch_depth_20_snapshot(args.depth20), indent=2))
        return 0
    if args.option_chain:
        oc = feed.fetch_option_chain(args.option_chain)
        if not oc:
            print(json.dumps({"ok": False}))
            return 1
        print(json.dumps({k: v for k, v in oc.items() if k != "strikes"} | {"strikes_count": len(oc["strikes"])}, indent=2))
        return 0
    if args.export_csv:
        sym, out_p = args.export_csv
        print(json.dumps(feed.export_calibration_csv(sym, Path(out_p), days=args.days), indent=2))
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())
