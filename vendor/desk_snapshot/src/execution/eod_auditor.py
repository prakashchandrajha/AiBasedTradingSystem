import os
import sys
import time
import sqlite3
import datetime
import pytz
import logging
from pathlib import Path

# Ensure src is in python path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from src.core.config import MASTER_DB, TRADES_TABLE
from src.core.clock import ist_trading_date, utc_now_iso
from src.broker.kite_adapter import KiteDataAdapter
from src.math.trading_calcy import TradingCalcy

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger("EOD-Auditor")

class EODAuditor:
    def __init__(self):
        self.adapter = KiteDataAdapter()
        self.kite = self._init_kite()
        
    def _init_kite(self):
        try:
            from kiteconnect import KiteConnect
        except ImportError:
            logger.critical("KiteConnect not installed.")
            sys.exit(1)
            
        session = self.adapter.get_session()
        if not session:
            logger.critical("No active Kite session found in .kite_session. Cannot fetch historical data.")
            sys.exit(1)
            
        kite = KiteConnect(api_key=session["api_key"])
        kite.set_access_token(session["access_token"])
        return kite

    def run(self):
        logger.info("📊 EOD Auditor booting. Reconciling Paper Ledger for 15:20 MIS Square-Off...")
        
        conn = sqlite3.connect(MASTER_DB)
        conn.execute("PRAGMA journal_mode=WAL")
        cursor = conn.cursor()
        
        today = ist_trading_date().isoformat()
        cursor.execute(
            "SELECT trade_id, ticker, direction, entry_price, stop_loss, target, quantity "
            f"FROM {TRADES_TABLE} WHERE status='OPEN' AND trading_date = ?",
            (today,),
        )
        open_trades = cursor.fetchall()
        
        if not open_trades:
            logger.info("No open trades to reconcile for today.")
            conn.close()
            return

        unique_tickers = list(set([t[1] for t in open_trades]))
        logger.info(f"Found {len(open_trades)} open trades across {len(unique_tickers)} unique symbols.")
        
        # 1. Fetch exactly 15:20 closing prices
        exit_prices = {}
        target_time = pytz.timezone('Asia/Kolkata').localize(
            datetime.datetime.strptime(f"{today} 15:20:00", "%Y-%m-%d %H:%M:%S")
        )
        
        # We query 15:00 to 15:25 to ensure we catch the candle even if feed is truncated
        from_date = f"{today} 15:00:00"
        to_date = f"{today} 15:25:00"

        for ticker in unique_tickers:
            token = self.adapter.get_instrument_token(ticker)
            if not token:
                logger.error(f"Could not map {ticker} to an instrument token.")
                continue
                
            try:
                candles = self.kite.historical_data(
                    instrument_token=token,
                    from_date=from_date,
                    to_date=to_date,
                    interval="minute"
                )
                
                # Find the candle closest to or exactly at 15:20:00 without exceeding it
                best_candle = None
                for c in candles:
                    c_date = c['date']
                    if c_date <= target_time:
                        if best_candle is None or c_date > best_candle['date']:
                            best_candle = c
                            
                if best_candle:
                    exit_prices[ticker] = best_candle['close']
                    logger.info(f"Extracted 15:20 close for {ticker}: ₹{best_candle['close']} (Time matched: {best_candle['date']})")
                else:
                    logger.error(f"No historical candles found near 15:20 for {ticker}")
                    
            except Exception as e:
                logger.error(f"API Error fetching historical data for {ticker}: {e}")
                
            # Throttle to respect 3 req/sec limit
            time.sleep(0.5)

        # 2. Process Ledger Updates
        total_pnl = 0.0
        total_friction = 0.0
        best_trade = None
        worst_trade = None
        best_pnl = -999999
        worst_pnl = 999999
        
        closed_count = 0

        for trade in open_trades:
            tid, sym, direction, entry, sl, target, qty = trade
            
            if sym not in exit_prices:
                logger.warning(f"Skipping {tid} ({sym}) - No exit price resolved.")
                continue
                
            exit_price = exit_prices[sym]
            
            if direction == "BUY":
                gross = (exit_price - entry) * qty
            else:
                gross = (entry - exit_price) * qty

            from src.execution.paper_umpire import classify_instrument_ticker
            instrument_type = classify_instrument_ticker(sym)
            if instrument_type not in {"OPT", "FUT"}:
                logger.error("Unsupported EOD instrument type for %s: %s", sym, instrument_type)
                continue
            friction_data = TradingCalcy.calculate_fo_stt_and_friction(
                entry_price=entry,
                exit_price=exit_price,
                qty=qty,
                instrument_type=instrument_type,
                direction=direction,
            )
            charges = friction_data["total_friction"]
            net_pnl = gross - charges
            pnl_pct = (net_pnl / (entry * qty)) * 100
            
            # Update DB only if still OPEN (concurrency protection)
            exit_ts = utc_now_iso()
            cursor.execute(f"""
                UPDATE {TRADES_TABLE} 
                SET status='STRANDED_EOD', exit_timestamp=?, exit_price=?, pnl_rupees=?, pnl_pct=?, exit_reason='STRANDED_EOD'
                WHERE trade_id=? AND status='OPEN'
            """, (exit_ts, exit_price, net_pnl, pnl_pct, tid))
            
            if cursor.rowcount == 0:
                logger.info(f"⏭️ Skipping {tid} ({sym}): position was already closed concurrently by broker/wicket-keeper.")
                continue

            total_pnl += net_pnl
            total_friction += charges
            closed_count += 1
            
            if net_pnl > best_pnl:
                best_pnl = net_pnl
                best_trade = f"{sym} ({direction}) | Net: ₹{net_pnl:.2f}"
            if net_pnl < worst_pnl:
                worst_pnl = net_pnl
                worst_trade = f"{sym} ({direction}) | Net: ₹{net_pnl:.2f}"
                
            logger.info(f"✅ CLOSED {tid}: {sym} {direction} | Entry: {entry} | Exit: {exit_price} | Net: ₹{net_pnl:.2f}")

        conn.commit()
        conn.close()
        
        # 3. Generate Report
        report = (
            "==========================================================\n"
            f" 🚀 EOD AUDIT REPORT - {today} \n"
            "==========================================================\n"
            f" Trades Reconciled: {closed_count}\n"
            f" Total Statutory Friction Paid: ₹ {total_friction:.2f}\n"
            f" FINAL NET PNL: ₹ {total_pnl:.2f}\n"
            "----------------------------------------------------------\n"
            f" Best Trade : {best_trade if best_trade else 'N/A'}\n"
            f" Worst Trade: {worst_trade if worst_trade else 'N/A'}\n"
            "==========================================================\n"
        )
        
        logs_dir = Path(__file__).resolve().parent.parent.parent / "logs"
        logs_dir.mkdir(exist_ok=True)
        report_path = logs_dir / f"daily_pnl_{today.replace('-','')}.txt"
        
        with open(report_path, "w") as f:
            f.write(report)
            
        print("\n" + report)
        logger.info(f"Audit Complete. Report saved to {report_path}")

if __name__ == "__main__":
    auditor = EODAuditor()
    auditor.run()
