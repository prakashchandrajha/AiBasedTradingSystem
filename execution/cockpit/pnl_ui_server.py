#!/usr/bin/env python3
"""Minimal local PnL & Exit/Profit-Book HTTP bridge for frontend/my-trading-ui.

Binds strictly to 127.0.0.1, serves exact live open Net P&L (gross minus real
Indian F&O brokerage & statutory taxes via AIPaperLedger.estimate_open_trade_net_pnl),
routes manual BOOK_PROFIT / EXIT clicks through TraderCockpit.manage_position,
and optionally serves the built SPA in frontend/my-trading-ui/dist.
"""
from __future__ import annotations

import argparse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.parse

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

try:
    from zoneinfo import ZoneInfo

    IST = ZoneInfo("Asia/Kolkata")
except Exception:  # pragma: no cover
    IST = None

from execution.core.trading_policy import get_trading_policy
from execution.trade.broker_execution import get_execution_broker, resolve_trade_mark_from_quotes
from execution.trade.paper_ledger import AIPaperLedger

DEFAULT_PORT = 8778
DEFAULT_DIST_DIR = PROJECT_ROOT / "frontend" / "my-trading-ui" / "dist"
DEFAULT_HEARTBEAT_PATH = PROJECT_ROOT / "execution" / "runtime" / "guardian_heartbeat.json"
ALLOWED_ACTIONS = frozenset({"BOOK_PROFIT", "EXIT"})


def _read_guardian_health(heartbeat_path: Path) -> Tuple[bool, Optional[float]]:
    try:
        if not heartbeat_path.exists():
            return False, None
        data = json.loads(heartbeat_path.read_text(encoding="utf-8"))
        ts = float(data.get("ts") or 0.0)
        if ts <= 0.0:
            return False, None
        age_s = max(0.0, time.time() - ts)
        return age_s <= 20.0, round(age_s, 1)
    except Exception:
        return False, None


class PnlUiBridge:
    """Thread-safe controller computing net MTM PnL and executing owner exits."""

    def __init__(
        self,
        cockpit: Optional[Any] = None,
        cockpit_factory: Optional[Callable[[], Any]] = None,
        quote_cache_ttl_s: float = 1.5,
        heartbeat_path: Optional[Path] = None,
    ) -> None:
        self._cockpit = cockpit
        self._cockpit_factory = cockpit_factory
        self._quote_cache_ttl_s = max(0.0, float(quote_cache_ttl_s))
        self._heartbeat_path = Path(heartbeat_path) if heartbeat_path else DEFAULT_HEARTBEAT_PATH
        self._state_lock = threading.RLock()
        self._action_lock = threading.Lock()
        self._quote_cache: Optional[Tuple[Tuple[str, ...], float, Dict[str, Dict[str, Any]]]] = None
        self._last_known_marks: Dict[int, Tuple[float, Optional[float]]] = {}

    def _get_cockpit(self) -> Any:
        with self._state_lock:
            if self._cockpit is None:
                if self._cockpit_factory is not None:
                    self._cockpit = self._cockpit_factory()
                else:
                    from execution.cockpit.trader_cockpit import get_cockpit

                    self._cockpit = get_cockpit()
            cp = self._cockpit
            if not getattr(cp, "_explicit_policy", False):
                latest = get_trading_policy()
                prev_venue = getattr(cp.policy, "target_venue", None)
                prev_broker = getattr(cp.policy, "live_broker", None)
                cp.policy = latest
                if prev_venue != latest.target_venue or prev_broker != latest.live_broker:
                    cp.broker = get_execution_broker(
                        policy=latest,
                        ledger=cp.ledger,
                        feed=cp.feed,
                        dhan_feed=getattr(cp, "dhan_feed", None),
                    )
            return cp

    def _fetch_quotes_cached(self, cp: Any, open_trades: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        if not open_trades:
            return {}
        syms: List[str] = []
        for t in open_trades:
            syms.append(str(t["symbol"]))
            if t.get("short_contract"):
                syms.append(str(t["short_contract"]))
        unique_syms = list(dict.fromkeys(syms))
        cache_key = tuple(sorted(unique_syms))
        now_m = time.monotonic()

        with self._state_lock:
            if self._quote_cache is not None and self._quote_cache_ttl_s > 0.0:
                c_key, c_ts, c_quotes = self._quote_cache
                if c_key == cache_key and (now_m - c_ts) < self._quote_cache_ttl_s:
                    return dict(c_quotes)

        try:
            q_map = cp.feed.fetch_contract_quotes(unique_syms) or {}
        except Exception:
            q_map = {}

        if q_map:
            with self._state_lock:
                self._quote_cache = (cache_key, now_m, dict(q_map))
        return q_map

    def invalidate_cache(self) -> None:
        with self._state_lock:
            self._quote_cache = None

    def get_state(self) -> Dict[str, Any]:
        cp = self._get_cockpit()
        open_trades = cp.ledger.get_open_trades()
        quotes = self._fetch_quotes_cached(cp, open_trades)

        enriched: List[Dict[str, Any]] = []
        open_gross = 0.0
        open_charges = 0.0
        open_net = 0.0
        all_quotes_live = True

        with self._state_lock:
            open_ids = {int(t["trade_id"]) for t in open_trades if t.get("trade_id")}
            for stale_tid in [k for k in self._last_known_marks if k not in open_ids]:
                self._last_known_marks.pop(stale_tid, None)

        for t in open_trades:
            tid = int(t["trade_id"])
            sym = str(t["symbol"])
            short_sym = t.get("short_contract")
            with self._state_lock:
                cached_fb = dict(self._last_known_marks)
            mark, short_mark = resolve_trade_mark_from_quotes(t, quotes, last_known_marks=cached_fb)
            lq_row = quotes.get(sym)
            sq_row = quotes.get(str(short_sym)) if short_sym else None
            has_live_q = _has_valid_quote(lq_row) and (not short_sym or _has_valid_quote(sq_row))
            if has_live_q:
                with self._state_lock:
                    self._last_known_marks[tid] = (mark, short_mark)
            else:
                all_quotes_live = False

            calc = AIPaperLedger.estimate_open_trade_net_pnl(
                t, mark, short_exit_price=short_mark
            )
            open_gross += float(calc["gross_pnl"])
            open_charges += float(calc["friction"])
            open_net += float(calc["net_pnl"])

            enriched.append(
                {
                    "trade_id": tid,
                    "underlying": t.get("underlying"),
                    "symbol": sym,
                    "short_contract": short_sym,
                    "direction": t.get("direction"),
                    "lots": int(t.get("lots") or 1),
                    "quantity": int(t.get("quantity") or 0),
                    "entry_price": round(float(t["entry_price"]), 2),
                    "live_mark": round(float(mark), 2),
                    "stop_loss": round(float(t.get("stop_loss") or 0.0), 2),
                    "quote_live": has_live_q,
                    "gross_pnl_inr": round(float(calc["gross_pnl"]), 2),
                    "charges_inr": round(float(calc["friction"]), 2),
                    "net_pnl_inr": round(float(calc["net_pnl"]), 2),
                }
            )

        session_date = (
            cp._session_date_str()
            if hasattr(cp, "_session_date_str")
            else (datetime.now(IST).strftime("%Y-%m-%d") if IST else None)
        )
        today_realized_net = float(cp.ledger.get_today_pnl(date_str=session_date) or 0.0)
        open_gross = round(open_gross, 2)
        open_charges = round(open_charges, 2)
        open_net = round(open_net, 2)
        combined_net = round(today_realized_net + open_net, 2)
        guardian_alive, hb_age_s = _read_guardian_health(self._heartbeat_path)
        now_ist = datetime.now(IST) if IST else datetime.now()

        return {
            "ok": True,
            "venue": str(getattr(cp.policy, "target_venue", "PAPER")),
            "live_broker": str(getattr(cp.policy, "live_broker", "dhan")),
            "guardian_alive": guardian_alive,
            "heartbeat_age_s": hb_age_s,
            "timestamp_ist": now_ist.strftime("%H:%M:%S"),
            "has_open_trade": bool(enriched),
            "quote_live": all_quotes_live if enriched else True,
            "open_gross_pnl_inr": open_gross,
            "open_charges_inr": open_charges,
            "open_net_pnl_inr": open_net,
            "today_realized_net_pnl_inr": round(today_realized_net, 2),
            "combined_net_pnl_inr": combined_net,
            "open_trades": enriched,
        }

    def execute_action(
        self,
        action: str,
        trade_id: Optional[int] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        act = str(action or "").upper().strip()
        if act not in ALLOWED_ACTIONS:
            return 400, {"ok": False, "error": f"Unsupported action '{action}'. Use BOOK_PROFIT or EXIT."}

        with self._action_lock:
            self.invalidate_cache()
            cp = self._get_cockpit()
            open_trades = cp.ledger.get_open_trades()
            target = None
            if trade_id is not None:
                target = next((t for t in open_trades if int(t["trade_id"]) == int(trade_id)), None)
            elif open_trades:
                target = open_trades[0]

            if target is None:
                return 200, {
                    "ok": False,
                    "outcome": "flat",
                    "message": "No open trade to close.",
                    "state": self.get_state(),
                }

            tid = int(target["trade_id"])
            owner_note = "Owner UI book profit" if act == "BOOK_PROFIT" else "Owner UI exit"
            res = cp.manage_position(trade_id=tid, action=act, reason=owner_note)
            self.invalidate_cache()
            res_state = str(res.get("status") or "").upper()
            ok = res_state in ("CLOSED", "PARTIAL_BOOKED")
            code = 200 if ok else 409
            outcome = (
                "partial_booked"
                if res_state == "PARTIAL_BOOKED"
                else ("closed" if ok else "failed")
            )
            return code, {
                "ok": ok,
                "outcome": outcome,
                "action": act,
                "trade_id": tid,
                "result": res,
                "state": self.get_state(),
            }


def _has_valid_quote(qrow: Any) -> bool:
    if not isinstance(qrow, dict) or not qrow:
        return False
    return float(qrow.get("bid") or qrow.get("mark") or qrow.get("ltp") or 0.0) > 0.0


def _is_localhost_origin(origin: Optional[str]) -> bool:
    if not origin:
        return True
    try:
        parsed = urllib.parse.urlparse(origin)
        return parsed.scheme in ("http", "https") and parsed.hostname in ("127.0.0.1", "localhost", "::1")
    except Exception:
        return False


def _make_handler(bridge: PnlUiBridge, dist_dir: Optional[Path] = None):
    static_root = dist_dir.resolve() if dist_dir and dist_dir.exists() else None

    class _PnlUiHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # pragma: no cover
            return

        def _send_cors_headers(self) -> None:
            origin = self.headers.get("Origin")
            if origin and _is_localhost_origin(origin):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")

        def _send_json(self, code: int, body: Dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self._send_cors_headers()
            self.end_headers()
            self.wfile.write(raw)

        def _send_file(self, file_path: Path) -> None:
            raw = file_path.read_bytes()
            ctype, _ = mimetypes.guess_type(str(file_path))
            self.send_response(200)
            self.send_header("Content-Type", ctype or "application/octet-stream")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(min(length, 65536))
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}

        def do_OPTIONS(self) -> None:
            origin = self.headers.get("Origin")
            if origin and not _is_localhost_origin(origin):
                self.send_response(403)
                self.end_headers()
                return
            self.send_response(204)
            self._send_cors_headers()
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()

        def do_GET(self) -> None:
            req_path = urllib.parse.urlparse(self.path).path
            if req_path == "/api/health":
                self._send_json(200, {"ok": True, "service": "pnl-ui"})
                return

            if req_path in ("/api/state", "/api/pnl"):
                try:
                    self._send_json(200, bridge.get_state())
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": str(exc)})
                return

            if static_root is not None:
                rel = req_path.lstrip("/") or "index.html"
                candidate = (static_root / rel).resolve()
                if candidate.is_relative_to(static_root) and candidate.is_file():
                    self._send_file(candidate)
                    return
                index_file = static_root / "index.html"
                if not req_path.startswith("/api/") and index_file.is_file():
                    self._send_file(index_file)
                    return

            self._send_json(404, {"ok": False, "error": "Not found"})

        def do_POST(self) -> None:
            origin = self.headers.get("Origin")
            referer = self.headers.get("Referer")
            if (origin and not _is_localhost_origin(origin)) or (referer and not _is_localhost_origin(referer)):
                self._send_json(403, {"ok": False, "error": "Cross-origin action forbidden"})
                return
            req_path = urllib.parse.urlparse(self.path).path.rstrip("/")
            if req_path != "/api/action":
                self._send_json(404, {"ok": False, "error": "Not found"})
                return

            try:
                body = self._read_json_body()
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": f"Invalid JSON: {exc}"})
                return

            action = str(body.get("action") or "")
            raw_tid = body.get("trade_id")
            try:
                tid = int(raw_tid) if raw_tid is not None else None
            except (TypeError, ValueError):
                self._send_json(400, {"ok": False, "error": f"Invalid trade_id: {raw_tid!r}"})
                return
            try:
                code, payload = bridge.execute_action(action, trade_id=tid)
                self._send_json(code, payload)
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})

    return _PnlUiHandler


class PnlUiHttpServer:
    """Lifecycle wrapper around ThreadingHTTPServer for the local PnL & Exit UI."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = DEFAULT_PORT,
        bridge: Optional[PnlUiBridge] = None,
        dist_dir: Optional[Path] = DEFAULT_DIST_DIR,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.bridge = bridge or PnlUiBridge()
        self._httpd = ThreadingHTTPServer((self.host, self.port), _make_handler(self.bridge, dist_dir))
        self._httpd.daemon_threads = True
        self.actual_port = int(self._httpd.server_address[1])
        self._thread: Optional[threading.Thread] = None

    def start(self, blocking: bool = False) -> "PnlUiHttpServer":
        if blocking:
            self._httpd.serve_forever()
            return self
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True, name="pnl-ui-server")
        self._thread.start()
        return self

    def stop(self) -> None:
        try:
            self._httpd.shutdown()
            self._httpd.server_close()
        except Exception:
            pass


def main() -> None:  # pragma: no cover
    parser = argparse.ArgumentParser(description="Local Net PnL & Exit/Profit-Booking UI Server")
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"HTTP port (default {DEFAULT_PORT})")
    parser.add_argument("--dist-dir", default=str(DEFAULT_DIST_DIR), help="Optional built SPA directory")
    args = parser.parse_args()

    srv = PnlUiHttpServer(host=args.host, port=args.port, dist_dir=Path(args.dist_dir))
    print(f"PnL UI server listening on http://{args.host}:{srv.actual_port}", flush=True)
    try:
        srv.start(blocking=True)
    except KeyboardInterrupt:
        pass
    finally:
        srv.stop()


if __name__ == "__main__":  # pragma: no cover
    main()
