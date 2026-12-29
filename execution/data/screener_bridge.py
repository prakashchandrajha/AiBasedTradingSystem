#!/usr/bin/env python3
"""
Screener.in Chrome Extension Bridge (:8776) & Lightweight Scoring Engine.

Implements the HTTP polling queue expected by `common/extensions/screener_bridge/background.js`
and scores company fundamentals, announcements, and screen results into
`execution/runtime/screener_intelligence.json` for Cockpit & AI Trader MCP queries.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    from bs4 import BeautifulSoup  # type: ignore[import-untyped]
except Exception:  # pragma: no cover
    BeautifulSoup = None  # type: ignore[assignment]

try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:  # pragma: no cover
    IST = timezone.utc

EXECUTION_DIR = Path(__file__).resolve().parent.parent
RUNTIME_DIR = EXECUTION_DIR / "runtime"
DEFAULT_INTEL_PATH = RUNTIME_DIR / "screener_intelligence.json"

FALLBACK_INTEL_ROOTS = [
    EXECUTION_DIR.parent / "data" / "by_date",
]
LEGACY_RUNTIME_INTEL = EXECUTION_DIR / "runtime" / "screener_intelligence.json"

_INTEL_FILE_LOCK = threading.Lock()
_NEWS_CACHE_LOCK = threading.Lock()
_NEWS_CACHE: Dict[str, Any] = {"ts": 0.0, "items": []}

DEFAULT_LIVE_NEWS_FEEDS: Tuple[Tuple[str, str], ...] = (
    ("ET_MARKETS", "https://economictimes.indiatimes.com/markets/stocks/rssfeeds/2146842.cms"),
    ("LIVEMINT_MARKETS", "https://www.livemint.com/rss/markets"),
)
_COMPANY_NAME_STOPWORDS = frozenset({
    "ltd", "limited", "pvt", "private", "public", "share", "price",
    "screener", "company", "co", "and", "of", "the",
})
_GENERIC_SOLO_WORDS = frozenset({
    "india", "indian", "corp", "corporation", "industries", "industry",
    "enterprises", "enterprise", "services", "service", "holdings",
    "holding", "financial", "finance", "bank", "group", "motors", "capital",
})

DEFAULT_SCREENER_QUERY = (
    "Sales growth > 15 AND Profit growth > 15 AND "
    "Return on capital employed > 15 AND Market Capitalization > 5000"
)

_NEGATIVE_KEYWORDS = (
    "sebi", "fraud", "resignation of auditor", "default", "insolvency", "nclt",
    "downgrade", "raid", "penalty", "pledge invoked", "asm stage", "gsm",
    "show cause", "suspended", "forensic",
)
_CATALYST_KEYWORDS = (
    "order win", "contract awarded", "capacity expansion", "capex",
    "record profit", "margin expansion", "approval", "demerger",
    "buyback", "upgrade", "joint venture", "mou",
)

_ROUTINE_SEBI_CITATION_RE = re.compile(
    r"\b(?:(?:under|pursuant\s+to|of)\s+(?:the\s+)?)?sebi\s*(?:"
    r"\(\s*(?:"
    r"lodr|sast|pit|icdr|sbeb|buyback|delisting|"
    r"listing\s+obligations?(?:\s*(?:&|and)\s*disclosure\s+requirements?)?|"
    r"substantial\s+acquisition\s+of\s+shares(?:\s*(?:&|and)\s*takeovers?)?|"
    r"prohibition\s+of\s+insider\s+trading|"
    r"issue\s+of\s+capital\s+(?:&|and)\s+disclosure\s+requirements?|"
    r"share\s+based\s+employee\s+benefits(?:\s*(?:&|and)\s*sweat\s+equity)?"
    r")\s*\)"
    r"|(?:lodr|sast|pit|icdr|listing)\b"
    r")(?:\s*,?\s*regulations?(?:\s*,?\s*\d{4})?)?",
    flags=re.IGNORECASE,
)


def _strip_routine_sebi_citations(text: str) -> str:
    """Removes statutory Regulation 30/SAST/PIT headers so routine filings do not trip KW:SEBI."""
    return _ROUTINE_SEBI_CITATION_RE.sub(" ", text or "")


def _extract_symbol_from_href(href: str) -> str:
    """Extracts NSE ticker from a Screener company URL path like /company/MCX/consolidated/."""
    m = re.search(r"/company/([^/?#]+)", str(href or ""))
    return _normalize_symbol(m.group(1)) if m else ""


def _now_ist_iso() -> str:
    return datetime.now(timezone.utc).astimezone(IST).isoformat()


def _parse_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "").replace("%", "").replace("₹", "").replace("Cr.", "").strip()
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def _normalize_symbol(symbol: str) -> str:
    clean = re.sub(r"[^A-Z0-9&_-]", "", str(symbol or "").upper().strip())
    return clean


def _find_metric(ratios: Dict[str, Any], *keys: str) -> Optional[float]:
    if not ratios:
        return None
    lowered = {str(k).lower(): v for k, v in ratios.items()}
    for k in keys:
        kl = k.lower()
        for rk, rv in lowered.items():
            if kl in rk:
                parsed = _parse_float(rv)
                if parsed is not None:
                    return parsed
    return None


def _extract_announcements_text(announcements: Any, raw_text: str = "") -> List[str]:
    lines: List[str] = []
    if isinstance(announcements, list):
        for item in announcements:
            if isinstance(item, dict):
                title = str(item.get("title") or item.get("text") or item.get("headline") or "").strip()
                if title:
                    lines.append(title)
            elif item:
                lines.append(str(item).strip())
    elif isinstance(announcements, str) and announcements.strip():
        lines.extend([ln.strip() for ln in announcements.splitlines() if ln.strip()])
    if not lines and raw_text:
        for ln in raw_text.splitlines():
            s = ln.strip()
            if 12 <= len(s) <= 220:
                lines.append(s)
    return lines[:30]


def score_company_capture(symbol: str, capture: Dict[str, Any]) -> Dict[str, Any]:
    """Scores a captured Screener.in company snapshot into actionable intraday risk guidance."""
    sym = _normalize_symbol(symbol or capture.get("symbol", ""))
    ratios = capture.get("ratios") if isinstance(capture.get("ratios"), dict) else {}
    announcements = capture.get("announcements") or []
    raw_text = str(capture.get("raw_text") or "")
    ann_lines = _extract_announcements_text(announcements, raw_text)
    # Scan captured announcements when available so static About/sidebar prose (e.g. "regulated by SEBI") does not poison filings.
    blob = (" ".join(ann_lines) if ann_lines else raw_text[:4000]).lower()
    sebi_blob = _strip_routine_sebi_citations(blob)

    score = 55.0
    reasons: List[str] = []
    warnings: List[str] = []
    risk_flags: List[str] = []
    blocked_reasons: List[str] = []

    roce = _find_metric(ratios, "roce", "return on capital")
    roe = _find_metric(ratios, "roe", "return on equity")
    de = _find_metric(ratios, "debt to equity", "debt / eq", "d/e")
    pledged = _find_metric(ratios, "pledged")
    sales_g = _find_metric(ratios, "sales growth", "qtr sales var")
    profit_g = _find_metric(ratios, "profit growth", "qtr profit var")
    pe = _find_metric(ratios, "stock p/e", "p/e")
    mcap = _find_metric(ratios, "market cap")

    if roce is not None:
        if roce >= 18.0:
            score += 10
            reasons.append(f"Strong ROCE {roce:.1f}%")
        elif roce < 8.0:
            score -= 10
            warnings.append(f"Weak ROCE {roce:.1f}%")
    if roe is not None and roe >= 15.0:
        score += 5
    if de is not None:
        if de <= 0.35:
            score += 8
            reasons.append(f"Low D/E {de:.2f}")
        elif de > 1.8:
            score -= 15
            warnings.append(f"High leverage D/E {de:.2f}")
            risk_flags.append("HIGH_LEVERAGE")
    if pledged is not None and pledged > 15.0:
        score -= 20
        risk_flags.append(f"PROMOTER_PLEDGE_{pledged:.1f}%")
        warnings.append(f"Promoter pledge {pledged:.1f}%")
        if pledged >= 50.0:
            blocked_reasons.append(f"High promoter pledge {pledged:.1f}%")
    if sales_g is not None and sales_g >= 15.0:
        score += 7
        reasons.append(f"Sales growth {sales_g:.1f}%")
    if profit_g is not None:
        if profit_g >= 20.0:
            score += 10
            reasons.append(f"Profit growth {profit_g:.1f}%")
        elif profit_g < -15.0:
            score -= 10
            warnings.append(f"Profit contraction {profit_g:.1f}%")
    if mcap is not None and mcap < 3000.0:
        score -= 8
        warnings.append(f"Smaller MCap ₹{mcap:.0f} Cr")
    if pe is not None and pe > 90.0:
        score -= 5
        warnings.append(f"Rich P/E {pe:.1f}")

    for kw in _NEGATIVE_KEYWORDS:
        matched = bool(re.search(r"\bsebi\b", sebi_blob)) if kw == "sebi" else (kw in blob)
        if matched:
            score -= 18
            risk_flags.append(f"KW:{kw.upper()}")
            warnings.append(f"Negative news/filing keyword: '{kw}'")
            if kw in ("sebi", "fraud", "insolvency", "nclt", "default", "asm stage", "gsm", "suspended"):
                blocked_reasons.append(f"Regulatory/credit headline risk: {kw}")

    catalyst_hits = [kw for kw in _CATALYST_KEYWORDS if kw in blob]
    if catalyst_hits:
        score += min(12, len(catalyst_hits) * 4)
        reasons.append(f"Catalysts: {', '.join(catalyst_hits[:3])}")

    score = round(max(0.0, min(100.0, score)), 1)
    if blocked_reasons or score < 30.0:
        risk_bucket = "BLOCKED" if blocked_reasons else "HIGH_RISK"
        intraday_use = "AVOID"
        size_mult = 0.0
    elif score >= 70.0 and not risk_flags:
        risk_bucket = "LOW_RISK"
        intraday_use = "FULL_SIZE"
        size_mult = 1.0
    elif score >= 52.0:
        risk_bucket = "MODERATE_RISK"
        intraday_use = "NORMAL"
        size_mult = 0.85 if warnings else 1.0
    else:
        risk_bucket = "ELEVATED_RISK"
        intraday_use = "REDUCED_SIZE"
        size_mult = 0.5

    return {
        "symbol": sym,
        "name": str(capture.get("title") or sym).replace(" - Screener", "").strip(),
        "url": capture.get("url") or f"https://www.screener.in/company/{sym}/consolidated/",
        "captured_at": capture.get("captured_at") or _now_ist_iso(),
        "ratios": ratios,
        "metrics": {
            "roce_pct": roce,
            "roe_pct": roe,
            "debt_to_equity": de,
            "pledged_pct": pledged,
            "sales_growth_pct": sales_g,
            "profit_growth_pct": profit_g,
            "pe": pe,
            "market_cap_cr": mcap,
        },
        "announcements": ann_lines[:10],
        "bot_score": score,
        "risk_bucket": risk_bucket,
        "risk_flags": risk_flags,
        "intraday_use": intraday_use,
        "position_size_hint": size_mult,
        "position_size_multiplier": size_mult,
        "reasons": reasons,
        "warnings": warnings,
        "blocked_reasons": blocked_reasons,
    }


def _score_table_row(headers: List[str], row: List[Any]) -> Optional[Dict[str, Any]]:
    mapping: Dict[str, Any] = {}
    for idx, hdr in enumerate(headers):
        if idx < len(row):
            mapping[str(hdr).strip()] = row[idx]

    sym_val = ""
    name_val = ""
    for k, v in mapping.items():
        kl = k.lower()
        if any(tok in kl for tok in ("symbol", "ticker", "nse")):
            sym_val = _normalize_symbol(str(v))
        elif "name" in kl and not name_val:
            name_val = str(v).strip()

    if not sym_val and name_val:
        sym_val = _normalize_symbol(name_val.split()[0])
    if not sym_val:
        return None

    ratios = {k: v for k, v in mapping.items()}
    scored = score_company_capture(
        sym_val,
        {"symbol": sym_val, "title": name_val or sym_val, "ratios": ratios, "announcements": []},
    )
    return scored


def score_screen_capture(capture: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Parses captured Screener.in tables into sorted candidate scores."""
    tables = capture.get("tables") or []
    candidates: List[Dict[str, Any]] = []
    seen: set = set()

    for tbl in tables:
        if not isinstance(tbl, dict):
            continue
        headers = tbl.get("headers") or tbl.get("columns") or []
        rows = tbl.get("rows") or []
        for row in rows:
            if isinstance(row, dict):
                href_sym = _extract_symbol_from_href(str(row.get("_href") or ""))
                sym = _normalize_symbol(str(row.get("symbol") or href_sym or row.get("Name") or row.get("name") or ""))
                if not sym or sym in seen:
                    continue
                seen.add(sym)
                candidates.append(score_company_capture(sym, {"symbol": sym, "title": str(row.get("Name") or sym), "ratios": row}))
            elif isinstance(row, list) and headers:
                scored = _score_table_row(headers, row)
                if scored and scored["symbol"] not in seen:
                    seen.add(scored["symbol"])
                    candidates.append(scored)

    candidates.sort(key=lambda c: float(c.get("bot_score", 0.0)), reverse=True)
    return candidates


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    tmp.replace(path)


def _read_json_safe(path: Path) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _latest_date_screener_file() -> Optional[Path]:
    best_path: Optional[Path] = None
    best_mtime = -1.0
    for root in FALLBACK_INTEL_ROOTS:
        if not root.exists():
            continue
        try:
            for d in sorted(root.iterdir(), reverse=True):
                if not d.is_dir():
                    continue
                for candidate in (
                    d / "screener" / "screener_intelligence.json",
                    d / "screener_intelligence.json",
                ):
                    if candidate.exists():
                        st_mtime = candidate.stat().st_mtime
                        if st_mtime > best_mtime:
                            best_mtime = st_mtime
                            best_path = candidate
                        break
                if best_path is not None:
                    break
        except Exception:
            continue
    return best_path


def screener_intel_age_hours(intel: Optional[Dict[str, Any]]) -> Optional[float]:
    """Age of the Screener intel file in hours (from source file mtime); None if unknown."""
    try:
        src = (intel or {}).get("source_path")
        if not src:
            return None
        p = Path(src)
        if not p.exists():
            return None
        return round(max(0.0, (time.time() - p.stat().st_mtime) / 3600.0), 2)
    except Exception:
        return None


DEFAULT_COMPANY_MAX_AGE_HOURS = 24.0
SCREENER_INTRADAY_LAG_NOTE = (
    "Screener.in CMP and filings lag ~5-15 min intraday; "
    "use for fundamental/regulatory risk only, NEVER for live price or timing."
)


def _iso_timestamp_age_hours(ts_raw: Any) -> Optional[float]:
    """Age in hours for an ISO timestamp (supports trailing Z and naive UTC); None if invalid."""
    if not isinstance(ts_raw, str) or not ts_raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(ts_raw.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return round(
            max(0.0, (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds() / 3600.0),
            2,
        )
    except Exception:
        return None


def _enrich_and_rescore_company_entry(
    sym: str,
    raw_entry: Dict[str, Any],
    *,
    max_age_hours: float = DEFAULT_COMPANY_MAX_AGE_HOURS,
    fallback_age_hours: Optional[float] = None,
) -> Dict[str, Any]:
    """Re-scores stored captures under current rules while preserving captured_at and per-company staleness."""
    entry = dict(raw_entry)
    orig_captured_at = entry.get("captured_at") or entry.get("updated_at") or entry.get("timestamp")
    rescoring_applied = False
    if "ratios" in entry or "announcements" in entry or "raw_text" in entry:
        rescored = score_company_capture(
            sym,
            {
                "symbol": sym,
                "title": entry.get("name") or entry.get("title") or sym,
                "url": entry.get("url"),
                "captured_at": orig_captured_at,
                "ratios": entry.get("ratios") or {},
                "announcements": entry.get("announcements") or [],
                "raw_text": entry.get("raw_text") or "",
            },
        )
        old_sig = (entry.get("risk_bucket"), tuple(entry.get("risk_flags") or ()), entry.get("bot_score"))
        new_sig = (rescored.get("risk_bucket"), tuple(rescored.get("risk_flags") or ()), rescored.get("bot_score"))
        rescoring_applied = old_sig != new_sig
        # Re-evaluating stored captures eliminates legacy false KW:SEBI blocks without hiding real stale dates.
        entry.update(rescored)
        if orig_captured_at:
            entry["captured_at"] = orig_captured_at

    comp_age_h = _iso_timestamp_age_hours(orig_captured_at)
    if comp_age_h is None:
        comp_age_h = fallback_age_hours
    entry["age_hours"] = comp_age_h
    entry["is_stale"] = bool(comp_age_h is None or comp_age_h > float(max_age_hours))
    entry["rescoring_applied"] = rescoring_applied
    entry["lag_note"] = SCREENER_INTRADAY_LAG_NOTE
    return entry


def load_latest_screener_intel(
    symbol: Optional[str] = None,
    intel_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Loads latest Screener intelligence from runtime cache or local daily archive.
    If `symbol` is provided, also attaches `symbol_match` from cached candidates/companies.
    """
    target_path = intel_path or DEFAULT_INTEL_PATH
    payload: Optional[Dict[str, Any]] = _read_json_safe(target_path) if target_path.exists() else None
    source = str(target_path)

    used_legacy = False
    if not payload:
        fallback = _latest_date_screener_file()
        if fallback and fallback.exists():
            payload = _read_json_safe(fallback)
            source = str(fallback)
        elif LEGACY_RUNTIME_INTEL.exists():
            payload = _read_json_safe(LEGACY_RUNTIME_INTEL)
            source = str(LEGACY_RUNTIME_INTEL)
            used_legacy = True

    if not payload:
        payload = {
            "status": "NO_CACHED_SCREENER_DATA",
            "generated_at_ist": _now_ist_iso(),
            "screen_candidates": [],
            "companies": {},
        }
        source = "none"

    result = dict(payload)
    result.setdefault("source_path", source)
    age_h = screener_intel_age_hours(result)
    result["age_hours"] = age_h
    result["is_legacy_fallback"] = used_legacy
    result["is_stale"] = bool(used_legacy or age_h is None or age_h > 24.0)
    result["lag_note"] = SCREENER_INTRADAY_LAG_NOTE

    screen_ts = result.get("screen_updated_at_ist") or result.get("timestamp")
    screen_age_h = _iso_timestamp_age_hours(screen_ts)
    result["screen_age_hours"] = screen_age_h
    result["screen_is_stale"] = bool(
        result.get("screen_status") in ("EXTENSION_LOGIN_REQUIRED", "EMPTY_SCREEN")
        or (bool(result.get("screen_candidates")) and (screen_age_h is None or screen_age_h > 24.0))
    )

    if symbol:
        sym = _normalize_symbol(symbol)
        sm = lookup_symbol_intel(sym, result)
        result["symbol_match"] = sm
        if sm is not None:
            result["company_age_hours"] = sm.get("age_hours")
            result["company_is_stale"] = bool(sm.get("is_stale"))
    return result


def lookup_symbol_intel(
    symbol: str,
    intel: Optional[Dict[str, Any]] = None,
    *,
    max_age_hours: float = DEFAULT_COMPANY_MAX_AGE_HOURS,
) -> Optional[Dict[str, Any]]:
    """Fast local lookup of scored fundamental/news flags with per-company staleness and re-scoring."""
    sym = _normalize_symbol(symbol)
    if not sym:
        return None
    data = intel if intel is not None else load_latest_screener_intel()
    fallback_age = data.get("age_hours")

    companies = data.get("companies") or {}
    if isinstance(companies, dict) and sym in companies and isinstance(companies[sym], dict):
        return _enrich_and_rescore_company_entry(
            sym, companies[sym], max_age_hours=max_age_hours, fallback_age_hours=fallback_age
        )

    sym_match = data.get("symbol_match")
    if isinstance(sym_match, dict) and _normalize_symbol(str(sym_match.get("symbol", ""))) == sym:
        return _enrich_and_rescore_company_entry(
            sym, sym_match, max_age_hours=max_age_hours, fallback_age_hours=fallback_age
        )

    snap = data.get("company_snapshot")
    if isinstance(snap, dict) and _normalize_symbol(str(snap.get("symbol", ""))) == sym:
        return _enrich_and_rescore_company_entry(
            sym, snap, max_age_hours=max_age_hours, fallback_age_hours=fallback_age
        )

    if _normalize_symbol(str(data.get("symbol", ""))) == sym and (
        "risk_bucket" in data or "bot_score" in data or "ratios" in data
    ):
        return _enrich_and_rescore_company_entry(
            sym, data, max_age_hours=max_age_hours, fallback_age_hours=fallback_age
        )

    for cand in data.get("screen_candidates") or []:
        if isinstance(cand, dict) and _normalize_symbol(str(cand.get("symbol", ""))) == sym:
            cand_out = dict(cand)
            scr_age = data.get("screen_age_hours") if data.get("screen_age_hours") is not None else fallback_age
            cand_out["age_hours"] = scr_age
            cand_out["is_stale"] = bool(
                data.get("screen_is_stale") or scr_age is None or scr_age > float(max_age_hours)
            )
            cand_out["lag_note"] = SCREENER_INTRADAY_LAG_NOTE
            return cand_out
    return None


@dataclass
class ScreenerJob:
    id: str
    job_type: str  # "company" | "screen"
    symbol: str = ""
    query: str = ""
    url: str = ""
    created_at: float = field(default_factory=time.time)
    status: str = "PENDING"  # PENDING | DISPATCHED | DONE | ERROR
    result: Optional[Dict[str, Any]] = None
    event: threading.Event = field(default_factory=threading.Event, repr=False)

    def to_wire_job(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "job_id": self.id,
            "job_type": self.job_type,
            "symbol": self.symbol,
            "query": self.query,
            "url": self.url,
        }


class ScreenerBridgeState:
    """Thread-safe queue and persistence manager for :8776 Screener bridge."""

    def __init__(self, intel_path: Optional[Path] = None) -> None:
        self.intel_path = intel_path or DEFAULT_INTEL_PATH
        self._lock = threading.Lock()
        self._queue: List[str] = []
        self._jobs: Dict[str, ScreenerJob] = {}
        self.last_extension_poll_ts: float = 0.0
        self.last_result_ts: float = 0.0

    def is_extension_connected(self, max_age_s: float = 20.0) -> bool:
        if self.last_extension_poll_ts <= 0.0:
            return False
        return (time.time() - self.last_extension_poll_ts) <= max_age_s

    def enqueue(self, job_type: str, symbol: str = "", query: str = "", job_id: Optional[str] = None) -> ScreenerJob:
        jtype = "company" if str(job_type).lower() == "company" else "screen"
        sym = _normalize_symbol(symbol)
        q_text = str(query or (DEFAULT_SCREENER_QUERY if jtype == "screen" else "")).strip()
        if jtype == "company":
            url = f"https://www.screener.in/company/{sym}/consolidated/"
        elif q_text.startswith("http://") or q_text.startswith("https://"):
            url = q_text
        else:
            url = f"https://www.screener.in/screen/raw/?query={urllib.parse.quote_plus(q_text)}"

        job = ScreenerJob(
            id=str(job_id).strip() if job_id else str(uuid.uuid4()),
            job_type=jtype,
            symbol=sym,
            query=q_text,
            url=url,
        )
        with self._lock:
            self._jobs[job.id] = job
            self._queue.append(job.id)
        return job

    def pop_next_job(self) -> Optional[ScreenerJob]:
        with self._lock:
            self.last_extension_poll_ts = time.time()
            while self._queue:
                jid = self._queue.pop(0)
                job = self._jobs.get(jid)
                if job and job.status == "PENDING":
                    job.status = "DISPATCHED"
                    return job
        return None

    def get_job(self, job_id: str) -> Optional[ScreenerJob]:
        with self._lock:
            return self._jobs.get(job_id)

    def list_jobs(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)[:limit]
            return [
                {"job_id": j.id, "job_type": j.job_type, "symbol": j.symbol, "status": j.status}
                for j in jobs
            ]

    def complete_job(self, job_id: str, raw_payload: Dict[str, Any]) -> Dict[str, Any]:
        capture = raw_payload.get("result") if isinstance(raw_payload.get("result"), dict) else raw_payload
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                job = ScreenerJob(
                    id=job_id,
                    job_type=str(capture.get("job_type") or ("company" if capture.get("symbol") else "screen")),
                    symbol=_normalize_symbol(str(capture.get("symbol") or "")),
                    query=str(capture.get("query") or ""),
                )
                self._jobs[job_id] = job

            self.last_result_ts = time.time()
            error = capture.get("error")
            if error:
                scored_out: Dict[str, Any] = {
                    "status": "EXTENSION_CAPTURE_ERROR",
                    "job_id": job_id,
                    "job_type": job.job_type,
                    "symbol": job.symbol,
                    "error": str(error),
                    "captured_at": _now_ist_iso(),
                }
                job.status = "ERROR"
                job.result = scored_out
                job.event.set()
                return scored_out

            existing = _read_json_safe(self.intel_path) or {
                "screen_candidates": [],
                "companies": {},
            }
            existing["generated_at_ist"] = _now_ist_iso()
            existing["status"] = "OK"

            if job.job_type == "company" or (job.symbol and not capture.get("tables")):
                sym = job.symbol or _normalize_symbol(str(capture.get("symbol") or ""))
                company_scored = score_company_capture(sym, capture)
                companies = existing.get("companies") if isinstance(existing.get("companies"), dict) else {}
                companies[company_scored["symbol"]] = company_scored
                existing["companies"] = companies
                existing["company_snapshot"] = company_scored
                scored_out = {
                    "status": "OK",
                    "job_id": job_id,
                    "job_type": "company",
                    "company_snapshot": company_scored,
                }
            else:
                url_lower = str(capture.get("url") or "").lower()
                title_lower = str(capture.get("title") or "").lower()
                login_required = any(tok in url_lower for tok in ("/register", "/login", "/accounts/")) or (
                    "register - screener" in title_lower or "login - screener" in title_lower
                )
                candidates = [] if login_required else score_screen_capture(capture)
                existing["last_screen_query"] = job.query or capture.get("url", "")
                if candidates:
                    existing["screen_candidates"] = candidates
                    existing["screen_updated_at_ist"] = _now_ist_iso()
                    existing["screen_status"] = "OK"
                    existing.pop("timestamp", None)
                    companies = existing.get("companies") if isinstance(existing.get("companies"), dict) else {}
                    for c in candidates:
                        prev = companies.get(c["symbol"])
                        if isinstance(prev, dict) and prev.get("announcements"):
                            continue
                        companies[c["symbol"]] = c
                    existing["companies"] = companies
                    scored_out = {
                        "status": "OK",
                        "job_id": job_id,
                        "job_type": "screen",
                        "candidate_count": len(candidates),
                        "screen_candidates": candidates,
                    }
                else:
                    screen_status = "EXTENSION_LOGIN_REQUIRED" if login_required else "EMPTY_SCREEN"
                    existing["screen_status"] = screen_status
                    scored_out = {
                        "status": screen_status,
                        "job_id": job_id,
                        "job_type": "screen",
                        "url": capture.get("url") or "",
                        "candidate_count": 0,
                        "screen_candidates": [],
                        "cached_screen_candidates_count": len(existing.get("screen_candidates") or []),
                        "cached_screen_stale": True,
                        "note": (
                            "Screener /screen/raw/ redirected to login/register in Chrome; sign in on screener.in for live custom screens."
                            if login_required
                            else "Live screen returned 0 rows; existing cached screen_candidates were preserved untouched."
                        ),
                    }

            _atomic_write_json(self.intel_path, existing)
            job.status = "DONE"
            job.result = scored_out
            job.event.set()
            return scored_out

    def health_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            poll_age = round(time.time() - self.last_extension_poll_ts, 1) if self.last_extension_poll_ts > 0 else None
            pending = sum(1 for j in self._jobs.values() if j.status == "PENDING")
            done = sum(1 for j in self._jobs.values() if j.status == "DONE")
            return {
                "status": "ok",
                "extension_connected": self.is_extension_connected(),
                "last_extension_poll_age_s": poll_age,
                "pending_jobs": pending,
                "pending": pending,
                "completed_jobs": done,
                "results": done,
                "intel_path": str(self.intel_path),
            }


def _make_handler(state: ScreenerBridgeState):
    class _ScreenerHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # pragma: no cover
            return

        def _send_json(self, code: int, body: Dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()

        def do_GET(self) -> None:
            path = urllib.parse.urlparse(self.path).path.rstrip("/")
            if path == "/health" or path == "":
                self._send_json(200, state.health_snapshot())
                return

            if path == "/jobs":
                self._send_json(200, {"jobs": state.list_jobs()})
                return

            if path == "/jobs/next":
                job = state.pop_next_job()
                if job is None:
                    self.send_response(204)
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    return
                self._send_json(200, {"job": job.to_wire_job()})
                return

            if path.startswith("/jobs/"):
                jid = path[len("/jobs/"):].split("/")[0]
                job = state.get_job(jid)
                if job is None:
                    self._send_json(404, {"error": "JOB_NOT_FOUND", "job_id": jid})
                    return
                self._send_json(
                    200,
                    {"job_id": job.id, "status": job.status, "result": job.result},
                )
                return

            if path == "/intel":
                self._send_json(200, load_latest_screener_intel(intel_path=state.intel_path))
                return

            self._send_json(404, {"error": "NOT_FOUND"})

        def do_POST(self) -> None:
            path = urllib.parse.urlparse(self.path).path.rstrip("/")
            try:
                body = self._read_json_body()
            except Exception as exc:
                self._send_json(400, {"error": f"INVALID_JSON:{exc}"})
                return

            if path in ("/enqueue", "/jobs"):
                raw_job = body.get("job") if isinstance(body.get("job"), dict) else body
                job = state.enqueue(
                    job_type=str(raw_job.get("job_type") or "company"),
                    symbol=str(raw_job.get("symbol") or ""),
                    query=str(raw_job.get("query") or ""),
                    job_id=raw_job.get("id") or raw_job.get("job_id"),
                )
                wait_s = float(body.get("wait_seconds") or 0.0)
                if wait_s > 0:
                    job.event.wait(timeout=wait_s)
                self._send_json(
                    200,
                    {
                        "job_id": job.id,
                        "status": job.status,
                        "extension_connected": state.is_extension_connected(),
                        "result": job.result,
                    },
                )
                return

            if path.startswith("/jobs/") and (path.endswith("/result") or path.endswith("/results")):
                parts = [p for p in path.split("/") if p]
                if len(parts) >= 3 and parts[0] == "jobs":
                    jid = parts[1]
                    out = state.complete_job(jid, body)
                    self._send_json(200, out)
                    return

            self._send_json(404, {"error": "NOT_FOUND"})

    return _ScreenerHandler


class ScreenerBridgeServer:
    """Lifecycle wrapper around ThreadingHTTPServer for Screener bridge."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 8776,
        intel_path: Optional[Path] = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.state = ScreenerBridgeState(intel_path=intel_path)
        self._httpd = ThreadingHTTPServer((self.host, self.port), _make_handler(self.state))
        self._httpd.daemon_threads = True
        self.actual_port = self._httpd.server_address[1]
        self._thread: Optional[threading.Thread] = None

    def start(self, blocking: bool = False) -> "ScreenerBridgeServer":
        if blocking:
            self._httpd.serve_forever()
            return self
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True, name="screener-bridge")
        self._thread.start()
        return self

    def stop(self) -> None:
        try:
            self._httpd.shutdown()
            self._httpd.server_close()
        except Exception:
            pass


def start_screener_server(
    host: str = "127.0.0.1",
    port: int = 8776,
    intel_path: Optional[Path] = None,
    blocking: bool = False,
) -> ScreenerBridgeServer:
    srv = ScreenerBridgeServer(host=host, port=port, intel_path=intel_path)
    return srv.start(blocking=blocking)


def _http_json(url: str, payload: Optional[Dict[str, Any]] = None, timeout_s: float = 5.0) -> Optional[Dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except Exception:
        return None


def is_bridge_running(host: str = "127.0.0.1", port: int = 8776) -> Dict[str, Any]:
    health = _http_json(f"http://{host}:{port}/health", timeout_s=1.2)
    if health:
        health["running"] = True
        return health
    return {"running": False, "extension_connected": False}


def _fetch_url_text(url: str, timeout_s: float = 4.0) -> Optional[Tuple[int, str, str]]:
    """Fetches UTF-8 text from an HTTP/HTTPS URL cleanly with browser headers."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.8,*/*;q=0.7",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            final_url = str(getattr(resp, "geturl", lambda: url)() or url)
            raw = resp.read().decode("utf-8", errors="ignore")
            return status, final_url, raw
    except Exception:
        return None


def _parse_bs_number(val_str: str) -> Optional[float]:
    parsed = _parse_float(val_str)
    return parsed


def parse_screener_company_html(symbol: str, html: str, *, url: str = "") -> Dict[str, Any]:
    """Parses Screener.in public company HTML into capture payload for `score_company_capture`."""
    sym = _normalize_symbol(symbol)
    raw_html = str(html or "")
    if not raw_html.strip():
        return {"ok": False, "error": "EMPTY_HTML"}

    title = sym
    ratios: Dict[str, Any] = {}
    announcements: List[Dict[str, str]] = []
    cons_list: List[str] = []
    clean_text = ""

    if BeautifulSoup is not None:
        soup = BeautifulSoup(raw_html, "html.parser")
        if soup.title and soup.title.string:
            title = str(soup.title.string).strip()
        lower_t = title.lower()
        if any(tok in lower_t for tok in ("register - screener", "login - screener", "page not found", "404")):
            return {"ok": False, "error": "NOT_FOUND_OR_LOGIN", "title": title}

        for li in soup.select("#top-ratios li"):
            n_el = li.select_one(".name")
            v_el = li.select_one(".value")
            if n_el and v_el:
                k = n_el.get_text(" ", strip=True)
                v = v_el.get_text(" ", strip=True)
                if k:
                    ratios[k] = v

        # Compounded sales/profit growth (TTM prioritized over 3 Years)
        for tbl in soup.select("table.ranges-table"):
            hdr_el = tbl.select_one("th")
            h_txt = hdr_el.get_text(" ", strip=True).lower() if hdr_el else ""
            row_map: Dict[str, str] = {}
            for tr in tbl.select("tr")[1:]:
                tds = [td.get_text(" ", strip=True) for td in tr.select("td")]
                if len(tds) >= 2:
                    row_map[tds[0].rstrip(":").strip().lower()] = tds[1]
            chosen = row_map.get("ttm") or row_map.get("3 years") or row_map.get("last year")
            if chosen is not None and _parse_float(chosen) is not None:
                if "sales growth" in h_txt and "Sales growth" not in ratios:
                    ratios["Sales growth"] = chosen
                elif "profit growth" in h_txt and "Profit growth" not in ratios:
                    ratios["Profit growth"] = chosen

        # Balance sheet fallback for Debt / Equity when absent from top-ratios
        if _find_metric(ratios, "debt to equity", "debt / eq", "d/e") is None:
            bs_sec = soup.select_one("#balance-sheet")
            if bs_sec is not None:
                borrowings: Optional[float] = None
                eq_cap: Optional[float] = None
                reserves: Optional[float] = None
                for tr in bs_sec.select("tbody tr"):
                    tds = [td.get_text(" ", strip=True) for td in tr.select("td")]
                    if len(tds) < 2:
                        continue
                    label = tds[0].lower()
                    latest_val = _parse_bs_number(tds[-1])
                    if latest_val is None:
                        continue
                    if "borrow" in label and borrowings is None:
                        borrowings = latest_val
                    elif "equity capital" in label and eq_cap is None:
                        eq_cap = latest_val
                    elif "reserves" in label and reserves is None:
                        reserves = latest_val
                if borrowings is not None and (eq_cap is not None or reserves is not None):
                    net_worth = (eq_cap or 0.0) + (reserves or 0.0)
                    if net_worth > 0.0:
                        ratios["Debt to equity"] = f"{round(max(0.0, borrowings) / net_worth, 2):.2f}"

        # Documents / corporate announcements (keep actual filings ahead of annual report archive links)
        doc_sec = soup.select_one("#documents")
        ann_scope = doc_sec.select("ul.list-links li") if doc_sec is not None else soup.select(".announcements li, ul.list-links li")
        real_anns: List[str] = []
        annual_anns: List[str] = []
        for li in ann_scope:
            txt = li.get_text(" ", strip=True)
            if not txt or len(txt) < 10:
                continue
            cleaned = txt[:240]
            if cleaned.lower().startswith("annual report "):
                annual_anns.append(cleaned)
            else:
                real_anns.append(cleaned)
        announcements = [{"title": ln} for ln in (real_anns + annual_anns[:2])[:25]]

        for li in soup.select(".cons li"):
            c_txt = li.get_text(" ", strip=True)
            if c_txt:
                cons_list.append(c_txt)

        clean_text = soup.get_text(" ", strip=True)
    else:  # pragma: no cover - bs4 fallback
        t_m = re.search(r"<title[^>]*>(.*?)</title>", raw_html, flags=re.I | re.S)
        if t_m:
            title = re.sub(r"\s+", " ", t_m.group(1)).strip()
        clean_text = re.sub(r"<[^>]+>", " ", raw_html)
        clean_text = re.sub(r"\s+", " ", clean_text)

    if _find_metric(ratios, "pledged") is None and clean_text:
        p_m = re.search(
            r"Pledged\s*(?:percentage|holding|shares)?[^0-9%]{0,36}(\d+(?:\.\d+)?)\s*%",
            clean_text,
            flags=re.IGNORECASE,
        )
        if p_m:
            ratios["Pledged percentage"] = f"{p_m.group(1)}%"

    numeric_ratio_count = sum(1 for v in ratios.values() if _parse_float(v) is not None)
    if numeric_ratio_count == 0 and not announcements:
        return {"ok": False, "error": "NO_RATIOS_OR_DOCS_PARSED", "title": title}

    clean_title = re.sub(r"\s+share\s+price\s*$", "", title.split("|")[0], flags=re.IGNORECASE).strip()
    return {
        "ok": True,
        "symbol": sym,
        "title": clean_title or sym,
        "url": url or f"https://www.screener.in/company/{sym}/consolidated/",
        "captured_at": _now_ist_iso(),
        "ratios": ratios,
        "announcements": announcements,
        "cons": cons_list[:8],
    }


def _symbol_match_tokens(symbol: str, company_name: str = "") -> Tuple[str, List[str]]:
    sym = _normalize_symbol(symbol)
    words = [
        re.sub(r"[^a-z0-9]", "", w.lower())
        for w in str(company_name or "").split()
    ]
    core = [w for w in words if len(w) >= 3 and w not in _COMPANY_NAME_STOPWORDS]
    phrases: List[str] = []
    if len(core) >= 2:
        phrases.append(f"{core[0]} {core[1]}")
    for w in core:
        if len(w) >= 7 and w not in _GENERIC_SOLO_WORDS:
            phrases.append(w)
    return sym, list(dict.fromkeys(phrases))


def match_live_news_for_symbol(
    symbol: str,
    headlines: Sequence[Dict[str, Any]],
    *,
    company_name: str = "",
) -> List[Dict[str, Any]]:
    """Matches breaking RSS/Dhan headlines cleanly against ticker symbols or multi-word company names."""
    sym, name_phrases = _symbol_match_tokens(symbol, company_name=company_name)
    if not sym:
        return []
    short_sym_re = re.compile(rf"\b{re.escape(sym)}\b") if len(sym) <= 3 else re.compile(
        rf"\b{re.escape(sym)}\b", flags=re.IGNORECASE
    )
    matched: List[Dict[str, Any]] = []
    for item in headlines:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        stock_tag = _normalize_symbol(str(item.get("stock") or item.get("symbol") or ""))
        if not title and not stock_tag:
            continue
        title_l = title.lower()
        is_hit = bool(
            (stock_tag and stock_tag == sym)
            or (title and short_sym_re.search(title))
            or any(re.search(rf"\b{re.escape(ph)}\b", title_l) for ph in name_phrases)
        )
        if is_hit:
            matched.append(dict(item))
    return matched


def fetch_live_market_news_direct(
    *,
    ttl_s: float = 90.0,
    timeout_s: float = 2.5,
    feeds: Optional[Sequence[Tuple[str, str]]] = None,
    extra_headlines: Optional[Sequence[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Fetches low-latency Indian market RSS headlines concurrently (~50-300ms) with cache."""
    now_ts = time.time()
    use_default = feeds is None
    if use_default and ttl_s > 0.0:
        with _NEWS_CACHE_LOCK:
            cached_items = _NEWS_CACHE.get("items") or []
            if cached_items and (now_ts - float(_NEWS_CACHE.get("ts") or 0.0)) <= ttl_s:
                items = [dict(x) for x in cached_items]
            else:
                items = []
    else:
        items = []

    if not items:
        target_feeds = list(feeds if feeds is not None else DEFAULT_LIVE_NEWS_FEEDS)

        def _pull_rss(src_name: str, feed_url: str) -> List[Dict[str, Any]]:
            fetched = _fetch_url_text(feed_url, timeout_s=timeout_s)
            if not fetched or not fetched[2]:
                return []
            out_rows: List[Dict[str, Any]] = []
            try:
                root = ET.fromstring(fetched[2])
                for it in root.findall(".//item")[:40]:
                    ttl = str(it.findtext("title") or "").strip()
                    if not ttl:
                        continue
                    out_rows.append({
                        "source": src_name,
                        "title": ttl,
                        "published": str(it.findtext("pubDate") or "").strip(),
                        "link": str(it.findtext("link") or "").strip(),
                    })
            except Exception:
                return []
            return out_rows

        fetched_rows: List[Dict[str, Any]] = []
        if target_feeds:
            with ThreadPoolExecutor(max_workers=min(4, len(target_feeds))) as pool:
                futs = [pool.submit(_pull_rss, nm, u) for nm, u in target_feeds]
                for fut in futs:
                    try:
                        fetched_rows.extend(fut.result(timeout=timeout_s + 0.5))
                    except Exception:
                        continue
        items = fetched_rows
        if use_default and ttl_s > 0.0 and items:
            with _NEWS_CACHE_LOCK:
                _NEWS_CACHE["ts"] = now_ts
                _NEWS_CACHE["items"] = [dict(x) for x in items]

    combined: List[Dict[str, Any]] = []
    seen_titles: set = set()
    for src in list(extra_headlines or []) + list(items):
        if not isinstance(src, dict):
            continue
        t = str(src.get("title") or "").strip()
        key = t.lower()
        if not t or key in seen_titles:
            continue
        seen_titles.add(key)
        combined.append(dict(src))
    return combined


def _merge_company_into_intel_file(company_scored: Dict[str, Any], intel_path: Optional[Path] = None) -> None:
    target = intel_path or DEFAULT_INTEL_PATH
    with _INTEL_FILE_LOCK:
        existing = _read_json_safe(target) or {"screen_candidates": [], "companies": {}}
        companies = existing.get("companies") if isinstance(existing.get("companies"), dict) else {}
        companies[company_scored["symbol"]] = company_scored
        existing["companies"] = companies
        existing["company_snapshot"] = company_scored
        existing["generated_at_ist"] = _now_ist_iso()
        existing["status"] = "OK"
        _atomic_write_json(target, existing)


def fetch_company_direct(
    symbol: str,
    *,
    persist: bool = True,
    intel_path: Optional[Path] = None,
    timeout_s: float = 4.0,
    include_live_news: bool = True,
    extra_headlines: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Fetches & scores Screener company HTML + zero-lag RSS news directly in pure Python."""
    sym = _normalize_symbol(symbol)
    if not sym:
        return {"status": "ERROR", "error": "INVALID_SYMBOL"}

    encoded = urllib.parse.quote(sym)
    urls_to_try = [
        f"https://www.screener.in/company/{encoded}/consolidated/",
        f"https://www.screener.in/company/{encoded}/",
    ]
    parsed: Optional[Dict[str, Any]] = None
    for candidate_url in urls_to_try:
        fetched = _fetch_url_text(candidate_url, timeout_s=timeout_s)
        if not fetched:
            continue
        _, final_url, html = fetched
        cand = parse_screener_company_html(sym, html, url=final_url)
        if cand.get("ok"):
            parsed = cand
            break

    if parsed is None:
        search_res = _fetch_url_text(
            f"https://www.screener.in/api/company/search/?q={urllib.parse.quote_plus(sym)}",
            timeout_s=min(timeout_s, 3.0),
        )
        if search_res and search_res[2]:
            try:
                matches = json.loads(search_res[2])
                if isinstance(matches, list) and matches:
                    rel_url = str(matches[0].get("url") or "").strip()
                    if rel_url.startswith("/"):
                        fetched = _fetch_url_text(f"https://www.screener.in{rel_url}", timeout_s=timeout_s)
                        if fetched:
                            cand = parse_screener_company_html(sym, fetched[2], url=fetched[1])
                            if cand.get("ok"):
                                parsed = cand
            except Exception:
                pass

    if parsed is None:
        return {"status": "DIRECT_FETCH_FAILED", "symbol": sym}

    matched_news: List[Dict[str, Any]] = []
    if include_live_news:
        try:
            all_news = fetch_live_market_news_direct(extra_headlines=extra_headlines)
            matched_news = match_live_news_for_symbol(
                sym, all_news, company_name=str(parsed.get("title") or "")
            )
        except Exception:
            matched_news = []

    merged_anns = list(parsed.get("announcements") or [])
    if matched_news:
        live_rows = [
            {"title": f"[{n.get('source', 'NEWS')}] {n['title']}"}
            for n in matched_news[:6]
            if n.get("title")
        ]
        merged_anns = live_rows + merged_anns

    scored = score_company_capture(
        sym,
        {
            "symbol": sym,
            "title": parsed.get("title") or sym,
            "url": parsed.get("url"),
            "captured_at": parsed.get("captured_at") or _now_ist_iso(),
            "ratios": parsed.get("ratios") or {},
            "announcements": merged_anns,
        },
    )
    cons_notes = list(parsed.get("cons") or [])
    if cons_notes:
        scored["screener_cons"] = cons_notes
    if matched_news:
        scored["live_news"] = matched_news[:6]
    scored["data_origin"] = "DIRECT_PYTHON_SCREENER"
    scored["age_hours"] = 0.0
    scored["is_stale"] = False
    scored["lag_note"] = (
        "Fundamentals/filings refreshed directly via Python Screener HTML + live RSS news fusion."
        if matched_news
        else SCREENER_INTRADAY_LAG_NOTE
    )

    if persist:
        _merge_company_into_intel_file(scored, intel_path=intel_path)

    return {
        "status": "OK",
        "source": "DIRECT_PYTHON_SCREENER",
        "extension_connected": False,
        "lag_note": scored["lag_note"],
        "company_snapshot": scored,
        "symbol_match": scored,
        "live_news": matched_news[:6],
    }


def refresh_companies_direct(
    symbols: Sequence[str],
    *,
    max_workers: int = 4,
    timeout_s: float = 4.0,
    intel_path: Optional[Path] = None,
    max_age_hours: float = 12.0,
    include_live_news: bool = True,
) -> Dict[str, Any]:
    """Concurrently warms Screener company cache in pure Python for a list of F&O tickers."""
    clean_syms = list(dict.fromkeys(_normalize_symbol(s) for s in symbols if _normalize_symbol(s)))
    existing = load_latest_screener_intel(intel_path=intel_path)
    to_fetch: List[str] = []
    skipped_fresh: List[str] = []
    for s in clean_syms:
        sm = lookup_symbol_intel(s, existing, max_age_hours=max_age_hours)
        if (
            sm
            and not sm.get("is_stale")
            and (
                sm.get("data_origin") == "DIRECT_PYTHON_SCREENER"
                or (sm.get("metrics") or {}).get("pledged_pct") is not None
            )
        ):
            skipped_fresh.append(s)
        else:
            to_fetch.append(s)

    refreshed: List[str] = []
    failed: List[str] = []
    if to_fetch:
        shared_news = fetch_live_market_news_direct() if include_live_news else []
        with ThreadPoolExecutor(max_workers=max(1, min(int(max_workers), len(to_fetch)))) as pool:
            futs = {
                s: pool.submit(
                    fetch_company_direct,
                    s,
                    persist=False,
                    timeout_s=timeout_s,
                    include_live_news=False,
                )
                for s in to_fetch
            }
            target = intel_path or DEFAULT_INTEL_PATH
            with _INTEL_FILE_LOCK:
                doc = _read_json_safe(target) or {"screen_candidates": [], "companies": {}}
                companies = doc.get("companies") if isinstance(doc.get("companies"), dict) else {}
                for s, fut in futs.items():
                    try:
                        res = fut.result(timeout=timeout_s + 2.0)
                    except Exception:
                        res = None
                    snap = res.get("company_snapshot") if (isinstance(res, dict) and res.get("status") == "OK") else None
                    if isinstance(snap, dict):
                        if shared_news:
                            m_news = match_live_news_for_symbol(s, shared_news, company_name=str(snap.get("name") or ""))
                            if m_news:
                                anns = [{"title": f"[{n.get('source', 'NEWS')}] {n['title']}"} for n in m_news[:5]] + [
                                    {"title": a} for a in (snap.get("announcements") or [])
                                ]
                                snap = score_company_capture(
                                    s,
                                    {
                                        "symbol": s,
                                        "title": snap.get("name") or s,
                                        "url": snap.get("url"),
                                        "captured_at": snap.get("captured_at") or _now_ist_iso(),
                                        "ratios": snap.get("ratios") or {},
                                        "announcements": anns,
                                    },
                                )
                                snap["live_news"] = m_news[:5]
                                snap["data_origin"] = "DIRECT_PYTHON_SCREENER"
                                snap["age_hours"] = 0.0
                                snap["is_stale"] = False
                        companies[s] = snap
                        refreshed.append(s)
                    else:
                        failed.append(s)
                if refreshed:
                    doc["companies"] = companies
                    doc["generated_at_ist"] = _now_ist_iso()
                    doc["status"] = "OK"
                    _atomic_write_json(target, doc)

    return {
        "status": "OK",
        "refreshed": refreshed,
        "skipped_fresh": skipped_fresh,
        "failed": failed,
    }


def _parse_simple_screen_filters(query: str) -> List[Tuple[str, str, float]]:
    """Extracts basic numeric metric clauses like 'Return on capital employed > 15'."""
    key_map = {
        "sales growth": "sales_growth_pct",
        "profit growth": "profit_growth_pct",
        "return on capital employed": "roce_pct",
        "roce": "roce_pct",
        "return on equity": "roe_pct",
        "roe": "roe_pct",
        "market capitalization": "market_cap_cr",
        "market cap": "market_cap_cr",
        "debt to equity": "debt_to_equity",
        "pledged percentage": "pledged_pct",
        "stock p/e": "pe",
    }
    clauses: List[Tuple[str, str, float]] = []
    for lhs, op, rhs in re.findall(r"([A-Za-z0-9 /._-]+?)\s*(>=|<=|>|<)\s*(-?\d+(?:\.\d+)?)", str(query or "")):
        norm = re.sub(r"\s+", " ", lhs.strip().lower())
        norm = re.sub(r"^(?:and|or)\s+", "", norm)
        metric_k = key_map.get(norm)
        if metric_k:
            try:
                clauses.append((metric_k, op, float(rhs)))
            except ValueError:
                pass
    return clauses


def run_local_screen(
    query: str = DEFAULT_SCREENER_QUERY,
    *,
    intel_path: Optional[Path] = None,
    limit: int = 30,
) -> List[Dict[str, Any]]:
    """Filters locally cached/refreshed Screener company universe in Python without Chrome login."""
    data = load_latest_screener_intel(intel_path=intel_path)
    pool_map: Dict[str, Dict[str, Any]] = {}
    for s_sym, raw in (data.get("companies") or {}).items():
        if isinstance(raw, dict):
            norm_s = _normalize_symbol(s_sym)
            if norm_s:
                pool_map[norm_s] = _enrich_and_rescore_company_entry(
                    norm_s, raw, fallback_age_hours=data.get("age_hours")
                )
    for cand in data.get("screen_candidates") or []:
        if isinstance(cand, dict):
            norm_s = _normalize_symbol(str(cand.get("symbol") or ""))
            if norm_s and norm_s not in pool_map:
                pool_map[norm_s] = _enrich_and_rescore_company_entry(
                    norm_s, cand, fallback_age_hours=data.get("age_hours")
                )

    filters = _parse_simple_screen_filters(query)
    matched: List[Dict[str, Any]] = []
    for sym, entry in pool_map.items():
        metrics = entry.get("metrics") or {}
        ok = True
        for m_key, op, thresh in filters:
            val = metrics.get(m_key)
            if val is None:
                continue  # Don't drop legacy entries lacking an optional ratio column
            fval = float(val)
            if op == ">" and not (fval > thresh):
                ok = False
            elif op == ">=" and not (fval >= thresh):
                ok = False
            elif op == "<" and not (fval < thresh):
                ok = False
            elif op == "<=" and not (fval <= thresh):
                ok = False
            if not ok:
                break
        if ok:
            matched.append(entry)

    matched.sort(
        key=lambda e: (float(e.get("bot_score") or 0.0), float(((e.get("metrics") or {}).get("market_cap_cr") or 0.0))),
        reverse=True,
    )
    return matched[: max(1, int(limit))]


def _dispatch_or_cached(
    job_type: str,
    symbol: str = "",
    query: str = "",
    host: str = "127.0.0.1",
    port: int = 8776,
    timeout_s: float = 12.0,
    intel_path: Optional[Path] = None,
    allow_direct_http: bool = True,
    prefer_cache_max_age_hours: float = 6.0,
    include_live_news: bool = True,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    health = is_bridge_running(host=host, port=port)
    if health.get("running") and health.get("extension_connected") and not force_refresh:
        res = _http_json(
            f"http://{host}:{port}/enqueue",
            payload={
                "job_type": job_type,
                "symbol": symbol,
                "query": query,
                "wait_seconds": timeout_s,
            },
            timeout_s=timeout_s + 2.0,
        )
        if res and res.get("status") == "DONE" and res.get("result"):
            out = {
                "source": "LIVE_SCREENER_EXTENSION",
                "extension_connected": True,
                "lag_note": SCREENER_INTRADAY_LAG_NOTE,
                **res["result"],
            }
            if isinstance(out.get("company_snapshot"), dict):
                snap_live = dict(out["company_snapshot"])
                snap_live.setdefault("age_hours", 0.0)
                snap_live.setdefault("is_stale", False)
                snap_live["lag_note"] = SCREENER_INTRADAY_LAG_NOTE
                out["company_snapshot"] = snap_live
            return out
        if job_type == "company" and symbol and allow_direct_http:
            direct = fetch_company_direct(
                symbol, persist=True, intel_path=intel_path, timeout_s=min(timeout_s, 4.0), include_live_news=include_live_news
            )
            if direct.get("status") == "OK":
                return direct
        fallback_payload = {
            "source": "EXTENSION_TIMEOUT_FALLBACK",
            "extension_connected": bool(health.get("extension_connected")),
            "cached_fallback": True,
            "job_response": res,
            **load_latest_screener_intel(symbol=symbol or None, intel_path=intel_path),
        }
        if job_type == "screen":
            fallback_payload["local_screen_candidates"] = run_local_screen(query or DEFAULT_SCREENER_QUERY, intel_path=intel_path)
        return fallback_payload

    if job_type == "company" and symbol:
        cached_check = load_latest_screener_intel(symbol=symbol, intel_path=intel_path)
        sm = cached_check.get("symbol_match")
        cache_is_rich_fresh = bool(
            not force_refresh
            and isinstance(sm, dict)
            and not sm.get("is_stale")
            and isinstance(sm.get("age_hours"), (int, float))
            and float(sm["age_hours"]) <= float(prefer_cache_max_age_hours)
            and (
                sm.get("data_origin") == "DIRECT_PYTHON_SCREENER"
                or (sm.get("metrics") or {}).get("pledged_pct") is not None
                or (sm.get("metrics") or {}).get("sales_growth_pct") is not None
            )
        )
        if cache_is_rich_fresh and isinstance(sm, dict):
            live_hits = (
                match_live_news_for_symbol(symbol, fetch_live_market_news_direct(), company_name=str(sm.get("name") or ""))
                if include_live_news
                else []
            )
            return {
                "source": "CACHED_SCREENER_INTEL",
                "bridge_running": bool(health.get("running")),
                "extension_connected": bool(health.get("extension_connected")),
                "company_snapshot": sm,
                "live_news": live_hits[:6],
                **cached_check,
            }
        if allow_direct_http:
            direct = fetch_company_direct(
                symbol,
                persist=True,
                intel_path=intel_path,
                timeout_s=min(float(timeout_s), 5.0),
                include_live_news=include_live_news,
            )
            if direct.get("status") == "OK":
                return direct

    cached = load_latest_screener_intel(symbol=symbol or None, intel_path=intel_path)
    out_cached: Dict[str, Any] = {
        "source": "CACHED_SCREENER_INTEL",
        "bridge_running": bool(health.get("running")),
        "extension_connected": bool(health.get("extension_connected")),
        "note": (
            "Screener Chrome extension is offline; served from local cache"
            + (" / direct Python fallback." if allow_direct_http else ".")
        ),
        **cached,
    }
    if job_type == "screen":
        out_cached["local_screen_candidates"] = run_local_screen(query or DEFAULT_SCREENER_QUERY, intel_path=intel_path)
    return out_cached


def query_company(
    symbol: str,
    host: str = "127.0.0.1",
    port: int = 8776,
    timeout_s: float = 12.0,
    intel_path: Optional[Path] = None,
    *,
    allow_direct_http: bool = True,
    prefer_cache_max_age_hours: float = 6.0,
    include_live_news: bool = True,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """Queries Screener company fundamentals & filings directly in Python (or Chrome :8776 when connected)."""
    sym = _normalize_symbol(symbol)
    if not sym:
        return {"status": "ERROR", "error": "INVALID_SYMBOL"}
    return _dispatch_or_cached(
        job_type="company",
        symbol=sym,
        host=host,
        port=port,
        timeout_s=timeout_s,
        intel_path=intel_path,
        allow_direct_http=allow_direct_http,
        prefer_cache_max_age_hours=prefer_cache_max_age_hours,
        include_live_news=include_live_news,
        force_refresh=force_refresh,
    )


def run_screen(
    query: str = DEFAULT_SCREENER_QUERY,
    host: str = "127.0.0.1",
    port: int = 8776,
    timeout_s: float = 15.0,
    intel_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Runs a Screener query via Chrome extension or falls back to local Python F&O screening."""
    return _dispatch_or_cached(
        job_type="screen",
        query=query,
        host=host,
        port=port,
        timeout_s=timeout_s,
        intel_path=intel_path,
    )


if __name__ == "__main__":  # pragma: no cover
    srv = start_screener_server(blocking=False)
    print(f"Screener bridge listening on http://{srv.host}:{srv.actual_port}")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        srv.stop()
