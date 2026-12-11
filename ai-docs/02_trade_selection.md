# 02 — TRADE SELECTION & ENTRY CALIBRATION

**Universe:** **Indices** (`NIFTY`, `BANKNIFTY` in briefing; `FINNIFTY`, `MIDCPNIFTY` via `inspect_symbol`) + **~218 liquid NSE F&O stocks** (`NFO-OPT`).  
**Instruments:** Long `CE`, Long `PE`, or Vertical Debit Spread (`short_contract`). Short selling / naked writing is blocked.

---

## 1. Header
Phase 02 · TRADE SELECTION · 09:25 – 14:40 IST (entries only).

## 2. Read first
`AGENTS.md`, `ai-docs/00_START_HERE.md`, `ai-docs/04_execution_failures.md`,
`ai-docs/05_portfolio_risk.md`, `ai-docs/10_decision_schema.md`.

## 3. Objective
Find one candidate whose evidence survives the audit, price a stop outside the noise, and
write the thesis — or stand aside.

## 4. Inputs & tools
Allowed: `get_session_context`, `get_compact_radar`, `inspect_symbol`, `audit_sl_sizing`,
`get_portfolio`, `arm_trigger`, `authorize_entry`, `log_stand_aside`.
Forbidden: nothing — but every entry call still needs a written thesis and a valid stop.

## 5. Rules
- **HARD** §1–§5 below are the rules; the hard vetoes there outrank every other pillar.
- **HARD** read `ai-docs/10_decision_schema.md` and write the thesis before the call.
- **NEVER** relax a pillar, widen a stop or raise a target to make the EV “work”.

## 6. Decision table
The flow, veto and candidate tables in §1–§2 below are the decision table.

## 7. Output
Either an accepted entry (thesis journaled with the trade) or `log_stand_aside` naming the
pillar that failed.

---

## 1. IDENTIFY LIVE MONEY FLOW (`get_compact_radar()` or `./run_trader.sh radar`)

Prefer `get_compact_radar(force_refresh=true)` (~20-line hot digest) over raw `get_briefing()` (130 KB JSON). Verify freshness, then check flow:

| Signal Field | Bullish (`CE`) | Bearish (`PE`) | Neutral / Skip |
| :--- | :--- | :--- | :--- |
| **`six_generals`** (`regime`, `above_vwap_count` as `n/8`) | `STRONG_INSTITUTIONAL_BULLISH` (`weighted_avg_chg_pct >= +0.35` **and** `>= 5` of 8 above VWAP) else `MILD_BULLISH_BIAS` (any `> 0`) | `STRONG_INSTITUTIONAL_BEARISH` (`<= -0.35` **and** `<= 3` above VWAP) else `MILD_BEARISH_BIAS` (`< 0`) | `NEUTRAL_CHOP` (exactly `0.00`) |
| **`market_breadth.ad_ratio`** | `>= 1.3` | `<= 0.7` | `0.8 – 1.2` |
| **`desk_macro`** *(only if `desk_pulse_fresh == true`)* | `10.5 <= VIX <= 28`, positive `nifty_fut_ofi_z` / `aggressor_imb_z` | `10.5 <= VIX <= 28`, negative `nifty_fut_ofi_z` / `aggressor_imb_z` | `VIX < 10.5` or `ofi_z ~ 0` |
| **If `desk_pulse_fresh == false`** | Ignore stale `macro_regime` / `ofi_z`; lean on live `six_generals`, `ad_ratio`, `sector_heatmap`, `spot_l1_imb`. | Same — rely on Kite live quotes & NSE MCP. | — |
| **`sector_heatmap` & `nse_sector_snapshot`** | Strong `% chg` + high `₹ Cr` turnover in leading sector | Weak `% chg` + distribution turnover | Chop across sectors |

- **Generals are 8, not 6:** `HDFCBANK, RELIANCE, ICICIBANK, INFY, TCS, BHARTIARTL, ITC, LT` with percent weights `11.54 / 9.12 / 7.91 / 5.82 / 3.98 / 3.85 / 3.78 / 3.65` = ≈ 49.65 % of NIFTY (the briefing label "6 Generals ~42 %" is a legacy string). The executed source is `trader_cockpit.generals_weights`; `strategy.yaml: macro_the_6_generals` now mirrors the same 8 names and weights, so either read agrees.

- **Candidate Filter:**
  - Pick `COILED_READY` (`coiled.is_compressed and not coiled.is_overextended`), `FLOW_BREAKOUT`, or `EMA_PULLBACK` aligned with `six_generals` + leading sector.
  - `FLOW_BREAKOUT` additionally requires `|z_vwap| <= 1.8` on the **σ scale** (`technical_lens.z_vwap`, i.e. `(spot - vwap) / max(6 × ATR_5m, 0.9 % × spot)` — *not* the coiled ATR-unit `Z_VWAP`), price on the trade side of VWAP, slope-fan open **or** `gamma_squeeze_score >= 55`, and (`bars < 12` **or** `efficiency_ratio >= 0.25` **or** `gamma_squeeze_score >= 60`).
  - `EMA_PULLBACK` rescues clean afternoon trend continuations that are > `1.20 ATR` from `09:15` VWAP (`|chg_pct| < 3.2 %`, `vwap_aligned == true`, `ER >= 0.25`, stacked `9/20/40` EMAs with aligned `slope_20`, and spot hugging the `9/20` EMA within `1.25 ATR` of `ema_20` and `<= 0.85 ATR` beyond `ema_9`).
  - **Reject `OVEREXTENDED` — three thresholds on two different scales; never compare them:**
    - `Z_VWAP > 1.20` where `Z_VWAP = |spot - vwap| / max(ATR_5m, 0.001 × spot)` — **ATR units**; enforced by `capital_hopper` Gate 2 (`Climax Overextension Veto`, `modules/coiled_ema/engine.py`), overridden only when the setup qualifies as `EMA_PULLBACK` (pullback into `9/20` EMA, never a vertical blow-off).
    - `|chg_pct| >= 3.2 %` — `authorize_entry`.
    - `|vwap_distance_pct| > 2.5 %` or `|z_vwap| > 3.2` where `z_vwap = (spot - vwap) / max(6 × ATR_5m, 0.009 × spot)` — **σ units, ~6× finer than the ATR unit** (`technical_lens.py`); it is **reported only — `trader_cockpit`'s reject uses the coiled flag and `chg_pct`, not this one**.
    - Also reject `desk_open_symbols`, `screener.risk_bucket == "BLOCKED"`, `delivery_blocked == true` (`E-4`).
  - **Sizing Discipline:** Stock 1-lot tickets above `tier_1_super_setup_budget_inr` or `max_single_trade_risk_inr` -> convert to **Vertical Debit Spread** (`short_contract`) or skip. *(In `LIVE` venue, entry is SEBI hedge-first: BUY the long leg, then SELL the short leg (reverse on exit) — so ensure margin headroom for the long leg first. If the short leg is rejected the broker immediately unwinds the long leg; if that unwind also fails it persists a naked-guarded trade (`OPENED_PARTIAL_NAKED_GUARDED`) for `stop_loss` cover. Never assume a spread is either fully on or fully off — check the status.)*

- **Low-Volatility / No-Payoff Regime Gate (applies BEFORE any candidate audit):**
  - If `india_vix <= 12.5` OR every flow-aligned candidate repeatedly shows negative proxy MC EV with `p_win_target < 5%` across 2+ scan cycles, the session has **direction without velocity** *(CIO policy — no code branch reads VIX ≤ 12.5; the only VIX gate in code is the desk band `10.5 ≤ VIX ≤ 28.0`)* — naked long premium is structurally unprofitable in this regime (theta + friction dominate any realistic move).
  - Required response: **stand aside** (`log_stand_aside`) or trade **Vertical Debit Spreads only** (defined risk, cheaper theta exposure). Do **not** keep re-scanning for a naked entry or loosen a pillar to force a trade.
  - Regime exits the gate when VIX expands `> 12.5` or a candidate shows `expected_value_inr > 0` at realistic levels.

- **Intraday Flow-Flip Rule (regime transition, e.g. BEARISH -> BULLISH):**
  - On a regime flip, the first positive-EV candidate is almost always the most **overextended** one (index/leader already several ATR beyond VWAP). **Never chase the breakout bar.**
  - Wait for the first pullback / retest: at least one completed 5m bar holding the flipped side of VWAP, then `arm_trigger` at the retest barrier (e.g. `GTE` VWAP or prior 5m swing) instead of a market entry.
  - An `OVEREXTENDED` rejection (coiled `Z_VWAP > 1.20 ATR`) on the flip bar is not a signal to relax — it means the payable entry is the retest, later.
  - Cancel any `ARMED` triggers whose direction opposes the new regime.

---

## 2. DEEP SETUP AUDIT (`inspect_symbol(symbol=..., query_nse_mcp=true)`)

**Pillar hierarchy — two tiers:**

- **HARD VETO pillars (cannot be outvoted; a fail here = no trade, regardless of the others):**
  - **Liquidity (4):** long-leg spread `<= 2.5%` (hard-enforced default `max_spread_pct=2.5%` in `authorize_entry`).
  - **OI Wall headroom (2):** directional wall `>= 0.80 ATR` away (`CallWall >= Spot`, `PutWall <= Spot`; `code` vetoes `< 0.80`).
- **EVIDENCE pillars (require >= 3 of 3 aligned):** Coiled EMA (`coiled_ema` + `ER >= 0.25` + Spot/VWAP alignment), GEX Regime (`gex_nuvama` + `RV/IV`), flow/momentum alignment (sector + NSE sectoral indices + Generals).

A missing/stale data source (e.g. `desk_pulse_fresh == false`, `screener.is_stale == true`) neutralizes that evidence pillar — it is not a fail, but then the remaining evidence pillars must **all** pass and sizing leans one notch smaller (or Vertical Debit Spread).

1. **Coiled EMA (`coiled_ema` / `technicals`):** Ribbon `ribbon_width_atr <= 0.35` (`MAX_RIBBON_WIDTH_ATR`; the lens field is named `ribbon_spread_atr`) and VWAP distance `Z_VWAP <= 1.20 ATR` (hard veto). `trader_cockpit`'s pillar gate is `|z_vwap| <= 1.8`, but it reads that field name from **either** `coiled_ema` (ATR units) **or** `technical_lens` (σ units) — so recompute VWAP distance in ATR yourself instead of trusting the mixed number. Or take a clean `FLOW_BREAKOUT` with `vwap_aligned == true`, `ER >= 0.25`, and aligned fan slopes. Check `spot_l1_imb`.
2. **Sensibull OI Surface (`sensibull`):** Directional walls (`CallWall >= Spot`, `PutWall <= Spot`) normalized by **`atr_5m`** (`call_headroom_atr` / `put_headroom_atr`, prefer `>= 1.8`, code vetoes `< 0.80`). Remember `change_oi` is intraday vs session `oi_baseline_<date>.json` and deltas default to `±0.50` in Sensibull proxy.
3. **GEX Regime (`gex_nuvama`):** `SHORT_GAMMA_VOLATILITY` favors breakouts; `LONG_GAMMA_PINNING` near `max_pain` favors stand-aside; `TRANSITIONAL_NEUTRAL` requires strong spot/Generals alignment. Check `rv_iv_ratio` (`> 1.0` supports long premium).
4. **Contract & Liquidity (`contracts`):** Entry fills at `ask` (`long_ask - short_bid`), while MTM values at `bid` (`long_bid - short_ask`) — expect immediate `-spread_width - friction` drag at entry. Target `>= 3× hurdle_3x_pts` and check `friction_to_debit_pct` on 4-order spreads (avoid spreads where 4-leg fees exceed ~3% of net debit unless target room is wide).
5. **CUDA Monte Carlo (`monte_carlo` — measure at the levels you will actually trade):**
   - `inspect_symbol` runs a **fixed proxy** (`target=+35% / sl=-18%` per lot using live `effective_dte_days` and intraday realized daily vol). A negative **proxy** EV is a *screening* result, not a final verdict when all structural pillars pass.
   - **Recalibrate before rejecting:** re-run the payoff at your **actual** intended levels — regime-scaled target (e.g. `target_option ≈ entry + 1.5–2.5 × option_atr_15m` rather than a fixed %, and `stop_loss_option` at the structural spot-barrier-implied level; use `audit_sl_sizing` to derive it).
   - **Machine veto (MC):** `authorize_entry` re-runs single-leg MC with your exact `target_option` / `stop_loss_option` and rejects only catastrophic EV, `expected_value_inr < -max(₹500, 0.75 × max_risk)`. Vertical spreads skip MC entirely (`SKIPPED_VERTICAL_SPREAD`) because their payoff is capped — the machine has **no** EV opinion on a spread.
   - **Machine veto (book risk) — `BOOK_RISK_CAP_EXCEEDED`:** the sum of every open trade's *remaining* loss at its **current** stop, plus this trade's risk, must fit inside `daily_loss_limit_inr` (₹6,000). Per-trade and position-count caps alone allowed 3 × ₹3,000 = ₹9,000 of possible loss. A trailed stop reduces its own contribution automatically. If you hit this, trail an existing stop, cut lots, or use a debit spread — do **not** shrink the stop to sneak under the cap.
   - **Machine veto (stop noise) — `STOP_INSIDE_OPTION_NOISE`:** on a single leg, a stop closer than **0.5 × one-sigma 15-minute option move** (computed from live IV with `delta + 0.5·gamma·dS²`, `position_math.one_sigma_option_move_pts`) is rejected. That risk distance is inside normal premium swing, so the trade is a coin-flip loss by construction. Fix it with a wider structural stop, a cheaper strike, or a vertical. The gate only arms when real 5m history exists (ATR known); with synthetic/absent history it is skipped, not guessed.
   - **CIO bar (yours; code does not enforce it):** at the intended levels require `expected_value_inr > 0` **and** `expected_value_inr >= round-trip friction` (₹60–70 naked / ~₹120 spread per lot) **and** `p_win_target >= 15 %`. Nothing stops you entering on positive-but-under-friction EV; that is the slow bleed that kills a green day. If the bar fails the setup is **no-payoff** — stand aside, do not shave the bar.

---

## 3. PRE-ENTRY STRUCTURAL SL CALIBRATION (NEVER CHOKE NOISE)

- **One-shot shortcut:** Call hot MCP **`audit_sl_sizing(symbol, direction, spot_sl, strike, lots)`** or `./run_trader.sh sl-audit <SYMBOL> <CE|PE> --spot-sl <LEVEL>` -> deterministically computes live-IV Black-Scholes `delta` (`effective_dte_days`), `option_atr_15m`, `atr_cushion`, the one-sigma premium swing (`one_sigma_move_pts`) and the smallest stop the machine will accept (`min_noise_stop_pts` = 0.5σ, `STOP_INSIDE_OPTION_NOISE`), structural `RecSL`, `max_risk_inr` (`[OK]` / `EXCEEDS_RISK_CAP` / `SL_TOO_DEEP_FOR_STRIKE` / `INVALID_SPOT_SL_SIDE`), and direction-matched vertical debit spread alternative with 4-leg friction % of debit & hurdle.
- **Invariant:** If structural room exceeds `max_single_trade_risk_inr`, **use Vertical Debit Spread (`short_contract`)**, cheaper liquid strike, or **`log_stand_aside`** — never fake a tight SL inside ATR noise.

---

## 4. EXECUTION ACTION

- **Spot waiting at barrier (`COILED_READY`):** `arm_trigger(symbol, direction, spot_condition="GTE"|"LTE", spot_trigger, contract, lots, max_ask_price, stop_loss_option, spot_stop_loss, target_option, ttl_minutes=45, thesis=...)`. **Always supply explicit `stop_loss_option`** (never omit). For spreads, `max_ask_price` checks `long_ask - short_bid` (plus optional `max_short_bid`).
- **Live confirmed breakout (`spread <= 2.5%`):** `authorize_entry(...)`.
- **No clean edge / `LONG_GAMMA_PINNING` / Caution band:** `log_stand_aside(symbol=..., reason=...)`.

---

## 4A. FILL-TIME FRESHNESS — ARM LEVELS GO STALE (2026-12-03)

An `ARMED` trigger is a **hypothesis with an expiry**, not a standing order. Its levels are computed from live IV/ATR and flow at arm time; both move before the fill.

- **Re-audit any arm older than ~2 minutes** (`sl-audit` again) before you trust its stop. 2026-12-03 BAJFINANCE: audited 09:40 with option 15m ATR ₹2.05, fired 09:42:54 with ATR **₹6.04** — the ₹1.35 risk was inside the fresh ₹3.42 noise band, so the guardian rejected it (`STOP_INSIDE_OPTION_NOISE`). Two minutes were enough to invalidate the stop.
- **Flow must be re-confirmed AT FILL, not inherited from arm time.** Same session: armed with Generals `8/8` above VWAP and `AD 1.55`; filled 7 minutes later with **`0/8`** and `AD 0.73`. The breakout was already over, and the position was −4.7% within minutes. A CE fill requires **current** spot above VWAP and current `above_vwap_count >= 4/8` (PE the mirror); otherwise **cancel the trigger instead of letting it fill**.
- **Buy the delta you need, not the one you can afford.** A `Δ ≈ 0.38` 5-DTE strike needing 3–4 ATR to reach target cannot be fast — that is a lottery ticket with theta rent. When the `Δ >= 0.5` strike breaks `tier_1_super_setup_budget_inr`, the correct vehicle is the **vertical debit spread** (or no trade), never the cheap OTM leg that happens to fit the wallet.
- **Theta pace test:** ₹15,900 ticket at `theta ≈ ₹76/h` burns **1.8 %/hour** before the spot does anything. If the target needs more hours than `theta_budget_minutes` allows, the setup is slow by construction — skip it. Speed comes from **0-DTE index gamma** (`NIFTY`/`BANKNIFTY`); on a day both indices are `OVEREXTENDED`, there is no fast trade and standing aside is the answer.

---

## 5. SESSION DISCIPLINE (QUALITY GATE — APPLIES EVERY DAY)

- **Loss-streak quality gate:** After **3 consecutive stopped-out entries** in one session, only **A+ setups** may be taken for the rest of the day: all hard vetoes pass + all 3 evidence pillars pass + recalibrated MC EV `> 0` with `p_win_target >= 15%` + flow alignment. If no A+ setup exists, the correct P&L for the day is **no more trades**. Waiting is not a wasted cycle; forced trades in no-payoff regimes are the fastest way to convert a small red day into a deep one.
- **Entry frequency cap:** Do not exceed **3 discretionary entries before 13:00 IST** unless every entry met the full §2 audit at arm/fire time. A pattern of entries that fail the audit *moments later* (instant `OVEREXTENDED`, wall too close, spread blowout) means the radar filter is degraded — stop, re-verify data freshness, and re-run `get_morning_prep` / Screener before the next attempt.
- **Every stand-aside is journalable evidence:** `log_stand_aside` entries should name the *pillar that failed* so the EOD review (`eod-review`) can score filter quality, not just PnL.
- **Never negotiate with a veto:** If a hard veto (liquidity, wall headroom, overextension) blocks a trade you "feel" is good, the answer is a **different strike/spread or no trade** — never a wider SL, a bigger target "to make the EV work", or a FORCE.

## 8. Failure modes → reason codes
| Code | Mandatory next step |
|---|---|
| `THESIS_REQUIRED` / `THESIS_TOO_SHORT` / `THESIS_NO_INVALIDATION` | Rewrite the thesis per `10_decision_schema.md`, or `log_stand_aside`. |
| `STOP_INSIDE_OPTION_NOISE` | Wider structural stop, cheaper strike, or a vertical — never a fake tight stop. |
| `BOOK_RISK_CAP_EXCEEDED` | Reduce book risk first; see `05_portfolio_risk.md`. |
| `EXCEEDS_MAX_TRADE_RISK` / `EXCEEDS_DEMAT_BUDGET` | Smaller size or a debit spread; never raise the budget. |
| `WIDE_BID_ASK_SPREAD` | Choose a liquid strike or wait; never chase a wide book. |
| `SPREAD_ENTRIES_DISABLED` | Spreads stay off until the owner enables them (`04_execution_failures.md`). |
| `ZERO_DTE_ENTRY_CUTOFF` | Past 14:30 on expiry day: no new 0-DTE entries; manage or stand aside. |
| `DUPLICATE_OPEN_UNDERLYING` / `MAX_CONCURRENT_POSITIONS` / `DESK_COLLISION` | Another underlying, or manage the open book. |
| `T_MINUS_<n>_PHYSICAL_DELIVERY_BAN` | Stock option too close to delivery: no entry. |

## 9. Exit criteria
An entry is accepted with its thesis, or `log_stand_aside` names the pillar that failed.

## 10. Handover
`03_trade_management.md` when filled; `02` again for the next candidate; `08_safe_mode.md`
on any fault.

## 11. Related
`execution/trader_cockpit.py` (`authorize_entry`, `inspect_symbol`),
`execution/armed_triggers.py`, `execution/cio_helper.py` (`run_sl_audit`).
