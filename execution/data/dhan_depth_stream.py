#!/usr/bin/env python3
"""Persistent Dhan 20-level depth WebSocket ring-buffer manager (DEFAULT-OFF, Step 3 foundation).

Does NOT open any socket unless explicitly enabled (`enabled=True` and `start()` called).
Reuses `parse_20_depth_packet` and `DHAN_TWENTY_DEPTH_WSS` from `execution.data.dhan_feed`.
Provides:
- Thread-safe ring buffer (`deque(maxlen=256)`) per subscribed symbol.
- Shadow CKS OFI computation on consecutive depth frames.
- Reconnect backoff state, latency ms metrics, and explicit `stale` flag (`age > stale_after_s`).
"""
from __future__ import annotations

import asyncio
from collections import deque
import json
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from execution.analytics.microstructure import compute_cks_ofi, normalize_levels
from execution.data.dhan_feed import DHAN_TWENTY_DEPTH_WSS, parse_20_depth_packet


class DhanDepthStream:
    """Default-off persistent Dhan 20-level depth WS ring buffer with stale guard."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        max_buffer: int = 256,
        stale_after_s: float = 5.0,
        session_provider: Optional[Callable[[], Optional[Dict[str, str]]]] = None,
        connector: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self.enabled = bool(enabled)
        self.max_buffer = max(8, int(max_buffer))
        self.stale_after_s = max(0.5, float(stale_after_s))
        self._session_provider = session_provider
        self._connector = connector

        self._lock = threading.Lock()
        self._buffers: Dict[str, Deque[Dict[str, Any]]] = {}
        self._pending_sides: Dict[str, Dict[str, Any]] = {}
        self._secid_to_label: Dict[str, str] = {}
        self._instruments: List[Tuple[str, str, str]] = []  # (label, seg, sec_id)
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._connected = False
        self._reconnects = 0
        self._last_error: Optional[str] = None
        self._last_latency_ms: Optional[float] = None

    def register_instrument(self, label: str, exchange_segment: str, security_id: str) -> None:
        lbl = str(label or "").upper().strip()
        sid = str(security_id or "").strip()
        seg = str(exchange_segment or "NSE_FNO").strip()
        if not lbl or not sid:
            return
        with self._lock:
            if (lbl, seg, sid) not in self._instruments:
                self._instruments.append((lbl, seg, sid))
            self._secid_to_label[sid] = lbl
            self._buffers.setdefault(lbl, deque(maxlen=self.max_buffer))

    def ingest_packet(self, raw_packet: bytes, *, recv_ts: Optional[float] = None, label_override: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Parses a binary Dhan 20-depth packet and commits complete (bid+ask) frames into the ring buffer."""
        now_ts = float(recv_ts if recv_ts is not None else time.time())
        t0 = time.monotonic()
        buf: Optional[bytes] = bytes(raw_packet)
        committed: Optional[Dict[str, Any]] = None
        while buf:
            parsed = parse_20_depth_packet(buf)
            if not parsed:
                break
            buf = parsed.get("remaining_data")
            ptype = parsed.get("type")
            if ptype == "disconnect":
                with self._lock:
                    self._connected = False
                return None
            sid = str(parsed.get("security_id") or "")
            with self._lock:
                label = label_override or self._secid_to_label.get(sid) or sid or "UNKNOWN"
                slot = self._pending_sides.setdefault(label, {})
                if ptype == "bid":
                    slot["bids"] = parsed.get("levels") or []
                elif ptype == "ask":
                    slot["asks"] = parsed.get("levels") or []
                if "bids" in slot and "asks" in slot:
                    bids = normalize_levels(slot["bids"], max_levels=20)
                    asks = normalize_levels(slot["asks"], max_levels=20)
                    ring = self._buffers.setdefault(label, deque(maxlen=self.max_buffer))
                    prev = ring[-1] if ring else None
                    ofi = (
                        compute_cks_ofi(prev["bids"], prev["asks"], bids, asks, levels=5)
                        if prev is not None
                        else {"ofi_weighted": 0.0, "ofi_norm": 0.0, "level1_ofi": 0.0}
                    )
                    frame = {
                        "label": label,
                        "ts": now_ts,
                        "bids": bids,
                        "asks": asks,
                        "ofi": ofi,
                    }
                    ring.append(frame)
                    self._pending_sides[label] = {}
                    self._last_latency_ms = round((time.monotonic() - t0) * 1000.0, 3)
                    committed = frame
        return committed

    def get_latest(self, label: str, *, now_ts: Optional[float] = None) -> Dict[str, Any]:
        """Returns latest depth frame plus explicit age_s and `stale` flag."""
        lbl = str(label or "").upper().strip()
        ref = float(now_ts if now_ts is not None else time.time())
        with self._lock:
            ring = self._buffers.get(lbl)
            frame = ring[-1] if ring else None
        if frame is None:
            return {"status": "EMPTY", "stale": True, "age_s": None, "frame": None}
        age_s = max(0.0, ref - float(frame["ts"]))
        return {
            "status": "OK" if age_s <= self.stale_after_s else "STALE",
            "stale": age_s > self.stale_after_s,
            "age_s": round(age_s, 3),
            "frame": frame,
        }

    def health(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "enabled": self.enabled,
                "connected": self._connected,
                "reconnects": self._reconnects,
                "last_error": self._last_error,
                "last_latency_ms": self._last_latency_ms,
                "symbols": {k: len(v) for k, v in self._buffers.items()},
            }

    def start(self) -> bool:
        """Starts background WS loop ONLY when `enabled=True`. Returns False if disabled."""
        if not self.enabled:
            return False
        if self._thread is not None and self._thread.is_alive():
            return True
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._run_thread, name="dhan-depth-stream", daemon=True)
        self._thread.start()
        return True

    def stop(self, timeout_s: float = 2.0) -> None:
        self._stop_evt.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)
        with self._lock:
            self._connected = False

    def _run_thread(self) -> None:  # pragma: no cover (network daemon loop)
        asyncio.run(self._ws_loop())

    async def _ws_loop(self) -> None:  # pragma: no cover (tested via ingest_packet & start guard)
        backoff = 1.0
        while not self._stop_evt.is_set():
            sess = self._session_provider() if self._session_provider else None
            if not sess or not sess.get("access_token") or not sess.get("client_id"):
                with self._lock:
                    self._last_error = "NO_SESSION"
                await asyncio.sleep(min(5.0, backoff))
                continue
            url = f"{DHAN_TWENTY_DEPTH_WSS}?token={sess['access_token']}&clientId={sess['client_id']}&authType=2"
            try:
                if self._connector is not None:
                    ws_ctx = self._connector(url)
                else:
                    import websockets

                    ws_ctx = websockets.connect(url, open_timeout=3.0)
                async with ws_ctx as ws:
                    with self._lock:
                        self._connected = True
                        self._last_error = None
                        inst_list = [{"ExchangeSegment": seg, "SecurityId": sid} for _, seg, sid in self._instruments]
                    if inst_list:
                        await ws.send(json.dumps({"RequestCode": 23, "InstrumentCount": len(inst_list), "InstrumentList": inst_list}))
                    backoff = 1.0
                    while not self._stop_evt.is_set():
                        pkt = await asyncio.wait_for(ws.recv(), timeout=self.stale_after_s)
                        if isinstance(pkt, (bytes, bytearray)):
                            self.ingest_packet(bytes(pkt))
            except Exception as exc:
                with self._lock:
                    self._connected = False
                    self._reconnects += 1
                    self._last_error = str(exc)
                await asyncio.sleep(backoff)
                backoff = min(30.0, backoff * 2.0)
