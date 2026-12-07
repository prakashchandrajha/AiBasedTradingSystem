import os
import sys
import zmq
import json
import sqlite3
import signal
import logging
import time
from datetime import datetime
from pathlib import Path

TICKER_ZMQ_URL = "tcp://127.0.0.1:9898"
# Futures and option quotes use this bounded lane so spot index traffic cannot make
# a valid option observation stale. Persist it too: the recording database
# is the audit source for both regular and derivative observations.
DERIVATIVE_PRIORITY_ZMQ_URL = "tcp://127.0.0.1:9897"
TICKER_ZMQ_URLS = (TICKER_ZMQ_URL, DERIVATIVE_PRIORITY_ZMQ_URL)
PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
from src.core.logging_setup import configure_logging
from src.scanner.pre_market_contract import trading_date

configure_logging()
logger = logging.getLogger("Data-Recorder")


def tick_history_db_path(now: datetime | None = None, root: str | Path | None = None) -> Path:
    base = Path(root) if root is not None else PROJECT_ROOT
    date_str = trading_date(now)
    by_date_dir = base / "data" / "by_date" / date_str
    zerodha_dir = by_date_dir / "zerodha"
    zerodha_dir.mkdir(parents=True, exist_ok=True)
    db_path = zerodha_dir / "tick_history.db"
    tape_dir = by_date_dir / "tape"
    tape_dir.mkdir(parents=True, exist_ok=True)
    tape_link = tape_dir / "tick_history.db"
    if not tape_link.exists() and not tape_link.is_symlink():
        try:
            rel = os.path.relpath(db_path, tape_dir)
            tape_link.symlink_to(rel)
        except OSError as exc:
            logger.debug("Tape link creation skipped: %s", exc)
    return db_path


DB_PATH = str(tick_history_db_path())

class DataRecorder:
    def __init__(self, db_path: str | Path | None = None):
        self.db_path = str(db_path or DB_PATH)
        self.context = zmq.Context()
        self.subscriber = self.context.socket(zmq.SUB)
        self.subscriber.setsockopt(zmq.RCVHWM, 50000)
        for endpoint in TICKER_ZMQ_URLS:
            self.subscriber.connect(endpoint)
        self.subscriber.setsockopt_string(zmq.SUBSCRIBE, "")
        
        self.running = False
        self.dropped_ticks = 0
        self._receipt_wall_ns = time.time_ns()
        self._receipt_mono_ns = time.monotonic_ns()
        self._last_receipt_wall_ns = self._receipt_wall_ns - 1
        
        # Ensure DB dir exists
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        
        # Init DB connection (Write-Ahead Logging for high concurrency)
        self.conn = sqlite3.connect(self.db_path, isolation_level=None)
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self.init_db()
        
    def init_db(self):
        # We store the raw JSON payload and timestamp to replay it exactly as it arrived
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS recorded_ticks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                receipt_ts REAL NOT NULL,
                receipt_seq INTEGER,
                payload JSON NOT NULL
            )
        """)
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(recorded_ticks)")}
        if "receipt_seq" not in columns:
            self.conn.execute("ALTER TABLE recorded_ticks ADD COLUMN receipt_seq INTEGER")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_receipt_ts ON recorded_ticks(receipt_ts)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_receipt_seq ON recorded_ticks(receipt_seq)")

    def _receipt_stamp(self) -> tuple[float, int]:
        """Return a wall epoch plus a strictly increasing monotonic sequence.

        The epoch remains useful for human timelines.  Ordering and replay use
        ``receipt_seq`` so repeated exchange seconds and wall-clock adjustments
        cannot reorder packets received by this process.
        """
        elapsed_ns = max(0, time.monotonic_ns() - self._receipt_mono_ns)
        wall_ns = self._receipt_wall_ns + elapsed_ns
        wall_ns = max(wall_ns, self._last_receipt_wall_ns + 1)
        self._last_receipt_wall_ns = wall_ns
        return wall_ns / 1_000_000_000.0, wall_ns // 1_000
    
    def run(self):
        logger.info(
            "🚀 DataRecorder started. Subscribed to %s. Saving to %s",
            ", ".join(TICKER_ZMQ_URLS),
            self.db_path,
        )
        self.running = True
        
        batch = []
        last_commit = time.time()
        
        while self.running:
            try:
                # Use poll to allow graceful shutdown
                if self.subscriber.poll(100):
                    msg = self.subscriber.recv_string()
                    # The message is exactly the JSON string
                    if msg.startswith("{"):
                        receipt_ts, receipt_seq = self._receipt_stamp()
                        batch.append((receipt_ts, receipt_seq, msg))
                
                # Commit every 100ms or 100 ticks to avoid blocking I/O and batch inserts
                if len(batch) >= 100 or (time.time() - last_commit > 0.1 and batch):
                    committed = False
                    for attempt in range(3):
                        try:
                            self.conn.execute("BEGIN TRANSACTION")
                            self.conn.executemany(
                                "INSERT INTO recorded_ticks (receipt_ts, receipt_seq, payload) VALUES (?, ?, ?)",
                                batch,
                            )
                            self.conn.execute("COMMIT")
                            committed = True
                            break
                        except Exception as commit_err:
                            try:
                                self.conn.execute("ROLLBACK")
                            except Exception as rb_err:
                                logger.warning("DB rollback failed: %s", rb_err)
                            logger.error(
                                "DB commit error attempt %d/3, rolling back: %s",
                                attempt + 1,
                                commit_err,
                            )
                            time.sleep(0.01 * (attempt + 1))
                    if not committed:
                        self.dropped_ticks += len(batch)
                        logger.critical(
                            "RECORDER DATA LOSS: dropping %d ticks after retries (total_dropped=%d)",
                            len(batch),
                            self.dropped_ticks,
                        )
                        batch.clear()
                    else:
                        batch.clear()
                    last_commit = time.time()
                    
            except Exception as e:
                logger.error(f"Error recording tick: {e}")
                
        logger.info("DataRecorder loop exited. Committing remaining ticks...")
        if batch:
            committed = False
            for attempt in range(3):
                try:
                    self.conn.execute("BEGIN TRANSACTION")
                    self.conn.executemany(
                        "INSERT INTO recorded_ticks (receipt_ts, receipt_seq, payload) VALUES (?, ?, ?)",
                        batch,
                    )
                    self.conn.execute("COMMIT")
                    committed = True
                    logger.info("Committed final %d ticks.", len(batch))
                    break
                except Exception as error:
                    try:
                        self.conn.execute("ROLLBACK")
                    except Exception as rb_err:
                        logger.warning("Final DB rollback failed: %s", rb_err)
                    logger.error("Final DB commit attempt %d/3 failed: %s", attempt + 1, error)
                    time.sleep(0.01 * (attempt + 1))
            if not committed:
                self.dropped_ticks += len(batch)
                logger.critical(
                    "RECORDER DATA LOSS at shutdown: dropped %d ticks (total_dropped=%d)",
                    len(batch),
                    self.dropped_ticks,
                )
                
        logger.info("Cleaning up sockets...")
        self.subscriber.close()
        self.context.term()
        self.conn.close()
                
    def shutdown(self, signum=None, frame=None):
        logger.info("Signal received. Initiating DataRecorder shutdown...")
        self.running = False

if __name__ == "__main__":
    recorder = DataRecorder()
    signal.signal(signal.SIGINT, recorder.shutdown)
    signal.signal(signal.SIGTERM, recorder.shutdown)
    recorder.run()
