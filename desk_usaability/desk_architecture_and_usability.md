# Desk Usability & Zero-HTTP Physics Architecture

This specification defines how the AI Trader taps into **100% of the quantitative physics of `SmartTrading/desk`** with **zero slow HTTP 9192 calls, zero desk trading opinions, and zero process coupling**.

---

## 1. What We Throw Away Completely (0% Interest)

- ❌ **Drop HTTP Port `9192` (`desk_server.py`) completely:** No `/health`, no `/macro_state`, no `/positions`, no `/signals`, no `/candles`. It is slow human-UI HTTP.
- ❌ **Ignore `desk`'s performance & trade decisions:** Zero interest in `desk`'s P&L, win rate, `VETO`, `STAND_ASIDE`, `permitted_side`, or `sizing_lots`.

---

## 2. What We Extract (Maximum Potential, Pure Physics, <1ms Speed)

`desk` already consumes C-kernel accelerated computations and Kite ticks. We tap its raw high-speed data pipes passively:

| Source Channel | What We Extract (Pure Physics Only) | Transport / Speed | Why It Makes Us a Better Trader |
| :--- | :--- | :--- | :--- |
| **1. RAM Cache** (`/dev/shm/smart_trading/ltp_cache.db`) | Live `last_price`, `previous_close`, `last_update`, and **full 5-level `depth_buy` / `depth_sell`** for **all 51+ streams** (NIFTY Spot/Fut, BANKNIFTY, INDIA VIX, CRUDEOIL, USDINR, active option strikes). | **MMAP Read-Only SQLite** (`< 0.5 ms`) | Instant Macro Tide + Futures Basis + full Index Option order books in microseconds, zero Kite API calls. |
| **2. Live Tick Firehose** (`ZMQ 9897` & `9898`) | Sub-second tick updates (LTP, OI, Volume, Depth) on Index Futures & Priority Options. | **Passive ZMQ SUB** | Builds exact 15-min price/spread/depth trajectories (`path_15m`) and captures real-time tape velocity. |
| **3. Scanner Physics Stream** (`ZMQ 9899`) | Strips desk's trade opinion; extracts ONLY raw flow metrics: **`hawkes_intensity`, `ofi_z`, `quote_bid`, `quote_ask`, `quote_spread`, `delta`, `gamma`**. | **Passive ZMQ SUB** | Reuses desk's Hawkes intensity & order-flow math without running duplicate computations. |
| **4. Flow Journal Tail** (`decision_journal/*.jsonl`) | Strips `action`/`VETO`; tails ONLY **`fut_ofi_z`, `aggressor_imb_z` (Lee-Ready buyer/seller aggression), `oi_delta_z`, `underlying_vwap`, `velocity_persistence`**. | **Incremental byte-offset file tail** | Indicates whether aggressive buyers are lifting asks or sellers are hitting bids on Index Futures. |
| **5. Macro Math File** (`frontier_policy.json`) | Strips `permitted_side`/`thesis`; extracts ONLY **`z_vecm` (NIFTY–BANKNIFTY cointegration divergence), `dist_open_bps`, `dist_vwap_bps`, `expected_drift_pts`**. | **mtime-cached JSON read** | Quantifies mathematically if NIFTY and BANKNIFTY are diverging or aligned. |
| **6. Morning & Stock Intelligence** (`desk/data/by_date/...`) | • `nse/premarket.json` (49 Nifty stocks pre-open)<br>• `inputs/morning_intel.json` (GIFT Nifty gap)<br>• `nse/institutional_intel.json` (2,782 stocks Delivery %, T-1 FII/Client/Pro OI, F&O Ban)<br>• `screener/screener_intelligence.json` (Earnings/debt flags)<br>• `daily_regime.json` (Expiry DTE) | **Read on startup / file change** | Powers Stock F&O trading directly (pre-open gaps, delivery accumulation, F&O ban) with zero duplicate scraping. |
| **7. Collision Lock** (`smart_trading.db`) | `SELECT ticker FROM paper_trades/live_trades WHERE status='OPEN'`. | **Read-Only SQLite** (`< 0.3 ms`, zero HTTP) | Safety mutex only—zero PnL reading. |

---

## 3. Exact Clean HUD Format Produced

[`desk_reader.py`](file:///home/vvd/prakash/AiBasedTradingSystem/desk_usaability/desk_reader.py) synthesizes all channels in RAM into a single ultra-compact, high-signal JSON block:

```json
{
  "freshness": { "shm_age_sec": 0.3, "zmq_connected": true, "collision_symbols": [] },
  "macro_tide": {
    "NIFTY": {
      "spot": 25900.8, "fut": 25942.0, "basis": 41.2, "chg_pct": -0.32, "vwap_bps": 19.62,
      "path_15m": [25930.0, 25922.5, 25915.0, 25908.2, 25900.8],
      "fut_ofi_z": -2.10, "aggressor_imb_z": -1.85, "velocity_persistence": 0.44, "z_vecm_bnf": 0.00037
    },
    "BANKNIFTY": {
      "spot": 62140.0, "chg_pct": 0.18, "vwap_bps": 14.2,
      "path_15m": [62040, 62080, 62110, 62125, 62140]
    },
    "INDIA_VIX": { "ltp": 13.85, "chg_pct": 2.40, "path_15m": [13.50, 13.62, 13.71, 13.80, 13.85] },
    "CRUDEOIL":  { "chg_pct": 0.40 },
    "USDINR":    { "chg_pct": 0.05 }
  },
  "index_flow_bursts_5m": [
    { "ts": "10:14:22", "symbol": "NIFTY26D0125900PE", "bid": 195.15, "ask": 195.60, "spread_pct": 0.23, "ofi_z": 5.46, "hawkes": 3.40 }
  ],
  "index_book_ram": {
    "NIFTY26D0125900CE": { "ltp": 195.6, "bid": 195.15, "ask": 195.60, "bid_qty_5l": 1820, "ask_qty_5l": 2140 },
    "NIFTY26D0125900PE": { "ltp": 162.4, "bid": 162.10, "ask": 162.45, "bid_qty_5l": 2400, "ask_qty_5l": 1950 }
  },
  "morning_and_stock_intel": {
    "fresh": true, "gift_gap_pct": -0.17, "fii_net_fut": -88469, "fno_ban": ["APLAPOLLO", "MANAPPURAM"],
    "preopen_gappers": [{ "sym": "HINDALCO", "gap_pct": 1.37 }, { "sym": "JSWSTEEL", "gap_pct": 0.92 }],
    "delivery_map": { "HAL": { "deliv_pct": 64.2, "tag": "INSTITUTIONAL_ACCUMULATION" } }
  }
}
```

---

## 4. How Any Agent Calls It

From Python:

```python
from desk_usaability.desk_reader import DeskReader

reader = DeskReader()
hud = reader.get_unified_hud()  # Executes in < 1 ms
```
