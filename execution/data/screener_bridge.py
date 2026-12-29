#!/usr/bin/env python3
"""
Screener.in Chrome Extension Bridge (:8776) & Lightweight Scoring Engine.

Implements the HTTP polling queue expected by `common/extensions/screener_bridge/background.js`
and scores company fundamentals, announcements, and screen results into
`execution/runtime/screener_intelligence.json` for Cockpit & AI Trader MCP queries.
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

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


def _dispatch_or_cached(
    job_type: str,
    symbol: str = "",
    query: str = "",
    host: str = "127.0.0.1",
    port: int = 8776,
    timeout_s: float = 12.0,
    intel_path: Optional[Path] = None,
) -> Dict[str, Any]:
    health = is_bridge_running(host=host, port=port)
    if health.get("running") and health.get("extension_connected"):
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
        return {
            "source": "EXTENSION_TIMEOUT_FALLBACK",
            "extension_connected": bool(health.get("extension_connected")),
            "cached_fallback": True,
            "job_response": res,
            **load_latest_screener_intel(symbol=symbol or None, intel_path=intel_path),
        }

    cached = load_latest_screener_intel(symbol=symbol or None, intel_path=intel_path)
    return {
        "source": "CACHED_SCREENER_INTEL",
        "bridge_running": bool(health.get("running")),
        "extension_connected": bool(health.get("extension_connected")),
        "note": (
            "Screener Chrome extension is not actively polling :8776; returning cached intelligence. "
            "Open Screener.in in Chrome with the Screener Bridge extension enabled & start guardian for live scrape."
        ),
        **cached,
    }


def query_company(
    symbol: str,
    host: str = "127.0.0.1",
    port: int = 8776,
    timeout_s: float = 12.0,
    intel_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Queries live Screener.in company fundamentals/announcements via Chrome extension or returns cached intel."""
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
    )


def run_screen(
    query: str = DEFAULT_SCREENER_QUERY,
    host: str = "127.0.0.1",
    port: int = 8776,
    timeout_s: float = 15.0,
    intel_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Runs a live Screener.in query via Chrome extension or returns cached screen candidates."""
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
