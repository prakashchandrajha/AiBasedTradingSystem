import logging
import os
from typing import Dict, List, Any
from pathlib import Path

logger = logging.getLogger(__name__)

from src.core.instrument_master import (
    KITE_INSTRUMENTS_URL,
    InstrumentMasterError,
    load_instrument_artifact,
    parse_instrument_csv,
    write_instrument_artifact,
)

__risk_class__ = "R5"

# Stub for tomorrow's Zerodha Kite API Integration

def format_kite_symbol(symbol: str) -> str:
    """Format symbol with canonical Kite exchange prefix (NFO for derivatives, NSE for index spots/underlyings)."""
    s = str(symbol or "").strip()
    if ":" in s:
        return s
    upper = s.upper()
    if len(upper) > 10 and (upper.endswith("CE") or upper.endswith("PE")):
        return f"NFO:{s}"
    if upper.endswith("FUT"):
        return f"NFO:{s}"
    return f"NSE:{s}"


class KiteDataAdapter:
    """Adapter for Zerodha Kite Connect API.
    
    Provides:
    - Real-time LTP via websocket (replaces Chartink price lookups)
    - Historical OHLCV candles (replaces TradingView, computes ATR)
    - 5-level market depth (new capability)
    - Instrument master (maps NSE symbols to tokens)
    """

    def __init__(self, api_key: str = "", access_token: str = ""):
        if not api_key or not access_token:
            import json
            cred_file = Path.home() / ".zerodha" / "credentials.json"
            if cred_file.exists():
                with open(cred_file, "r") as f:
                    _creds = json.load(f)
                self.api_key = api_key or _creds.get("api_key")
                self.access_token = access_token or _creds.get("access_token")
            else:
                self.api_key = api_key
                self.access_token = access_token
        else:
            self.api_key = api_key
            self.access_token = access_token
        self.session_file = Path(__file__).resolve().parent.parent.parent / ".kite_session"
        self.instruments_cache_file = Path(__file__).resolve().parent.parent.parent / "data" / "instruments.json"
        self.symbol_to_token: Dict[str, int] = {}
        
        # Override with session file if it exists
        if self.session_file.exists():
            try:
                with open(self.session_file, "r") as f:
                    import json
                    session_data = json.load(f)
                    self.api_key = session_data.get("api_key", self.api_key)
                    self.access_token = session_data.get("access_token", self.access_token)
            except Exception as e:
                print(f"Failed to read .kite_session: {e}")
                
        self.kite = None
        if self.api_key and self.access_token:
            try:
                from kiteconnect import KiteConnect
                from requests.adapters import HTTPAdapter
                self.kite = KiteConnect(api_key=self.api_key)
                self.kite.set_access_token(self.access_token)
                adapter = HTTPAdapter(pool_connections=5, pool_maxsize=10, max_retries=1)
                self.kite.reqsession.mount("https://", adapter)
            except ImportError:
                print("kiteconnect not installed")
        
        # ltp cache is now handled directly by get_ltp_db_connection
        pass

    def close(self) -> None:
        """Release the HTTP session owned by the optional Kite client."""
        client = self.kite
        session = getattr(client, "reqsession", None) if client is not None else None
        close = getattr(session, "close", None)
        if callable(close):
            close()

    def __enter__(self) -> "KiteDataAdapter":
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def get_ltp(self, symbols: List[str]) -> Dict[str, float]:
        """
        Get Last Traded Price (LTP) for a list of symbols.
        Fetches instantaneously from local SQLite `ltp_cache` updated by ticker_daemon.
        Example return: {"NFO:NIFTY26OCT22500CE": 145.20, "NIFTY26OCT22500CE": 145.20}
        """
        import sqlite3
        from src.core.config import LTP_STALENESS_THRESHOLD_SEC
        
        # Clean symbols to base names to match SQLite storage
        base_to_req = {}
        for s in symbols:
            base = s.split(":")[-1]
            base_to_req[base] = s
        
        clean_symbols = list(base_to_req.keys())
        
        if not clean_symbols:
            return {}
            
        results = {}
        missing_symbols = set(clean_symbols)
        
        try:
            from src.core.config import get_ltp_db_connection
            conn = get_ltp_db_connection(timeout=5.0)
            cursor = conn.cursor()
            
            placeholders = ",".join(["?"] * len(clean_symbols))
            # Get the exact age of the tick in seconds using sqlite date math
            # julianday('now') is current UTC. last_update is stored as UTC.
            query = f"""
                SELECT symbol, last_price, (julianday('now') - julianday(last_update)) * 86400 AS age_sec
                FROM ltp_cache 
                WHERE symbol IN ({placeholders})
            """
            cursor.execute(query, clean_symbols)
            
            for row in cursor.fetchall():
                sym = row[0]
                price = row[1]
                age = row[2]
                
                # STALENESS GUARD: Do not return prices older than the threshold
                if age is not None and age <= LTP_STALENESS_THRESHOLD_SEC and age >= -5.0:
                    results[sym] = price
                    if sym in base_to_req:
                        results[base_to_req[sym]] = price
                    # Fallback default alias for ecosystem compatibility
                    results[format_kite_symbol(sym)] = price
                    missing_symbols.discard(sym)
                else:
                    # Log or handle stale tick if needed, but DO NOT include it in results
                    pass
                    
            conn.close()
            
        except Exception as e:
            print(f"LTP Cache Error: {e}")
            
        # REST API FALLBACK FOR MISSING OR STALE SYMBOLS
        if missing_symbols and self.kite:
            try:
                # Format as NFO:SYMBOL for options/futures, NSE:SYMBOL for index spots
                kite_symbols = [format_kite_symbol(s) for s in missing_symbols]
                kite_resp = self.kite.ltp(kite_symbols)
                for k, v in kite_resp.items():
                    base_sym = k.split(":")[-1]
                    price = v.get("last_price", 0.0)
                    if price > 0:
                        results[base_sym] = price
                        if base_sym in base_to_req:
                            results[base_to_req[base_sym]] = price
                        results[k] = price
            except Exception as err:
                # Log debug for fallback so we don't spam stdout if network drops
                logger.debug("Kite quote batch fallback failed: %s", err)
                
        return results

    def get_ohlcv(self, symbol: str, interval: str, from_date: str, to_date: str) -> List[Dict[str, Any]]:
        """
        Get historical OHLCV candles.
        interval: 'minute', '3minute', '5minute', '15minute', 'day'
        """
        raise NotImplementedError("Kite API integration pending")

    def compute_atr(self, symbol: str, period: int = 14, interval: str = "15minute") -> float:
        """
        Compute Average True Range (ATR) using historical candles.
        Used for dynamic stop loss calculations.
        """
        raise NotImplementedError("Kite API integration pending")

    def get_market_depth(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        """
        Get real-time 5-level order book / market depth for multiple symbols.
        Fetches instantaneously from local SQLite `ltp_cache`.
        Returns: {"NIFTY26OCT22500CE": {"buy": [...], "sell": [...]}}
        """
        import sqlite3
        import json
        from src.core.config import LTP_STALENESS_THRESHOLD_SEC
        
        base_to_req = {}
        for s in symbols:
            base = s.split(":")[-1]
            base_to_req[base] = s
        
        clean_symbols = list(base_to_req.keys())
        if not clean_symbols:
            return {}
            
        results = {}
        missing_symbols = set(clean_symbols)
        
        try:
            from src.core.config import get_ltp_db_connection
            conn = get_ltp_db_connection(timeout=5.0)
            cursor = conn.cursor()
            
            placeholders = ",".join(["?"] * len(clean_symbols))
            query = f"""
                SELECT symbol, depth_buy, depth_sell, (julianday('now') - julianday(last_update)) * 86400 AS age_sec
                FROM ltp_cache 
                WHERE symbol IN ({placeholders})
            """
            cursor.execute(query, clean_symbols)
            
            for row in cursor.fetchall():
                sym = row[0]
                depth_buy_str = row[1]
                depth_sell_str = row[2]
                age = row[3]
                
                if age is not None and age <= LTP_STALENESS_THRESHOLD_SEC and age >= -5.0:
                    buy_depth = json.loads(depth_buy_str) if depth_buy_str else []
                    sell_depth = json.loads(depth_sell_str) if depth_sell_str else []
                    results[sym] = {"buy": buy_depth, "sell": sell_depth}
                    if sym in base_to_req:
                        results[base_to_req[sym]] = {"buy": buy_depth, "sell": sell_depth}
                    results[format_kite_symbol(sym)] = {"buy": buy_depth, "sell": sell_depth}
                    missing_symbols.discard(sym)
                    
            conn.close()
        except Exception as e:
            print(f"LTP Depth Cache Error: {e}")
            
        # REST API FALLBACK FOR MISSING OR STALE SYMBOLS
        if missing_symbols and self.kite:
            try:
                kite_symbols = [format_kite_symbol(s) for s in missing_symbols]
                kite_resp = self.kite.quote(kite_symbols)
                for k, v in kite_resp.items():
                    base_sym = k.split(":")[-1]
                    depth_data = v.get("depth", {})
                    if depth_data:
                        buy_depth = depth_data.get("buy", [])
                        sell_depth = depth_data.get("sell", [])
                        results[base_sym] = {"buy": buy_depth, "sell": sell_depth}
                        if base_sym in base_to_req:
                            results[base_to_req[base_sym]] = {"buy": buy_depth, "sell": sell_depth}
                        results[k] = {"buy": buy_depth, "sell": sell_depth}
            except Exception as err:
                logger.debug("Kite quote depth batch fallback failed: %s", err)
                
        return results

    def get_instrument_master(self) -> List[Dict[str, Any]]:
        """
        Get official instrument master for symbol tokens, lot sizes, and FNO eligibility.
        Replaces the static fno_eligible_underlyings.json.
        """
        raise NotImplementedError("Kite API integration pending")

    def get_session(self) -> Dict[str, str]:
        """
        Retrieve cached session containing api_key and access_token.
        """
        if self.api_key and self.access_token:
            return {"api_key": self.api_key, "access_token": self.access_token}
        return {}

    def _load_instruments(self, *, now=None, urlopen=None):
        """Load today's sealed instrument master or fetch a validated one."""
        if getattr(self, "symbol_to_token", None):
            return

        import urllib.request

        cache_path = self.instruments_cache_file
        current = now

        # A legacy/unsealed or stale cache is intentionally not usable.  It is
        # retained for inspection, while a fresh response is required below.
        if cache_path.exists():
            try:
                cached_data = load_instrument_artifact(cache_path, now=current)
            except Exception:
                cached_data = None
            if cached_data is not None:
                self.symbol_to_token = dict(cached_data["map"])
                from src.core.instruments import populate_instruments

                populate_instruments(cached_data["raw"])
                print(f"Loaded {len(self.symbol_to_token)} tokens from cache.")
                return

        print("Downloading official instrument tokens from Zerodha...")
        opener = urlopen or urllib.request.urlopen
        request = urllib.request.Request(KITE_INSTRUMENTS_URL)
        try:
            try:
                response = opener(request, timeout=30)
            except TypeError:
                response = opener(request)
            context_enter = getattr(response, "__enter__", None)
            context_exit = getattr(response, "__exit__", None)
            entered = context_enter() if context_enter is not None else response
            try:
                body = entered.read() if hasattr(entered, "read") else entered
            finally:
                if context_exit is not None:
                    context_exit(None, None, None)
                else:
                    close = getattr(response, "close", None)
                    if close is not None:
                        close()
            if isinstance(body, bytes):
                body = body.decode("utf-8-sig")
            if not isinstance(body, str):
                raise InstrumentMasterError("instrument download body must be text or bytes")

            artifact = parse_instrument_csv(body, now=current)
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            # Do not mutate in-memory state until the complete artifact is
            # safely persisted.  Invalid downloads therefore cannot poison a
            # previously loaded map or replace a valid cache.
            write_instrument_artifact(cache_path, artifact)
            from src.core.instruments import populate_instruments

            populate_instruments(artifact["raw"])
            self.symbol_to_token = dict(artifact["map"])
            print(f"Successfully cached {len(self.symbol_to_token)} tokens.")
        except Exception:
            # A stale cache is never re-labelled as fresh after a download
            # failure.  Preserve the original exception for the caller.
            raise

    def get_instrument_token(self, symbol: str) -> int | None:
        """
        Map a symbol like 'NIFTY26OCT22500CE' or 'CDS:USDINR24OCTFUT' to its Kite instrument token.
        """
        self._load_instruments()
        clean_symbol = symbol.split(":")[-1]
        return self.symbol_to_token.get(clean_symbol)
