"""module_varuma.py — Machine-First Institutional Delivery & Pre-Market Ingestion Engine.

Varuma Alternate (Autonomous Institutional Pre-Market Candidate Feeder):
Designed for autonomous AI agents (Antigravity / Codex / Machine CIO):
1. Institutional Delivery & Turnover Analysis:
   - Scans NSE Bhavdata for delivery % and cash turnover (₹ Crores).
   - Enforces Institutional Deliverable Value floor (default >= ₹15 Cr) to eliminate penny stocks.
   - Enforces F&O Ban filter (rejects securities under ban to avoid regulatory & margin traps).
2. Pre-Open Call Auction Microstructure:
   - Ingests locked 09:07 AM Pre-Open auction orders from NSE (premarket.json).
   - Computes At-The-Open (ATO) Order Imbalance: (ATO_BUY - ATO_SELL) / (ATO_BUY + ATO_SELL).
   - Enforces ATO Order Rupee Value Floor (default >= ₹0.50 Cr) to filter out sub-institutional retail noise.
   - Computes Indicative Equilibrium Price (IEP) gap % vs previous cash close.
   - Rejects runaway exhaustion gaps (> 3.5%) vulnerable to market maker mean-reversion fades.
   - Selects "coiled sweet-spot" candidates (0.2% - 2.5% gap with institutional order imbalance).
3. Direct Official NSE Model Context Protocol (MCP) Integration:
   - Official CM Live Server: https://mcp.nseindia.in/cmmkt/mcp (live quotes, open bell, auction feeds).
   - Official Bhavcopy Server: https://mcp.nseindia.in/bhavcopy/cm/mcp (historical OHLCV, 52-week channels).
   - Enriches top candidates with 52-week channel position (e.g. 52w High Breakout vs 52w Low Breakdown).
4. Machine Conviction & Buildup Classification:
   - Identifies institutional state:
     - INSTITUTIONAL_LONG_BUILDUP: Gap >= 0, High Delivery, Institutional Buy ATO lock.
     - INSTITUTIONAL_SHORT_BUILDUP: Gap <= 0, Sell ATO lock, Heavy Distribution Turnover.
     - ABSORPTION_ACCUMULATION: Gap < 0, High Delivery, Strong Buy ATO lock (smart money buying dip).
     - EXHAUSTION_BREAKOUT: Runaway gap > 3.5% (fade risk).
     - SPECULATIVE_CHURN: Delivery < 30%, low conviction.
5. Macro-Tide Aware Autonomous Hopper Handoff:
   - Provides get_autonomous_hopper_spec() directly aligning candidate pools with Telemetry Macro Tide:
     - Under BEARISH_LIQUIDATION / PUT_BIAS: Primary hopper targets PE Breakdown leaders.
     - Under BULLISH_SQUEEZE / CALL_BIAS: Primary hopper targets CE Breakout leaders.
     - Protects the AI trader from taking suicide counter-trend breakout trades.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field, asdict
from datetime import datetime
import http.cookiejar
import json
import logging
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import urllib.request
from zoneinfo import ZoneInfo

logger = logging.getLogger("ModuleVaruma")
IST = ZoneInfo("Asia/Kolkata")


class NseOfficialMcpClient:
    """
    Direct client for Official NSE Model Context Protocol (MCP) servers:
    1. CM Live Server: https://mcp.nseindia.in/cmmkt/mcp
    2. Bhavcopy Server: https://mcp.nseindia.in/bhavcopy/cm/mcp
    Uses streamable HTTP JSON-RPC transport to query official exchange tools natively.
    """
    CM_LIVE_URL = "https://mcp.nseindia.in/cmmkt/mcp"
    BHAVCOPY_URL = "https://mcp.nseindia.in/bhavcopy/cm/mcp"

    def __init__(self, timeout: float = 3.5) -> None:
        self.timeout = timeout
        self._cookie_jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self._cookie_jar))
        self._headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36",
        }
        self._session_ids: Dict[str, Optional[str]] = {}

    def _ensure_initialized(self, url: str) -> Optional[str]:
        if url in self._session_ids:
            return self._session_ids[url]
        try:
            init_payload = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "AntigravityVaruma", "version": "1.0.0"},
                },
            }
            req = urllib.request.Request(
                url, data=json.dumps(init_payload).encode("utf-8"), headers=self._headers
            )
            with self._opener.open(req, timeout=self.timeout) as resp:
                sess_id = resp.headers.get("Mcp-Session-Id")
                self._session_ids[url] = sess_id
                return sess_id
        except Exception as exc:
            logger.debug("Failed initializing NSE MCP endpoint %s: %s", url, exc)
            return None

    def call_tool(self, url: str, tool_name: str, arguments: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        sess_id = self._ensure_initialized(url)
        call_payload = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }
        headers = dict(self._headers)
        if sess_id:
            headers["Mcp-Session-Id"] = sess_id
        try:
            req = urllib.request.Request(
                url, data=json.dumps(call_payload).encode("utf-8"), headers=headers
            )
            with self._opener.open(req, timeout=self.timeout) as resp:
                raw_body = resp.read().decode("utf-8")
                for line in raw_body.splitlines():
                    if line.startswith("data: "):
                        raw_body = line[6:]
                data = json.loads(raw_body)
                result = data.get("result", {})
                content = result.get("content", [])
                if content and isinstance(content, list):
                    raw_text = content[0].get("text", "")
                    try:
                        return json.loads(raw_text)
                    except Exception:
                        return {"raw_text": raw_text}
                return result
        except Exception as exc:
            logger.debug("Error calling NSE MCP tool %s: %s", tool_name, exc)
            return None

    def call_any_tool(
        self,
        tool_name: str,
        arguments: Optional[Dict[str, Any]] = None,
        server: str = "auto",
    ) -> Optional[Dict[str, Any]]:
        """Invokes any official NSE MCP tool across live market (cmmkt) or bhavcopy servers."""
        tname = str(tool_name or "").strip()
        srv = str(server or "auto").lower().strip()
        if srv in ("cm", "live", "cmmkt"):
            target_url = self.CM_LIVE_URL
        elif srv in ("bhavcopy", "hist", "history"):
            target_url = self.BHAVCOPY_URL
        elif tname.startswith(("cm_", "nse_get_")):
            target_url = self.CM_LIVE_URL
        else:
            target_url = self.BHAVCOPY_URL
        return self.call_tool(target_url, tname, dict(arguments or {}))

    def get_stock_quote(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Queries live equity quote via cm_get_stock_quote on official NSE live server."""
        return self.call_tool(self.CM_LIVE_URL, "cm_get_stock_quote", {"symbol": symbol.upper().strip()})

    def get_open_bell(self) -> Optional[Dict[str, Any]]:
        """Queries official open bell brief via cm_get_open_bell on official NSE live server."""
        return self.call_tool(self.CM_LIVE_URL, "cm_get_open_bell", {})

    def get_call_auction(self, limit: int = 100, symbol_filter: str = "") -> Optional[Dict[str, Any]]:
        """Queries pre-open call auction leaders via cm_get_call_auction_stocks.

        Call-auction ATO/IEP is the one input nothing else can supply, so NSE stays the
        source - but it is a PRE-OPEN fact, not an intraday tick. Cache it for
        `auction_cache_ttl_s` so a briefing rebuild, a pulse, or a multi-symbol audit
        can never repeatedly hammer the official server for the same snapshot.
        """
        key = (int(limit), str(symbol_filter or ""))
        cache = getattr(self, "_auction_cache", None)
        if cache is None:
            cache = {}
            self._auction_cache = cache
        now_ts = time.time()
        ttl_s = float(getattr(self, "auction_cache_ttl_s", 90.0))
        hit = cache.get(key)
        if hit is not None and 0.0 <= (now_ts - hit[0]) <= ttl_s:
            return hit[1]
        res = self.call_tool(
            self.CM_LIVE_URL,
            "cm_get_call_auction_stocks",
            {"limit": limit, "symbolFilter": symbol_filter},
        )
        if res is not None:
            cache[key] = (now_ts, res)
        return res

    def get_live_indices(self, group: str = "sectoral", name_filter: str = "") -> Optional[Dict[str, Any]]:
        """Queries live NSE sectoral/broad indices via cm_get_live_indices."""
        return self.call_tool(
            self.CM_LIVE_URL,
            "cm_get_live_indices",
            {"group": group, "nameFilter": name_filter},
        )

    def get_market_movers(self, index_name: str = "", limit: int = 20) -> Optional[Dict[str, Any]]:
        """Queries live NSE gainers/losers via nse_get_market_movers."""
        return self.call_tool(
            self.CM_LIVE_URL,
            "nse_get_market_movers",
            {"indexName": index_name, "limit": limit},
        )

    def get_52w_range(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Queries 52-week high/low range via get_52_week_high_low on official NSE Bhavcopy server."""
        return self.call_tool(self.BHAVCOPY_URL, "get_52_week_high_low", {"symbol": symbol.upper().strip()})

    def get_index_movers(self, date: str = "today", period: str = "1D", n: int = 15, scope: str = "equity") -> Optional[Dict[str, Any]]:
        """Queries top gaining and losing NSE indices via get_index_movers."""
        return self.call_tool(
            self.BHAVCOPY_URL,
            "get_index_movers",
            {"date": date, "period": period, "n": n, "scope": scope},
        )

    def get_stock_vs_index(self, symbol: str, index_name: str = "Nifty 50", months: int = 3, date: str = "today") -> Optional[Dict[str, Any]]:
        """Queries relative strength vs benchmark index via get_stock_vs_index."""
        return self.call_tool(
            self.BHAVCOPY_URL,
            "get_stock_vs_index",
            {"symbol": symbol.upper().strip(), "indexName": index_name, "months": months, "date": date},
        )

    def get_volume_analysis(self, symbol: str, days: int = 20) -> Optional[Dict[str, Any]]:
        """Queries NSE delivery/volume profile via get_volume_analysis."""
        return self.call_tool(
            self.BHAVCOPY_URL,
            "get_volume_analysis",
            {"symbol": symbol.upper().strip(), "days": days},
        )

    def get_corporate_actions(self, symbol: str, from_date: str = "", to_date: str = "") -> Optional[Dict[str, Any]]:
        """Queries dividends/splits/bonus/rights via get_corporate_actions."""
        args: Dict[str, Any] = {
            "symbol": symbol.upper().strip(),
            "fromDate": from_date or "2024-01-01",
            "toDate": to_date or "today",
        }
        return self.call_tool(self.BHAVCOPY_URL, "get_corporate_actions", args)

    def get_volatility(self, symbol: str, days: int = 30) -> Optional[Dict[str, Any]]:
        """Queries historical realized volatility via get_volatility."""
        return self.call_tool(
            self.BHAVCOPY_URL,
            "get_volatility",
            {"symbol": symbol.upper().strip(), "days": days},
        )

    def get_market_mood(self, date: str = "today") -> Optional[Dict[str, Any]]:
        """Queries NSE Bhavcopy market mood summary via get_market_mood."""
        return self.call_tool(self.BHAVCOPY_URL, "get_market_mood", {"date": date})


@dataclass
class VarumaCandidate:
    """Represents a validated institutional pre-market candidate stock."""
    symbol: str
    close_price: float
    iep_price: float
    gap_pct: float
    deliverable_qty: int
    delivery_pct: float
    delivery_value_cr: float
    ato_buy_qty: int
    ato_sell_qty: int
    ato_imbalance: float
    ato_value_cr: float           # In ₹ Crores
    pre_open_volume: int
    in_fno_ban: bool
    delivery_quality: str         # INSTITUTIONAL_ACCUMULATION, HEALTHY_DELIVERY, SPECULATIVE_CHURN, NORMAL
    directional_bias: str         # BULLISH_ACCUMULATION, BEARISH_DISTRIBUTION, NEUTRAL
    fno_buildup_state: str        # INSTITUTIONAL_LONG_BUILDUP, INSTITUTIONAL_SHORT_BUILDUP, ABSORPTION_ACCUMULATION, etc.
    conviction_score: float       # -1.0 to +1.0
    position_in_52w_range_pct: Optional[float] = None  # 0.0 (52w low) to 100.0 (52w high)
    fifty_two_week_high: Optional[float] = None
    fifty_two_week_low: Optional[float] = None
    reasons: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class VarumaSelectionResult:
    """Canonical output of the Varuma candidate discovery engine."""
    trading_date: str
    macro_regime: str
    macro_primary_bias: str
    macro_confidence: float
    total_scanned: int
    total_qualified: int
    candidates: List[VarumaCandidate]
    bullish_hopper_pool: List[str]
    bearish_hopper_pool: List[str]
    ato_flow_available: bool = True
    delivery_available: bool = True
    generated_at: str = field(default_factory=lambda: datetime.now(IST).isoformat())

    def to_dict(self) -> Dict[str, Any]:
        return {
            "trading_date": self.trading_date,
            "macro_regime": self.macro_regime,
            "macro_primary_bias": self.macro_primary_bias,
            "macro_confidence": self.macro_confidence,
            "total_scanned": self.total_scanned,
            "total_qualified": self.total_qualified,
            "bullish_hopper_pool": self.bullish_hopper_pool,
            "bearish_hopper_pool": self.bearish_hopper_pool,
            "ato_flow_available": self.ato_flow_available,
            "delivery_available": self.delivery_available,
            "candidates": [c.to_dict() for c in self.candidates],
            "generated_at": self.generated_at,
        }

    @property
    def top_candidates(self) -> List[VarumaCandidate]:
        return self.candidates

    @property
    def status(self) -> str:
        if self.candidates:
            return "OK"
        if not self.ato_flow_available:
            return "ATO_FLOW_UNAVAILABLE_BLIND_SNAPSHOT"
        return "NO_QUALIFIED_CANDIDATES"

    @property
    def regime(self) -> str:
        return self.macro_regime

    @property
    def formatted_report(self) -> str:
        lines = [
            f"=== VARUMA INSTITUTIONAL PRE-MARKET ({self.trading_date}) ===",
            f"Macro Regime: {self.macro_regime} ({self.macro_primary_bias})",
            f"Scanned: {self.total_scanned} | Qualified: {self.total_qualified}",
            f"Data: ato_flow={'OK' if self.ato_flow_available else 'UNAVAILABLE (pre-lock snapshot: re-extract premarket after 09:08)'} | delivery={'OK' if self.delivery_available else 'UNAVAILABLE (no bhavdata)'}",
            f"Bullish Hopper: {', '.join(self.bullish_hopper_pool[:5]) or 'NONE'}",
            f"Bearish Hopper: {', '.join(self.bearish_hopper_pool[:5]) or 'NONE'}",
        ]
        return "\n".join(lines)


class VarumaEngine:
    """
    Autonomous Institutional Delivery & Pre-Market Discovery Engine.
    Discovers coiled momentum candidates prior to the 09:15 AM opening bell.
    """

    DEFAULT_DATA_ROOTS = [
        Path(__file__).resolve().parents[2] / "data" / "by_date",
    ]

    DEFAULT_AI_RUNTIME = Path(__file__).resolve().parents[2] / "execution" / "runtime"

    def __init__(
        self,
        data_roots: Optional[List[Path]] = None,
        ai_runtime_dir: Optional[Path] = None,
        mcp_client: Optional[NseOfficialMcpClient] = None,
        min_delivery_pct: float = 50.0,
        min_delivery_val_cr: float = 15.0,
        min_ato_val_cr: float = 0.50,   # Minimum ₹50 Lakhs in ATO orders to be statistically significant
        max_gap_pct: float = 3.5,
        min_gap_pct: float = 0.15,
        today_event_blacklist: Optional[Set[str]] = None,
    ) -> None:
        self.data_roots = data_roots or self.DEFAULT_DATA_ROOTS
        self.ai_runtime_dir = ai_runtime_dir if ai_runtime_dir is not None else self.DEFAULT_AI_RUNTIME
        self.mcp_client = mcp_client or NseOfficialMcpClient()
        self.min_delivery_pct = float(min_delivery_pct)
        self.min_delivery_val_cr = float(min_delivery_val_cr)
        self.min_ato_val_cr = float(min_ato_val_cr)
        self.max_gap_pct = float(max_gap_pct)
        self.min_gap_pct = float(min_gap_pct)
        self.today_event_blacklist: Set[str] = {s.upper() for s in today_event_blacklist} if today_event_blacklist else set()

    def find_latest_trading_date(self) -> str:
        """Finds the most recent date with REAL premarket data (nse/premarket.json).

        A by_date/<date>/ directory that merely exists (tape/inputs only, no nse/) is NOT
        a valid trading-date signal: selecting it silently freezes Varuma on a stale
        pre-open snapshot from days ago. """
        for root in self.data_roots:
            if not root.exists():
                continue
            date_dirs = sorted(
                (
                    d.name
                    for d in root.iterdir()
                    if d.is_dir()
                    and len(d.name) == 10
                    and ((d / "nse" / "premarket.json").exists() or (d / "premarket.json").exists())
                ),
                reverse=True,
            )
            if date_dirs:
                return date_dirs[0]
        return datetime.now(IST).strftime("%Y-%m-%d")

    def load_premarket_files(self, target_date: Optional[str] = None) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
        """
        Loads premarket.json, premarket_analysis.json, and institutional_intel.json
        for the given date with fail-safe resolution.
        """
        dt = target_date or self.find_latest_trading_date()
        premarket_data: Dict[str, Any] = {}
        analysis_data: Dict[str, Any] = {}
        intel_data: Dict[str, Any] = {}

        # 1. Search in data_roots
        for root in self.data_roots:
            date_dir = root / dt / "nse"
            if not date_dir.exists():
                date_dir = root / dt

            pm_file = date_dir / "premarket.json"
            if not premarket_data and pm_file.exists():
                try:
                    premarket_data = json.loads(pm_file.read_text(encoding="utf-8"))
                except Exception as exc:
                    logger.warning("Failed to parse %s: %s", pm_file, exc)

            pma_file = date_dir / "premarket_analysis.json"
            if not analysis_data and pma_file.exists():
                try:
                    analysis_data = json.loads(pma_file.read_text(encoding="utf-8"))
                except Exception as exc:
                    logger.warning("Failed to parse %s: %s", pma_file, exc)

            intel_file = date_dir / "institutional_intel.json"
            if not intel_data and intel_file.exists():
                try:
                    intel_data = json.loads(intel_file.read_text(encoding="utf-8"))
                except Exception as exc:
                    logger.warning("Failed to parse %s: %s", intel_file, exc)

        # 2. Local NSE bhavcopy fallback. This is the delivery source after the Desk
        #    dependency was removed. Only recent dates are fetched; a replay uses cache.
        if not intel_data:
            try:
                from execution.data.nse_bhavcopy import build_intel

                today = datetime.now(IST).date()
                try:
                    target = datetime.fromisoformat(dt).date()
                    recent = abs((today - target).days) <= 7
                except Exception:
                    recent = False
                intel_data = build_intel(dt, fetch=recent)
            except Exception as exc:
                logger.debug("Local bhavcopy fallback failed: %s", exc)

        # 3. Fallback to AI runtime cache if intel_data missing
        if not intel_data and self.ai_runtime_dir and self.ai_runtime_dir.exists():
            ai_intel = self.ai_runtime_dir / "nse_institutional_intel.json"
            if ai_intel.exists():
                try:
                    intel_data = json.loads(ai_intel.read_text(encoding="utf-8"))
                except Exception as exc:
                    logger.warning("Failed to parse AI runtime intel %s: %s", ai_intel, exc)

        return premarket_data, analysis_data, intel_data

    def compute_conviction(
        self,
        delivery_pct: float,
        delivery_val_cr: float,
        gap_pct: float,
        ato_imbalance: float,
        ato_val_cr: float,
        macro_bias: str,
        in_fno_ban: bool,
        is_earnings_day: bool = False,
    ) -> Tuple[float, str, str, List[str]]:
        """
        Deterministic Machine Conviction Scoring:
        Combines delivery % + turnover + ATO imbalance + gap profile into conviction score in [-1.0, 1.0].
        Returns: (conviction_score, directional_bias, fno_buildup_state, reasons)
        """
        reasons: List[str] = []
        if in_fno_ban:
            return -1.0, "EXCLUDED_FNO_BAN", "EXCLUDED_FNO_BAN", ["Security is under NSE F&O Ban"]

        if is_earnings_day:
            return 0.0, "EXCLUDED_EARNINGS", "EVENT_BLACKOUT", [
                "Earnings Event Day (T=0) Veto: Avoid uninsurable jump-diffusion, wide spreads, and announcement volatility"
            ]

        # Validate statistical significance of ATO orders
        effective_ato_imb = ato_imbalance
        if ato_val_cr < self.min_ato_val_cr and ato_val_cr > 0:
            effective_ato_imb = ato_imbalance * 0.25  # Heavily dampen sub-institutional retail ATO
            reasons.append(f"Sub-Institutional ATO Volume (₹{ato_val_cr:.2f}Cr < ₹{self.min_ato_val_cr}Cr); ATO Dampened")

        # Determine if pre-market order flow is bullish or bearish
        is_selling_pressure = effective_ato_imb <= -0.15 and gap_pct <= 0.10
        is_buying_pressure = effective_ato_imb >= 0.15 and gap_pct >= -0.10

        score = 0.0

        if is_selling_pressure:
            # Bearish Distribution Scoring
            score -= 0.25
            score += (effective_ato_imb * 0.35)  # Adds negative contribution
            reasons.append(f"Heavy ATO Sell Overhang ({effective_ato_imb * 100:.1f}%)")

            # High turnover on the sell side confirms institutional liquidation
            if delivery_val_cr >= 500.0:
                score -= 0.25
                reasons.append(f"Mega-Cap Institutional Liquidation (₹{delivery_val_cr:.1f} Cr)")
            elif delivery_val_cr >= 100.0:
                score -= 0.15
                reasons.append(f"Heavy Distribution Value (₹{delivery_val_cr:.1f} Cr)")
            elif delivery_val_cr >= 25.0:
                score -= 0.08

            if gap_pct < 0 and abs(gap_pct) <= 2.2:
                score -= 0.15
                reasons.append(f"Coiled Breakdown Gap Down ({gap_pct:+.2f}%)")

            if macro_bias == "PUT_BIAS":
                score -= 0.15
                reasons.append("Aligned with Macro Market Tide PUT_BIAS")
            elif macro_bias == "CALL_BIAS":
                score += 0.05

            buildup_state = "INSTITUTIONAL_SHORT_BUILDUP"

        elif is_buying_pressure:
            # Bullish Accumulation Scoring
            score += 0.25
            score += (effective_ato_imb * 0.35)  # Adds positive contribution
            reasons.append(f"Heavy ATO Buy Imbalance (+{effective_ato_imb * 100:.1f}%)")

            if delivery_pct >= 65.0:
                score += 0.25
                reasons.append(f"Institutional Delivery Accumulation ({delivery_pct:.1f}% >= 65%)")
            elif delivery_pct >= 55.0:
                score += 0.15
                reasons.append(f"High Delivery Support ({delivery_pct:.1f}% >= 55%)")

            if delivery_val_cr >= 500.0:
                score += 0.20
                reasons.append(f"Mega-Cap Institutional Turnover (₹{delivery_val_cr:.1f} Cr)")
            elif delivery_val_cr >= 100.0:
                score += 0.12
            elif delivery_val_cr >= 25.0:
                score += 0.06

            if gap_pct > 0 and gap_pct <= 2.2:
                score += 0.15
                reasons.append(f"Coiled Sweet-Spot Gap Up ({gap_pct:+.2f}%)")

            if macro_bias == "CALL_BIAS":
                score += 0.15
                reasons.append("Aligned with Macro Market Tide CALL_BIAS")
            elif macro_bias == "PUT_BIAS":
                score -= 0.10

            buildup_state = "INSTITUTIONAL_LONG_BUILDUP"

        else:
            # Absorption or Neutral
            if gap_pct < 0 and delivery_pct >= 60.0 and effective_ato_imb >= 0.10:
                score += 0.20
                buildup_state = "ABSORPTION_ACCUMULATION"
                reasons.append("Institutional Absorption Buying on Dip")
            elif delivery_pct < 30.0:
                score -= 0.10
                buildup_state = "SPECULATIVE_CHURN"
                reasons.append(f"Speculative Day Churn ({delivery_pct:.1f}% < 30%)")
            else:
                buildup_state = "NEUTRAL"

        # Gap Exhaustion Penalty (Overextended runaway gaps)
        if gap_pct > self.max_gap_pct:
            score -= 0.35
            buildup_state = "EXHAUSTION_BREAKOUT"
            reasons.append(f"Overextended Exhaustion Gap ({gap_pct:+.2f}% > {self.max_gap_pct}%)")
        elif gap_pct < -self.max_gap_pct:
            score += 0.35
            buildup_state = "EXHAUSTION_BREAKDOWN"
            reasons.append(f"Overextended Exhaustion Breakdown ({gap_pct:+.2f}% < -{self.max_gap_pct}%)")

        final_score = max(-1.0, min(1.0, round(score, 3)))

        if final_score >= 0.28:
            bias = "BULLISH_ACCUMULATION"
        elif final_score <= -0.25:
            bias = "BEARISH_DISTRIBUTION"
        else:
            bias = "NEUTRAL"

        return final_score, bias, buildup_state, reasons

    def enrich_with_mcp_52w(self, candidates: List[VarumaCandidate]) -> None:
        """Enriches top qualified candidates with official 52-week channel position via NSE MCP."""
        for c in candidates:
            try:
                res = self.mcp_client.get_52w_range(c.symbol)
                if res and isinstance(res, dict) and "position_in_range_pct" in res:
                    c.position_in_52w_range_pct = round(float(res["position_in_range_pct"]), 1)
                    c.fifty_two_week_high = float(res.get("52w_high", 0.0))
                    c.fifty_two_week_low = float(res.get("52w_low", 0.0))
                    if c.position_in_52w_range_pct >= 85.0:
                        c.reasons.append(f"52-Week High Breakout Territory ({c.position_in_52w_range_pct}% of 52W Range)")
                    elif c.position_in_52w_range_pct <= 20.0:
                        c.reasons.append(f"52-Week Low Breakdown Risk ({c.position_in_52w_range_pct}% of 52W Range)")
            except Exception as exc:
                logger.debug("Failed 52W enrichment for %s: %s", c.symbol, exc)

    def _merge_live_auction(
        self,
        cand: VarumaCandidate,
        auction_row: Dict[str, Any],
        macro_bias: str,
        blacklist: Optional[Set[str]] = None,
    ) -> bool:
        """Fills a blind pre-lock snapshot row's zero ATO with live auction flow.

        Today's `nse/premarket.json` written at 08:56 is captured *before* the 09:07
        lock, so `atoBuyQty`/`atoSellQty`/`totalTradedVolume` are 0 and every row
        scores NEUTRAL 0.0. Merging a live auction row (when it carries ATO) and
        re-scoring turns that silence into the actual pre-open imbalance. Returns True
        when the row was merged, False when the auction row has no usable price.
        """
        try:
            ato_buy = int(auction_row.get("atoBuyQty") or 0)
            ato_sell = int(auction_row.get("atoSellQty") or 0)
            ltp = float(
                auction_row.get("lastTradedPrice")
                or auction_row.get("openPrice")
                or cand.iep_price
                or cand.close_price
            )
            close = float(auction_row.get("preClosePrice") or cand.close_price or ltp)
            if ltp <= 0 or close <= 0:
                return False
            tot_ato = ato_buy + ato_sell
            ato_imb = ((ato_buy - ato_sell) / tot_ato) if tot_ato > 0 else float(cand.ato_imbalance)
            ato_val_cr = (tot_ato * ltp) / 10_000_000.0 if tot_ato > 0 else float(cand.ato_value_cr)
            gap_pct = ((ltp - close) / close) * 100.0
            vol = int(
                auction_row.get("totalTradedVolume")
                or auction_row.get("volume")
                or cand.pre_open_volume
            )

            score, bias, buildup_state, reasons = self.compute_conviction(
                delivery_pct=float(cand.delivery_pct),
                delivery_val_cr=float(cand.delivery_value_cr),
                gap_pct=gap_pct,
                ato_imbalance=ato_imb,
                ato_val_cr=ato_val_cr,
                macro_bias=macro_bias,
                in_fno_ban=bool(cand.in_fno_ban),
                is_earnings_day=str(cand.symbol).upper() in (blacklist or set()),
            )
            cand.ato_buy_qty = ato_buy
            cand.ato_sell_qty = ato_sell
            cand.ato_imbalance = round(ato_imb, 3)
            cand.ato_value_cr = round(ato_val_cr, 2)
            cand.pre_open_volume = vol
            cand.iep_price = round(ltp, 2)
            cand.gap_pct = round(gap_pct, 2)
            cand.conviction_score = score
            cand.directional_bias = bias
            cand.fno_buildup_state = buildup_state
            cand.reasons = reasons
            return True
        except Exception as exc:
            logger.debug("Failed merging live auction for %s: %s", getattr(cand, "symbol", "?"), exc)
            return False

    def scan(
        self,
        target_date: Optional[str] = None,
        top_n: int = 10,
        fno_only: bool = True,
        enable_mcp_enrichment: bool = False,
        **kwargs: Any,
    ) -> VarumaSelectionResult:
        """
        Executes the Varuma Institutional Selection pipeline.
        Returns top coiled candidates partitioned into bullish and bearish hopper pools.
        """
        dt = target_date or self.find_latest_trading_date()
        today_str = datetime.now(IST).strftime("%Y-%m-%d")
        # Stale snapshot: the newest premarket.json on disk predates today (e.g. 2026-12-01/nse/ never
        # materialized). Gap/ATO fields from an old pre-open snapshot are meaningless for today,
        # so the live NSE MCP Call Auction fallback must be permitted even if stale-file
        # candidates exist.
        stale_snapshot = str(dt) != today_str
        premarket_data, analysis_data, intel_data = self.load_premarket_files(dt)

        macro_bias_info = analysis_data.get("bias", {})
        macro_regime = macro_bias_info.get("regime", "UNKNOWN")
        macro_primary_bias = macro_bias_info.get("primary_bias", "NEUTRAL")
        macro_confidence = float(macro_bias_info.get("confidence_score", 0.0))

        deliv_map: Dict[str, Any] = intel_data.get("all_delivery_data", {})
        fno_ban_set = set(intel_data.get("fno_ban_list", []))

        candidates: List[VarumaCandidate] = []
        scanned_count = 0

        # Primary extraction: Iterate through Pre-Open Call Auction Data
        pre_open_items = premarket_data.get("pre_open", {}).get("data", [])
        scanned_symbols = set()

        for item in pre_open_items:
            metadata = item.get("metadata", {})
            sym = metadata.get("symbol", "").strip().upper()
            if not sym:
                continue

            scanned_symbols.add(sym)
            scanned_count += 1

            pre_market = item.get("detail", {}).get("preOpenMarket", {})
            iep = float(pre_market.get("IEP", metadata.get("lastPrice", 0.0)))
            ato_buy = int(pre_market.get("atoBuyQty", 0))
            ato_sell = int(pre_market.get("atoSellQty", 0))
            tot_vol = int(pre_market.get("totalTradedVolume", 0))

            deliv_record = deliv_map.get(sym, {})
            close = float(deliv_record.get("close_price", metadata.get("lastPrice", iep)))
            deliv_pct = float(deliv_record.get("delivery_pct", 50.0))
            deliv_qty = int(deliv_record.get("deliverable_qty", 0))
            quality = deliv_record.get("delivery_quality", "NORMAL")

            # Deliverable turnover in ₹ Crores
            deliv_val_cr = (deliv_qty * close) / 10_000_000.0 if close > 0 else 0.0

            # Gap %
            gap_pct = ((iep - close) / close) * 100.0 if close > 0 else 0.0

            # ATO Imbalance & ATO Value in ₹ Crores
            tot_ato = ato_buy + ato_sell
            ato_imb = (ato_buy - ato_sell) / tot_ato if tot_ato > 0 else 0.0
            ato_val_cr = (tot_ato * iep) / 10_000_000.0 if iep > 0 else 0.0

            in_ban = sym in fno_ban_set
            is_earnings_today = sym.upper() in self.today_event_blacklist

            # Turnover Threshold Filter
            if deliv_val_cr > 0 and deliv_val_cr < self.min_delivery_val_cr:
                continue

            score, bias, buildup_state, reasons = self.compute_conviction(
                delivery_pct=deliv_pct,
                delivery_val_cr=deliv_val_cr,
                gap_pct=gap_pct,
                ato_imbalance=ato_imb,
                ato_val_cr=ato_val_cr,
                macro_bias=macro_primary_bias,
                in_fno_ban=in_ban,
                is_earnings_day=is_earnings_today,
            )

            cand = VarumaCandidate(
                symbol=sym,
                close_price=round(close, 2),
                iep_price=round(iep, 2),
                gap_pct=round(gap_pct, 2),
                deliverable_qty=deliv_qty,
                delivery_pct=round(deliv_pct, 2),
                delivery_value_cr=round(deliv_val_cr, 2),
                ato_buy_qty=ato_buy,
                ato_sell_qty=ato_sell,
                ato_imbalance=round(ato_imb, 3),
                ato_value_cr=round(ato_val_cr, 2),
                pre_open_volume=tot_vol,
                in_fno_ban=in_ban,
                delivery_quality=quality,
                directional_bias=bias,
                fno_buildup_state=buildup_state,
                conviction_score=score,
                reasons=reasons,
            )
            candidates.append(cand)

        # Fallback if pre_open_items were empty: fallback to top delivery leaders from intel_data
        if not candidates and deliv_map:
            for sym, rec in deliv_map.items():
                if sym in scanned_symbols:
                    continue
                scanned_count += 1
                deliv_pct = float(rec.get("delivery_pct", 0.0))
                close = float(rec.get("close_price", 0.0))
                deliv_qty = int(rec.get("deliverable_qty", 0))
                deliv_val_cr = (deliv_qty * close) / 10_000_000.0 if close > 0 else 0.0

                if deliv_pct < self.min_delivery_pct or deliv_val_cr < self.min_delivery_val_cr:
                    continue

                in_ban = sym in fno_ban_set
                score, bias, buildup_state, reasons = self.compute_conviction(
                    delivery_pct=deliv_pct,
                    delivery_val_cr=deliv_val_cr,
                    gap_pct=0.0,
                    ato_imbalance=0.0,
                    ato_val_cr=0.0,
                    macro_bias=macro_primary_bias,
                    in_fno_ban=in_ban,
                )

                candidates.append(
                    VarumaCandidate(
                        symbol=sym,
                        close_price=round(close, 2),
                        iep_price=round(close, 2),
                        gap_pct=0.0,
                        deliverable_qty=deliv_qty,
                        delivery_pct=round(deliv_pct, 2),
                        delivery_value_cr=round(deliv_val_cr, 2),
                        ato_buy_qty=0,
                        ato_sell_qty=0,
                        ato_imbalance=0.0,
                        ato_value_cr=0.0,
                        pre_open_volume=0,
                        in_fno_ban=in_ban,
                        delivery_quality=rec.get("delivery_quality", "NORMAL"),
                        directional_bias=bias,
                        fno_buildup_state=buildup_state,
                        conviction_score=score,
                        reasons=reasons,
                    )
                )

        # A pre-open snapshot written BEFORE the 09:07 lock carries zero ATO quantities and
        # zero auction volume for every symbol. It still builds one NEUTRAL 0.0 row per stock,
        # which reads downstream as "49 candidates, none directional" - a silent empty day.
        snapshot_has_ato_flow = any(
            (
                int((item.get("detail") or {}).get("preOpenMarket", {}).get("atoBuyQty") or 0)
                + int((item.get("detail") or {}).get("preOpenMarket", {}).get("atoSellQty") or 0)
            ) > 0
            for item in pre_open_items
        )
        ato_flow_available = bool(snapshot_has_ato_flow)

        # Fallback if candidates empty (or snapshot is stale or blind): query live Official
        # NSE MCP Call Auction stocks. Stale dates ALWAYS qualify so today's real pre-open
        # flow is used; a blind (pre-lock) snapshot qualifies so its zero ATO can be filled.
        # Live auction flow can only stand in for TODAY. An explicitly requested
        # historical date (e.g. a replay, or a date whose files do not exist) must
        # never be filled with today's auction book - that fabricates history.
        live_date_ok = (target_date is None) or (str(dt) == today_str)
        allow_live_auction = bool(kwargs.get("allow_live_call_auction", False))
        no_local_data = not pre_open_items and not deliv_map
        # NSE is the exception, not the heartbeat. A live auction call is justified only
        # when (a) the caller explicitly asks for it (an explicit radar / pre-market prep),
        # or (b) today has no usable snapshot at all. A blind pre-lock snapshot may be
        # completed live ONLY on an explicit request: a background briefing loop must never
        # poll the official server for it, because the snapshot's zeros cannot change just
        # by asking again.
        live_auction_allowed = (allow_live_auction or stale_snapshot or no_local_data) and live_date_ok
        needs_live_merge = (
            allow_live_auction and bool(pre_open_items) and not snapshot_has_ato_flow and live_date_ok
        )
        if self.mcp_client is not None and (
            live_auction_allowed or needs_live_merge
        ) and (not candidates or stale_snapshot or needs_live_merge):
            try:
                auc_res = self.mcp_client.get_call_auction(limit=30)
                stocks = auc_res.get("stocks") if isinstance(auc_res, dict) else []
                existing_by_symbol = {c.symbol: c for c in candidates}
                for st in (stocks or []):
                    sym = str(st.get("symbol") or "").strip().upper()
                    if not sym:
                        continue
                    if sym in existing_by_symbol:
                        # Fill a blind (pre-lock) snapshot's zeros with real auction flow.
                        self._merge_live_auction(
                            existing_by_symbol[sym], st, macro_primary_bias, self.today_event_blacklist
                        )
                        if (
                            int(st.get("atoBuyQty") or 0) + int(st.get("atoSellQty") or 0)
                        ) > 0:
                            ato_flow_available = True
                        continue
                    if sym in scanned_symbols:
                        continue
                    scanned_symbols.add(sym)
                    scanned_count += 1
                    ltp = float(st.get("lastTradedPrice") or st.get("openPrice") or 0.0)
                    close = float(st.get("preClosePrice") or ltp)
                    if ltp <= 0 or close <= 0:
                        continue
                    chg_pct = float(st.get("pChange") or (((ltp - close) / close) * 100.0))
                    cand_delivery_pct = float(deliv_map.get(sym, {}).get("delivery_pct", 50.0))
                    vol = int(st.get("totalTradedVolume") or 0)
                    val_cr = (vol * ltp) / 10_000_000.0

                    # The live MCP Call Auction row carries NO ATO quantities, only
                    # prices and volume. Inventing an ATO (+/-0.20 from the price
                    # change) and a floor turnover (max(val_cr, 15.0)) manufactured
                    # a +0.62 "INSTITUTIONAL_LONG_BUILDUP" for every gap-up ticker
                    # (BE-series junk included) - fake institutional flow. Price and
                    # volume are recorded as what they are; the row stays non-directional
                    # until a real ATO capture exists, and the result says so.
                    score, bias, buildup_state, reasons = self.compute_conviction(
                        delivery_pct=float(cand_delivery_pct),
                        delivery_val_cr=val_cr,
                        gap_pct=chg_pct,
                        ato_imbalance=0.0,
                        ato_val_cr=0.0,
                        macro_bias=macro_primary_bias,
                        in_fno_ban=sym in fno_ban_set,
                        is_earnings_day=sym in self.today_event_blacklist,
                    )
                    candidates.append(
                        VarumaCandidate(
                            symbol=sym,
                            close_price=round(close, 2),
                            iep_price=round(ltp, 2),
                            gap_pct=round(chg_pct, 2),
                            deliverable_qty=vol,
                            delivery_pct=float(cand_delivery_pct),
                            delivery_value_cr=round(val_cr, 2),
                            ato_buy_qty=0,
                            ato_sell_qty=0,
                            ato_imbalance=0.0,
                            ato_value_cr=0.0,
                            pre_open_volume=vol,
                            in_fno_ban=sym in fno_ban_set,
                            delivery_quality="UNAVAILABLE",
                            directional_bias=bias,
                            fno_buildup_state=buildup_state,
                            conviction_score=score,
                            reasons=reasons + ["Live MCP auction row has no ATO quantities; price/volume only"],
                        )
                    )
            except Exception as exc:
                logger.debug("Failed MCP call auction fallback in Varuma: %s", exc)

        # Filter out banned symbols and earnings day event blackouts from active hopper pools
        active_candidates = [
            c for c in candidates if not c.in_fno_ban and c.fno_buildup_state != "EVENT_BLACKOUT"
        ]

        # Partition into Bullish (CE) and Bearish (PE) candidates
        bullish = [c for c in active_candidates if c.directional_bias == "BULLISH_ACCUMULATION"]
        bearish = [c for c in active_candidates if c.directional_bias == "BEARISH_DISTRIBUTION"]

        # Sort bullish by conviction descending
        bullish.sort(key=lambda x: (x.conviction_score, x.delivery_pct), reverse=True)
        # Sort bearish by conviction ascending (most negative first)
        bearish.sort(key=lambda x: (x.conviction_score, -x.delivery_pct))

        # Overall candidates sorted by absolute conviction
        candidates.sort(key=lambda x: abs(x.conviction_score), reverse=True)

        # Optional 52-week range enrichment via official NSE MCP
        if enable_mcp_enrichment:
            top_subset = (bullish[:top_n] + bearish[:top_n])
            self.enrich_with_mcp_52w(top_subset)

        bullish_pool = [c.symbol for c in bullish[:top_n]]
        bearish_pool = [c.symbol for c in bearish[:top_n]]

        return VarumaSelectionResult(
            trading_date=dt,
            macro_regime=macro_regime,
            macro_primary_bias=macro_primary_bias,
            macro_confidence=macro_confidence,
            total_scanned=scanned_count,
            total_qualified=len(active_candidates),
            candidates=candidates[:top_n * 2],
            bullish_hopper_pool=bullish_pool,
            bearish_hopper_pool=bearish_pool,
            ato_flow_available=ato_flow_available,
            delivery_available=bool(deliv_map),
        )

    def get_hopper_pool(
        self,
        target_date: Optional[str] = None,
        pool_size: int = 5,
    ) -> Dict[str, List[str]]:
        """
        Direct interface for the legacy capital hopper coordinator (removed 2026-12-15).
        Returns:
            {"CE": [symbol1, symbol2, ...], "PE": [symbolA, symbolB, ...]}
        """
        res = self.scan(target_date=target_date, top_n=pool_size)
        return {
            "CE": res.bullish_hopper_pool[:pool_size],
            "PE": res.bearish_hopper_pool[:pool_size],
        }

    def get_autonomous_hopper_spec(
        self,
        target_date: Optional[str] = None,
        pool_size: int = 5,
        min_counter_trend_conviction: float = 0.65,
        enable_mcp_enrichment: bool = False,
    ) -> Dict[str, Any]:
        """
        Machine CIO Interface for Autonomous Execution:
        Aligns hopper candidates strictly with Telemetry Macro Tide.
        """
        res = self.scan(
            target_date=target_date,
            top_n=pool_size * 2,
            enable_mcp_enrichment=enable_mcp_enrichment,
        )

        is_bearish_macro = res.macro_primary_bias == "PUT_BIAS" or "BEARISH" in res.macro_regime
        is_bullish_macro = res.macro_primary_bias == "CALL_BIAS" or "BULLISH" in res.macro_regime

        if is_bearish_macro:
            primary_direction = "PE"
            primary_pool = res.bearish_hopper_pool[:pool_size]
            # Counter-trend CE trades permitted ONLY if conviction exceeds safety threshold
            counter_candidates = [
                c.symbol for c in res.candidates
                if c.directional_bias == "BULLISH_ACCUMULATION" and c.conviction_score >= min_counter_trend_conviction
            ]
            thesis = (
                f"MACRO TIDE {res.macro_regime} ({res.macro_primary_bias}): Primary capital deployed on PE Breakdowns "
                f"({', '.join(primary_pool) or 'NONE'}). Counter-trend CE permitted only for high-conviction "
                f"accumulation ({', '.join(counter_candidates) or 'NONE'})."
            )
        elif is_bullish_macro:
            primary_direction = "CE"
            primary_pool = res.bullish_hopper_pool[:pool_size]
            counter_candidates = [
                c.symbol for c in res.candidates
                if c.directional_bias == "BEARISH_DISTRIBUTION" and c.conviction_score <= -min_counter_trend_conviction
            ]
            thesis = (
                f"MACRO TIDE {res.macro_regime} ({res.macro_primary_bias}): Primary capital deployed on CE Breakouts "
                f"({', '.join(primary_pool) or 'NONE'}). Counter-trend PE permitted only for high-conviction "
                f"distribution ({', '.join(counter_candidates) or 'NONE'})."
            )
        else:
            primary_direction = "DUAL"
            primary_pool = res.bullish_hopper_pool[:pool_size]
            counter_candidates = res.bearish_hopper_pool[:pool_size]
            thesis = f"MACRO TIDE NEUTRAL: Dual-direction hopper active across top coiled CE and PE candidates."

        return {
            "trading_date": res.trading_date,
            "macro_regime": res.macro_regime,
            "macro_primary_bias": res.macro_primary_bias,
            "macro_confidence": res.macro_confidence,
            "primary_direction": primary_direction,
            "primary_hopper_pool": primary_pool,
            "counter_trend_hopper_pool": counter_candidates[:pool_size],
            "thesis": thesis,
        }


def format_varuma_report(result: VarumaSelectionResult) -> str:
    """Formats Varuma scan results as an executive markdown report."""
    lines = [
        f"### Varuma Institutional Selection Intelligence — {result.trading_date}",
        f"- **Macro Tide Regime:** `{result.macro_regime}` | **Primary Bias:** `{result.macro_primary_bias}` (Conf: {result.macro_confidence:+.2f})",
        f"- **Universe Scanned:** {result.total_scanned} | **Qualified Institutional Leaders:** {result.total_qualified}",
        f"- **Top CE Breakout Hopper Pool:** `{', '.join(result.bullish_hopper_pool) or 'NONE'}`",
        f"- **Top PE Breakdown Hopper Pool:** `{', '.join(result.bearish_hopper_pool) or 'NONE'}`",
        "",
        "| Symbol | Bias | Buildup State | Score | Deliv % | Deliv ₹Cr | Gap % | ATO Imb | ATO ₹Cr | 52W Pos | Key Reasons |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for c in result.candidates[:14]:
        reasons_str = "; ".join(c.reasons[:2])
        pos_str = f"{c.position_in_52w_range_pct:.1f}%" if c.position_in_52w_range_pct is not None else "N/A"
        lines.append(
            f"| **{c.symbol}** | `{c.directional_bias}` | `{c.fno_buildup_state}` | `{c.conviction_score:+.2f}` | "
            f"{c.delivery_pct:.1f}% | ₹{c.delivery_value_cr:.1f}Cr | {c.gap_pct:+.2f}% | "
            f"{c.ato_imbalance:+.2f} | ₹{c.ato_value_cr:.2f}Cr | {pos_str} | {reasons_str} |"
        )
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Varuma Institutional Discovery Engine")
    parser.add_argument("--date", type=str, default=None, help="Target date YYYY-MM-DD")
    parser.add_argument("--top", type=int, default=8, help="Top candidates per pool")
    parser.add_argument("--mcp", action="store_true", help="Enrich with official NSE MCP 52-week channels")
    args = parser.parse_args()

    engine = VarumaEngine()
    result = engine.scan(target_date=args.date, top_n=args.top, enable_mcp_enrichment=args.mcp)
    print(format_varuma_report(result))
    print("\n--- Autonomous Machine CIO Specification ---")
    spec = engine.get_autonomous_hopper_spec(target_date=args.date, enable_mcp_enrichment=args.mcp)
    print(json.dumps(spec, indent=2))
