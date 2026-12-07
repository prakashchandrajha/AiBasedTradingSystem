import json
import logging
import sqlite3
import threading
import queue
import time
import os
from datetime import datetime, time as datetime_time
from pathlib import Path
import pytz
from src.scanner.pre_market_contract import trading_date

# Assuming kiteconnect is installed in the environment and KiteApp auth works
# We will use the existing kite_auth module if possible, or just standard KiteTicker initialization.
try:
    from src.kite_auth import get_kite_session, get_enctoken
except ImportError:
    get_kite_session, get_enctoken = None, None

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(threadName)s] [%(levelname)s] %(message)s")

class TickRecorder:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.tick_queue = queue.Queue(maxsize=100000)
        self.event_queue = queue.Queue(maxsize=1000)
        self.is_running = False
        self.writer_thread = None
        
        self.ist_tz = pytz.timezone('Asia/Kolkata')
        self.start_time = datetime_time(9, 15, 0)
        self.end_time = datetime_time(15, 40, 0)
        
        self._init_db()
        
    def _init_db(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path))
        # High performance PRAGMAs
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ticks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                exchange_timestamp TEXT,
                receive_timestamp REAL NOT NULL,
                ltp REAL,
                ltq INTEGER,
                atp REAL,
                volume_traded INTEGER,
                bid_qty_1 INTEGER, bid_price_1 REAL,
                bid_qty_2 INTEGER, bid_price_2 REAL,
                bid_qty_3 INTEGER, bid_price_3 REAL,
                bid_qty_4 INTEGER, bid_price_4 REAL,
                bid_qty_5 INTEGER, bid_price_5 REAL,
                ask_qty_1 INTEGER, ask_price_1 REAL,
                ask_qty_2 INTEGER, ask_price_2 REAL,
                ask_qty_3 INTEGER, ask_price_3 REAL,
                ask_qty_4 INTEGER, ask_price_4 REAL,
                ask_qty_5 INTEGER, ask_price_5 REAL,
                raw_payload TEXT
            )
        """)
        # Index on symbol and receive_timestamp for fast replay sorting
        conn.execute("CREATE INDEX IF NOT EXISTS idx_symbol_time ON ticks (symbol, receive_timestamp)")
        
        conn.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                receive_timestamp REAL NOT NULL,
                event_type TEXT NOT NULL,
                details TEXT
            )
        """)
        conn.commit()
        conn.close()

    def _is_market_hours(self):
        now_ist = datetime.now(self.ist_tz).time()
        return self.start_time <= now_ist <= self.end_time

    def start(self):
        self.is_running = True
        self.writer_thread = threading.Thread(target=self._db_writer_loop, name="DBWriterThread", daemon=True)
        self.writer_thread.start()
        self.log_event("START", "Recorder started")
        logging.info("Recorder DB Writer Thread started.")

    def stop(self):
        self.is_running = False
        self.log_event("STOP", "Recorder stopped")
        if self.writer_thread:
            self.writer_thread.join(timeout=5)
            
    def log_event(self, event_type: str, details: str = ""):
        self.event_queue.put({
            "receive_timestamp": time.time(),
            "event_type": event_type,
            "details": details
        })

    def on_ticks(self, ws, ticks):
        if not self._is_market_hours():
            return
            
        receive_time = time.time()
        for tick in ticks:
            # We want to record immediately without parsing here to minimize latency on the ws thread.
            # But the spec requires parsed columns. We will parse it in the background thread.
            try:
                self.tick_queue.put_nowait((receive_time, tick))
            except queue.Full:
                logging.error("Tick queue is FULL. Dropping ticks! Disk write is too slow.")

    def on_connect(self, ws, response):
        self.log_event("CONNECT", str(response))
        logging.info("WebSocket connected.")

    def on_close(self, ws, code, reason):
        self.log_event("CLOSE", f"Code: {code}, Reason: {reason}")
        logging.warning("WebSocket closed.")

    def on_error(self, ws, code, reason):
        self.log_event("ERROR", f"Code: {code}, Reason: {reason}")
        logging.error(f"WebSocket error: {reason}")

    def on_reconnect(self, ws, attempts_count):
        self.log_event("RECONNECT", f"Attempt: {attempts_count}")
        logging.info(f"WebSocket reconnecting... Attempt {attempts_count}")

    def on_noreconnect(self, ws):
        self.log_event("NO_RECONNECT", "Max retries exceeded")
        logging.error("WebSocket maximum retries exceeded.")

    def _db_writer_loop(self):
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        
        batch_ticks = []
        batch_events = []
        last_commit_time = time.time()
        
        while self.is_running or not self.tick_queue.empty() or not self.event_queue.empty():
            try:
                # Drain event queue
                while not self.event_queue.empty():
                    batch_events.append(self.event_queue.get_nowait())
                    
                # Drain tick queue
                try:
                    recv_time, tick = self.tick_queue.get(timeout=0.1)
                    
                    # Parse tick
                    symbol = tick.get("instrument_token", 0) # Normally instrument token is returned. We'll map to symbol if needed, but for now store token/symbol.
                    exchange_timestamp = str(tick.get("exchange_timestamp", ""))
                    ltp = tick.get("last_price", 0.0)
                    ltq = tick.get("last_traded_quantity", 0)
                    atp = tick.get("average_traded_price", 0.0)
                    volume_traded = tick.get("volume_traded", 0)
                    
                    depth = tick.get("depth", {})
                    buy_depth = depth.get("buy", [{} for _ in range(5)])
                    sell_depth = depth.get("sell", [{} for _ in range(5)])
                    
                    # Pad depth if incomplete
                    while len(buy_depth) < 5: buy_depth.append({"quantity": 0, "price": 0.0})
                    while len(sell_depth) < 5: sell_depth.append({"quantity": 0, "price": 0.0})
                    
                    raw_payload = json.dumps(tick, default=str)
                    
                    row = (
                        str(symbol), exchange_timestamp, recv_time, ltp, ltq, atp, volume_traded,
                        buy_depth[0].get('quantity', 0), buy_depth[0].get('price', 0.0),
                        buy_depth[1].get('quantity', 0), buy_depth[1].get('price', 0.0),
                        buy_depth[2].get('quantity', 0), buy_depth[2].get('price', 0.0),
                        buy_depth[3].get('quantity', 0), buy_depth[3].get('price', 0.0),
                        buy_depth[4].get('quantity', 0), buy_depth[4].get('price', 0.0),
                        sell_depth[0].get('quantity', 0), sell_depth[0].get('price', 0.0),
                        sell_depth[1].get('quantity', 0), sell_depth[1].get('price', 0.0),
                        sell_depth[2].get('quantity', 0), sell_depth[2].get('price', 0.0),
                        sell_depth[3].get('quantity', 0), sell_depth[3].get('price', 0.0),
                        sell_depth[4].get('quantity', 0), sell_depth[4].get('price', 0.0),
                        raw_payload
                    )
                    batch_ticks.append(row)
                except queue.Empty:
                    row = None
                
                # Commit batch if > 1000 or > 1 second elapsed
                now = time.time()
                if len(batch_ticks) >= 1000 or (len(batch_ticks) > 0 and now - last_commit_time >= 1.0):
                    conn.executemany("""
                        INSERT INTO ticks (
                            symbol, exchange_timestamp, receive_timestamp, ltp, ltq, atp, volume_traded,
                            bid_qty_1, bid_price_1, bid_qty_2, bid_price_2, bid_qty_3, bid_price_3, bid_qty_4, bid_price_4, bid_qty_5, bid_price_5,
                            ask_qty_1, ask_price_1, ask_qty_2, ask_price_2, ask_qty_3, ask_price_3, ask_qty_4, ask_price_4, ask_qty_5, ask_price_5,
                            raw_payload
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """, batch_ticks)
                    batch_ticks.clear()
                    last_commit_time = now
                    
                if batch_events:
                    events_tuples = [(e["receive_timestamp"], e["event_type"], e["details"]) for e in batch_events]
                    conn.executemany("INSERT INTO events (receive_timestamp, event_type, details) VALUES (?,?,?)", events_tuples)
                    batch_events.clear()
                    
                if len(batch_ticks) == 0 and len(batch_events) == 0:
                    conn.commit()

            except Exception as e:
                logging.error(f"DB Writer Error: {e}")
                
        # Final commit before exiting
        if batch_ticks:
            conn.executemany("""
                INSERT INTO ticks (
                    symbol, exchange_timestamp, receive_timestamp, ltp, ltq, atp, volume_traded,
                    bid_qty_1, bid_price_1, bid_qty_2, bid_price_2, bid_qty_3, bid_price_3, bid_qty_4, bid_price_4, bid_qty_5, bid_price_5,
                    ask_qty_1, ask_price_1, ask_qty_2, ask_price_2, ask_qty_3, ask_price_3, ask_qty_4, ask_price_4, ask_qty_5, ask_price_5,
                    raw_payload
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, batch_ticks)
        if batch_events:
            events_tuples = [(e["receive_timestamp"], e["event_type"], e["details"]) for e in batch_events]
            conn.executemany("INSERT INTO events (receive_timestamp, event_type, details) VALUES (?,?,?)", events_tuples)
        conn.commit()
        conn.close()
        logging.info("DB Writer Thread finished cleanly.")

def daily_tick_capture_path(base_dir: str | Path, now: datetime | None = None) -> Path:
    root = Path(base_dir)
    return root / "data" / "ticks" / f"ticks_{trading_date(now)}.sqlite"


def main():
    base_dir = Path(__file__).resolve().parent.parent.parent
    universe_path = base_dir / "data" / "universe.json"
    instruments_path = base_dir / "data" / "instruments.json"
    db_path = daily_tick_capture_path(base_dir)
    
    if not universe_path.exists():
        logging.error("Universe not found. Please run universe.py first.")
        return
        
    with open(universe_path, 'r') as f:
        universe_data = json.load(f)
        
    symbols = [item["symbol"] for item in universe_data.get("symbols", [])]
    logging.info(f"Loaded {len(symbols)} symbols from universe to record.")
    
    # Map symbols to instrument tokens
    token_map = {}
    if instruments_path.exists():
        with open(instruments_path, 'r') as f:
            inst_data = json.load(f)
            for item in inst_data.get("raw", []):
                name = item.get("name")
                tradingsymbol = item.get("tradingsymbol")
                segment = item.get("segment")
                if (name in symbols or tradingsymbol in symbols) and segment in ("NFO-OPT", "NFO-FUT", "INDICES", "NSE"):
                    # Prioritize NFO options and futures for derivatives scalping
                    target_key = tradingsymbol if tradingsymbol in symbols else name
                    if target_key not in token_map or segment in ("NFO-OPT", "NFO-FUT"):
                        token_map[target_key] = item.get("instrument_token")
    
    tokens = list(token_map.values())
    if not tokens:
        logging.error("Could not resolve instrument tokens. Check instruments.json.")
        return
        
    # Kite session setup (assuming KiteTicker is available via kiteconnect)
    try:
        from kiteconnect import KiteTicker
        import src.kite_auth as auth
        kite_app = auth.get_kite_session()
        enctoken = auth.get_enctoken()
        # Since standard KiteConnect needs api_key/access_token, if using enctoken we need a workaround
        # For this script we will assume the standard KiteTicker works if configured.
        # kws = KiteTicker(api_key, access_token)
        logging.info("Please implement your specific KiteTicker authentication here if using enctoken.")
        
        recorder = TickRecorder(db_path)
        recorder.start()
        
        # kws.on_ticks = recorder.on_ticks
        # kws.on_connect = recorder.on_connect
        # ...
        
        logging.info("Recorder is ready. (KiteTicker instantiation placeholder reached)")
        
    except ImportError:
        logging.error("kiteconnect or kite_auth not found. Recorder logic is saved.")

if __name__ == "__main__":
    main()
