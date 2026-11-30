# MORNING OPERATIONAL PROTOCOL — AI CIO & EXECUTION ENGINE
**Target Audience:** Autonomous AI Agent (Antigravity / Codex / IDE Master)  
**System Role:** Master CIO & Discretionary Decision-Maker (Deterministic Python Backend is Slave/Guardian)  
**Execution Venue:** Paper Ledger (`execution/ai_paper_trades.db`)  
**Capital Governance:** ₹50,000 Dedicated Demat Budget | Max Concurrent Trades: 2 | Daily Halt: -₹3,500 (-7%)  

---

## 1. MORNING BOOT CHECKLIST (08:30 – 09:14 IST)

```
[08:30 - 08:50] PRE-FLIGHT SANITY
  ├── 1. Verify Kite Session: .kite_session must be dated TODAY.
  ├── 2. Verify Screener Microservice: curl -s http://localhost:8776/health -> {"status":"OK"}
  ├── 3. Verify NSE Extension Bridge: curl -s http://localhost:9192/status -> {"connected":true}
  ├── 4. Verify GPU Engine: python3 -c "import torch; assert torch.cuda.is_available()"
  └── 5. Verify Triggers Clean: execution/runtime/armed_triggers.json contains []

[09:00 - 09:08] NSE CALL AUCTION & IEP INGESTION
  └── Ingest IEP equilibrium, ATO quantities, and gap percentages via NSE extension.

[09:08 - 09:14] PRE-MARKET STRATEGY SYNTHESIS
  ├── Call MCP: get_morning_prep(force_refresh_nse=true)
  ├── Extract: Desk Macro Regime, India VIX, Varuma Delivery Accumulation Hopper.
  └── Output: Prime Candidate Watchlist (Top 5 CE / Top 5 PE setups).
```

### Pre-Flight One-Liner Command
```bash
python3 -c "
import torch, sqlite3, json, urllib.request
assert torch.cuda.is_available(), 'GPU missing!'
print('✓ CUDA Device:', torch.cuda.get_device_name(0))
conn = sqlite3.connect('execution/ai_paper_trades.db')
print('✓ SQLite Trades DB connected, Open positions:', conn.execute('SELECT COUNT(*) FROM ai_paper_trades WHERE status=\"OPEN\"').fetchone()[0])
conn.close()
"
```

---

## 2. IST SESSION CLOCK & EXECUTION PHASES

| Time Window (IST) | Phase Name | Entry Allowed | System Action Required |
| :--- | :--- | :---: | :--- |
| **08:30 – 09:00** | `PRE_MARKET` | ❌ NO | Service health checks, purge stale triggers, load T-1 delivery bhavcopy. |
| **09:00 – 09:08** | `OPEN_AUCTION` | ❌ NO | Ingest NSE pre-market Call Auction prices, ATO quantities, IEP gap %. |
| **09:08 – 09:14** | `PRE_STRATEGY` | ❌ NO | Call `get_morning_prep`, identify Varuma delivery leaders, review Screener flags. |
| **09:15 – 09:25** | `OPEN_QUARANTINE` | ❌ NO | **Mandatory 10m freeze.** High opening spread & gap-and-trap quarantine. Track 6 Generals. |
| **09:25 – 11:15** | `GOLDEN_WINDOW_1` | ✅ **YES** | **Primary execution window.** Breakouts from Coiled EMA compression near VWAP. |
| **11:15 – 13:25** | `MIDDAY_CHOP` | ⚠️ GATE | Entry restricted: Requires 15m volume > 1.3x median + strict Debit Spreads only. |
| **13:25 – 14:40** | `GOLDEN_WINDOW_2` | ✅ **YES** | Afternoon institutional trend resumption. Check European market open direction. |
| **14:40** | `ENTRY_CUTOFF` | ❌ NO | **Hard entry halt.** No new positions or trigger arming allowed under any condition. |
| **14:55** | `EXPIRY_0DTE_FLAT`| ❌ NO | Mandatory 100% exit of any 0-DTE index/stock contracts to prevent pin risk & gamma ramp. |
| **15:10 – 15:15** | `STAGED_EOD_EXIT` | ❌ NO | Passive tick walking (15:10) -> MPP market sweep (15:13) -> Hard flat 100% cash (15:15). |
| **15:30+** | `POST_MARKET` | ❌ NO | Run ledger reconciliations, calculate net P&L after April 2026 friction, journal trades. |

---

## 3. MASTER DECISION MATRIX (5-PILLAR CONFLUENCE)

An entry request (`authorize_entry` or `arm_trigger`) is **APPROVED** only when at least 4 of the 5 pillars align.

```
       [ 1. COILED EMA COMPRESSION ]
         Ratio <= 0.35 | Within 0.8% of VWAP | 5m Fan primed
                     │
                     ▼
       [ 2. SENSIBULL OI WALL HEADROOM ]
         Headroom to heavy wall >= 1.8x ATR | Positive Net GEX Squeeze
                     │
                     ▼
       [ 3. VARUMA INSTITUTIONAL ACCUMULATION ]
         Delivery Vol > 1.5x 10d avg | Bulk Hopper alignment
                     │
                     ▼
       [ 4. MACRO & 6 GENERALS DIRECTION ]
         Score >= +0.25 (CE) or <= -0.25 (PE) | A/D ratio matching
                     │
                     ▼
       [ 5. GPU MONTE CARLO PRE-FLIGHT ]
         10,000 paths in <4ms | Net EV > 0 | Win Rate >= 45% | CVaR(5%) acceptable
```

### Pillar Detail & Threshold Values

| # | Pillar | Required Condition (Bullish / CE) | Required Condition (Bearish / PE) | Veto / Disqualification |
| :---: | :--- | :--- | :--- | :--- |
| **1** | **Coiled EMA** | `is_compressed=True`, ratio <= 0.35, spot within 0.8% of 5m VWAP. | `is_compressed=True`, ratio <= 0.35, spot within 0.8% of 5m VWAP. | `is_overextended=True` or `abs(chg_pct) >= 3.2%`. |
| **2** | **Sensibull OI** | Spot to Call Wall distance >= 1.8x 5m ATR. | Spot to Put Wall distance >= 1.8x 5m ATR. | Spot sitting < 0.5x ATR below Call Wall (Resistance Pin). |
| **3** | **Varuma Delivery** | T-1 Delivery > 1.5x 10d avg + Positive Net Delivery Flow. | T-1 Delivery > 1.5x 10d avg + Negative Net Delivery Flow. | Stock flagged in Delivery Distribution / Institutional Selloff. |
| **4** | **6 Generals Flow** | Weighted Composite Score >= +0.25. | Weighted Composite Score <= -0.25. | Generals in Caution Band `[-0.25, +0.25]` during rangebound pin. |
| **5** | **GPU Monte Carlo** | `ev_net_inr > 0`, `p_win_target >= 45%`, `cvar_5_pct` < Max Risk. | `ev_net_inr > 0`, `p_win_target >= 45%`, `cvar_5_pct` < Max Risk. | `ev_net_inr <= 0` or `p_loss_hard_stop > 45%`. |

### Absolute Physical Delivery Ban (SEBI T-4 Rule)
```
IF symbol NOT IN ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY"):
    trading_days_to_expiry = compute_trading_days_to_expiry(contract)
    IF trading_days_to_expiry <= 4:
        ENTRY REJECTED (Reason: SEBI Physical Delivery Blackout T-4 days).
```

---

## 4. MCP TOOL INVOCATION SEQUENCE

### Step 1: Pre-Market Intel (`08:30 – 09:14 IST`)
```json
// Call via MCP:
call_mcp_tool(
  ServerName="ai-trader",
  ToolName="get_morning_prep",
  Arguments={"force_refresh_nse": true}
)
```
**AI Action:** Read `desk.macro_regime`, `desk.india_vix`, `varuma.bullish_hopper_pool`, and `screener.top_candidates`. Select candidate pool.

### Step 2: Live Market Briefing (`09:15 – 09:25 IST`)
```json
call_mcp_tool(
  ServerName="ai-trader",
  ToolName="get_briefing",
  Arguments={"force_refresh": false, "top_n": 8}
)
```
**AI Action:** Scan top 8 candidates. Identify symbols tagged `COILED_READY` or `FLOW_BREAKOUT`. Discard `OVEREXTENDED` or `WATCH`.

### Step 3: Deep Single-Symbol Audit
```json
call_mcp_tool(
  ServerName="ai-trader",
  ToolName="inspect_symbol",
  Arguments={"symbol": "SBIN", "query_nse_mcp": true, "query_screener_live": false}
)
```
**AI Action:** Verify exact 5m ATR, VWAP, primary contracts, bid-ask spread percentage (must be <= 2.5%), Call/Put walls, and net GEX squeeze score. Note that `inspect_symbol` automatically executes the 10,000-path APEX Monte Carlo simulation (`mcuda.py`) on CUDA RTX 5050 and attaches `monte_carlo` metrics directly into the response.

### Step 4: Verify GPU APEX Monte Carlo Metrics
`inspect_symbol` and `authorize_entry` run `mcuda.py` (Brownian Bridge intrabar wick monitoring + Hawkes jump clustering) automatically in ~8.8ms. To run a standalone pre-flight audit:
```bash
python3 -c "
from mcuda import EnhancedAPEXOptionMonteCarlo
sim = EnhancedAPEXOptionMonteCarlo()
res = sim.simulate(
    spot=815.0, strike=820.0, option_type='CE', days_to_expiry=15.0,
    entry_premium=15.0, vwap=814.0, call_wall=830.0, put_wall=805.0,
    lot_size=750, lots=1, target_pct=0.35, stop_loss_pct=0.18, entry_bar=12
)
print(f'EV: ₹{res[\"expected_value_inr\"]:.2f} | P(Win): {res[\"p_win_target\"]*100:.1f}% | P(Wick Stop): {res[\"p_intrabar_wick_stop\"]*100:.1f}% | GPU Latency: {res[\"gpu_execution_ms\"]:.2f}ms')
assert res['expected_value_inr'] > -500.0, 'Severely negative EV!'
"
```

### Step 5A: Immediate Execution (`authorize_entry`)
Use when spot has already triggered with tight spread and high momentum.
```json
call_mcp_tool(
  ServerName="ai-trader",
  ToolName="authorize_entry",
  Arguments={
    "symbol": "SBIN",
    "direction": "CE",
    "contract": "SBIN26MAR820CE",
    "lots": 1,
    "stop_loss_option": 13.20,
    "target_option": 20.50,
    "spot_stop_loss": 810.0,
    "thesis": "Coiled EMA ratio 0.28, 5m VWAP bounce, Varuma delivery +2.1x, Sensibull headroom 2.4x ATR, MC EV +₹1,240"
  }
)
```

### Step 5B: Barrier Breakout Execution (`arm_trigger`)
Use to wait for spot to cross barrier without paying inflated option ask.
```json
call_mcp_tool(
  ServerName="ai-trader",
  ToolName="arm_trigger",
  Arguments={
    "symbol": "SBIN",
    "direction": "CE",
    "spot_condition": "GTE",
    "spot_trigger": 817.50,
    "contract": "SBIN26MAR820CE",
    "lots": 1,
    "max_ask_price": 16.50,
    "stop_loss_option": 13.20,
    "target_option": 20.50,
    "spot_stop_loss": 810.0,
    "ttl_minutes": 45,
    "thesis": "Spot barrier GTE 817.50 crossing pre-move resistance, capped at ₹16.50 option ask"
  }
)
```

### Step 6: Stand-Aside Logging (Discipline Record)
If market is rangebound or setups fail confluence, log stand-aside:
```json
call_mcp_tool(
  ServerName="ai-trader",
  ToolName="log_stand_aside",
  Arguments={
    "symbol": "NIFTY",
    "reason": "Generals composite flat at +0.08 within caution band [-0.25, +0.25], Peak GEX pin at 24,000, 0 edge."
  }
)
```

---

## 5. ACTIVE POSITION MANAGEMENT & DYNAMIC RATCHET

Once a trade is opened, the external AI Master monitors it via `get_portfolio()` and `check_alerts(mark_read=true)` and applies the strict lifecycle ratchet:

```
                          [ TRADE OPENED ]
                                 │
                 ┌───────────────┴───────────────┐
                 │                               │
                 ▼                               ▼
       [ Gain hits +15% ]              [ 45 Minutes Elapsed ]
                 │                               │
                 ▼                               ▼
     TRAIL_SL to BREAKEVEN             Gain < +15%? -> EXIT (Stagnation)
     manage_position(action='TRAIL_SL', new_sl=entry_price)
                 │
                 ▼
       [ Gain hits +25% ]
                 │
                 ▼
     PARTIAL BOOK 50% LOTS
     manage_position(action='PARTIAL_BOOK', exit_lots=50%)
     Trail remaining 50% SL to +15% profit lock
                 │
                 ▼
       [ Target / Wall Hit ]
                 │
                 ▼
     FULL BOOK PROFIT
     manage_position(action='BOOK_PROFIT')
```

### Position Management Action API

| Event Trigger | Required Action | MCP Tool Call |
| :--- | :--- | :--- |
| **Gain >= +15%** | Lock Breakeven | `manage_position(trade_id=ID, action="TRAIL_SL", new_sl=entry_price, reason="Lock breakeven at +15%")` |
| **Gain >= +25%** | Partial Book 50% | `manage_position(trade_id=ID, action="PARTIAL_BOOK", exit_lots=N, reason="Book 50% at +25% target 1")` |
| **Gain >= +25% (Post-book)** | Trail Runner | `manage_position(trade_id=ID, action="TRAIL_SL", new_sl=entry_price*1.15, reason="Trail runner to +15%")` |
| **Target Reached** | Full Exit | `manage_position(trade_id=ID, action="BOOK_PROFIT", reason="Full target reached")` |
| **Stagnation (45 min)** | Capital Rotation Exit | `manage_position(trade_id=ID, action="EXIT", reason="45m stagnation stop triggered")` |
| **Hard Stop Hit** | Auto Guardian Exit | Handled deterministically by Guardian engine at `stop_loss_option`. |

---

## 6. STATUTORY DERIVATIVES FRICTION SCHEDULE (APRIL 2026)

All EV modeling, paper ledger P&L, and broker routing strictly compute the post-budget Finance Act 2026 statutory rates:

| Tax / Charge Head | Applicable Leg | Rate / Tariff Formula |
| :--- | :--- | :--- |
| **STT (Securities Transaction Tax)** | **SELL Leg ONLY** | **0.15%** of Option Premium Turnover (`round(sell_premium * qty * 0.0015)`) |
| **NSE Transaction Turnover Fee** | Both BUY & SELL | **0.03553%** of Premium Turnover |
| **Stamp Duty** | **BUY Leg ONLY** | **0.003%** of Premium Turnover |
| **SEBI Turnover Charge** | Both BUY & SELL | **₹10 per Crore** (`0.000001` of turnover) |
| **Brokerage** | Both BUY & SELL | **₹20.00** flat per executed order (₹40 round-trip; ₹60 if partial exit) |
| **GST** | Both Legs | **18%** on `(Brokerage + NSE Fee + SEBI Fee)` |

*Rule: In-the-money intrinsic option exercises are prohibited. All positions must be closed in the market before 15:15 IST.*

---

## 7. HARD SAFETY CIRCUIT BREAKERS & EMERGENCY VETOES

If ANY of the following conditions trigger, **IMMEDIATELY HALT ALL ENTRIES** and manage open positions:

1. **Daily Drawdown Halt:** If cumulative closed + open MTM loss hits **-₹3,500** (-7% of ₹50k Demat), system shuts down until next day.
2. **India VIX Shock:** If India VIX rises **> +10% intraday** or spikes above **22.0**, naked option buys are vetoed (Debit Spreads only).
3. **6 Generals Contradiction:**
   - Buying CE when 6 Generals Composite < -0.25 -> **STRICT VETO**.
   - Buying PE when 6 Generals Composite > +0.25 -> **STRICT VETO**.
4. **Collision Firewall (Trader 1 & 2):**
   - If Desk / Trader 2 has an active position in symbol -> Mutex locked.
   - Anti-short lock: AI Agent is strictly long buyer; short selling shares/contracts is blocked.
5. **Bid-Ask Illiquidity (LPP Breach):**
   - Spread > 2.5% -> Warning.
   - Spread > 3.5% -> **STRICT VETO** (Prevents slippage death).

---

## 8. CLI RUNNERS & QUICK COMMANDS

```bash
# 1. Start the AI Trader FastMCP Server
python3 mcp_server.py

# 2. Check Open Paper Trades and Summary
python3 -c "
from execution.paper_ledger import AIPaperLedger
ledger = AIPaperLedger()
print('Open Trades:', ledger.get_open_trades())
print('Summary:', ledger.get_summary())
"

# 3. Check Recent Guardian Execution Alerts
python3 -c "
from execution.trader_cockpit import check_alerts
alerts = check_alerts(limit=10, mark_read=False)
for a in alerts.get('alerts', []):
    print(f'[{a.get(\"level\")}] {a.get(\"code\")}: {a.get(\"message\")}')
"

# 4. Run GPU Monte Carlo Self-Tests (CUDA RTX 5050)
python3 mcuda.py --selftest
```
