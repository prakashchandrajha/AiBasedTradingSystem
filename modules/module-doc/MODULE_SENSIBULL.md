# Module Sensibull: Sub-Second Option Chain Surface & 4x2 Dealer Positioning Engine
`AiBasedTradingSystem/modules/module_sensibull.py` | **Gate 3: Dealer Matrix & Wall Headroom**

---

## 1. System Role & Pipeline Context
`module_sensibull` is **Gate 3** of the autonomous Capital Hopper pipeline. It executes directly on the candidates selected by Gate 0 (`module_varuma`) and verified by Gate 1 (Desk Fresh Pulse) & Gate 2 (9/20/40 Coiled Ribbon).

```
[Candidate from Gate 0/1/2]
              │
              ▼
   ┌───────────────────────────┐
   │ Gate 3: module_sensibull  │
   │  1. Wall & Headroom Veto  │ ──► Headroom >= 0.80 ATR
   │  2. 4x2 Dealer Matrix     │ ──► Residual de-confounding: ΔP_opt - Δ·ΔS
   │  3. Max Pain DTE Weight   │ ──► 0.15 (4-DTE) to 0.95 (0-DTE)
   │  4. Liquidity & Spread    │ ──► Spread <= 2.5%, OI >= 15 lots
   └───────────────────────────┘
              │
              ▼
   Passes to Gate 4: Synthetic Spot-Triggered Execution
```

---

## 2. Core Mathematical Pillars

### A. Residual Price De-Confounding (Eliminating Underlying Drift)
$$\Delta P_{\text{residual}} = \Delta P_{\text{opt}} - (\Delta \cdot \Delta S)$$
* Prevents misclassifying delta drift as dealer writing.
* Isolates genuine institutional bid-ask aggression on option contracts.

### B. The 4x2 Dealer Positioning State Matrix
* Lot-normalized theta noise tolerance: $\text{tol} = \max(1, \text{lot\_size} // 2)$.
* If $|\Delta \text{OI}| < \text{tol}$ and $|\Delta P_{\text{residual}}| \le \theta_{\text{expected}} \implies$ **`AMBIGUOUS_THETA_DECAY`**.

| $\Delta\text{OI}$ | $\Delta P_{\text{residual}}$ | State | Call Sign ($S_C$) | Put Sign ($S_P$) |
|---|---|---|---|---|
| $> 0$ | $\ge 0$ | **`LONG_BUILDUP`** | $+1.0$ (Demand) | $-1.0$ (Hedging/Drag) |
| $> 0$ | $< 0$ | **`SHORT_BUILDUP`** | $-1.0$ (Wall writing) | $+1.0$ (Floor support) |
| $< 0$ | $\ge 0$ | **`SHORT_COVERING`** | $+1.0$ (Relief rally) | $-1.0$ (Support fleeing) |
| $< 0$ | $< 0$ | **`LONG_UNWINDING`** | $-1.0$ (Liquidation) | $+1.0$ (Hedge closing) |

### C. Inferred Net Dealer Delta Flow
$$\text{Net\_Delta\_Shares} = |\Delta_P| \cdot |\Delta\text{OI}_P| \cdot S_P + \Delta_C \cdot |\Delta\text{OI}_C| \cdot S_C$$
$$\text{Net\_Delta\_Lots} = \frac{\text{Net\_Delta\_Shares}}{\max(1, \text{lot\_size})}$$
* $\text{Net\_Delta\_Shares} > 0 \implies$ Institutional flows favor Call expansion.
* $\text{Net\_Delta\_Shares} < 0 \implies$ Institutional flows favor Put expansion.

### D. Wall Detection & Headroom Veto
$$\text{Call Wall} = \arg\max_K (\text{Call\_OI}(K)), \quad \text{Put Wall} = \arg\max_K (\text{Put\_OI}(K))$$
$$\text{Headroom}_{\text{Call}} = \frac{\text{Call\_Wall} - \text{Spot}}{\max(\text{ATR}_{5\text{m}}, 0.001 \times \text{Spot})}, \quad \text{Headroom}_{\text{Put}} = \frac{\text{Spot} - \text{Put\_Wall}}{\max(\text{ATR}_{5\text{m}}, 0.001 \times \text{Spot})}$$
* **Hard Veto Rule:** $\text{Headroom} < 0.80\text{ ATR} \implies$ **REJECT TRADE**.
* Protects capital from slamming directly into an institutional gamma wall where theta burns premium.

### E. Max Pain Pin Gravity
$$\text{Max Pain} = \arg\min_S \left( \sum_K \max(0, S - K) \cdot \text{OI}_{\text{Call}}(K) + \sum_K \max(0, K - S) \cdot \text{OI}_{\text{Put}}(K) \right)$$
* **DTE Pin Weight:**
  - $0\text{-DTE}: 0.95$ (hyper-gravity magnet)
  - $1\text{-DTE}: 0.70$
  - $2\text{-DTE}: 0.45$
  - $\ge 4\text{-DTE}: 0.15$ (loose macro drift)

---

## 3. Output Contract: `SensibullAnalysisResult`

```python
@dataclass
class SensibullAnalysisResult:
    symbol: str
    underlying_price: float
    atm_strike: float
    call_wall_strike: float
    put_wall_strike: float
    call_wall_oi: int
    put_wall_oi: int
    call_wall_headroom_atr: float
    put_wall_headroom_atr: float
    max_pain_strike: float
    effective_max_pain_weight: float
    pcr: float
    ce_state: str
    pe_state: str
    net_inferred_delta_flow: float
    net_inferred_lots_flow: float
    is_viable_ce: bool
    is_viable_pe: bool
    veto_reasons: List[str]
    raw_observations: Dict[str, Any]
```

---

## 4. Test Verification
```bash
pytest AiBasedTradingSystem/stock_scanner/tests/test_module_sensibull.py -v
```
* **5/5 Tests Passing** in 0.03s.
