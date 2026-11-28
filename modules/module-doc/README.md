# Capital Hopper Autonomous Modules Architecture
`AiBasedTradingSystem/modules/` | **Machine-First Multi-Gate Execution Core**

This directory contains the decoupled, institutional-grade quantitative engines powering the autonomous Capital Hopper trading system. Each module transforms manual retail trading heuristics into sub-millisecond, mathematical, machine-first decision gates.

---

## Autonomous Pipeline Gate Map

```
   [09:07 AM Pre-Open & EOD Bhavcopy]
                 │
                 ▼
      ┌───────────────────────┐
      │ Gate 0: module_varuma │ ──► Target Selection (CE / PE Hopper Pools)
      └───────────────────────┘
                 │
                 ▼
      ┌───────────────────────┐
      │ Gate 1: module_desk   │ ──► Desk Pulse Freshness (<15s), Volatility Floor, Macro Tide
      └───────────────────────┘
                 │
                 ▼
      ┌───────────────────────────┐
      │ Gate 2: module_coiled_ema │ ──► Absolute 9/20/40 Envelope (<= 0.35 ATR) & Fan Slope
      └───────────────────────────┘
                 │
                 ▼
      ┌───────────────────────────┐
      │ Gate 3: module_sensibull  │ ──► 4x2 Dealer Matrix, Residual De-confounding & Headroom
      └───────────────────────────┘
                 │
                 ▼
      ┌───────────────────────────────┐
      │ Gate 4: module_execution (Trg)│ ──► Synthetic Spot Ceiling/Floor Breakout Execution
      └───────────────────────────────┘
                 │
                 ▼
      ┌───────────────────────────────┐
      │ Gate 5: module_execution (Pos)│ ──► +15% Trail, +25% Book Half, +35% Close, E-4 Delivery Exit
      └───────────────────────────────┘
```

---

## Module Documentation Matrix

| Module | Gate | Core Responsibility | Key Math / Invariants | Doc Link | Status |
|---|---|---|---|---|---|
| [`module_varuma.py`](../module_varuma.py) | **Gate 0** | Pre-market delivery & ATO imbalance filtering | Turn $\ge ₹15\text{Cr}$, ATO $\ge ₹0.50\text{Cr}$, Liquidation Inverter | [MODULE_VARUMA.md](MODULE_VARUMA.md) | **Production Ready** (9/9 tests) |
| [`module_desk.py`](../module_desk.py) | **Gate 1** | Shared memory `/dev/shm` pulse & Ledger | Pulse age $< 15.0\text{s}$, VIX tide, Zerodha micro-rupee fees | [MODULE_DESK.md](MODULE_DESK.md) | **Production Ready** (7/7 tests) |
| [`module_coiled_ema.py`](../module_coiled_ema.py) | **Gate 2** | Direction-agnostic ribbon compression & fan slope | Ribbon $\le 0.35\text{ ATR}$, $Z_{\text{VWAP}} \le 1.20$, $\frac{d\text{EMA}}{dt}$ | [MODULE_COILED_EMA.md](MODULE_COILED_EMA.md) | **Production Ready** (5/5 tests) |
| [`module_sensibull.py`](../module_sensibull.py) | **Gate 3** | Option surface, residual de-confounding, walls | $\Delta P - \Delta\cdot\Delta S$, Headroom $\ge 0.80\text{ ATR}$, DTE pin | [MODULE_SENSIBULL.md](MODULE_SENSIBULL.md) | **Production Ready** (5/5 tests) |
| [`module_execution.py`](../module_execution.py) | **Gates 4 & 5** | Synthetic spot trigger & ratchet lifecycle | Zero option slippage, $+15\%/+25\%/+35\%$ ratchet, E-4 physical exit | [MODULE_EXECUTION.md](MODULE_EXECUTION.md) | **Production Ready** (9/9 tests) |

---

## Test Verification
Run full test suite across all modules:
```bash
pytest stock_scanner/tests/ -v
```
Currently **54/54 passing** tests.
