# Module Desk: High-Speed Telemetry, Freshness Guard & Statutory Fee Engine
`AiBasedTradingSystem/modules/desk/engine.py` | **Gate 1: Telemetry Freshness, Volatility & Collision Mutex**

---

## 1. System Role & Pipeline Context
`module_desk` is **Gate 1** of the autonomous Capital Hopper pipeline. It acts as the operational health and risk boundary, validating real-time market pulse, volatility conditions, and collision isolation before any technical or derivative gates execute.

```
[Candidate from Gate 0: module_varuma]
                 │
                 ▼
      ┌──────────────────────────────────────────┐
      │ Gate 1: modules/desk                     │
      │  1. /dev/shm Pulse Freshness (<15.0s)    │ ──► Fail-close on stale feed
      │  2. Volatility Floor & Ceiling Guard     │ ──► 10.5 <= India VIX <= 28.0
      │  3. Collision Mutex (Zero-Opposing)      │ ──► Read-only SQLite check
      │  4. Macro Tide Alignment                 │ ──► Lockout counter-trend unless >= 0.75
      │  5. Micro-Rupee Statutory Ledger         │ ──► Brokerage, STT, GST, Breakeven
      └──────────────────────────────────────────┘
                 │
                 ▼
      Passes to Gate 2: Coiled Ribbon Envelope (`module_coiled_ema`)
```

---

## 2. Core Mathematical Pillars & Invariants

### A. Sub-Second Pulse Freshness Guard
To protect capital from executing on stale quotes or network freezes, telemetry age is checked against epoch time:

$$\Delta t_{\text{pulse}} = t_{\text{now}} - t_{\text{pulse}}$$

* **Fail-Close Invariant:** $\Delta t_{\text{pulse}} \le 15.0\text{s}$.
* If $\Delta t_{\text{pulse}} > 15.0\text{s}$ or the pulse file is missing/unreadable $\implies$ **`STALE_PULSE_LOCKOUT`** (`permitted = False`).

### B. Volatility Floor & Ceiling Guard (India VIX)
Option buyers suffer immediate capital erosion if implied volatility is dead or excessively inflated:

* **Volatility Floor:** $\text{India VIX} < 10.5 \implies$ **`VIX_TOO_LOW_VETO`**.
  - In dead-volatility regimes, option theta decay outpaces gamma expansion; breakouts fail to produce option delta gains.
* **Volatility Ceiling:** $\text{India VIX} > 28.0 \implies$ **`VIX_TAIL_RISK_LOCKOUT`**.
  - Extreme event volatility exposes option buyers to catastrophic IV crush upon post-announcement mean reversion.
* **Viable Range:** $10.5 \le \text{India VIX} \le 28.0$ (`is_vix_viable = True`).

### C. Active Collision Mutex (Desk Independence)
Direct, read-only query to `smart_trading.db` (`positions` table):

$$\text{Symbol} \in \text{Open Desk Positions} \implies \textbf{`DESK_COLLISION_VETO`}$$

* AI Hopper never collides with Desk discretionary trades, opposing positions, or shared allocation limits.

### D. Macro Tide Dynamic Lockdown
Prevents fighting institutional market regime:

* If Macro Regime = **`BEARISH_LIQUIDATION`**:
  - PE Breakdowns are unconditionally permitted.
  - CE Breakouts are **vetoed** unless candidate conviction $\ge +0.75$ (e.g. mega-cap institutional cash accumulation like `ITC`).
* If Macro Regime = **`BULLISH_SQUEEZE`**:
  - CE Breakouts are unconditionally permitted.
  - PE Breakdowns are **vetoed** unless candidate conviction $\le -0.75$.

### E. Micro-Rupee Statutory Fee Schedule (Zerodha / NSE April 2026)
Exact calculation of all regulatory friction to prevent taking trades with negative mathematical expectancy:

$$\text{Brokerage} = ₹40.0 \quad (₹20\text{ entry} + ₹20\text{ exit})$$
$$\text{STT} = 0.1\% \times \text{Sell Turnover}$$
$$\text{Exchange Turnover Charges} = 0.0505\% \times (\text{Buy Turnover} + \text{Sell Turnover})$$
$$\text{SEBI Charges} = ₹10 \text{ per Crore} = 0.0001\% \times (\text{Buy Turnover} + \text{Sell Turnover})$$
$$\text{Stamp Duty} = 0.003\% \times \text{Buy Turnover}$$
$$\text{GST} = 18\% \times (\text{Brokerage} + \text{Exchange Charges} + \text{SEBI Charges})$$
$$\text{Total Friction } F = \text{Brokerage} + \text{STT} + \text{Exchange} + \text{SEBI} + \text{Stamp} + \text{GST}$$

$$\text{Breakeven Move} = \text{Entry} + \frac{F}{\text{Qty}}$$
$$\text{3x Friction Hurdle} = 3.0 \times \frac{F}{\text{Qty}}$$

---

## 3. Class Schema & API

```python
class DeskTelemetryEngine:
    def __init__(
        self,
        pulse_path: Optional[Path] = None,
        master_db_path: Optional[Path] = None,
        max_pulse_age_seconds: float = 15.0,
        min_vix: float = 10.5,
        max_vix: float = 28.0,
    ) -> None: ...

    def read_pulse(self, now_timestamp: Optional[float] = None) -> DeskPulse: ...
    def evaluate_permission(
        self,
        symbol: str,
        direction: str,
        candidate_conviction: float = 0.0,
        now_timestamp: Optional[float] = None,
    ) -> DeskPermissionResult: ...
    def calculate_friction(
        self,
        entry_price: float,
        exit_price: float,
        qty: int,
        direction: str = "BUY",
    ) -> FrictionEstimate: ...
```

---

## 4. Verification Test Matrix
Verified by `stock_scanner/tests/test_module_desk.py` (7/7 passing):
1. `test_read_pulse_fresh`: Verifies age calculation and `NORMAL_EXPANSION` classification.
2. `test_read_pulse_stale_fail_close`: Confirms age $> 15.0\text{s}$ fails close with `STALE_PULSE_LOCKOUT`.
3. `test_missing_pulse_file_failsafe`: Missing file returns `is_fresh=False` and blocks trade.
4. `test_vix_floor_and_ceiling_veto`: Validates VIX $< 10.5$ and VIX $> 28.0$ fail-close vetoes.
5. `test_desk_collision_mutex`: Active desk symbols are blocked while unheld symbols pass.
6. `test_macro_tide_alignment`: Enforces regime bias restrictions and high-conviction overrides.
7. `test_exact_friction_ledger_math`: Audits STT, GST, Exchange, SEBI, and Stamp Duty down to ₹0.01.
