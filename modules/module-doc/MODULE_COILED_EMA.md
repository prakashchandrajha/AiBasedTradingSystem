# Module Coiled EMA: Direction-Agnostic Ribbon Envelope & Slope Fan Opening Engine
`AiBasedTradingSystem/modules/module_coiled_ema.py` | **Gate 2: Volatility Compression & Energy Coil Sensor**

---

## 1. System Role & Pipeline Context
`module_coiled_ema` is **Gate 2** of the autonomous Capital Hopper pipeline. It continuously monitors 5-minute OHLCV candles to detect low-volatility structural energy compression (coiled spring) before an institutional volatility expansion.

```
[Candidate from Gate 0/1]
              │
              ▼
   ┌──────────────────────────────────────────┐
   │ Gate 2: module_coiled_ema                │
   │  1. Direction-Agnostic Ribbon Envelope   │ ──► Width <= 0.35 ATR
   │  2. VWAP Z-Score Confinement             │ ──► Z_VWAP <= 1.20 ATR
   │  3. Angular Slope Sensors (dEMA/dt)      │ ──► Fan opening alignment
   │  4. Synthetic Gate 4 Barriers            │ ──► Ceiling / Floor boundaries
   └──────────────────────────────────────────┘
              │
              ▼
   Passes to Gate 3: Option Chain & Dealer Matrix (`module_sensibull`)
```

---

## 2. Core Mathematical Architecture

### A. Direction-Agnostic Absolute Ribbon Envelope
Retail indicators treat EMA crossovers (9 over 20 over 40) as lagging trend signals. In high-frequency quant execution, crossovers lag the initial explosive move by 3 to 7 bars. Gate 2 instead measures **compression energy** regardless of directional ordering:

$$\text{Envelope Width } W = \max(\text{EMA}_9, \text{EMA}_{20}, \text{EMA}_{40}) - \min(\text{EMA}_9, \text{EMA}_{20}, \text{EMA}_{40})$$

$$W_{\text{normalized}} = \frac{W}{\max(\text{ATR}_{14}, 0.001 \times \text{Spot})}$$

* **Coil Invariant:** $W_{\text{normalized}} \le 0.35\text{ ATR}$.
* When $W_{\text{normalized}} \le 0.35$, all three moving averages converge into a single narrow band. The market is coiled in low volatility equilibrium.
* Once $W_{\text{normalized}} > 0.35$, the ribbon is scattered/uncoiled. Entry is rejected.

### B. Climax Overextension Veto (VWAP Z-Score Confinement)
Prevents chasing exhaustion spikes far from institutional mean cost:

$$Z_{\text{VWAP}} = \frac{|\text{Spot} - \text{VWAP}|}{\max(\text{ATR}_{14}, 0.001 \times \text{Spot})}$$

* **Hard Veto Rule:** $Z_{\text{VWAP}} > 1.20\text{ ATR} \implies$ **REJECT ENTRY**.
* If price has already moved $> 1.20\text{ ATR}$ from VWAP, the probability of mean reversion or pullback into the ribbon is high.

### C. Slope Fan Opening Sensors ($\frac{d\text{EMA}}{dt}$)
Evaluates the derivative / angular velocity of each ribbon component over the latest 5-minute bar:

$$\text{slope}_k = \text{EMA}_k[t] - \text{EMA}_k[t-1], \quad k \in \{9, 20, 40\}$$

* **Bullish Fan Opening:**
  $$\text{slope}_9 > \text{slope}_{20} > \text{slope}_{40} \quad \text{and} \quad \text{slope}_9 > 0$$
* **Bearish Fan Opening:**
  $$\text{slope}_9 < \text{slope}_{20} < \text{slope}_{40} \quad \text{and} \quad \text{slope}_9 < 0$$
* Captures the precise kinetic impulse where the fastest average accelerates away from the slower baselines.

### D. Synthetic Gate 4 Barrier Generation
Derives the strict breakout boundaries required for synthetic spot trigger execution:

$$\text{spot\_ceiling} = \max(\text{EMA}_9, \text{EMA}_{20}, \text{EMA}_{40}) + \text{tick\_size}$$

$$\text{spot\_floor} = \min(\text{EMA}_9, \text{EMA}_{20}, \text{EMA}_{40}) - \text{tick\_size}$$

* If Gate 0 conviction is Bullish ($> 0$), order trigger is: $\text{Spot} \ge \text{spot\_ceiling}$.
* If Gate 0 conviction is Bearish ($< 0$), order trigger is: $\text{Spot} \le \text{spot\_floor}$.

---

## 3. Class Schema & API

```python
class CoiledEmaEngine:
    MAX_RIBBON_WIDTH_ATR: float = 0.35  # Equilibrium threshold
    MAX_Z_VWAP: float = 1.20            # Climax overextension limit
    MIN_BARS_REQUIRED: int = 42         # Minimum 5m bars needed

    def evaluate(
        self,
        symbol: str,
        bars: List[CandleBar],
        tick_size: float = 0.05
    ) -> Optional[CoiledEmaEvaluation]
```

### Output Evaluation Model:
```python
@dataclass
class CoiledEmaEvaluation:
    symbol: str
    spot_price: float
    ema_9: float
    ema_20: float
    ema_40: float
    vwap: float
    z_vwap: float
    atr_5m: float
    ribbon_width_pts: float
    ribbon_width_atr: float
    slope_9: float
    slope_20: float
    slope_40: float
    is_compressed: bool
    is_overextended: bool
    is_fan_opening_bullish: bool
    is_fan_opening_bearish: bool
    spot_ceiling: float
    spot_floor: float
    is_ready_for_trigger: bool
    reasons: List[str]
```

---

## 4. Verification Test Matrix
Verified by `stock_scanner/tests/test_module_coiled_ema.py` (5/5 passing):
1. `test_calculate_ema_series`: Verifies exact multiplier weighting: $\alpha = \frac{2}{N+1}$.
2. `test_coiled_compression_detection`: Confirms tight consolidation correctly triggers `is_compressed=True` and `is_ready_for_trigger=True`.
3. `test_scattered_fan_rejection`: Confirms uncoiled / scattered ribbon $> 0.35\text{ ATR}$ fails-close.
4. `test_fan_opening_breakout`: Validates slope derivative acceleration ($\text{slope}_9 > \text{slope}_{20} > \text{slope}_{40} > 0$).
5. `test_insufficient_bars_failsafe`: Validates $< 42$ bars gracefully returns `None`.
