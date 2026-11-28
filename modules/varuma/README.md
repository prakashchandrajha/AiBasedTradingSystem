# Module Varuma: Machine-First Institutional Pre-Market Engine
`AiBasedTradingSystem/modules/module_varuma.py` | **Gate 0: Target Selector**

---

## 1. System Role & Pipeline Context
`module_varuma` is **Gate 0** of the autonomous Capital Hopper pipeline. It runs prior to the 09:15 AM IST opening bell (09:07:05 AM – 09:11:00 AM) to select the daily 3–5 high-conviction candidate stocks for RAM streaming (`/dev/shm`).

```
[09:07 AM Pre-Open & EOD Bhavcopy]
              │
              ▼
   ┌───────────────────────┐
   │ Gate 0: module_varuma │ ──► Outputs AutonomousHopperSpec (CE / PE Pools)
   └───────────────────────┘
              │
              ▼
   ┌───────────────────────┐
   │ Gate 1: Desk RAM Tide │ ──► Freshness Guard (<15s) & Toxic Flow Sweep
   └───────────────────────┘
              │
              ▼
   ┌───────────────────────┐
   │ Gate 2: Coiled Ribbon │ ──► Absolute 9/20/40 EMA Envelope (<= 0.35 ATR)
   └───────────────────────┘
              │
              ▼
   ┌───────────────────────┐
   │ Gate 3: Dealer Matrix │ ──► Sensibull 4x2 Dealer Positioning & Wall Headroom
   └───────────────────────┘
              │
              ▼
   ┌───────────────────────┐
   │ Gate 4: Synthetic Trg │ ──► Spot Ceiling/Floor Breakout -> BaseExecutionBroker
   └───────────────────────┘
              │
              ▼
   ┌───────────────────────┐
   │ Gate 5: Order Ratchet │ ──► +15% Trail, +25% Book 50%, +35% Close, E-4 Delivery Exit
   └───────────────────────┘
```

---

## 2. Core Differences from Human "Varuma"

| Feature | Human / Retail "Varuma" | Machine `module_varuma` |
|---|---|---|
| **Delivery %** | Sorts raw delivery %; gets blinded by illiquid pennies (e.g. ₹0.16 stock with 95% delivery). | Enforces **Institutional Deliverable Turnover Floor** ($\ge ₹15\text{ Cr}$) + F&O derivatives eligibility. |
| **Pre-Market Ingestion** | Manual visual check on NSE website at 09:08 AM. | Directly ingests locked 09:07 AM Pre-Open Call Auction books (`premarket.json`). |
| **Order Depth** | Looks only at IEP price. | Calculates **ATO Imbalance Ratio** + **ATO Rupee Value Floor** ($\ge ₹0.50\text{ Cr}$) to kill retail noise. |
| **Distribution Dumps** | Sees high delivery on falling stock and buys the "dip" (retail trap). | **Liquidation Inverter:** Negative gap + ATO sell lock $\implies$ **`INSTITUTIONAL_SHORT_BUILDUP`** (Score `-1.00`, routed to PE hopper). |
| **Macro Alignment** | Trades against market tide. | **Locked to Desk Macro Tide:** Under `BEARISH_LIQUIDATION`, primary capital is 100% locked to PE breakdowns. |
| **Regulatory Gate** | Often trades banned stocks. | **Automatic memory scrub** against `fno_ban_list` (`fo_secban.csv`). |
| **Exchange Connectivity** | Brittle HTML scrapers (403 Akamai blocks). | **Direct Official NSE MCP Client** (`https://mcp.nseindia.in`). |

---

## 3. Mathematical Formulas & Scoring Rules

### A. Institutional Deliverable Turnover
$$\text{deliv\_val\_cr} = \frac{\text{deliverable\_qty} \times \text{close\_price}}{10,000,000}$$
* $\text{deliv\_val\_cr} < 15.0\text{ Cr} \implies$ **Reject** (illiquid/retail counters eliminated).
* $\ge 500.0\text{ Cr} \implies +0.20$ score (Mega-cap institutional weight).
* $\ge 100.0\text{ Cr} \implies +0.12$ to $+0.15$ score.

### B. Pre-Open Order Imbalance (ATO)
$$\text{ATO}_{\text{imb}} = \frac{\text{ATO\_Buy\_Qty} - \text{ATO\_Sell\_Qty}}{\max(1, \text{ATO\_Buy\_Qty} + \text{ATO\_Sell\_Qty})}, \quad \text{ATO}_{\text{imb}} \in [-1.0, 1.0]$$
$$\text{ato\_val\_cr} = \frac{(\text{ATO\_Buy\_Qty} + \text{ATO\_Sell\_Qty}) \times \text{IEP}}{10,000,000}$$
* **Retail Dampening Rule:** If $\text{ato\_val\_cr} < 0.50\text{ Cr}$ (sub-institutional), $\text{ATO}_{\text{imb}} \leftarrow \text{ATO}_{\text{imb}} \times 0.25$.

### C. Gap Sweet-Spot & Exhaustion Penalty
$$\text{gap\_pct} = \frac{\text{IEP} - \text{Close}_{\text{prev}}}{\text{Close}_{\text{prev}}} \times 100$$
* **Coiled Sweet-Spot:** $0.2\% \le |\text{gap\_pct}| \le 2.2\% \implies +0.15$ score boost (coiled expansion fuel).
* **Runaway Exhaustion Gap:** $|\text{gap\_pct}| > 3.5\% \implies -0.35$ penalty (fade risk; retail FOMO trap).

### D. Liquidation Inversion (The Bearish Discovery Edge)
* If $\text{ATO}_{\text{imb}} \le -0.15$ and $\text{gap\_pct} \le 0.10$:
  - Baseline score: $-0.25$
  - Order flow contribution: $\text{ATO}_{\text{imb}} \times 0.35$ (negative)
  - Deliverable turnover on sell side: $\ge ₹500\text{ Cr} \implies -0.25$ (heavy fund liquidation)
  - State classification: **`INSTITUTIONAL_SHORT_BUILDUP`**
  - Result: Stocks like `INFY`, `TCS`, `AXISBANK` on Nov 27 receive score **`-1.00`** and populate the **`PE` Breakdown Hopper**.

---

## 4. Multi-Source Sourcing Hierarchy

```
Level 1: Local Daily Desk Cache (SmartTrading/data/by_date/<date>/nse/)
         ├─ premarket.json (09:07 AM Pre-open auction books)
         ├─ premarket_analysis.json (Macro regime & breadth)
         └─ institutional_intel.json (Cash delivery & F&O ban)
                           │ (if missing)
                           ▼
Level 2: Official Direct NSE MCP Server (mcp.nseindia.in)
         ├─ CM Live: https://mcp.nseindia.in/cmmkt/mcp (cm_get_stock_quote, cm_get_open_bell)
         └─ Bhavcopy: https://mcp.nseindia.in/bhavcopy/cm/mcp (get_52_week_high_low)
                           │ (if offline)
                           ▼
Level 3: Desk Chrome Extension Bridge (Port 9192)
         └─ background.js pulls with residential browser cookies -> localhost:9192/ingest_premarket
```

---

## 5. Data Contracts & Interfaces

### `VarumaCandidate`
```python
@dataclass
class VarumaCandidate:
    symbol: str
    close_price: float
    iep_price: float
    gap_pct: float
    deliverable_qty: int
    delivery_pct: float
    delivery_value_cr: float
    ato_buy_qty: int
    ato_sell_qty: int
    ato_imbalance: float
    ato_value_cr: float
    pre_open_volume: int
    in_fno_ban: bool
    delivery_quality: str         # INSTITUTIONAL_ACCUMULATION | HEALTHY_DELIVERY | SPECULATIVE_CHURN | NORMAL
    directional_bias: str         # BULLISH_ACCUMULATION | BEARISH_DISTRIBUTION | NEUTRAL
    fno_buildup_state: str        # INSTITUTIONAL_LONG_BUILDUP | INSTITUTIONAL_SHORT_BUILDUP | ABSORPTION_ACCUMULATION | EXHAUSTION_BREAKOUT | SPECULATIVE_CHURN
    conviction_score: float       # Float in [-1.00, +1.00]
    position_in_52w_range_pct: Optional[float] = None  # 0.0 to 100.0%
    fifty_two_week_high: Optional[float] = None
    fifty_two_week_low: Optional[float] = None
    reasons: List[str] = field(default_factory=list)
```

### `get_autonomous_hopper_spec()` Output Contract
```json
{
  "trading_date": "2026-11-27",
  "macro_regime": "BEARISH_LIQUIDATION",
  "macro_primary_bias": "PUT_BIAS",
  "macro_confidence": -0.45,
  "primary_direction": "PE",
  "primary_hopper_pool": [
    "BHARTIARTL",
    "INFY",
    "AXISBANK",
    "TCS",
    "HCLTECH"
  ],
  "counter_trend_hopper_pool": [
    "ITC"
  ],
  "thesis": "MACRO TIDE BEARISH_LIQUIDATION (PUT_BIAS): Primary capital deployed on PE Breakdowns (BHARTIARTL, INFY, AXISBANK, TCS, HCLTECH). Counter-trend CE permitted only for high-conviction accumulation (ITC)."
}
```

---

## 6. Official NSE MCP Client (`NseOfficialMcpClient`)
Built-in HTTP Streamable JSON-RPC client connecting natively to NSE:
* **No API Keys or Login Required.**
* **Protocol Version:** `2024-11-05` / `2025-11-25`.
* **Endpoints:**
  - `https://mcp.nseindia.in/cmmkt/mcp`
  - `https://mcp.nseindia.in/bhavcopy/cm/mcp`
* **Handshake Sequence:**
  1. `POST initialize` with `clientInfo: {"name": "AntigravityVaruma", "version": "1.0.0"}` $\rightarrow$ saves `Mcp-Session-Id`.
  2. `POST tools/call` with `Mcp-Session-Id` header passing tool arguments.

---

## 7. Real Market Baseline (2026-11-27 Data)

| Symbol | Bias | Buildup State | Score | Gap % | ATO Imb | ATO ₹Cr | 52W Pos | Outcome |
|---|---|---|---|---|---|---|---|---|
| **INFY** | `BEARISH_DISTRIBUTION` | `INSTITUTIONAL_SHORT_BUILDUP` | **`-1.00`** | -0.34% | **-98.4%** | ₹3.30 Cr | **22.9%** | Primary PE Target (52W Low Breakdown) |
| **AXISBANK** | `BEARISH_DISTRIBUTION` | `INSTITUTIONAL_SHORT_BUILDUP` | **`-1.00`** | -0.50% | **-90.6%** | ₹2.37 Cr | 74.5% | Primary PE Target |
| **TCS** | `BEARISH_DISTRIBUTION` | `INSTITUTIONAL_SHORT_BUILDUP` | **`-1.00`** | -0.39% | **-87.2%** | ₹2.39 Cr | 43.4% | Primary PE Target |
| **BHARTIARTL**| `BEARISH_DISTRIBUTION` | `INSTITUTIONAL_SHORT_BUILDUP` | **`-1.00`** | -0.64% | **-97.1%** | ₹1.82 Cr | 76.5% | Primary PE Target |
| **ITC** | `BULLISH_ACCUMULATION` | `INSTITUTIONAL_LONG_BUILDUP` | **`+0.76`** | +0.16% | **+96.6%** | ₹0.78 Cr | 81.2% | Only Permitted Counter-Trend CE |

---

## 8. CLI & Test Verification

```bash
# 1. Run Varuma Scan with MCP 52W channel enrichment
python3 AiBasedTradingSystem/modules/module_varuma.py --date 2026-11-27 --top 5 --mcp

# 2. Run Module Unit Tests
pytest AiBasedTradingSystem/stock_scanner/tests/test_module_varuma.py -v

# 3. Run Full Scanner Suite (21 tests)
pytest AiBasedTradingSystem/stock_scanner/tests/ -v
```
