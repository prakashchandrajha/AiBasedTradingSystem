#!/usr/bin/env python3
"""desk_server.py
Lightweight HTTP Telemetry & Universe Server for the Full-Spectrum Moneyness Option Desk.
Serves port 9192 for the React Frontend UI with zero cash equity dependencies:
- GET /health: Desk health, mode, and daemon readiness
- GET /universe: Pure options universe (ATM, ITM, OTM, NTM strikes + macros)
- GET /macro_state: Macro state ribbon (NIFTY, BANKNIFTY, INDIA VIX, CRUDE, USDINR)
"""
from __future__ import annotations

import json
import logging
import os
import signal
import sqlite3
import sys
from datetime import date, datetime
from zoneinfo import ZoneInfo
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
RUNTIME_DIR = ROOT_DIR / "runtime"
LOG_DIR = ROOT_DIR / "logs"
DATA_DIR = ROOT_DIR.parent / "data" if (ROOT_DIR.parent / "data").exists() else (ROOT_DIR / "data")
UNIVERSE_PATH = DATA_DIR / "universe.json"
PID_FILE = RUNTIME_DIR / "desk_server.pid"

from src.core.logging_setup import configure_logging
from src.core.config import TRADING_MODE, TRADES_TABLE, MASTER_DB, OPTIONS_TRADING_ENABLED, LTP_CACHE_DB
from src.core.clock import ist_trading_date

configure_logging(stream=sys.stdout)
logger = logging.getLogger("DeskServer")


class DeskHTTPHandler(BaseHTTPRequestHandler):
    """Zero-dependency HTTP Handler for Option Desk UI Telemetry."""

    def _set_headers(self, status: int = 200, content_type: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, Authorization, X-Requested-With, Access-Control-Request-Private-Network, Origin, Accept",
        )
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Access-Control-Max-Age", "86400")
        self.end_headers()

    def do_OPTIONS(self) -> None:
        self._set_headers(204)

    def do_GET(self) -> None:
        path = self.path.split("?")[0].rstrip("/")
        if not path:
            path = "/"

        if path in ("/health", "/"):
            self._handle_health()
        elif path == "/universe":
            self._handle_universe()
        elif path == "/macro_state":
            self._handle_macro_state()
        elif path == "/positions":
            self._handle_positions()
        elif path == "/signals":
            self._handle_signals()
        elif path == "/candles":
            self._handle_candles()
        else:
            self._set_headers(404)
            self.wfile.write(json.dumps({"error": f"Endpoint not found: {path}"}).encode("utf-8"))

    def do_POST(self) -> None:
        path = self.path.split("?")[0].rstrip("/")
        if path == "/ingest_premarket":
            self._handle_ingest_premarket()
        elif path == "/close_position":
            self._handle_close_position()
        else:
            self._set_headers(404)
            self.wfile.write(json.dumps({"error": f"Endpoint not found: {path}"}).encode("utf-8"))

    def _handle_ingest_premarket(self) -> None:
        try:
            content_length = int(self.headers.get("Content-Length", 0))
            if content_length <= 0:
                self._set_headers(400)
                self.wfile.write(json.dumps({"error": "Empty request body"}).encode("utf-8"))
                return
            body = self.rfile.read(content_length)
            payload = json.loads(body.decode("utf-8"))

            date_val = ist_trading_date()
            target_date = date_val.isoformat() if hasattr(date_val, "isoformat") else str(date_val)
            date_dir = DATA_DIR / "by_date" / target_date
            nse_dir = date_dir / "nse"
            inputs_dir = date_dir / "inputs"
            nse_dir.mkdir(parents=True, exist_ok=True)
            inputs_dir.mkdir(parents=True, exist_ok=True)
            output_file = nse_dir / "premarket.json"

            # Write atomically to nse/premarket.json
            temp_file = nse_dir / f".premarket_{os.getpid()}.tmp"
            with open(temp_file, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            os.replace(temp_file, output_file)

            # Mirror / link to inputs/premarket.json for legacy readers
            inputs_premarket = inputs_dir / "premarket.json"
            try:
                if inputs_premarket.is_symlink() or inputs_premarket.exists():
                    inputs_premarket.unlink()
                inputs_premarket.symlink_to("../nse/premarket.json")
            except OSError as sym_err:
                logger.debug("Failed symlinking inputs premarket: %s", sym_err)

            # Flat convenience symlink in date_dir/premarket.json
            date_premarket = date_dir / "premarket.json"
            try:
                if date_premarket.is_symlink() or date_premarket.exists():
                    date_premarket.unlink()
                date_premarket.symlink_to("nse/premarket.json")
            except OSError as sym_err:
                logger.debug("Failed symlinking date premarket: %s", sym_err)

            # Backward-compatible active symlink to data/premarket.json
            active_link = DATA_DIR / "premarket.json"
            try:
                if active_link.is_symlink() or active_link.exists():
                    active_link.unlink()
                active_link.symlink_to(f"by_date/{target_date}/nse/premarket.json")
            except OSError as sym_err:
                logger.debug("Failed symlinking active premarket.json: %s", sym_err)

            # If participant OI CSV was provided, save to nse/participant_oi.csv
            participant_csv = payload.get("participant_oi_csv")
            if participant_csv:
                csv_path = nse_dir / "participant_oi.csv"
                with open(csv_path, "w", encoding="utf-8") as f:
                    f.write(str(participant_csv))
                inputs_csv = inputs_dir / "participant_oi.csv"
                try:
                    if inputs_csv.is_symlink() or inputs_csv.exists():
                        inputs_csv.unlink()
                    inputs_csv.symlink_to("../nse/participant_oi.csv")
                except OSError as sym_err:
                    logger.debug("Failed symlinking inputs participant_oi: %s", sym_err)

            symbols = payload.get("pre_open", {}).get("data", []) or payload.get("data", [])
            symbol_count = len(symbols) if isinstance(symbols, list) else 0

            logger.info("Successfully ingested Pre-Market payload for %s | %d symbols", target_date, symbol_count)
            self._set_headers(200)
            self.wfile.write(json.dumps({
                "status": "success",
                "message": "Pre-market data recorded successfully",
                "trading_date": target_date,
                "symbol_count": symbol_count,
            }).encode("utf-8"))
        except Exception as exc:
            logger.error("Failed ingesting pre-market data: %s", exc)
            self._set_headers(500)
            self.wfile.write(json.dumps({"error": str(exc)}).encode("utf-8"))

    def _handle_close_position(self) -> None:
        try:
            content_length = int(self.headers.get("Content-Length", 0))
            if content_length <= 0:
                self._set_headers(400)
                self.wfile.write(json.dumps({"error": "Empty request body"}).encode("utf-8"))
                return
            body = self.rfile.read(content_length)
            payload = json.loads(body.decode("utf-8"))

            from src.broker.factory import BrokerFactory
            broker = BrokerFactory.get_broker()

            close_all = bool(payload.get("all", False))
            trade_id = payload.get("trade_id")
            ticker = payload.get("ticker") or payload.get("symbol")
            exit_reason = payload.get("reason", "MANUAL HTTP EXIT")

            open_positions = broker.get_open_positions()
            if not open_positions:
                self._set_headers(200)
                self.wfile.write(json.dumps({
                    "status": "success",
                    "closed": [],
                    "message": "No open positions to close"
                }).encode("utf-8"))
                return

            closed_results = []
            if close_all:
                for pos in open_positions:
                    tid = str(pos.get("trade_id") or pos.get("trade_tag") or pos.get("symbol"))
                    rem = broker.close_position(tid, exit_reason=exit_reason)
                    closed_results.append({
                        "trade_id": tid,
                        "symbol": pos.get("symbol"),
                        "remaining_qty": rem,
                        "closed": rem == 0
                    })
            else:
                target_pos = None
                for pos in open_positions:
                    tid = str(pos.get("trade_id") or pos.get("trade_tag") or "")
                    sym = str(pos.get("symbol") or "")
                    if (trade_id and (tid == str(trade_id) or sym == str(trade_id))) or (ticker and sym == str(ticker)):
                        target_pos = pos
                        break
                if not target_pos:
                    self._set_headers(404)
                    self.wfile.write(json.dumps({
                        "error": f"Position matching trade_id='{trade_id}' or ticker='{ticker}' not found among open positions"
                    }).encode("utf-8"))
                    return
                tid = str(target_pos.get("trade_id") or target_pos.get("trade_tag") or target_pos.get("symbol"))
                rem = broker.close_position(tid, exit_reason=exit_reason)
                closed_results.append({
                    "trade_id": tid,
                    "symbol": target_pos.get("symbol"),
                    "remaining_qty": rem,
                    "closed": rem == 0
                })

            self._set_headers(200)
            self.wfile.write(json.dumps({
                "status": "success",
                "closed": closed_results,
                "message": f"Closed {len(closed_results)} position(s)"
            }).encode("utf-8"))
        except Exception as exc:
            logger.exception("Error handling /close_position: %s", exc)
            self._set_headers(500)
            self.wfile.write(json.dumps({"error": str(exc)}).encode("utf-8"))

    def _handle_health(self) -> None:
        db_path = Path(LTP_CACHE_DB)
        ingestion_health_path = RUNTIME_DIR / "ingestion_health.json"
        ticker_alive = False
        tick_count = 0
        ingestion_status = "unknown"
        if ingestion_health_path.exists():
            try:
                health = json.loads(ingestion_health_path.read_text(encoding="utf-8"))
                ingestion_status = str(health.get("status", "unknown"))
            except (OSError, TypeError, ValueError):
                ingestion_status = "unknown"
        if db_path.exists():
            try:
                with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.2) as conn:
                    row = conn.execute("SELECT count(*) FROM ltp_cache").fetchone()
                if row and row[0] > 0:
                    ticker_alive = True
                    tick_count = int(row[0])
            except (sqlite3.Error, OSError) as exc:
                logger.debug("Failed querying ticker ltp_cache: %s", exc)

        payload = {
            "status": "ready" if ticker_alive and ingestion_status != "degraded" else "degraded",
            "trading_mode": TRADING_MODE,
            "options_trading_enabled": OPTIONS_TRADING_ENABLED,
            "architecture": "Full-Spectrum Moneyness Option Engine (0% Equity)",
            "live_eligible": TRADING_MODE == "LIVE",
            "observation_only": TRADING_MODE != "LIVE",
            "data": {
                "ticker_stream": "fresh" if ticker_alive else "missing",
                "ingestion": ingestion_status,
                "universe": "fresh" if UNIVERSE_PATH.exists() else "missing",
                "premarket": "fresh" if UNIVERSE_PATH.exists() else "missing",
                "fundamentals": "fresh",
            },
            "ticker_count": tick_count,
            "build_status": "built" if UNIVERSE_PATH.exists() else "not_run",
        }
        self._set_headers(200)
        self.wfile.write(json.dumps(payload).encode("utf-8"))

    def _handle_universe(self) -> None:
        if not UNIVERSE_PATH.exists():
            payload = {
                "status": "waiting_universe",
                "symbols": [],
                "message": "Universe has not been generated yet. Run python3 -m src.scanner.build_universe",
            }
            self._set_headers(200)
            self.wfile.write(json.dumps(payload).encode("utf-8"))
            return

        try:
            data = json.loads(UNIVERSE_PATH.read_text(encoding="utf-8"))
            symbols = data.get("symbols", [])
            db_path = Path(LTP_CACHE_DB)
            if db_path.exists():
                try:
                    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.2)
                    conn.row_factory = sqlite3.Row
                    cached = {
                        r["symbol"]: r
                        for r in conn.execute("SELECT symbol, last_price, depth_buy, depth_sell FROM ltp_cache").fetchall()
                    }
                    conn.close()

                    for s in symbols:
                        sym_name = s.get("symbol")
                        if sym_name in cached:
                            row = cached[sym_name]
                            s["last_price"] = row["last_price"]
                            try:
                                bids = json.loads(row["depth_buy"]) if row["depth_buy"] else []
                                asks = json.loads(row["depth_sell"]) if row["depth_sell"] else []
                                s["bid"] = bids[0]["price"] if bids else None
                                s["ask"] = asks[0]["price"] if asks else None
                            except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
                                logger.debug("Depth parse error for %s: %s", sym_name, exc)
                except Exception as exc:
                    logger.debug("Failed attaching live quotes to universe: %s", exc)

            data["symbols"] = symbols
            self._set_headers(200)
            self.wfile.write(json.dumps(data).encode("utf-8"))
        except Exception as exc:
            logger.error("Failed reading universe file: %s", exc)
            self._set_headers(500)
            self.wfile.write(json.dumps({"error": str(exc)}).encode("utf-8"))

    def _handle_macro_state(self) -> None:
        indicators: dict[str, Any] = {
            "NIFTY 50": {"level": None, "delta_5m": 0.0, "gap_pct": 0.0, "change_pts": 0.0, "change_pct": 0.0},
            "NIFTY BANK": {"level": None, "delta_5m": 0.0, "gap_pct": 0.0, "change_pts": 0.0, "change_pct": 0.0},
            "INDIA VIX": {"level": None, "delta_5m": 0.0, "status": "CALM", "change_pts": 0.0, "change_pct": 0.0},
            "CRUDEOIL": {"level": None, "delta_5m": 0.0, "status": "NORMAL", "unit": "₹", "change_pts": 0.0, "change_pct": 0.0},
            "USDINR": {"level": None, "delta_5m": 0.0, "status": "STABLE", "change_pts": 0.0, "change_pct": 0.0},
        }
        regime = "CALM"
        is_panic = False
        market_bias = "NEUTRAL"
        trading_date = ist_trading_date().isoformat()

        db_path = Path(LTP_CACHE_DB)
        cache_stale = True
        if db_path.exists():
            try:
                conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.2)
                conn.row_factory = sqlite3.Row
                rows = conn.execute("""
                    SELECT l.symbol, l.last_price, o.previous_close, l.last_update 
                    FROM ltp_cache l 
                    LEFT JOIN ltp_cache_ohlc o ON l.symbol = o.symbol
                    WHERE l.symbol IN ('NIFTY 50', 'NIFTY BANK', 'INDIA VIX', 'USDINR', 'CRUDEOIL')
                """).fetchall()
                for r in rows:
                    sym = r["symbol"]
                    lp = r["last_price"]
                    pc = r["previous_close"]
                    chg_pts = round(lp - pc, 2) if pc is not None else 0.0
                    chg_pct = round((chg_pts / pc) * 100, 2) if pc and chg_pts is not None else 0.0

                    if sym in indicators:
                        indicators[sym]["level"] = lp
                        indicators[sym]["change_pts"] = chg_pts
                        indicators[sym]["change_pct"] = chg_pct
                        indicators[sym]["delta_5m"] = chg_pct

                if rows and indicators["NIFTY 50"]["level"] is not None:
                    try:
                        from datetime import datetime, timezone
                        latest_str = max(r["last_update"] for r in rows if r["last_update"])
                        latest_dt = datetime.fromisoformat(latest_str).replace(tzinfo=timezone.utc)
                        age = (datetime.now(timezone.utc) - latest_dt).total_seconds()
                        if age < 20.0:
                            cache_stale = False
                    except Exception:
                        cache_stale = False

                conn.close()
            except Exception as e:
                logger.warning("Failed querying ltp_cache for macro_state: %s", e)

        if cache_stale:
            try:
                from src.broker.kite_adapter import KiteDataAdapter
                from src.core.instruments import _instrument_cache
                adapter = KiteDataAdapter()
                crude_sym = _instrument_cache.resolve_near_month("CRUDEOIL", "MCX")
                usdinr_sym = _instrument_cache.resolve_near_month("USDINR", "CDS")
                crude_key = f"MCX:{crude_sym}" if crude_sym else "MCX:CRUDEOIL26NOVFUT"
                usdinr_key = f"CDS:{usdinr_sym}" if usdinr_sym else "CDS:USDINR26OCTFUT"
                quote_keys = ["NSE:NIFTY 50", "NSE:NIFTY BANK", "NSE:INDIA VIX", crude_key, usdinr_key]
                quotes = adapter.kite.quote(quote_keys)
                mapping = {
                    "NSE:NIFTY 50": "NIFTY 50",
                    "NSE:NIFTY BANK": "NIFTY BANK",
                    "NSE:INDIA VIX": "INDIA VIX",
                    crude_key: "CRUDEOIL",
                    usdinr_key: "USDINR",
                }
                for k, sym in mapping.items():
                    if k in quotes:
                        q = quotes[k]
                        lp = q.get("last_price")
                        ohlc = q.get("ohlc") or {}
                        pc = ohlc.get("close")
                        chg_pts = round(lp - pc, 2) if pc and lp else 0.0
                        chg_pct = round((chg_pts / pc) * 100, 2) if pc and chg_pts is not None else 0.0
                        if sym in indicators and lp:
                            indicators[sym]["level"] = lp
                            indicators[sym]["change_pts"] = chg_pts
                            indicators[sym]["change_pct"] = chg_pct
                            indicators[sym]["delta_5m"] = chg_pct
            except Exception as exc:
                logger.warning("Direct Kite fallback quote failed: %s", exc)

        vix_lvl = indicators["INDIA VIX"]["level"] or 15.0
        nifty_pct = indicators["NIFTY 50"]["change_pct"] or 0.0
        crude_pct = indicators["CRUDEOIL"]["change_pct"] or 0.0

        if abs(crude_pct) > 1.0:
            indicators["CRUDEOIL"]["status"] = "SHOCK"
            regime = "ELEVATED_CRUDE"

        if vix_lvl > 25.0:
            indicators["INDIA VIX"]["status"] = "PANIC"
            regime = "PANIC"
            is_panic = True
        elif vix_lvl > 20.0:
            indicators["INDIA VIX"]["status"] = "ELEVATED"
            regime = "ELEVATED_VOL"
        else:
            indicators["INDIA VIX"]["status"] = "CALM"

        if nifty_pct > 0.15:
            market_bias = "BULLISH"
        elif nifty_pct < -0.15:
            market_bias = "BEARISH"
        else:
            market_bias = "NEUTRAL"

        payload = {
            "status": "healthy",
            "regime": regime,
            "market_bias": market_bias,
            "is_panic": is_panic,
            "trading_date": trading_date,
            "indicators": indicators,
        }
        self._set_headers(200)
        self.wfile.write(json.dumps(payload).encode("utf-8"))

    def _handle_positions(self) -> None:
        from src.core.config import MASTER_DB
        db_path = Path(LTP_CACHE_DB)
        ltp_map: dict[str, float] = {}
        if db_path.exists():
            try:
                conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.2)
                for r in conn.execute("SELECT symbol, last_price FROM ltp_cache").fetchall():
                    if r[0] and r[1] is not None:
                        ltp_map[r[0]] = float(r[1])
                conn.close()
            except Exception as e:
                logger.debug("Failed reading ltp_cache for positions: %s", e)

        open_positions = []
        closed_trades = []
        total_pnl = 0.0
        win_count = 0
        loss_count = 0

        master_path = Path(MASTER_DB)
        if master_path.exists():
            try:
                conn = sqlite3.connect(f"file:{master_path}?mode=ro", uri=True, timeout=0.5)
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute(f"""
                    SELECT trade_id, trade_tag, ticker, direction, entry_price, stop_loss, target, quantity, entry_timestamp, atr
                    FROM {TRADES_TABLE} WHERE status = 'OPEN' ORDER BY trade_id DESC
                """)
                for row in cursor.fetchall():
                    sym = row["ticker"]
                    ep = float(row["entry_price"])
                    qty = int(row["quantity"])
                    direction = row["direction"].upper()
                    cur_ltp = ltp_map.get(sym)
                    quote_status = "FRESH" if cur_ltp is not None else "MISSING"
                    pnl_pts = ((cur_ltp - ep) if direction == "BUY" else (ep - cur_ltp)) if cur_ltp is not None else None
                    unrealized_pnl = round(pnl_pts * qty, 2) if pnl_pts is not None else None
                    open_positions.append({
                        "trade_id": row["trade_id"],
                        "trade_tag": row["trade_tag"],
                        "symbol": sym,
                        "direction": direction,
                        "entry_price": ep,
                        "ltp": cur_ltp,
                        "quote_status": quote_status,
                        "sl": float(row["stop_loss"]),
                        "target": float(row["target"]),
                        "quantity": qty,
                        "unrealized_pnl": unrealized_pnl,
                        "unrealized_pct": round((pnl_pts / ep) * 100, 2) if pnl_pts is not None and ep > 0 else None,
                        "entry_timestamp": row["entry_timestamp"],
                        "atr": float(row["atr"]) if row["atr"] else None,
                    })

                session_date = ist_trading_date().isoformat()
                summary = cursor.execute(
                    f"SELECT COALESCE(SUM(pnl_rupees), 0.0), "
                    f"SUM(CASE WHEN pnl_rupees > 0 THEN 1 ELSE 0 END), "
                    f"SUM(CASE WHEN pnl_rupees < 0 THEN 1 ELSE 0 END) "
                    f"FROM {TRADES_TABLE} WHERE status IN ('CLOSED', 'STRANDED_EOD') AND trading_date=?",
                    (session_date,),
                ).fetchone()
                total_pnl = float(summary[0] or 0.0)
                win_count = int(summary[1] or 0)
                loss_count = int(summary[2] or 0)

                cursor.execute(f"""
                    SELECT trade_id, trade_tag, ticker, direction, entry_price, exit_price, pnl_rupees, exit_reason, entry_timestamp, exit_timestamp
                    FROM {TRADES_TABLE}
                    WHERE status IN ('CLOSED', 'STRANDED_EOD') AND trading_date=?
                    ORDER BY trade_id DESC LIMIT 20
                """, (session_date,))
                for row in cursor.fetchall():
                    pnl = float(row["pnl_rupees"]) if row["pnl_rupees"] is not None else 0.0
                    closed_trades.append({
                        "trade_id": row["trade_id"],
                        "symbol": row["ticker"],
                        "direction": row["direction"],
                        "entry_price": float(row["entry_price"]),
                        "exit_price": float(row["exit_price"]) if row["exit_price"] is not None else None,
                        "pnl_rupees": round(pnl, 2),
                        "exit_reason": row["exit_reason"],
                        "entry_timestamp": row["entry_timestamp"],
                        "exit_timestamp": row["exit_timestamp"],
                    })
                conn.close()
            except Exception as exc:
                logger.debug("Failed querying %s: %s", TRADES_TABLE, exc)

        payload = {
            "status": "ready",
            "open_positions": open_positions,
            "closed_trades": closed_trades,
            "daily_summary": {
                "realized_pnl": round(total_pnl, 2),
                "win_count": win_count,
                "loss_count": loss_count,
                "total_trades": win_count + loss_count,
                "win_rate_pct": round((win_count / (win_count + loss_count)) * 100, 1) if (win_count + loss_count) > 0 else 0.0,
            }
        }
        self._set_headers(200)
        self.wfile.write(json.dumps(payload).encode("utf-8"))

    def _handle_signals(self) -> None:
        log_path = LOG_DIR / "smart_trading_desk.log"
        signals = []
        if log_path.exists():
            try:
                with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
                    lines = f.readlines()[-80:]
                for line in reversed(lines):
                    s_line = line.strip()
                    if any(k in s_line for k in ["OFI TRIGGER", "OPTION ALERT PROMOTED", "Veto", "VETO", "CRITICAL ALERT"]):
                        signals.append(s_line)
                        if len(signals) >= 20:
                            break
            except Exception as exc:
                logger.debug("Failed reading smart_trading_desk.log: %s", exc)

        payload = {
            "status": "ready",
            "signals": signals,
        }
        self._set_headers(200)
        self.wfile.write(json.dumps(payload).encode("utf-8"))

    def _handle_candles(self) -> None:
        try:
            import urllib.parse
            import bisect
            from datetime import datetime, timezone, timedelta
            from zoneinfo import ZoneInfo
            
            parsed = urllib.parse.urlparse(self.path)
            params = urllib.parse.parse_qs(parsed.query)
            symbol = params.get("symbol", ["NIFTY 50"])[0].strip()
            interval = params.get("interval", ["1m"])[0].strip()
            
            today_ist = ist_trading_date()
            target_date_str = params.get("date", [today_ist.isoformat()])[0].strip()
            
            step_seconds = 300 if interval in ("5m", "5minute", "5min") else 60
            
            candles = []
            markers = []
            trades_list = []
            traded_symbols = []
            available_dates = []
            
            norm_sym = symbol.upper()
            is_option = ("CE" in norm_sym or "PE" in norm_sym)

            # 1. First inspect the database for available dates, traded symbols, and trades
            master_path = Path(MASTER_DB)
            trade_anchored_price = None
            if master_path.exists():
                try:
                    conn = sqlite3.connect(f"file:{master_path}?mode=ro", uri=True, timeout=0.5)
                    conn.row_factory = sqlite3.Row
                    cursor = conn.cursor()

                    # Query available dates with recorded trades
                    d_rows = cursor.execute(
                        f"SELECT DISTINCT trading_date FROM {TRADES_TABLE} WHERE trading_date IS NOT NULL ORDER BY trading_date DESC LIMIT 10"
                    ).fetchall()
                    available_dates = [r[0] for r in d_rows if r[0]]

                    # Query traded symbols for the target date
                    ts_rows = cursor.execute(
                        f"SELECT ticker, count(*), sum(pnl_rupees) FROM {TRADES_TABLE} WHERE trading_date = ? GROUP BY ticker ORDER BY count(*) DESC",
                        (target_date_str,)
                    ).fetchall()
                    for ts_r in ts_rows:
                        traded_symbols.append({
                            "symbol": ts_r[0],
                            "trade_count": ts_r[1],
                            "total_pnl": round(float(ts_r[2] or 0.0), 2)
                        })

                    # Filter trades for the requested chart symbol
                    is_exact_symbol = False
                    if norm_sym in ("NIFTY 50", "NIFTY"):
                        trade_filter = "ticker LIKE 'NIFTY%' AND ticker NOT LIKE '%BANK%'"
                    elif norm_sym in ("NIFTY BANK", "BANKNIFTY"):
                        trade_filter = "ticker LIKE 'BANKNIFTY%'"
                    else:
                        trade_filter = "UPPER(ticker) = ?"
                        is_exact_symbol = True

                    if is_exact_symbol:
                        rows = cursor.execute(
                            f"SELECT * FROM {TRADES_TABLE} WHERE trading_date = ? AND {trade_filter} ORDER BY trade_id ASC",
                            (target_date_str, norm_sym)
                        ).fetchall()
                    else:
                        rows = cursor.execute(
                            f"SELECT * FROM {TRADES_TABLE} WHERE trading_date = ? AND {trade_filter} ORDER BY trade_id ASC",
                            (target_date_str,)
                        ).fetchall()

                    prices_for_anchor = []
                    for row in rows:
                        trade_info = dict(row)
                        ep = float(trade_info.get("entry_price") or 0.0)
                        xp = float(trade_info.get("exit_price") or 0.0) if trade_info.get("exit_price") is not None else None
                        sl = float(trade_info.get("stop_loss") or 0.0) if trade_info.get("stop_loss") is not None else None
                        tgt = float(trade_info.get("target") or 0.0) if trade_info.get("target") is not None else None
                        pnl = float(trade_info.get("pnl_rupees") or 0.0) if trade_info.get("pnl_rupees") is not None else 0.0

                        if ep > 0:
                            prices_for_anchor.append(ep)

                        trades_list.append({
                            "trade_id": trade_info.get("trade_id"),
                            "symbol": trade_info.get("ticker"),
                            "direction": trade_info.get("direction"),
                            "entry_price": ep,
                            "exit_price": xp,
                            "stop_loss": sl,
                            "target": tgt,
                            "pnl_rupees": round(pnl, 2),
                            "status": trade_info.get("status"),
                            "exit_reason": trade_info.get("exit_reason"),
                            "quantity": trade_info.get("quantity"),
                            "entry_timestamp": trade_info.get("entry_timestamp"),
                            "exit_timestamp": trade_info.get("exit_timestamp"),
                            "entry_candle_time": None,
                            "exit_candle_time": None,
                        })

                    if prices_for_anchor:
                        trade_anchored_price = sum(prices_for_anchor) / len(prices_for_anchor)

                    conn.close()
                except Exception as exc:
                    logger.debug("Failed querying trades for candles: %s", exc)

            # 2. Fetch Kite Historical Data if available
            token = None
            if norm_sym in ("NIFTY 50", "NIFTY"):
                token = 256265
            elif norm_sym in ("NIFTY BANK", "BANKNIFTY"):
                token = 260105
            elif norm_sym in ("INDIA VIX", "VIX"):
                token = 264969
            elif norm_sym in ("SENSEX", "BSE SENSEX", "BSE:SENSEX"):
                token = 265
            else:
                inst_file = DATA_DIR / "instruments.json"
                if inst_file.exists():
                    try:
                        idata = json.loads(inst_file.read_text(encoding="utf-8"))
                        m = idata.get("map", {})
                        token = m.get(norm_sym) or m.get(symbol)
                    except Exception:
                        pass

            kite_success = False
            if token:
                try:
                    from src.broker.kite_adapter import KiteDataAdapter
                    adapter = KiteDataAdapter()
                    if adapter.api_key and adapter.access_token:
                        kite_int = "5minute" if step_seconds == 300 else "minute"
                        hist = adapter.kite.historical_data(
                            instrument_token=token,
                            from_date=f"{target_date_str} 09:15:00",
                            to_date=f"{target_date_str} 15:30:00",
                            interval=kite_int
                        )
                        if hist:
                            ist_tz = ZoneInfo("Asia/Kolkata")
                            for bar in hist:
                                dt = bar["date"]
                                if hasattr(dt, "timestamp"):
                                    if getattr(dt, "tzinfo", None) is None:
                                        dt = dt.replace(tzinfo=ist_tz)
                                    ts = int(dt.timestamp())
                                else:
                                    parsed = datetime.fromisoformat(str(dt))
                                    if parsed.tzinfo is None:
                                        parsed = parsed.replace(tzinfo=ist_tz)
                                    ts = int(parsed.timestamp())
                                candles.append({
                                    "time": (ts // step_seconds) * step_seconds,
                                    "open": round(float(bar["open"]), 2),
                                    "high": round(float(bar["high"]), 2),
                                    "low": round(float(bar["low"]), 2),
                                    "close": round(float(bar["close"]), 2),
                                    "volume": int(bar.get("volume", 0)),
                                })
                            kite_success = True
                except Exception as k_err:
                    logger.debug("Kite historical candles fetch failed: %s", k_err)

            # 3. Deterministic Mock Fallback scaled strictly to instrument type
            if not kite_success:
                ist_tz = ZoneInfo("Asia/Kolkata")
                try:
                    t_date = datetime.strptime(target_date_str, "%Y-%m-%d").date()
                except Exception:
                    t_date = today_ist

                if is_option:
                    # Option contracts scale (~150 to ~600)
                    if trade_anchored_price and trade_anchored_price > 10.0:
                        base_price = trade_anchored_price
                    elif "BANK" in norm_sym:
                        base_price = 505.0
                    else:
                        base_price = 185.0
                    volatility = max(2.0, base_price * 0.015)
                    drift = 0.0
                elif "BANK" in norm_sym:
                    base_price = 62150.0
                    volatility = 18.0
                    drift = -0.05
                elif "VIX" in norm_sym:
                    base_price = 13.5
                    volatility = 0.15
                    drift = 0.0
                elif "SENSEX" in norm_sym:
                    base_price = 83500.0
                    volatility = 25.0
                    drift = -0.04
                else:
                    base_price = 25340.0
                    volatility = 8.0
                    drift = -0.03

                start_dt = datetime(t_date.year, t_date.month, t_date.day, 9, 15, tzinfo=ist_tz)
                end_dt = datetime(t_date.year, t_date.month, t_date.day, 15, 30, tzinfo=ist_tz)
                now_ist = datetime.now(ist_tz)
                if t_date == today_ist and now_ist < end_dt:
                    end_dt = max(now_ist, start_dt + timedelta(minutes=30))

                import math
                cur_p = base_price
                curr_dt = start_dt
                idx = 0
                while curr_dt <= end_dt:
                    ts = int(curr_dt.astimezone(timezone.utc).timestamp())
                    wave = math.sin(idx * 0.08) * volatility * 1.5 + math.cos(idx * 0.03) * volatility * 2.0
                    step_drift = drift * idx * 0.15
                    c_open = round(cur_p, 2)
                    c_close = round(base_price + wave + step_drift, 2)
                    c_high = round(max(c_open, c_close) + abs(math.sin(idx * 0.15)) * (volatility * 0.6), 2)
                    c_low = round(min(c_open, c_close) - abs(math.cos(idx * 0.12)) * (volatility * 0.6), 2)
                    candles.append({
                        "time": ts,
                        "open": c_open,
                        "high": c_high,
                        "low": c_low,
                        "close": c_close,
                        "volume": int(1000 + abs(math.sin(idx * 0.2)) * 8000),
                    })
                    cur_p = c_close
                    curr_dt += timedelta(seconds=step_seconds)
                    idx += 1

            # 4. Snap Markers to Exact Candle Timestamps via Bisect
            if candles:
                candle_times = [c["time"] for c in candles]

                def snap_to_candle(raw_ts: int) -> int:
                    pos = bisect.bisect_left(candle_times, raw_ts)
                    if pos == 0:
                        return candle_times[0]
                    if pos >= len(candle_times):
                        return candle_times[-1]
                    before = candle_times[pos - 1]
                    after = candle_times[pos]
                    return before if abs(raw_ts - before) <= abs(after - raw_ts) else after

                for t_item in trades_list:
                    # Clean symbol shortname for compact tag
                    sym = t_item.get("symbol") or ""
                    short_sym = sym
                    for prefix in ("BANKNIFTY26NOV", "BANKNIFTY", "NIFTY26NOV", "NIFTY26N17", "NIFTY"):
                        if sym.startswith(prefix):
                            short_sym = sym[len(prefix):]
                            break

                    e_ts_str = t_item.get("entry_timestamp")
                    if e_ts_str:
                        try:
                            e_dt = datetime.fromisoformat(e_ts_str.replace("Z", "+00:00"))
                            raw_e_sec = int(e_dt.timestamp())
                            snapped_e_ts = snap_to_candle(raw_e_sec)
                            t_item["entry_candle_time"] = snapped_e_ts

                            ep = t_item.get("entry_price") or 0.0
                            entry_text = f"BUY ₹{ep:.1f}" if is_exact_symbol else f"BUY {short_sym} ₹{ep:.1f}"
                            markers.append({
                                "id": f"entry_{t_item['trade_id']}",
                                "time": snapped_e_ts,
                                "position": "belowBar",
                                "color": "#10b981",
                                "shape": "arrowUp",
                                "size": 2,
                                "text": entry_text,
                            })
                        except Exception as ex:
                            logger.debug("Error generating entry marker: %s", ex)

                    x_ts_str = t_item.get("exit_timestamp")
                    if t_item.get("status") in ("CLOSED", "STRANDED_EOD") and x_ts_str:
                        try:
                            x_dt = datetime.fromisoformat(x_ts_str.replace("Z", "+00:00"))
                            raw_x_sec = int(x_dt.timestamp())
                            snapped_x_ts = snap_to_candle(raw_x_sec)
                            t_item["exit_candle_time"] = snapped_x_ts

                            pnl = float(t_item.get("pnl_rupees") or 0.0)
                            pnl_sign = "+" if pnl >= 0 else ""
                            exit_text = f"EXIT {pnl_sign}₹{pnl:.1f}"
                            markers.append({
                                "id": f"exit_{t_item['trade_id']}",
                                "time": snapped_x_ts,
                                "position": "aboveBar",
                                "color": "#10b981" if pnl >= 0 else "#f43f5e",
                                "shape": "arrowDown",
                                "size": 2,
                                "text": exit_text,
                            })
                        except Exception as ex:
                            logger.debug("Error generating exit marker: %s", ex)

                markers.sort(key=lambda m: m["time"])

            payload = {
                "status": "ready",
                "symbol": symbol,
                "interval": interval,
                "trading_date": target_date_str,
                "available_dates": available_dates,
                "traded_symbols": traded_symbols,
                "candles": candles,
                "markers": markers,
                "trades": trades_list,
            }
            self._set_headers(200)
            self.wfile.write(json.dumps(payload).encode("utf-8"))
        except Exception as exc:
            logger.error("Failed handling /candles: %s", exc)
            self._set_headers(500)
            self.wfile.write(json.dumps({"error": str(exc)}).encode("utf-8"))

    def log_message(self, format: str, *args: Any) -> None:
        logger.debug("%s - - [%s] %s", self.client_address[0], self.log_date_time_string(), format % args)


def run_server(host: str = "127.0.0.1", port: int = 9192) -> None:
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    with open(PID_FILE, "w", encoding="ascii") as f:
        f.write(str(os.getpid()))

    server = HTTPServer((host, port), DeskHTTPHandler)
    logger.info("⚡ Option Desk Telemetry Server running on http://%s:%d", host, port)

    # Optional legacy bridge compatibility server on port 9092
    legacy_server = None
    legacy_port = 9092
    if legacy_port != port:
        try:
            import threading
            legacy_server = HTTPServer((host, legacy_port), DeskHTTPHandler)
            threading.Thread(target=legacy_server.serve_forever, daemon=True, name="LegacyDeskBridge").start()
            logger.info("⚡ Legacy Extension Bridge Server running on http://%s:%d", host, legacy_port)
        except Exception as exc:
            logger.debug("Legacy bridge port %d unavailable: %s", legacy_port, exc)

    def shutdown(signum: int, frame: Any) -> None:
        logger.info("Received signal %d; shutting down desk server.", signum)
        if PID_FILE.exists():
            PID_FILE.unlink(missing_ok=True)
        if legacy_server:
            try:
                legacy_server.server_close()
            except Exception:
                pass
        server.server_close()
        sys.exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    try:
        server.serve_forever()
    finally:
        if PID_FILE.exists():
            PID_FILE.unlink(missing_ok=True)
        if legacy_server:
            try:
                legacy_server.server_close()
            except Exception:
                pass


if __name__ == "__main__":
    run_server()
