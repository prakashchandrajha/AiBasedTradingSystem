# 03 — ACTIVE TRADE MANAGEMENT ("DEAL WITH TRADE")

**Scope:** Read whenever **>= 1 position is OPEN** or **>= 1 trigger is ARMED**.  
**Control Split:** You control all discretionary `TRAIL_SL`, `PARTIAL_BOOK`, `BOOK_PROFIT`, and `EXIT` actions via `manage_position` (or pre-arm 4s targets/givebacks via `arm_exit`); the owner can also trigger `BOOK_PROFIT` / `EXIT` from `./run_trader.sh ui` (`127.0.0.1:8778`). Guardian runs every 4s for hard stops (`HARD_OPTION_SL`, `HARD_SPOT_SL`), delivery (`E-5`), `14:55` 0-DTE flat, `EOD` square-off, armed `arm_exit` rules, and upward-only auto-trail once `>= +15%` + ATR cushion clears. System never widens stops or books discretionary profits on its own.

---

## 1. Header
Phase 03 · TRADE MANAGEMENT · 09:25 – 15:25 IST (15:20 expiry day, 14:55 for 0-DTE).

## 2. Read first
`AGENTS.md`, `ai-docs/00_START_HERE.md`, `ai-docs/04_execution_failures.md`,
`ai-docs/02_trade_selection.md`.

## 3. Objective
Keep the risk the entry accepted, and let the position run only while the thesis holds.

## 4. Inputs & tools
Allowed: `get_session_context`, `get_trade_pulse`, `manage_position`, `arm_exit`,
`cancel_exit`, `list_exits`, `get_portfolio`, `check_alerts`, `get_eod_review`.
Forbidden: `arm_trigger`; `authorize_entry` once the clock says no new entries.

## 5. Rules
- **HARD** §2–§4 below are the rules; the stop is never widened, the thesis is re-validated.
- **HARD** at 14:40 cancel every armed trigger; at 14:55 every 0-DTE position is flat.
- **NEVER** hold an invalidated thesis waiting for the hard stop.
- **HARD** on fast scalps (`ScalpTgt` from `audit_sl_sizing` / `inspect_symbol`) or 1-lot trades, pre-arm a protective exit via `arm_exit` (or atomically at entry) with `target_option=<ScalpTgt>` and optional `activate_profit_inr` (`>= +18%` of ticket, never `< +15%`) instead of waiting blind between 1–2m polls.

## 6. Decision table
The Scenario 1/2/3 and `position_math` tables in §2–§4 below are the decision table.

## 7. Output
One verdict per cycle (`HOLD` / `TRAIL_SL` / `PARTIAL_BOOK` / `BOOK_PROFIT` / `EXIT`),
journaled with the position math it was based on.

---

## 1. MONITORING LOOP (4s PRE-ARMED EXITS + 1–2 MIN PULSE ON ACTIVE / 0-DTE)

- **Arm 4s exit protection immediately after fill (`arm_exit`):**
  - `arm_exit(trade_id=<ID>, action="BOOK_PROFIT", target_option=<ScalpTgt>, activate_profit_inr=<GB_INR>, giveback_pct=0.40, reason="Scalp target + giveback")` (`list_exits()` to verify; `cancel_exit(exit_id="...")` to replace).
  - **Target / Spot-Barrier Book:** set `target_option` (`ScalpTgt` inside `85%` wall room for scalps, or `RunnerTgt` on broad trends) and/or `spot_condition` + `spot_target` (next OI wall) -> executes `BOOK_PROFIT` (or `PARTIAL_BOOK` when `lots >= 2`) inside `<= 4s`.
  - **Post-Threshold Giveback Lock:** set `activate_profit_inr` (`>= +18%` ticket, strictly respecting the `+15%` noise floor) + `giveback_pct` (e.g. `0.40`, optional `floor_profit_inr`). Stays dormant through normal `-5%..+10%` opening noise, arms once peak PnL hits `activate_profit_inr`, and closes in `<= 4s` if gain pulls back `giveback_pct` from peak.
  - **Spot-Level Auto-Abort / Spot Trail:** `arm_exit(trade_id=<ID>, action="EXIT"|"TRAIL_SL", spot_condition="GTE"|"LTE", spot_target=<VWAP_RECLAIM>, confirm_polls=2, new_sl=...)`.
- **Fast one-shot check (`1–2m` in-trade / `0-DTE`, `2–4m` calm runners):** Call **`get_trade_pulse(mark_read=True)`** (or `./run_trader.sh pulse --mark-read`; pass `force_refresh=True` only for a full rescan) — returns live `six_generals`, `ad_ratio`, `pulse_fresh`/`OFI_Z`, combined PnL, **`minutes_open` (`[STAGNATION_CHECK]`)**, `live_mark` (`bid`), **`trailing_guidance`**, `Hold:` position math, `ArmedTriggers`, **`ArmedExits`**, and latest alerts (`PROFIT_MILESTONE_REACHED`, `PROFIT_GIVEBACK_WARN`). Act via `manage_position(trade_id=<ID>, action="TRAIL_SL"|"PARTIAL_BOOK"|"BOOK_PROFIT"|"EXIT", new_sl=..., new_spot_sl=..., exit_lots=..., reason="...")`.

Issue one clear verdict: **HOLD** | **TRAIL_SL** | **PARTIAL_BOOK** | **BOOK_PROFIT** | **EXIT** (plus `arm_exit` updates when structure shifts).

---

## 2. SCENARIO 1 — MOVING IN OUR DIRECTION (HOLD / TRAIL / BOOK)

Never choke early momentum at `+5%` to `+10%`. Check `trailing_guidance` before every `TRAIL_SL`:

| Phase | Condition | AI Action |
| :--- | :--- | :--- |
| **0. Ignition Noise** | `mark - entry < atr_cushion` (or `< +5%`), spot holds VWAP/structure, Generals aligned. | **HOLD.** Do **not** touch Option SL or choke `new_spot_sl` (`ATR_BREAKEVEN_VETO` & `0.75× ATR` `ATR_CHANDELIER_VETO` protect here — e.g. `2026-12-29 #24 MFSL` died from choking `SpotSL` at `+1.56%`). Arm `arm_exit` so fast spikes book at 4s speed. |
| **1. Early Risk Cut** | Clean trend (`z_vwap` expanding, aligned flow) below `atr_cushion`, new swing formed. | Trail Option SL at most to `trailing_guidance.safe_max_trail_sl` (**below** `entry_avoid_band[0]`); tighten `new_spot_sl` only beyond `0.75 × 15m ATR` (`trailing_guidance.safe_max_spot_sl`) under VWAP / 20-EMA. |
| **2. Breakeven Unlocked** | `breakeven_unlocked == true` (`mark >= entry + atr_cushion`). | Step up in 1–2 graduated calls (`<= 50%` of `mark - current_SL` per call). Once `max_trail_step` clears `entry_avoid_band[1]`, park `new_sl >= entry_avoid_band[1]` (net-green above spread bounce; **never** inside `[entry - buf, entry + buf)`). |
| **3. Target / Wall (`< 0.8 atr_5m`)** | **Multi-lot (`lots >= 2`):** +25%–35% or wall near.<br>**1-lot (`lots == 1`):** approaching Call/Put Wall. | **Multi-lot:** Call `PARTIAL_BOOK` (`exit_lots=lots//2`, passing runner `new_sl >= entry_avoid_band[1]` / `new_spot_sl` in the **same** call). Trail runner via `chandelier_max_sl` + `arm_exit` giveback lock.<br>**1-lot:** Tighten via `safe_max_trail_sl` + 9-EMA `new_spot_sl`; pre-arm or call `BOOK_PROFIT` immediately if wall stalls + flow flips. |
| **4. Climax / Exhaustion** | Lens overextended (`|vwap_distance_pct| > 2.5 %` or `|z_vwap| > 3.2`), `< 0.4 atr_5m` to wall, opposing orderflow spike *(note: `2.2R` is only a default runner target, not an exhaustion signal)*. | Step SL tightly under last 5m/15m swing or execute full `BOOK_PROFIT`. |

- **Automatic Upward SL Ratchet (`GUARDIAN_AUTO_TRAIL`):** Stays inactive below `+15%` and `atr_cushion` (never chokes opening noise). Once both clear, Guardian automatically ratchets SL upward (`+15%->+4%`, `+22%->+10%`, `+30%->+18%`, `+40%->+28%`, `+55%->+42%`, `+75%->+60%`, `+100%->+80%`) and syncs resting `SL-L` upward in `LIVE`. It **never** books profit on its own — book via `manage_position` or pre-arm `arm_exit`.
- **4 Broker Guards on `TRAIL_SL`:** `ATR_BREAKEVEN_VETO`, `ATR_CHANDELIER_VETO`, `GRADUATED_TRAIL_VETO`, `MICROSTRUCTURE_ENTRY_VETO`.
- **Overrides:** `new_sl <= current_sl` is **always** rejected (even with `FORCE`). `"FORCE"` in `reason` overrides the 4 trailing guards and spot-widening checks only; `EXIT` / `BOOK_PROFIT` / `PARTIAL_BOOK` have zero trail vetoes.

---

## 2B. HOW TO READ `position_math` (HOLD VS BOOK VS EXIT)

Every `get_portfolio()` / `get_trade_pulse()` position includes a `position_math` block. Read it **before** deciding. Note `position_math` assumes zero trend drift — if `p_first_target < p_first_required` or `ev_hold_inr < 0`, **hold only** when live Generals/OFI/structure explicitly support continuation; otherwise exit.

| Field | Meaning | How to use it |
| :--- | :--- | :--- |
| `ev_hold_inr` | EV of holding to order levels minus theta until the hard flat (0 = exit now). | `> 0` means geometry pays to hold. `< 0` means only strong live flow justifies holding. |
| `p_first_target` | P(target hit before stop) under driftless move. | Compare against `p_first_required`. |
| `p_first_required` | Break-even probability needed to justify holding. | `p_first_target > p_first_required` = free hold; below means live trend must carry you. |
| `theta_burn_inr_per_hour` | ₹/hr decay at current mark. | Cost of waiting one more candle. |
| `theta_budget_minutes` | Minutes until theta eats open profit. | If shorter than time your setup needs, book now. |
| `one_sigma_option_move_pts` | Expected 1σ 15m option swing. | Any stop `< 0.5×` this is noise. |
| `stop_distance_in_noise_units` | Distance from mark to stop, in sigma units. | `< 1.0` = stop sits inside normal noise. |
| `target_spot_barrier` / `stop_spot_barrier` | Spot levels matching option target/stop. | Watch these spot barriers directly on the underlying. |
| `distance_to_target_atr` | Spot distance to target in 15m ATRs. | `< 0.8` = wall-fight zone; `> 3` = unrealistically far. |
| `r_multiple_open` | Open P&L in units of initial risk. | `+1R` start scaling; `-0.5R` with broken thesis = exit. |
| `giveback_from_peak_pct` | Drawdown from `max_mark_seen`. | Large giveback while spot stalls = move is likely over. |

### Book-level risk and greeks (`get_portfolio()`)

- **`book_risk.open_risk_inr`** — total loss if all open stops fill; `remaining_risk_inr` is what remains of the `₹2,500.00` daily limit (`BOOK_RISK_CAP_EXCEEDED`).
- **`portfolio_greeks`** — `net_delta_inr_per_1pct`, `net_vega_inr_per_vol_pt`, `net_theta_inr_per_day`, and `bias` (`LONG_DELTA` / `SHORT_DELTA` / `FLAT`). Three same-direction positions = one concentrated bet; check `net_delta` and `net_vega` before holding multiple long-premium legs (reported advisory only).

---

## 3. SCENARIO 2 — NOT MOVING IN OUR DIRECTION (PATIENCE VS EXIT)

**Iron Law:** **NEVER widen (lower) `stop_loss` underwater.** Allow for expected T=0 entry spread (`ask - bid`) + friction (~₹60–₹70 naked / double on spreads) right after entry before judging price action.

| Signal | HOLD PATIENCE (Normal Noise) | CUT EARLY (`EXIT` / `PARTIAL_BOOK`) |
| :--- | :--- | :--- |
| **Spot vs Structure** | Spot holds above `spot_stop_loss` & VWAP/20-EMA on shrinking pullback volume. | Decisive 5m close across VWAP/20-EMA on expanding volume toward `spot_stop_loss`. |
| **Generals (8) & Breadth** | Aligned (`>= 5/8` above VWAP on CE / `<= 3/8` on PE); `ad_ratio` supportive. | Heavyweights break VWAP against you; `ad_ratio` flips neutral/opposing. |
| **Orderflow** | Light passive pullback (`|nifty_fut_ofi_z| < 2.0`, or calm `spot_l1_imb` if the local pulse is unavailable). | Sustained aggressive sweep against trade (`|ofi_z| >= 2.0` or sharp `spot_l1_imb` reversal). |
| **OI Walls / GEX** | Target wall still `>= 0.8 atr_5m` away; writers supportive. | Heavy opposing `SHORT_BUILDUP` wall forms `< 0.8 atr_5m` away or GEX flips `LONG_GAMMA_PINNING`. |
| **Stagnation Clock** | `< 45 min` in active window (`< 25 min` on expiry). | `>= 45 min` elapsed (**`>= 25 min`** on `EXPIRY_DAY`, triggers `STAGNATION_WARNING`) without reaching `+15%` / `+atr_cushion` -> exit early to stop theta bleed. |

- **Verdict Rules:**
  - **All/4+ Green:** **HOLD PATIENCE** — let Guardian's initial `stop_loss_option` & `spot_stop_loss` guard silently.
  - **Stalling / Generals Neutral:** Multi-lot -> `PARTIAL_BOOK` 50%; 1-lot stagnant `>= 45m` (`25–30m` 0-DTE) -> `EXIT` early, preserving 50%–75% of risk.
  - **Generals + VWAP + Flow Break:** Call `EXIT` immediately **before** full `HARD_OPTION_SL`.
  - **Stopped Out by Guardian:** Accept loss; wait **10–15 min** (2–3 completed 5m bars) for a fresh coiled structure, then re-enter only a clean fresh strike via `02_trade_selection.md`.

---

## 3A. ENTRY THESIS INVALIDATION — EXIT BEFORE THE STOP

Name the invalidation **when you enter**, then act on it as `EXIT(trade_id=<ID>, reason="THESIS_INVALIDATED: ...")` the moment it breaks. Waiting for the hard SL turns a small loss into a maximum loss.

- **What counts as invalidation:** spot on the wrong side of VWAP, `six_generals` flipping across 50% (CE needs `>= 4/8` above), `ad_ratio` crossing `1.0`, target wall shifting closer than `0.80 ATR`, or `ev_hold_inr < 0` with `p_first_target < p_first_required` while your entry structure is broken.
- **Mark-to-fill gap is real:** Treat `live_mark` (`bid`) as **optimistic** on size — expect `₹0.4–₹0.9` pt worse on an actual exit fill when liquidity is thin.

---

## 4. SCENARIO 3 — MARKET CONDITIONS CHANGE MID-TRADE

| Regime / Clock Shift | Detection | Required Adjustment |
| :--- | :--- | :--- |
| **`MIDDAY_LULL` (`11:15–12:00`)** | `session.phase == "MIDDAY_LULL"`, breadth/IV compresses. | If `breakeven_unlocked`, lock `new_sl >= entry_avoid_band[1]` or tighten `spot_stop_loss` under 15m swing. Cancel weak `ARMED` triggers. |
| **Europe / LSE Opens (`12:00–13:30+`)** | `session.phase` transition + flow spike. | Hold if flow confirms direction; `EXIT` or `BOOK_PROFIT` immediately if opening sweep reverses against position. |
| **GEX Flip to Pin** | `gex_nuvama.gex_regime == "LONG_GAMMA_PINNING"` near `max_pain`. | Take `BOOK_PROFIT` earlier at wall / straddle boundary instead of holding for home runs. |
| **India VIX Spike (`> 22` or `+10%`)** | `india_vix` surges; spreads widen. | Scale out `>= 50%` of profitable naked longs into the IV pop (`PARTIAL_BOOK`/`BOOK_PROFIT`). New entries = Debit Spreads only. |
| **IV Crush / Theta Bleed** | Spot flat/slow grind, yet option `live_mark` drops steadily. | `Spot SL` will **not** catch IV crush. If option drops `> 1.25× option_atr_15m` off peak while spot stalls, `PARTIAL_BOOK` or `EXIT`. |
| **`14:40` & `14:55` Clocks** | `hhmm_ist >= "14:40"` or `EXPIRY_DAY` near `14:55`. | Cancel all remaining `ARMED` triggers at `14:40` (`list_triggers` → `cancel_trigger`). Guardian closes open `0-DTE` contracts at `14:55` (`HARD_EOD_1455`); prefer booking cleanly before `14:55`. |
| **Stock `E-5` Delivery** | Non-index `trading_days_to_expiry <= 5`. | Close manually before `15:05 IST` (ahead of Guardian's `15:10` auto-exit). |

- **Manual Override Audit & `mark(bid)` Optimism:** If the owner manually exits/enters via UI or broker (`corr=NA`), journal `who / why / counterfactual` and expect `₹0.4–₹0.9` pt slippage on thin fills.

---

## 4A. WHAT GUARDIAN HANDLES EVERY 4s VS WHAT YOU MANAGE

- **Guardian auto-enforces every 4s:** hard option/spot stops, armed `arm_exit` target/giveback/spot-barrier rules, upward-only auto-trail once `>= +15%` + `atr_cushion` clears, `E-5` delivery exit (`15:10`), `0-DTE` hard flat (`14:55`), and EOD square-off (`15:25` normal / `15:20` expiry).
- **`LIVE` vs `PAPER` stops:** In `LIVE`, single-leg stops rest as SEBI-compliant exchange `SL-L` orders synced upward on every trail; in `PAPER`, Guardian fills stops on its 4s quote poll.
- **What Guardian NEVER decides on its own:** macro flow flips, `position_math` edge collapse, or discretionary targets — **you** stay responsible for calling `get_trade_pulse(mark_read=True)` every `1–2m` (`2–4m` calm runners) and executing `manage_position(...)` or updating `arm_exit(...)`.

## 5. TRUE INTRADAY DRAWDOWN & COOLDOWN

- **Hard-enforced in code:** `authorize_entry()`, `get_trading_authority()`, `get_portfolio()`, and `get_trade_pulse()` all compute **`combined_daily_pnl_inr = today_realized_pnl_inr + total_unrealized_pnl_inr`**. Guardian continuously records `mfe_pct` / `mae_pct` excursions on open trades.
- **2 consecutive losses within 30m:** `[COOLDOWN_30M_ACTIVE]` triggers and **`authorize_entry()` hard-rejects (`COOLDOWN_30M_ACTIVE`)** new entries/triggers for 30 minutes (`cooldown_50pct_breached` also warns whenever combined loss reaches `>= 50%` of the daily limit).
- **Combined loss <= daily loss limit (`-12.5%` = `-₹2,500` on `₹20,000` demat budget):** Hard stop for the day (`drawdown_halted = true`, `authorize_entry` blocks new entries).

## 5A. PORTFOLIO RISK — BOOK, NOT TRADE

- **HARD** the per-trade cap (`max_single_trade_risk_inr`), the ticket cap
  (`tier_1_super_setup_budget_inr`) and `BOOK_RISK_CAP_EXCEEDED` all apply before entry.
- **HARD** `book_risk.open_risk_inr` is the sum of every open trade's remaining loss at its
  **current** stop; `remaining_risk_inr` is what is left of the daily limit.
- **NEVER** treat long NIFTY + long BANKNIFTY + high-beta stock CE as three ideas: check
  `portfolio_greeks.net_delta_inr_per_1pct` first, and cap the total.
- **NEVER** hold several long-premium positions into an IV-crush window without checking
  `net_vega_inr_per_vol_pt`.
- Portfolio greeks are **reported, not enforced**, until a cap exists in code. Say so when
  you rely on them.

| Check | Read | If it fails |
|---|---|---|
| New trade fits book risk | `book_risk.open_risk_inr` + new `max_risk` | trail an existing stop, cut lots, or a debit spread |
| Same direction as the book | `portfolio_greeks.bias` | smaller size, or a hedge — not a fourth copy |
| Same index beta | `net_delta_inr_per_1pct` | pick an uncorrelated underlying or stand aside |
| Theta rent | `net_theta_inr_per_day` | book profit on the weakest long-premium leg |
| Vega into an event | `net_vega_inr_per_vol_pt` | scale out before the event, not after |

Journal the book numbers you read (`open_risk_inr`, `remaining_risk_inr`,
`net_delta_inr_per_1pct`) with the decision.

## 8. Failure modes → reason codes
| Code | Mandatory next step |
|---|---|
| `SAFE_MODE_EXIT_COOLDOWN` | Wait out the cooldown; exits stay allowed. |
| `SAFE_MODE_ACTIVE` | `08_safe_mode.md`; reduce risk only. |
| `RECONCILIATION_REQUIRED` | No new entries; reconcile the book. |
| `ZERO_DTE_ENTRY_CUTOFF` | No new 0-DTE entry after 14:30 on expiry day. |
| `OUTSIDE_ENTRY_WINDOW` | Management only; the clock forbids entries. |
| `INVALID_TRAIL_SL` / `ATR_BREAKEVEN_VETO` / `MICROSTRUCTURE_ENTRY_VETO` | Use the guidance's `safe_max_trail_sl`; never widen a stop. |
| `HARD_OPTION_SL` / `HARD_SPOT_SL` | The stop fired: accept it, journal it, then wait 10–15 min for a fresh structure. |
| `HARD_EOD_SQUARE_OFF` / `HARD_DELIVERY_EXIT` | The clock closed it; write the missed management clock into `LESSONS.md`. |

## 9. Exit criteria
Every position is closed or carries a valid, tightened stop, and the cycle verdict is
journaled.

## 10. Handover
`07_post_trade_review.md` when flat after EOD square-off (`15:25` normal / `15:20` expiry CAS); `02_trade_selection.md` when flat with
entries still allowed.

## 11. Related
Operator router: `ai-docs/00_START_HERE.md` · Code paths (DEVELOPER mode only): `ARCHITECTURE.md`.
