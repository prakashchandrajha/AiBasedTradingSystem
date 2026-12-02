# NSE Option Desk Engine v3: evidence, audit, protocol

Files: `gpu_desk_mc.py` (engine, decision layer, NSE rules, tests) · `desk_calibrate.py` (calibration + validation) · this note.
Run: `python gpu_desk_mc.py --selftest` (44 checks) · `python desk_calibrate.py --selftest` (16 checks) · `python gpu_desk_mc.py --convergence` · `python gpu_desk_mc.py` (demo + latency on your GPU).

## 1. The desk workflow it supports

| Question | Call |
|---|---|
| What is this trade worth, net of every rupee, managed the way my executor manages it? | `simulate()` |
| What hit-rate must my AI have for it to break even? | `required_edge()`, `edge_curve()` |
| Which strike/target/stop, and is the ranking real? | `scan()` (ranks on half the paths, reports the untouched half) |
| Can ₹50k survive taking it repeatedly if my edge is smaller than believed? | `account_risk()` |
| One gate from "AI says X" to trade/no-trade + NSE-valid order plan | `decide()` |

## 2. Measured evidence (final shipped code, CPU runs, fixed seeds)

**Polled vs resting-order monitoring vs a 10-second-grid "truth"** (`--convergence`; m = sub-steps per 5-min bar):

| Expiry-day ATM CE, ₹57.94, 2 lots, +50%/−25% | EV ₹ | vs truth | P(stop) | P(BE) | P(trail) | P(target) |
|---|---|---|---|---|---|---|
| bar-close (polled; v1 behaviour) | +142.8 | **+186** | 42.98% | 9.34% | 17.18% | 28.06% |
| single bridge per bar (m=1) | −77.6 | −34 | 40.40% | 18.62% | 24.03% | 16.83% |
| m=2 | −52.4 | −9 | 37.62% | 22.55% | 25.32% | 14.39% |
| **m=3 (default)** | −45.0 | −2 | 36.75% | 23.88% | 25.74% | 13.54% |
| m=5 | −41.6 | +2 | 36.46% | 24.10% | 26.30% | 13.05% |
| truth (m=30) | −43.2 | 0 | 36.22% | 24.34% | 27.01% | 12.30% |

On the 2-DTE trade (CE 25100 @ ₹95, 100k paths) bar-close overstates EV by ₹39 (+6.1 vs −32.8); m=1 EV is within ₹2 but exit reasons are still off by ~1.3 points; m=3 is within 0.4 points everywhere. Resting stops are wicked out by the +15%/+25% ratchet levels (target hits fall 21% → 15%) while the hard-stop rate barely moves.

**Cross-check against the attached APEX engine** (same expiry-day trade, 60k paths): P(stop) 39.9 / BE 19.4 / trail 24.0 / target 16.2%. That reproduces the single-bridge row above, i.e. the architecture inherits the ordering bias. Its EV (−₹404) differs mainly through friction assumptions (its gap-chase rule fires on ~50% of paths here); compare probabilities, not EV, across engines.

**Estimators recover known truth** (synthetic 5-min history generated with known parameters): variance profile L1 error 0.04; intraday vol persistence 0.920 ± 0.042 (truth 0.92) and vol-of-vol 0.187 ± 0.060 (truth 0.20) at 2,500 days; IV skew −0.51 (truth −0.50); VWAP reversion absent/present detected correctly (t = +0.6 / −8.1); tail moments matched by simulated method of moments (objective 72 → 1.1; kurtosis 4.7 → 49.6 vs data 48.2). Tail parameters are only weakly separately identified, so what is matched is the moments, not each parameter.

**Two findings that change how you validate**
1. Persistence is poorly identified below ~1,500 days (sd 0.12 at 700 days vs 0.014 at 2,000). The calibrator bootstraps SEs and shrinks toward the prior with precision weights.
2. Trade-level P&L validation (PIT on realised trade P&L) has almost no power: a 2× volatility error survived 160 trades (KS 0.105 vs 0.108 critical). Use `spot_forecast_pit()` (thousands of continuous observations; rejects a 20% under-forecast, KS 0.065 vs 0.039 critical).

## 3. Verified exchange facts (re-verify before live use)

- SL-M orders in index and stock options discontinued 27-Sep-2021 (NSE/FAOP/49677). Protect with SL-L only.
- Limit Price Protection: order limit must lie within reference ±₹20 (ref ≤ ₹50) or ±40% (ref > ₹50); reference is a 30-second average. A resting SL-L is rejected if the reference falls fast enough that your limit exits the band; `NSE.plan_sll_order()` returns that threshold.
- Lots from the 30-Dec-2025 revision: NIFTY 65, BANKNIFTY 30, FINNIFTY 60, MIDCPNIFTY 120. NIFTY is the only NSE index with weekly options (Tuesday expiry).
- Charges (options, from 1-Apr-2026): STT 0.15% of premium on the **sell** leg; NSE transaction charge 0.03553% both legs; SEBI ₹10/crore; stamp 0.003% buy; GST 18% on brokerage + transaction + SEBI. Brokerage is modelled ₹20 per executed order (₹60 round trip when a partial exit adds an order).
- IV is quoted on a calendar clock. A full session on expiry day is 375/1440 = 0.26 days (`calendar_dte()`); never derive `daily_vol` from IV on 0–1 DTE.

## 4. Audit of the attached "APEX" document

| Point | Verdict |
|---|---|
| Bar-close stop/target evaluation is the dominant flaw | **Right** (flagged in my own limitations; measured ₹39–186 EV bias above) |
| SL-M banned; model SL-L, LPP | **Right, adopted** (mechanical jump-through-limit rule instead of an 8% heuristic) |
| Theta used futures-theta with spot moving; shadow delta ignored ivfac/clamp; attribution over live qty | **Right, fixed**, finite-difference tested |
| Hidden directional drift (regime tilt from VWAP offset); truncated-jump compensator mismatch | **Right, fixed** (neutral baseline; exact truncated moments; jumps cluster via a vol-driven Cox intensity) |
| At most one jump per bar | **Accepted limitation**: the compensator uses the exact per-bar Bernoulli probability, so the martingale is exact; P(2+ jumps) is ~λ²/2, well under 1% of jump bars |
| 0-DTE needs 0.26-day clock; lot rules; tick floor | **Right, adopted** |
| Hawkes jumps, 3-state HMM, 3-parameter SVI, wall-squeeze terms | **Declined**: ~20 more parameters (69 config fields vs 48 in v1) with no estimator behind them. v3 has 63 fields; I did not shrink the count, I made 14 scalar parameters and 3 vector inputs estimable and kept the rest as flagged priors |
| One Brownian bridge per bar with independent min/max | **Replaced**: measured 3–5 point exit-reason error on an expiry-day trade |

## 5. Mirror your executor (decides `monitoring=`)

- Broker-side SL-L and resting limit targets → `monitoring="intrabar"` (default).
- Your process polls bars and sends market orders → `monitoring="bar_close"`. This is a legitimate choice, not a bug: it ignores wicks, and you only pay what you actually trade.
- Mixed? Run both and compare; the gap is the cost of your latency/wick exposure. Fit `fit_stop_slippage()` from your own fills.

## 6. Go-live protocol

1. Calibrate on ≥1,500 days of 5-min bars: `python desk_calibrate.py --csv nifty_5m.csv --save calib.json`; load with `load_calibration(path).engine()`. Refit HAR/daily-vol nightly, tails/vol-state monthly.
2. Feed `daily_vol = cal.next_dvol(rv_history)`. Feed `p_up` only from a **calibrated** classifier (check `reliability()`; a 0.60 that is really 0.54 will be sized as an edge).
3. Monthly `spot_forecast_pit()`: stop trusting the engine if KS exceeds the critical value or tail coverage exceeds ~2%.
4. Shadow-trade 100+ signals logging predicted P(profit)/P(target); score with `reliability()`; do not use trade-level PIT as the detector.
5. Kill switch: pause when rolling realised EV or target-hit rate departs from prediction by > 2 SE.

## 7. Performance: an estimate, not a measurement

I have no GPU here. Anchor: your own v1 run, 3.74 ms for ~2,200 kernels (≈1.7 µs/kernel in a CUDA graph). Census of the shipped code (10k paths) with latency = kernels × 1.7 µs + traffic/(1.5 TB/s … 384 GB/s):

| Config | kernels | traffic | estimated |
|---|---|---|---|
| polled, OU off (fast path) | ~560 | 1.8 GB | 2–6 ms |
| polled, VWAP-OU on | ~1,670 | 1.9 GB | 4–8 ms |
| **intrabar m=3 default** | ~1,860 | 5.8 GB | **7–18 ms** |
| intrabar m=3 + OI walls | ~3,190 | 6.0 GB | 9–21 ms |
| intrabar m=3, OU off (fast path) | ~750 | 5.7 GB | 5–16 ms |
| intrabar m=3, 5k paths, OU off | ~750 | 2.9 GB | 3–9 ms |

Run `python gpu_desk_mc.py` for real numbers (it reports `graph=True/False`). If CUDA-graph capture fails on any new op the engine warns and runs eagerly (several times slower). Levers: `ou_half_life_bars=inf` (calibrate may switch it off), `substeps=2`, `n_paths=5000` for scans.

## 8. What this does not do

Long single options on one underlying only; no spreads or portfolio Greeks. Event risk enters only through the jump parameters. OI-wall effects are untested priors (kept small). Spread/slippage is a floor + tick + vol-state rule, not a limit-order-book model. Parameter uncertainty is propagated only for day-level volatility, not for the full parameter vector. The calibrators estimate volatility dynamics, not your signal's edge: that is your model's job, and `required_edge()` tells you how much it must be.
