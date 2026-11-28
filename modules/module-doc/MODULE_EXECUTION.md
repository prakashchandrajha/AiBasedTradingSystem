# Module Execution: Synthetic Spot Trigger, Ratchet Lifecycle & Delivery Guard
`AiBasedTradingSystem/modules/execution/engine.py` | **Gates 4 & 5: Execution Router & Order Lifecycle**

---

## 1. System Role & Pipeline Context
`module_execution` contains **Gate 4** (Synthetic Spot-Triggered Entry) and **Gate 5** (Profit Ratchet & Partial Exit Lifecycle) of the autonomous Capital Hopper trading system. It translates high-conviction quantitative signals from Gates 0–3 into zero-slippage, risk-mitigated live/paper orders.

```
[Candidate passing Gates 0, 1, 2, 3]
                 │
                 ▼
      ┌───────────────────────────────────────────────┐
      │ Gate 4: Synthetic Spot-Triggered Entry        │
      │  • Evaluates Spot vs Ceiling/Floor Barriers   │ ──► Zero option-wick stop hunts
      │  • Ask Slippage Guard (Ask <= Authorized Limit)│
      └───────────────────────────────────────────────┘
                 │
                 ▼
      ┌───────────────────────────────────────────────┐
      │ Gate 5: Profit Ratchet & Position Lifecycle   │
      │  • Tier 1 (+15% Gain): Lock SL at Breakeven   │ ──► 0% downside risk
      │  • Tier 2 (+25% Gain): Book 50% & Trail to +15%│
      │  • Tier 3 (+35% Gain): Full Exit 100%         │
      │  • Emergency SL & Spot Barrier Invalidation   │
      │  • SEBI E-4 Physical Delivery Mandatory Exit  │
      └───────────────────────────────────────────────┘
                 │
                 ▼
      Routes to BaseExecutionBroker (PAPER or LIVE Zerodha)
```

---

## 2. Core Mathematical Pillars & Invariants

### A. Gate 4: Synthetic Spot Trigger (Eliminating Option Wick Manipulation)
Retail traders place stop/limit orders directly on illiquid option premiums, allowing market makers to hunt stops with artificial 1-tick spikes:

$$\text{CE Entry Trigger: } S_{\text{spot}} \ge \text{spot\_ceiling}$$
$$\text{PE Entry Trigger: } S_{\text{spot}} \le \text{spot\_floor}$$

* **Authorized Limit Price:**
  $$P_{\text{authorized}} = \text{round\_nse\_tick}(P_{\text{ref\_ask}} + 0.05)$$
* **Slippage Guard Invariant:**
  $$P_{\text{live\_ask}} \le P_{\text{authorized}}$$
* If $P_{\text{live\_ask}} > P_{\text{authorized}}$, the trigger aborts to protect against illiquidity expansion.

### B. Gate 5: Multi-Tier Monotonic Profit Ratchet
Protects open gains by locking risk progressively without early whipsaw exits:

$$\text{Gain } g = \frac{P_{\text{mark}} - P_{\text{entry}}}{P_{\text{entry}}}$$

| Milestone | Condition | Action | Executed Lots | New Stop Loss | Resulting Risk |
|---|---|---|---|---|---|
| **Initial Risk** | $g < +15\%$ | Hold | $0$ | $P_{\text{entry}} \times 0.85$ (or Spot SL) | Max -15% |
| **Tier 1: Breakeven Lock** | $g \ge +15\%$ | `TRAIL_SL` | $0$ | $P_{\text{entry}}$ (₹0.00 Risk) | **0.0% Risk** |
| **Tier 2: Partial Book** | $g \ge +25\%$ | `PARTIAL_BOOK`| $\lceil N_{\text{lots}} / 2 \rceil$ | $P_{\text{entry}} \times 1.15$ | **+15% Guaranteed** |
| **Tier 3: Climax Exit** | $g \ge +35\%$ | `EXIT` | Remaining $50\%$ | N/A | **+35% Captured** |

### C. Dual Invalidation Emergency Exits
Position is immediately terminated if either:
1. **Premium Stop Loss Hit:** $P_{\text{mark}} \le \text{SL}_{\text{option}}$.
2. **Underlying Barrier Invalidation:**
   - CE Trade: $S_{\text{spot}} \le \text{spot\_stop\_loss}$ (underlying fell back inside ribbon).
   - PE Trade: $S_{\text{spot}} \ge \text{spot\_stop\_loss}$ (underlying rallied back inside ribbon).

### D. SEBI Physical Delivery Protection (E-4 Rule)
SEBI rules require 100% of single-stock contract value (₹10–25 Lakhs) as margin in expiry week:

$$\Delta t_{\text{business}} = \text{TradingDays}(\text{Date}_{\text{today}}, \text{Date}_{\text{expiry}})$$

* **Exempt:** Cash-settled index contracts (`NIFTY`, `BANKNIFTY`, `FINNIFTY`).
* **Single Stock Invariant:** If $\Delta t_{\text{business}} \le 4 \implies$ **`FORCE_EXIT`** / **`BLOCK_ENTRY`**.
* Single-stock options are automatically closed before the E-4 delivery margin window opens.

---

## 3. Class Schema & API

```python
class ExecutionEngine:
    def __init__(
        self,
        broker: Optional[Any] = None,
        tier1_trail_pct: float = 0.15,
        tier2_book_pct: float = 0.25,
        tier3_exit_pct: float = 0.35,
        max_loss_pct: float = 0.15,
        delivery_cutoff_days: int = 4,
    ) -> None: ...

    def evaluate_synthetic_trigger(
        self,
        plan: SyntheticOrderPlan,
        live_spot_tick: float,
        live_option_ask: float,
        clock: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]: ...

    def evaluate_ratchet(
        self,
        trade: Dict[str, Any],
        live_mark: float,
        live_spot: Optional[float] = None,
    ) -> RatchetEvaluationResult: ...

    def evaluate_delivery_protection(
        self,
        symbol: str,
        expiry_date_str: str,
        current_date: Optional[date] = None,
        holidays: Optional[frozenset[date]] = None,
    ) -> DeliveryProtectionResult: ...
```

---

## 4. Verification Test Matrix
Verified by `stock_scanner/tests/test_module_execution.py` (9/9 passing):
1. `test_round_nse_tick`: Validates NSE ₹0.05 tick rounding and positive floor.
2. `test_synthetic_spot_trigger_ce`: Validates spot ceiling trigger and slippage veto.
3. `test_synthetic_spot_trigger_pe`: Validates spot floor breakdown trigger.
4. `test_ratchet_tier1_breakeven_lock`: Confirms +15% moves SL to breakeven.
5. `test_ratchet_tier2_partial_book`: Confirms +25% books 50% pro-rata and trails SL to +15%.
6. `test_ratchet_tier3_full_exit`: Confirms +35% fully closes the position.
7. `test_ratchet_emergency_stop_loss`: Confirms premium breach forces immediate emergency exit.
8. `test_ratchet_spot_stop_loss_violation`: Confirms underlying barrier breach forces emergency exit.
9. `test_calendar_delivery_protection`: Confirms index exemption and E-4 single-stock forced exit.
