"""
Read-Only Live Zerodha Kite Market Feed & Instrument Master Resolver for AI Trading CIO.

Self-contained: reads the local `.kite_session` and a local `instruments.json`, then batches
live Kite REST `quote()` + `historical_data()` for stocks, options, 5-level depth, and true
exchange Advances/Declines breadth. No other project is read.
Fails closed (returns None / {}) whenever live market data is unavailable.
"""
from __future__ import annotations

import datetime
import json
import os
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

AI_DIR = Path(__file__).resolve().parent.parent
ROOT_DIR = AI_DIR.parent
REPO_ROOT = ROOT_DIR.parent

for p in (str(REPO_ROOT), str(ROOT_DIR), str(AI_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from execution.data.local_telemetry import LocalTelemetryBridge
from execution.analytics.options_analytics import OptionStrikeData
from execution.analytics.technical_lens import TechnicalLensEngine

IST = ZoneInfo("Asia/Kolkata")

INDEX_SPOT_MAP: Dict[str, Tuple[str, int]] = {
    "NIFTY": ("NSE:NIFTY 50", 256265),
    "BANKNIFTY": ("NSE:NIFTY BANK", 260105),
    "FINNIFTY": ("NSE:NIFTY FIN SERVICE", 257801),
    "MIDCPNIFTY": ("NSE:NIFTY MID SELECT", 288009),
}


@dataclass
class LiveMarketSnapshot:
    symbol: str
    spot_symbol: str
    spot_price: float
    vwap_live: float
    prev_close: float
    lot_size: int
    strike_step: float
    expiry: str
    chain: List[OptionStrikeData]
    contract_map: Dict[Tuple[float, str], str]
    price_history: List[float]
    volume_history: List[int]
    fetched_at: float
    high_history: List[float] = field(default_factory=list)
    low_history: List[float] = field(default_factory=list)
    spot_bid_depth: List[Tuple[float, int]] = field(default_factory=list)
    spot_ask_depth: List[Tuple[float, int]] = field(default_factory=list)
    prev_spot_bid_depth: List[Tuple[float, int]] = field(default_factory=list)
    prev_spot_ask_depth: List[Tuple[float, int]] = field(default_factory=list)
    spot_volume_today: int = 0
    spot_buy_qty: int = 0
    spot_sell_qty: int = 0
    bar_timestamps: List[str] = field(default_factory=list)
    # Which book `spot_bid_depth` / `spot_ask_depth` came from: "spot", or the front-month
    # index future ("fut:NIFTY26DECFUT") when the index spot book carries no size.
    l1_source: str = "spot"


def _depth_has_size(
    bid_d: List[Tuple[float, int]], ask_d: List[Tuple[float, int]]
) -> bool:
    """True only when BOTH sides carry real traded quantity.

    A `NSE:NIFTY 50` book lists price levels with zero size (an index is not traded), so
    summing it gives 0 and `bid_qty5 = 0 or None` stores a missing row. Size, not prices,
    is what makes a depth book usable.
    """
    return sum(int(q) for _, q in bid_d) > 0 and sum(int(q) for _, q in ask_d) > 0


def _extract_5level_depth(depth_dict: Optional[Dict[str, Any]]) -> Tuple[List[Tuple[float, int]], List[Tuple[float, int]]]:
    if not depth_dict:
        return [], []
    buys = [
        (float(x.get("price", 0.0) or 0.0), int(x.get("quantity", 0) or 0))
        for x in (depth_dict.get("buy") or [])[:5]
        if float(x.get("price", 0.0) or 0.0) > 0
    ]
    sells = [
        (float(x.get("price", 0.0) or 0.0), int(x.get("quantity", 0) or 0))
        for x in (depth_dict.get("sell") or [])[:5]
        if float(x.get("price", 0.0) or 0.0) > 0
    ]
    return buys, sells


class LiveKiteFeed:
    """
    Batched, fail-closed Zerodha Kite live option chain, 5-level depth, 5m bars, and market breadth feed.
    Persists intraday baseline OI cleanly to `ai/runtime/oi_baseline_<date>.json` across restarts.
    """

    def __init__(self, bridge: Optional[LocalTelemetryBridge] = None) -> None:
        self.bridge = bridge or LocalTelemetryBridge()
        self._kite = None
        self._kite_init_error: Optional[str] = None
        self._instruments_loaded = False
        self._spot_tokens: Dict[str, int] = {}
        self._nfo_opts: Dict[str, Dict[str, List[dict]]] = {}
        self._lot_sizes: Dict[str, int] = {}
        self._strike_steps: Dict[str, float] = {}
        self._nearest_expiry: Dict[str, str] = {}
        self._baseline_oi: Dict[str, int] = {}
        self._baseline_oi_date: str = ""
        self._prev_spot_depth: Dict[str, Tuple[List[Tuple[float, int]], List[Tuple[float, int]]]] = {}
        self._prev_opt_depth: Dict[str, Tuple[List[Tuple[float, int]], List[Tuple[float, int]]]] = {}
        # index name -> nearest-expiry NFO-FUT tradingsymbol (e.g. NIFTY -> NIFTY26DECFUT)
        self._index_futs: Dict[str, str] = {}
        self._bars_cache: Dict[str, Tuple[float, Dict[str, List[Any]]]] = {}
        self._state_lock = threading.RLock()
        self._load_baseline_oi()

    def _baseline_oi_path(self) -> Path:
        today_str = datetime.datetime.now(IST).strftime("%Y-%m-%d")
        return AI_DIR / "runtime" / f"oi_baseline_{today_str}.json"

    def _load_baseline_oi(self) -> None:
        with self._state_lock:
            today_str = datetime.datetime.now(IST).strftime("%Y-%m-%d")
            self._baseline_oi_date = today_str
            p = self._baseline_oi_path()
            if p.exists():
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        self._baseline_oi = {str(k): int(v) for k, v in data.items()}
                except Exception:
                    self._baseline_oi = {}

    def _save_baseline_oi(self) -> None:
        with self._state_lock:
            try:
                p = self._baseline_oi_path()
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(json.dumps(self._baseline_oi), encoding="utf-8")
            except Exception:
                pass

    def _load_credentials(self) -> Tuple[str, str]:
        if hasattr(self.bridge, "get_kite_session"):
            try:
                sess = self.bridge.get_kite_session() or {}
                api_key = str(sess.get("api_key") or os.environ.get("KITE_API_KEY") or "")
                access_token = str(sess.get("access_token") or os.environ.get("KITE_ACCESS_TOKEN") or "")
                if api_key and access_token:
                    return api_key, access_token
            except Exception:
                pass
        if hasattr(self.bridge, "get_session_credentials"):
            try:
                creds = self.bridge.get_session_credentials()
                if isinstance(creds, (list, tuple)) and len(creds) >= 2:
                    return str(creds[0] or ""), str(creds[1] or "")
            except Exception:
                pass
        api_key = os.environ.get("KITE_API_KEY", "")
        access_token = os.environ.get("KITE_ACCESS_TOKEN", "")
        return api_key, access_token

    def _ensure_kite(self):
        if self._kite is not None:
            return self._kite

        try:
            from kiteconnect import KiteConnect
        except Exception as exc:
            self._kite_init_error = f"kiteconnect import error: {exc}"
            return None

        api_key, access_token = self._load_credentials()
        if not api_key or not access_token:
            self._kite_init_error = "Missing Zerodha Kite credentials"
            return None

        try:
            kite = KiteConnect(api_key=api_key, timeout=6)
            kite.set_access_token(access_token)
            self._kite = kite
            self._kite_init_error = None
            return self._kite
        except Exception as exc:
            self._kite_init_error = f"KiteConnect init failed: {exc}"
            return None

    def _ensure_instruments(self) -> bool:
        if self._instruments_loaded:
            return bool(self._nfo_opts)
        with self._state_lock:
            if self._instruments_loaded:
                return bool(self._nfo_opts)

            today_str = datetime.datetime.now(IST).strftime("%Y-%m-%d")
            inst_path = None
            if hasattr(self.bridge, "get_master_instruments_path"):
                try:
                    inst_path = self.bridge.get_master_instruments_path()
                except Exception:
                    inst_path = None
            elif hasattr(self.bridge, "get_instruments_path"):
                try:
                    inst_path = self.bridge.get_instruments_path(today_str)
                except TypeError:
                    inst_path = self.bridge.get_instruments_path()
                except Exception:
                    inst_path = None

            if inst_path is None or not Path(inst_path).exists():
                for cand in [
                    ROOT_DIR / "data" / "instruments.json",
                    ROOT_DIR / "execution" / "instruments.json",
                    REPO_ROOT / "common" / "data" / "instruments.json",
                    REPO_ROOT / "common" / "zerodha" / "instruments.json",
                    Path("/tmp/instruments.json"),
                ]:
                    if cand.exists():
                        inst_path = cand
                        break

            if inst_path is None or not Path(inst_path).exists():
                return False

            try:
                payload = json.loads(Path(inst_path).read_text(encoding="utf-8"))
                raw_list = payload.get("raw", payload) if isinstance(payload, dict) else payload
                if not isinstance(raw_list, list):
                    return False

                by_name_exp: Dict[str, Dict[str, List[dict]]] = {}
                fut_expiry: Dict[str, str] = {}
                for item in raw_list:
                    seg = item.get("segment")
                    if seg == "NSE" and item.get("instrument_type") == "EQ":
                        tsym = item.get("tradingsymbol", "")
                        if tsym:
                            self._spot_tokens[f"NSE:{tsym}"] = int(item["instrument_token"])
                    elif seg == "INDICES":
                        tsym = item.get("tradingsymbol", "")
                        if tsym:
                            self._spot_tokens[f"NSE:{tsym}"] = int(item["instrument_token"])
                    elif seg == "NFO-OPT" and item.get("instrument_type") in ("CE", "PE"):
                        name = str(item.get("name", "")).upper()
                        exp = str(item.get("expiry", ""))
                        if not name or not exp or exp < today_str:
                            continue
                        by_name_exp.setdefault(name, {}).setdefault(exp, []).append(item)
                    elif seg == "NFO-FUT" and item.get("instrument_type") == "FUT":
                        # The index itself has no tradeable depth; its front-month future does.
                        name = str(item.get("name", "")).upper()
                        exp = str(item.get("expiry", ""))
                        tsym = str(item.get("tradingsymbol", ""))
                        # NFO-FUT lists every stock future too (~200 names). Only INDEX_SPOT_MAP
                        # names are ever quoted from this map, so keep it an index map: the
                        # docstring above, and the memory, should not claim stock coverage.
                        if name not in INDEX_SPOT_MAP or not exp or not tsym or exp < today_str:
                            continue
                        if name not in fut_expiry or exp < fut_expiry[name]:
                            fut_expiry[name] = exp
                            self._index_futs[name] = tsym

                for sym, exp_dict in by_name_exp.items():
                    sorted_expiries = sorted(exp_dict.keys())
                    nearest = sorted_expiries[0]
                    contracts = exp_dict[nearest]
                    self._nfo_opts[sym] = exp_dict
                    self._nearest_expiry[sym] = nearest
                    self._lot_sizes[sym] = int(contracts[0].get("lot_size", 1))
                    strikes = sorted({float(c["strike"]) for c in contracts})
                    if len(strikes) >= 2:
                        mid_idx = len(strikes) // 2
                        local_diffs = [
                            round(strikes[i + 1] - strikes[i], 2)
                            for i in range(max(0, mid_idx - 5), min(len(strikes) - 1, mid_idx + 5))
                            if strikes[i + 1] > strikes[i]
                        ]
                        self._strike_steps[sym] = min(local_diffs) if local_diffs else round(strikes[1] - strikes[0], 2)
                    else:
                        self._strike_steps[sym] = 10.0

                self._instruments_loaded = bool(self._nfo_opts)
                return bool(self._nfo_opts)
            except Exception:
                return False

    def _index_fut_l1(
        self, symbol: str
    ) -> Optional[Tuple[str, List[Tuple[float, int]], List[Tuple[float, int]]]]:
        """The front-month index future is the only index book with real size.

        `INDEX_SPOT_MAP` quotes the index itself (`NSE:NIFTY 50`). An index is not traded,
        so every depth level carries zero quantity and its L1 imbalance is empty - which is
        why 2026-12-03/04 tape rows have `l1_imb` filled for stocks but 0 for NIFTY and
        BANKNIFTY. `NFO:NIFTY26DECFUT` is a real order book: bid and ask sizes exist
        there, so the index imbalance becomes measurable. Costs one extra quote per index
        per snapshot (~60 s), not per 4 s tick.
        """
        fut_sym = self._index_futs.get(str(symbol or "").upper())
        kite = self._ensure_kite()
        if not fut_sym or kite is None:
            return None
        key = f"NFO:{fut_sym}"
        try:
            quote = (kite.quote([key]) or {}).get(key) or {}
        except Exception:
            return None
        bid_d, ask_d = _extract_5level_depth(quote.get("depth"))
        if not _depth_has_size(bid_d, ask_d):
            return None
        return f"fut:{fut_sym}", bid_d, ask_d

    def get_symbol_meta(self, symbol: str, target_expiry: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Returns real expiry, lot size, strike step, DTE, next expiry, and spot metadata from instruments.json."""
        sym = symbol.upper()
        if not self._ensure_instruments() or sym not in self._nfo_opts:
            return None

        exp_dict = self._nfo_opts[sym]
        sorted_exp = sorted(exp_dict.keys())
        if target_expiry and target_expiry in exp_dict:
            expiry_str = target_expiry
        else:
            expiry_str = self._nearest_expiry.get(sym) or sorted_exp[0]

        spot_sym = INDEX_SPOT_MAP[sym][0] if sym in INDEX_SPOT_MAP else f"NSE:{sym}"
        spot_tok = self._spot_tokens.get(spot_sym) or (INDEX_SPOT_MAP[sym][1] if sym in INDEX_SPOT_MAP else None)
        today_d = datetime.datetime.now(IST).date()
        try:
            exp_d = datetime.date.fromisoformat(expiry_str)
            dte_days = max(0, (exp_d - today_d).days)
        except Exception:
            dte_days = 7

        is_stock = sym not in INDEX_SPOT_MAP
        is_delivery_risk = bool(is_stock and dte_days <= 4)
        next_exp = sorted_exp[1] if len(sorted_exp) > 1 else None
        contracts = exp_dict[expiry_str]
        lot_sz = int(contracts[0].get("lot_size", self._lot_sizes.get(sym, 1)))

        return {
            "symbol": sym,
            "spot_symbol": spot_sym,
            "spot_token": spot_tok,
            "expiry": expiry_str,
            "all_expiries": sorted_exp,
            "next_expiry": next_exp,
            "is_physical_delivery_risk": is_delivery_risk,
            "dte_days": dte_days,
            "lot_size": lot_sz,
            "strike_step": self._strike_steps.get(sym, 10.0),
        }

    def get_contract_meta(self, contract_symbol: str, fallback_symbol: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Resolves expiry and lot_size for a specific option tradingsymbol (never nearest-expiry guess)."""
        tsym = str(contract_symbol or "").upper().strip()
        if not tsym:
            return self.get_symbol_meta(fallback_symbol) if fallback_symbol else None
        if self._ensure_instruments():
            search_syms = [str(fallback_symbol).upper()] if (fallback_symbol and str(fallback_symbol).upper() in self._nfo_opts) else list(self._nfo_opts.keys())
            for sym in search_syms:
                for exp_s, c_list in (self._nfo_opts.get(sym) or {}).items():
                    for item in c_list:
                        if str(item.get("tradingsymbol", "")).upper() == tsym:
                            return self.get_symbol_meta(sym, target_expiry=exp_s)
        try:
            from execution.data.dhan_feed import parse_kite_fno_symbol
            parsed = parse_kite_fno_symbol(tsym)
        except Exception:
            parsed = None
        if parsed:
            und = str(parsed["underlying"]).upper()
            target_exp = parsed.get("expiry_date")
            if target_exp:
                meta = self.get_symbol_meta(und, target_expiry=str(target_exp))
                if meta:
                    return meta
            exp_mo = str(parsed.get("expiry_month") or "")
            if exp_mo and self._ensure_instruments() and und in self._nfo_opts:
                month_exps = sorted(k for k in self._nfo_opts[und].keys() if k.startswith(exp_mo))
                if month_exps:
                    return self.get_symbol_meta(und, target_expiry=month_exps[-1])
        return self.get_symbol_meta(fallback_symbol) if fallback_symbol else None

    def get_available_universe(self, candidates: List[str]) -> List[str]:
        """Filters candidate symbols to those with active NFO-OPT contracts in instruments.json."""
        if not self._ensure_instruments():
            return []
        return [s for s in candidates if s.upper() in self._nfo_opts]

    def get_full_fno_universe(self, include_indices: bool = False) -> List[str]:
        """Returns ALL active NSE F&O optionable underlyings from instruments.json (~224 symbols)."""
        if not self._ensure_instruments():
            return []
        if include_indices:
            return sorted(self._nfo_opts.keys())
        return sorted(s for s in self._nfo_opts.keys() if s not in INDEX_SPOT_MAP and f"NSE:{s}" in self._spot_tokens)

    @staticmethod
    def _is_bar_cache_fresh(cached_ts: float, now_ts: float, ttl_s: float = 60.0) -> bool:
        """Validates 5m bar cache with early invalidation whenever a 5m candle boundary closes."""
        age_s = now_ts - float(cached_ts or 0.0)
        if age_s < 0.0 or age_s > ttl_s:
            return False
        if age_s >= 5.0 and int(float(cached_ts) // 300.0) != int(float(now_ts) // 300.0):
            return False
        return True

    @staticmethod
    def _slice_bars_for_days(bars: List[Dict[str, Any]], days: int, now_ist: datetime.datetime) -> List[Dict[str, Any]]:
        cutoff_date = (now_ist - datetime.timedelta(days=days)).strftime("%Y-%m-%d")
        sliced = [b for b in bars if str(b.get("date") or "")[:10] >= cutoff_date]
        return sliced if sliced else bars[-max(1, days * 75):]

    def _fetch_spot_5m_ohlcv(self, spot_symbol: str, spot_token: Optional[int], days: int = 2) -> Dict[str, List[Any]]:
        """Fetches recent 5-minute OHLCV bars (cached up to 60s or 5m candle close per symbol)."""
        cache_key = f"{spot_symbol}:{days}"
        now_ts = time.time()
        with self._state_lock:
            cached = self._bars_cache.get(cache_key)
        if cached and self._is_bar_cache_fresh(cached[0], now_ts, ttl_s=60.0):
            return cached[1]

        kite = self._ensure_kite()
        if kite is None or not spot_token:
            return {"closes": [], "highs": [], "lows": [], "volumes": [], "timestamps": []}

        try:
            now_ist = datetime.datetime.now(IST)
            from_dt = now_ist - datetime.timedelta(days=days)
            bars = kite.historical_data(spot_token, from_dt, now_ist, "5minute")
            parsed = {
                "closes": [float(b["close"]) for b in bars if b.get("close")],
                "highs": [float(b.get("high") or b["close"]) for b in bars if b.get("close")],
                "lows": [float(b.get("low") or b["close"]) for b in bars if b.get("close")],
                "volumes": [int(b.get("volume", 0)) for b in bars if b.get("close")],
                "timestamps": [b["date"].isoformat() if hasattr(b["date"], "isoformat") else str(b["date"]) for b in bars if b.get("close")],
            }
            if parsed["closes"]:
                with self._state_lock:
                    self._bars_cache[cache_key] = (time.time(), parsed)
            return parsed
        except Exception:
            return {"closes": [], "highs": [], "lows": [], "volumes": [], "timestamps": []}

    def _fetch_spot_5m_bars(self, spot_symbol: str, spot_token: Optional[int]) -> Tuple[List[float], List[int]]:
        """Backward-compatible wrapper returning `(closes, volumes)`."""
        ohlcv = self._fetch_spot_5m_ohlcv(spot_symbol, spot_token, days=2)
        return ohlcv["closes"], ohlcv["volumes"]

    def fetch_historical_5m_bars(self, symbol: str, days: int = 25, use_cache: bool = True) -> List[Dict[str, Any]]:
        """Fetches multi-day 5m OHLCV bars for non-curve-fit out-of-sample Logic Testing.

        Intraday-staleness fix: cache invalidates on 5m candle boundaries (>=5s age) or 60s TTL,
        and smaller lookbacks (`days=2` in `authorize_entry`) reuse fresh same-day larger caches
        (e.g., `15d` from `inspect_symbol`) cleanly without duplicate synchronous Kite calls.
        """
        meta = self.get_symbol_meta(symbol)
        if not meta or not meta.get("spot_token"):
            return []

        cache_dir = AI_DIR / "runtime" / "history_cache"
        now_ist = datetime.datetime.now(IST)
        today_str = now_ist.strftime("%Y-%m-%d")
        cache_file = cache_dir / f"{meta['symbol']}_{days}d_{today_str}.json"
        CACHE_TTL_S = 60.0
        now_ts = time.time()
        cached_bars: Optional[List[Dict[str, Any]]] = None
        if use_cache and cache_file.exists():
            try:
                cached_bars = json.loads(cache_file.read_text(encoding="utf-8"))
            except Exception:
                cached_bars = None
        if use_cache and cached_bars is not None:
            try:
                mtime = cache_file.stat().st_mtime
            except OSError:
                mtime = 0.0
            if self._is_bar_cache_fresh(mtime, now_ts, ttl_s=CACHE_TTL_S):
                return cached_bars

        if use_cache and cache_dir.exists():
            best_sup: Optional[Tuple[int, Path]] = None
            for cand_days in (5, 10, 15, 20, 25, 30):
                if cand_days <= days:
                    continue
                cand_file = cache_dir / f"{meta['symbol']}_{cand_days}d_{today_str}.json"
                if not cand_file.exists():
                    continue
                try:
                    if self._is_bar_cache_fresh(cand_file.stat().st_mtime, now_ts, ttl_s=CACHE_TTL_S):
                        best_sup = (cand_days, cand_file)
                        break
                except OSError:
                    continue
            if best_sup is not None:
                try:
                    sup_bars = json.loads(best_sup[1].read_text(encoding="utf-8"))
                    if isinstance(sup_bars, list) and sup_bars:
                        return self._slice_bars_for_days(sup_bars, days, now_ist)
                except Exception:
                    pass

        kite = self._ensure_kite()
        if kite is None:
            return cached_bars or []

        try:
            now_ist = datetime.datetime.now(IST)
            from_dt = now_ist - datetime.timedelta(days=days)
            bars = kite.historical_data(meta["spot_token"], from_dt, now_ist, "5minute")
            out = [
                {
                    "date": b["date"].isoformat() if hasattr(b["date"], "isoformat") else str(b["date"]),
                    "open": float(b["open"]),
                    "high": float(b["high"]),
                    "low": float(b["low"]),
                    "close": float(b["close"]),
                    "volume": int(b.get("volume", 0)),
                }
                for b in bars
                if b.get("close")
            ]
            if out and use_cache:
                cache_dir.mkdir(parents=True, exist_ok=True)
                tmp = cache_file.with_name(f"{cache_file.name}.{os.getpid()}.{threading.get_ident()}.tmp")
                tmp.write_text(json.dumps(out), encoding="utf-8")
                os.replace(tmp, cache_file)
                return out
            # Empty intraday refetch: serve previous cache rather than blanking callers.
            return out if out else (cached_bars or [])
        except Exception:
            return cached_bars or []

    def fetch_live_market_breadth(self, universe: List[str]) -> Dict[str, Any]:
        """
        Queries all universe stocks + benchmark indices in ONE batched `kite.quote()` call (~80ms)
        to compute real live NSE Advances/Declines, Sector Moves, and Volume Shockers.
        """
        kite = self._ensure_kite()
        if kite is None or not self._ensure_instruments():
            return {"status": "UNAVAILABLE"}

        sector_index_names = (
            "NIFTY BANK",
            "NIFTY IT",
            "NIFTY FIN SERVICE",
            "NIFTY AUTO",
            "NIFTY METAL",
            "NIFTY PHARMA",
            "NIFTY ENERGY",
            "NIFTY PSU BANK",
        )
        req_keys = ["NSE:NIFTY 50", "NSE:NIFTY BANK", "NSE:INDIA VIX"] + [
            f"NSE:{idx}" for idx in sector_index_names if idx != "NIFTY BANK"
        ]
        sym_to_key: Dict[str, str] = {}
        for sym in universe:
            up = sym.upper()
            if up in INDEX_SPOT_MAP:
                continue
            key = f"NSE:{up}"
            sym_to_key[up] = key
            req_keys.append(key)

        quotes: Dict[str, Any] = {}
        try:
            for start in range(0, len(req_keys), 350):
                chunk = req_keys[start : start + 350]
                quotes.update(kite.quote(chunk) or {})
        except Exception:
            if not quotes:
                return {"status": "UNAVAILABLE"}

        advances = 0
        declines = 0
        unchanged = 0
        stock_moves: List[Dict[str, Any]] = []

        for up, key in sym_to_key.items():
            q = quotes.get(key) or {}
            ltp = float(q.get("last_price", 0.0) or 0.0)
            prev_c = float((q.get("ohlc") or {}).get("close", 0.0) or 0.0)
            vol = int(q.get("volume", 0) or 0)
            vwap = float(q.get("average_price") or ltp)
            buy_q = int(q.get("buy_quantity", 0) or 0)
            sell_q = int(q.get("sell_quantity", 0) or 0)
            if ltp <= 0 or prev_c <= 0:
                continue
            chg_pct = ((ltp - prev_c) / prev_c) * 100.0
            turnover_cr = round((vol * ltp) / 1e7, 2)
            l1_imb = round((buy_q - sell_q) / max(1, buy_q + sell_q), 3) if (buy_q + sell_q) > 0 else 0.0
            if chg_pct > 0.10:
                advances += 1
            elif chg_pct < -0.10:
                declines += 1
            else:
                unchanged += 1
            stock_moves.append({
                "symbol": up,
                "ltp": round(ltp, 2),
                "prev_close": round(prev_c, 2),
                "chg_pct": round(chg_pct, 2),
                "vwap": round(vwap, 2),
                "above_vwap": ltp > vwap,
                "volume": vol,
                "turnover_cr": turnover_cr,
                "spot_l1_imb": l1_imb,
            })

        def _idx_summary(k: str) -> Dict[str, float]:
            q = quotes.get(k) or {}
            ltp = float(q.get("last_price", 0.0) or 0.0)
            pc = float((q.get("ohlc") or {}).get("close", 0.0) or 0.0)
            chg = ((ltp - pc) / pc * 100.0) if (ltp > 0 and pc > 0) else 0.0
            return {"ltp": round(ltp, 2), "prev_close": round(pc, 2), "chg_pct": round(chg, 2)}

        stock_moves.sort(key=lambda x: x["chg_pct"], reverse=True)
        top_turnover = sorted(stock_moves, key=lambda x: x["turnover_cr"], reverse=True)[:5]
        ad_ratio = round(advances / max(1, declines), 2) if (advances + declines) > 0 else 1.0

        indices_map: Dict[str, Dict[str, float]] = {
            "NIFTY 50": _idx_summary("NSE:NIFTY 50"),
            "NIFTY BANK": _idx_summary("NSE:NIFTY BANK"),
            "INDIA VIX": _idx_summary("NSE:INDIA VIX"),
        }
        for idx in sector_index_names:
            if idx not in indices_map:
                summary = _idx_summary(f"NSE:{idx}")
                if summary["ltp"] > 0:
                    indices_map[idx] = summary

        return {
            "status": "LIVE_KITE_BATCH",
            "advances": advances,
            "declines": declines,
            "unchanged": unchanged,
            "ad_ratio": ad_ratio,
            "indices": indices_map,
            "stock_moves": stock_moves,
            "top_turnover": top_turnover,
        }

    def fetch_spot_and_option_chain(
        self,
        symbol: str,
        num_strikes: int = 6,
        target_expiry: Optional[str] = None,
    ) -> Optional[LiveMarketSnapshot]:
        """
        Fetches genuine live spot quote, 5-level depth, 5m OHLCV bars, and NFO option chain.
        Returns None on any failure (strict fail-closed).
        """
        kite = self._ensure_kite()
        meta = self.get_symbol_meta(symbol, target_expiry=target_expiry)
        if kite is None or meta is None:
            return None

        today_str = datetime.datetime.now(IST).strftime("%Y-%m-%d")
        with self._state_lock:
            if today_str != self._baseline_oi_date:
                self._baseline_oi.clear()
                self._load_baseline_oi()

        sym = meta["symbol"]
        spot_sym = meta["spot_symbol"]
        expiry = meta["expiry"]

        try:
            spot_quotes = kite.quote([spot_sym])
            sq = spot_quotes.get(spot_sym)
            if not sq or float(sq.get("last_price", 0.0)) <= 0.0:
                return None

            spot_price = float(sq["last_price"])
            raw_avg_px = float(sq.get("average_price") or 0.0)
            vwap_live = raw_avg_px if raw_avg_px > 0 else spot_price
            prev_close = float((sq.get("ohlc") or {}).get("close") or spot_price)
            spot_vol_today = int(sq.get("volume", 0) or 0)
            spot_buy_q = int(sq.get("buy_quantity", 0) or 0)
            spot_sell_q = int(sq.get("sell_quantity", 0) or 0)
            bid_d, ask_d = _extract_5level_depth(sq.get("depth"))
            l1_source = "spot"
            if sym in INDEX_SPOT_MAP and not _depth_has_size(bid_d, ask_d):
                fut_l1 = self._index_fut_l1(sym)
                if fut_l1 is not None:
                    l1_source, bid_d, ask_d = fut_l1
            with self._state_lock:
                prev_bid_d, prev_ask_d = self._prev_spot_depth.get(spot_sym, ([], []))
                if bid_d or ask_d:
                    self._prev_spot_depth[spot_sym] = (bid_d, ask_d)
        except Exception:
            return None

        contracts = self._nfo_opts[sym][expiry]
        all_strikes = sorted({float(c["strike"]) for c in contracts})
        if not all_strikes:
            return None

        nearest_ranked = sorted(all_strikes, key=lambda k: abs(k - spot_price))
        selected_strikes = sorted(nearest_ranked[: max(3, num_strikes * 2 + 1)])
        strike_set = set(selected_strikes)

        strike_contracts: Dict[Tuple[float, str], str] = {}
        quote_keys: List[str] = []
        for c in contracts:
            k = float(c["strike"])
            otype = c["instrument_type"]
            if k in strike_set and otype in ("CE", "PE"):
                tsym = c["tradingsymbol"]
                strike_contracts[(k, otype)] = tsym
                quote_keys.append(f"NFO:{tsym}")

        if not quote_keys:
            return None

        try:
            opt_quotes = kite.quote(quote_keys)
        except Exception:
            return None

        baseline_updated = False
        chain: List[OptionStrikeData] = []
        for k in selected_strikes:
            ce_tsym = strike_contracts.get((k, "CE"))
            pe_tsym = strike_contracts.get((k, "PE"))
            ce_q = opt_quotes.get(f"NFO:{ce_tsym}", {}) if ce_tsym else {}
            pe_q = opt_quotes.get(f"NFO:{pe_tsym}", {}) if pe_tsym else {}

            ce_ltp = float(ce_q.get("last_price", 0.0) or 0.0)
            pe_ltp = float(pe_q.get("last_price", 0.0) or 0.0)
            ce_close = float((ce_q.get("ohlc") or {}).get("close") or ce_ltp)
            pe_close = float((pe_q.get("ohlc") or {}).get("close") or pe_ltp)
            ce_oi = int(ce_q.get("oi", 0) or 0)
            pe_oi = int(pe_q.get("oi", 0) or 0)

            def _oi_chg(tsym: Optional[str], cur_oi: int) -> int:
                if not tsym or cur_oi <= 0:
                    return 0
                nonlocal baseline_updated
                with self._state_lock:
                    if tsym not in self._baseline_oi:
                        self._baseline_oi[tsym] = cur_oi
                        baseline_updated = True
                    return cur_oi - self._baseline_oi[tsym]

            ce_chg = _oi_chg(ce_tsym, ce_oi)
            pe_chg = _oi_chg(pe_tsym, pe_oi)

            ce_bid_d, ce_ask_d = _extract_5level_depth(ce_q.get("depth"))
            pe_bid_d, pe_ask_d = _extract_5level_depth(pe_q.get("depth"))
            ce_bid = ce_bid_d[0][0] if ce_bid_d else 0.0
            ce_ask = ce_ask_d[0][0] if ce_ask_d else 0.0
            pe_bid = pe_bid_d[0][0] if pe_bid_d else 0.0
            pe_ask = pe_ask_d[0][0] if pe_ask_d else 0.0

            chain.append(
                OptionStrikeData(
                    strike=k,
                    call_oi=ce_oi,
                    put_oi=pe_oi,
                    call_ltp=ce_ltp,
                    put_ltp=pe_ltp,
                    call_change_oi=ce_chg,
                    put_change_oi=pe_chg,
                    call_volume=int(ce_q.get("volume", 0) or 0),
                    put_volume=int(pe_q.get("volume", 0) or 0),
                    call_bid=ce_bid,
                    call_ask=ce_ask,
                    put_bid=pe_bid,
                    put_ask=pe_ask,
                    call_prev_close=ce_close,
                    put_prev_close=pe_close,
                )
            )

        if baseline_updated:
            self._save_baseline_oi()

        ohlcv = self._fetch_spot_5m_ohlcv(spot_sym, meta.get("spot_token"), days=5)
        closes_out = list(ohlcv.get("closes") or [])
        highs_out = list(ohlcv.get("highs") or [])
        lows_out = list(ohlcv.get("lows") or [])
        vols_out = list(ohlcv.get("volumes") or [])
        ts_out = list(ohlcv.get("timestamps") or [])
        now_ist_dt = datetime.datetime.now(IST)
        cur_5m_pfx = f"{now_ist_dt.strftime('%Y-%m-%d')}T{now_ist_dt.hour:02d}:{(now_ist_dt.minute // 5) * 5:02d}"
        if (
            spot_price > 0
            and closes_out
            and ts_out
            and str(ts_out[-1]).replace(" ", "T")[:16] == cur_5m_pfx
        ):
            closes_out[-1] = spot_price
            if len(highs_out) == len(closes_out):
                highs_out[-1] = max(float(highs_out[-1]), spot_price)
            if len(lows_out) == len(closes_out):
                lows_out[-1] = min(float(lows_out[-1]), spot_price)

        if raw_avg_px <= 0 and closes_out and ts_out:
            # Kite's average_price is missing (pre-open / illiquid spot token): rebuild session VWAP
            # as a true volume-weighted sum of today's 5m typical prices. A plain mean of bars is NOT
            # VWAP: it over-weights quiet 5m buckets and shifts z_vwap / VWAP-alignment decisions.
            today_pfx = now_ist_dt.strftime("%Y-%m-%d")
            n_bars = min(len(closes_out), len(ts_out), len(vols_out))
            tp_vol = [
                (
                    (highs_out[i] + lows_out[i] + closes_out[i]) / 3.0,
                    max(0, int(vols_out[i])),
                )
                for i in range(n_bars)
                if str(ts_out[i]).startswith(today_pfx) and closes_out[i] > 0
            ]
            tot_vol = sum(v for _, v in tp_vol)
            if tp_vol and tot_vol > 0:
                vwap_live = round(sum(tp * v for tp, v in tp_vol) / tot_vol, 2)
            elif tp_vol:
                vwap_live = round(sum(tp for tp, _ in tp_vol) / len(tp_vol), 2)
        return LiveMarketSnapshot(
            symbol=sym,
            spot_symbol=spot_sym,
            spot_price=spot_price,
            vwap_live=vwap_live,
            prev_close=prev_close,
            lot_size=meta["lot_size"],
            strike_step=meta["strike_step"],
            expiry=expiry,
            chain=chain,
            contract_map=strike_contracts,
            price_history=closes_out,
            volume_history=vols_out,
            fetched_at=time.time(),
            high_history=highs_out,
            low_history=lows_out,
            spot_bid_depth=bid_d,
            spot_ask_depth=ask_d,
            prev_spot_bid_depth=prev_bid_d,
            prev_spot_ask_depth=prev_ask_d,
            spot_volume_today=spot_vol_today,
            spot_buy_qty=spot_buy_q,
            spot_sell_qty=spot_sell_q,
            bar_timestamps=ts_out,
            l1_source=l1_source,
        )

    def fetch_contract_quotes(self, tradingsymbols: List[str]) -> Dict[str, Dict[str, Any]]:
        """
        Fetches real live NFO quotes (ltp, bid, ask, 5-level depth, oi, volume) for option contracts.
        Returns {} if Kite unavailable.
        """
        kite = self._ensure_kite()
        if kite is None or not tradingsymbols:
            return {}

        nfo_keys = [
            f"NFO:{str(s).strip().upper()}" if not str(s).strip().upper().startswith("NFO:") else str(s).strip().upper()
            for s in tradingsymbols
            if str(s).strip()
        ]
        try:
            raw = kite.quote(nfo_keys)
        except Exception:
            return {}

        parsed: Dict[str, Dict[str, Any]] = {}
        for full_key, q in raw.items():
            short = full_key.replace("NFO:", "", 1).upper()
            bid_d, ask_d = _extract_5level_depth(q.get("depth"))
            with self._state_lock:
                prev_bd, prev_ad = self._prev_opt_depth.get(short, ([], []))
                if bid_d or ask_d:
                    self._prev_opt_depth[short] = (bid_d, ask_d)
            bid = bid_d[0][0] if bid_d else 0.0
            ask = ask_d[0][0] if ask_d else 0.0
            ask_qty = int(ask_d[0][1]) if ask_d else 0
            ask_qty5 = sum(int(lvl[1]) for lvl in ask_d[:5]) if ask_d else 0
            ltp = float(q.get("last_price", 0.0) or 0.0)
            parsed[short] = {
                "ltp": ltp,
                "bid": bid,
                "ask": ask,
                "ask_qty": ask_qty,
                "ask_qty5": ask_qty5,
                "oi": int(q.get("oi", 0) or 0),
                "volume": int(q.get("volume", 0) or 0),
                "mark": bid if bid > 0 else ltp,
                "bid_depth": bid_d,
                "ask_depth": ask_d,
                "prev_bid_depth": prev_bd,
                "prev_ask_depth": prev_ad,
            }
        return parsed

    def fetch_spot_ltps(self, underlyings: List[str]) -> Dict[str, float]:
        """Fetches lightweight spot LTPs for multiple underlyings in a single batched call."""
        kite = self._ensure_kite()
        if kite is None or not underlyings:
            return {}

        sym_to_spot: Dict[str, str] = {}
        for u in underlyings:
            up = str(u).strip().upper()
            if not up or up in sym_to_spot:
                continue
            sym_to_spot[up] = INDEX_SPOT_MAP[up][0] if up in INDEX_SPOT_MAP else f"NSE:{up}"

        spot_keys = list(dict.fromkeys(sym_to_spot.values()))
        try:
            raw = kite.ltp(spot_keys) if hasattr(kite, "ltp") else kite.quote(spot_keys)
        except Exception:
            return {}

        out: Dict[str, float] = {}
        for sym, spot_key in sym_to_spot.items():
            row = raw.get(spot_key) or {}
            px = float(row.get("last_price") or 0.0)
            if px > 0:
                out[sym] = px
        return out

    def fetch_spot_atr_15m(self, symbol: str, days: int = 5) -> Tuple[float, float]:
        """Returns `(spot_price, atr_15m)` for an underlying using live/cached 5m bars."""
        sym = str(symbol or "").upper().strip()
        spot_map = self.fetch_spot_ltps([sym]) or {}
        spot_px = float(spot_map.get(sym) or 0.0)
        meta = self.get_symbol_meta(sym) or {}
        spot_sym = meta.get("spot_symbol") or (INDEX_SPOT_MAP[sym][0] if sym in INDEX_SPOT_MAP else f"NSE:{sym}")
        spot_tok = meta.get("spot_token")

        ohlcv = self._fetch_spot_5m_ohlcv(spot_sym, spot_tok, days=days)
        closes = ohlcv.get("closes") or []
        if closes and spot_px <= 0:
            spot_px = float(closes[-1])

        atr_15m = TechnicalLensEngine.calculate_atr_15m(
            closes=closes,
            highs=ohlcv.get("highs"),
            lows=ohlcv.get("lows"),
            timestamps=ohlcv.get("timestamps"),
            period=14,
        )
        if atr_15m <= 0 and spot_px > 0:
            atr_15m = round(spot_px * 0.0025, 2)
        return round(spot_px, 2), round(atr_15m, 2)

