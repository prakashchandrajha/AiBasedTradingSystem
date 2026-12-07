#!/usr/bin/env python3
"""Zero-Conflict Market Tick Relay for SmartTrading.

Allows SmartTrading to run in tandem with an upstream ticker daemon (e.g. Plan A
at baseline desk) WITHOUT opening a competing Zerodha WebSocket session.

Architecture:
- Subscribes to Plan A ZMQ feeds:
    Regular ticks:     tcp://127.0.0.1:8898 (or SOURCE_TICKER_ZMQ_URL)
    Priority ticks:    tcp://127.0.0.1:8897 (or SOURCE_DERIVATIVE_PRIORITY_ZMQ_URL)
- Re-publishes onto Plan B isolated ZMQ feeds:
    Regular ticks:     tcp://127.0.0.1:9898 (or TICKER_ZMQ_URL)
    Priority ticks:    tcp://127.0.0.1:9897 (or DERIVATIVE_PRIORITY_ZMQ_URL)
- Maintains Plan B's local ephemeral tick cache (/dev/shm/smart_trading/ltp_cache.db).
"""
from __future__ import annotations

import json
import logging
import os
import queue
import signal
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import zmq
from src.core.config import LTP_CACHE_DB, get_ltp_db_connection
from src.core.logging_setup import configure_logging
from src.database.schema import setup_database

configure_logging()
logger = logging.getLogger("Ticker-Relay")

SOURCE_TICKER_ZMQ_URL = os.getenv("SOURCE_TICKER_ZMQ_URL", "tcp://127.0.0.1:8898")
SOURCE_PRIORITY_ZMQ_URL = os.getenv("SOURCE_DERIVATIVE_PRIORITY_ZMQ_URL", "tcp://127.0.0.1:8897")

TARGET_TICKER_ZMQ_URL = os.getenv("TICKER_ZMQ_URL", "tcp://127.0.0.1:9898")
TARGET_PRIORITY_ZMQ_URL = os.getenv("DERIVATIVE_PRIORITY_ZMQ_URL", "tcp://127.0.0.1:9897")


class TickerRelay:
    """Non-blocking dual-lane tick relay and local cache updater."""

    def __init__(
        self,
        source_reg: str = SOURCE_TICKER_ZMQ_URL,
        source_prio: str = SOURCE_PRIORITY_ZMQ_URL,
        target_reg: str = TARGET_TICKER_ZMQ_URL,
        target_prio: str = TARGET_PRIORITY_ZMQ_URL,
    ) -> None:
        self.source_reg = source_reg
        self.source_prio = source_prio
        self.target_reg = target_reg
        self.target_prio = target_prio

        self.runtime_dir = ROOT_DIR / "runtime"
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.pid_file = self.runtime_dir / "ticker_daemon.pid"

        setup_database()
        self.db_queue: queue.Queue[tuple[str, float, str, float]] = queue.Queue(maxsize=100000)
        if hasattr(self, "ctx") and self.ctx:
            try:
                if hasattr(self, "sub_reg"):
                    self.sub_reg.close(linger=0)
                if hasattr(self, "sub_prio"):
                    self.sub_prio.close(linger=0)
                if hasattr(self, "pub_reg"):
                    self.pub_reg.close(linger=0)
                if hasattr(self, "pub_prio"):
                    self.pub_prio.close(linger=0)
                self.ctx.term()
            except Exception:
                pass

        self.ctx = zmq.Context()

        # Regular SUB
        self.sub_reg = self.ctx.socket(zmq.SUB)
        self.sub_reg.setsockopt(zmq.RCVHWM, 10000)
        if "://" in str(self.source_reg):
            try:
                self.sub_reg.connect(self.source_reg)
                self.sub_reg.setsockopt_string(zmq.SUBSCRIBE, "")
            except zmq.ZMQError:
                pass

        # Priority SUB
        self.sub_prio = self.ctx.socket(zmq.SUB)
        self.sub_prio.setsockopt(zmq.RCVHWM, 10000)
        if "://" in str(self.source_prio):
            try:
                self.sub_prio.connect(self.source_prio)
                self.sub_prio.setsockopt_string(zmq.SUBSCRIBE, "")
            except zmq.ZMQError:
                pass

        # Regular PUB
        self.pub_reg = self.ctx.socket(zmq.PUB)
        self.pub_reg.setsockopt(zmq.SNDHWM, 10000)
        if "://" in str(self.target_reg):
            try:
                self.pub_reg.bind(self.target_reg)
            except zmq.ZMQError:
                pass

        # Priority PUB
        self.pub_prio = self.ctx.socket(zmq.PUB)
        self.pub_prio.setsockopt(zmq.SNDHWM, 10000)
        if "://" in str(self.target_prio):
            try:
                self.pub_prio.bind(self.target_prio)
            except zmq.ZMQError:
                pass

        self.poller = zmq.Poller()
        self.poller.register(self.sub_reg, zmq.POLLIN)
        self.poller.register(self.sub_prio, zmq.POLLIN)

        # DB Writer thread
        self.running = True
        if not hasattr(self, "db_thread") or not self.db_thread.is_alive():
            self.db_thread = threading.Thread(target=self._db_writer_loop, daemon=True)
            self.db_thread.start()

        self.forwarded_count = 0

    def _check_singleton(self) -> None:
        if self.pid_file.exists():
            try:
                old_pid = int(self.pid_file.read_text(encoding="ascii").strip())
                if old_pid != os.getpid():
                    os.kill(old_pid, 0)
                    logger.critical("Ticker process already running (PID %d). Aborting.", old_pid)
                    sys.exit(1)
            except (ValueError, OSError):
                pass
        self.pid_file.write_text(f"{os.getpid()}\n", encoding="ascii")

    def _db_writer_loop(self) -> None:
        conn = get_ltp_db_connection()
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=OFF;")

        while self.running:
            batch: list[tuple[str, float, str, float]] = []
            try:
                item = self.db_queue.get(timeout=0.2)
                batch.append(item)
                while len(batch) < 1000:
                    batch.append(self.db_queue.get_nowait())
            except (queue.Empty, Exception):
                pass

            if batch:
                try:
                    conn.executemany(
                        """
                        INSERT INTO ltp_cache (symbol, ltp, depth_json, timestamp)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(symbol) DO UPDATE SET
                            ltp=excluded.ltp,
                            depth_json=excluded.depth_json,
                            timestamp=excluded.timestamp
                        """,
                        batch,
                    )
                    conn.commit()
                except sqlite3.OperationalError as exc:
                    logger.debug("Transient DB write collision: %s", exc)

    def run(self) -> None:
        self._check_singleton()
        logger.info(
            "⚡ Ticker Relay active | Forwarding [%s -> %s] & [%s -> %s]",
            self.source_reg,
            self.target_reg,
            self.source_prio,
            self.target_prio,
        )

        def _signal_handler(signum: int, frame: Any) -> None:
            logger.info("Signal %d received; stopping Ticker Relay.", signum)
            self.running = False

        signal.signal(signal.SIGINT, _signal_handler)
        signal.signal(signal.SIGTERM, _signal_handler)

        while self.running:
            try:
                events = dict(self.poller.poll(timeout=100))
            except zmq.ZMQError:
                break

            if not events:
                continue

            if self.sub_prio in events:
                try:
                    msg = self.sub_prio.recv_string(flags=zmq.NOBLOCK)
                    self.pub_prio.send_string(msg, flags=zmq.NOBLOCK)
                    self._enqueue_tick(msg)
                    self.forwarded_count += 1
                except zmq.ZMQError:
                    pass

            if self.sub_reg in events:
                try:
                    msg = self.sub_reg.recv_string(flags=zmq.NOBLOCK)
                    self.pub_reg.send_string(msg, flags=zmq.NOBLOCK)
                    self._enqueue_tick(msg)
                    self.forwarded_count += 1
                except zmq.ZMQError:
                    pass

        self._cleanup()

    def _enqueue_tick(self, msg: str) -> None:
        try:
            data = json.loads(msg)
            sym = data.get("symbol")
            ltp = float(data.get("ltp") or 0.0)
            if sym and ltp > 0:
                depth_str = json.dumps(data.get("depth", {}))
                self.db_queue.put_nowait((sym, ltp, depth_str, time.time()))
        except (json.JSONDecodeError, ValueError, queue.Full):
            pass

    def _cleanup(self) -> None:
        self.pid_file.unlink(missing_ok=True)
        self.sub_reg.close()
        self.sub_prio.close()
        self.pub_reg.close()
        self.pub_prio.close()
        self.ctx.term()
        logger.info("Ticker Relay stopped cleanly. Forwarded %d ticks.", self.forwarded_count)


def main() -> None:
    relay = TickerRelay()
    relay.run()


if __name__ == "__main__":
    main()
