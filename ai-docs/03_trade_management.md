# 03 — ACTIVE TRADE MANAGEMENT ("DEAL WITH TRADE")

**Scope:** Read whenever **>= 1 position is OPEN** or **>= 1 trigger is ARMED**.  
**Control Split:** AI Agent controls all discretionary `TRAIL_SL`, `PARTIAL_BOOK`, `BOOK_PROFIT`, and `EXIT` actions via `manage_position`, and the owner can also trigger `BOOK_PROFIT` / `EXIT` directly from the local Net P&L UI (`./run_trader.sh ui`, `127.0.0.1:8778`). Guardian polls ~4s for emergency exits (`HARD_OPTION_SL`, `HARD_SPOT_SL`, `E-5/E-4` delivery, `EOD`), and when `guardian_auto_trail.enabled: true` in `strategy.yaml` it deterministically ratchets protective SL **strictly upward** on breakeven unlock and `profit_lock_tiers` (`GUARDIAN_AUTO_TRAIL`). System **never** lowers an SL or books profit autonomously.

---

## 1. Header
Phase 03 · TRADE MANAGEMENT · 09:25 – 15:25 IST (15:20 expiry day, 14:55 for 0-DTE).

## 2. Read first
`AGENTS.md`, `ai-docs/00_START_HERE.md`, `ai-docs/04_execution_failures.md`,
`ai-docs/02_trade_selection.md`, `ai-docs/04_execution_failures.md`.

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
- **HARD** on fast scalps (`ScalpTgt` goal from `audit_sl_sizing` / `inspect_symbol`) or 1-lot trades where `guardian_auto_trail` stays inactive below `+15%`, pre-arm a protective exit via `arm_exit` (or atomically at entry) with `target_option=scalp_target` and optional `activate_profit_inr` (`>= +18%` of ticket, never `< +15%`) instead of waiting on 3-minute chat polling or guessing exit vs hold.

## 6. Decision table
The Scenario 1/2/3 and position-math tables in §2–§4 below are the decision table.

## 7. Output
One verdict per cycle (`HOLD` / `TRAIL_SL` / `PARTIAL_BOOK` / `BOOK_PROFIT` / `EXIT`),
journaled with the position math it was based on.

---

## 1. MONITORING LOOP (4s PRE-ARMED EXITS + 1–2 MIN PULSE ON ACTIVE / 0-DTE)

- **Arm 4s exit protection immediately after fill (`arm_exit`):** Guardian (`4s` loop) never invents a target on its own (`autonomous_management_enabled: false`), so pre-authorize your exact exit plan via `arm_exit`:
  - **Target / Spot-Barrier Book:** set `target_option` (`ScalpTgt` capped inside `85%` wall room for intraday scalps, or `RunnerTgt` on broad trends) and/or `spot_condition` + `spot_target` (next OI wall) -> executes `BOOK_PROFIT` (or `PARTIAL_BOOK` when `lots >= 2`) inside `<= 4s` without waiting for AI wakeups.
  - **Post-Threshold Giveback Lock (zero early choking):** set `activate_profit_inr` (use `scalp_giveback_activate_inr` or `>= +18%` ticket, strictly respecting the `+15%` `LESSONS.md` noise floor) + `giveback_pct` (e.g. `0.40`, optional `floor_profit_inr`). It stays completely dormant through normal `-5%..+10%` opening noise, arms once peak PnL reaches `activate_profit_inr`, and closes in `<= 4s` if gain pulls back `giveback_pct` from peak.
  - **Spot-Level Auto-Abort / Spot Trail:** e.g. `spot_condition="GTE"|"LTE"`, `spot_target=<VWAP reclaim>`, `confirm_polls=2`, `action="EXIT"` or `"TRAIL_SL"`.
- **Fast one-shot check (`1–2m` in-trade / `0-DTE`, `2–4m` calm runners):** Call hot MCP **`get_trade_pulse(mark_read=true)`** (preferred: live MTM + `<= 25s` Guardian flow cache; pass `force_refresh=true` only to force a full rescan) or run `./run_trader.sh pulse --mark-read` — returns live `six_generals`, `ad_ratio`, `pulse_fresh`/`OFI_Z`, combined `realized + unrealized` PnL, **`minutes_open` (`[STAGNATION_CHECK]`)**, `live_mark` (`bid`), **`trailing_guidance`**, `Hold:` position math, `ArmedTriggers`, **`ArmedExits`**, and latest alerts (including `PROFIT_MILESTONE_REACHED` at `+₹750/+₹1,500/+₹2,500` and `PROFIT_GIVEBACK_WARN`).

Issue one clear verdict: **HOLD** | **TRAIL_SL** | **PARTIAL_BOOK** | **BOOK_PROFIT** | **EXIT** (plus `arm_exit` updates when structure shifts).

---

## 2. SCENARIO 1 — MOVING IN OUR DIRECTION (HOLD / TRAIL / BOOK)

Never choke early momentum at `+5%` to `+10%`. Check `trailing_guidance` before every `TRAIL_SL`:

| Phase | Condition | AI Action |
| :--- | :--- | :--- |
| **0. Ignition Noise** | `mark - entry < atr_cushion`, spot holds VWAP/structure, Generals aligned. | **HOLD.** Do not touch Option SL (`ATR_BREAKEVEN_VETO` protects here). Arm `arm_exit` (`target_option` at OI wall and/or `activate_profit_inr` giveback lock) so fast spikes are captured at 4s speed without choking early noise. |
| **1. Early Risk Cut** | Clean trend (`z_vwap` expanding, aligned flow) below `atr_cushion`, new swing formed. | Trail Option SL up to `trailing_guidance.safe_max_trail_sl` (**below** `entry_avoid_band[0]`); tighten `new_spot_sl` under VWAP / 20-EMA. |
| **2. Breakeven Unlocked** | `breakeven_unlocked == true` (`mark >= entry + atr_cushion`). | Step up in 1–2 graduated calls (`<= 50%` of `mark - current_SL` per call). Once `max_trail_step` clears `entry_avoid_band[1]`, park `new_sl >= entry_avoid_band[1]` (net-green above spread bounce; **never** inside `[entry - buf, entry + buf)`). |
| **3. Target / Wall (`< 0.8 atr_5m`)** | **Multi-lot (`lots >= 2`):** +25%–35% or wall near.<br>**1-lot (`lots == 1`):** approaching Call/Put Wall. | **Multi-lot:** Call `PARTIAL_BOOK` (`exit_lots=lots//2`) — can pass runner `new_sl` / `new_spot_sl` in the **same** call (`_apply_partial_runner_sl`, bypasses trail vetoes, so manually set `new_sl >= entry_avoid_band[1]`). Trail runner via `chandelier_max_sl` + `arm_exit` giveback lock.<br>**1-lot:** Tighten via `safe_max_trail_sl` + 9-EMA `new_spot_sl`; pre-arm or call `BOOK_PROFIT` immediately if wall stalls + flow flips. |
| **4. Climax / Exhaustion** | Lens overextended (`|vwap_distance_pct| > 2.5 %` or `|z_vwap| > 3.2`), `< 0.4 atr_5m` to wall, opposing orderflow spike. (`2.2` is **not** an exhaustion level — it is `authorize_entry`'s default target fallback: `entry + 2.2 × risk_per_share` when no `target_option` is passed.) | Step SL tightly under last 5m/15m swing or execute full `BOOK_PROFIT`. |

- **Automatic Upward SL Ratchet (`guardian_auto_trail.enabled: true`):** Guardian (`4s` loop) automatically locks breakeven + `friction_cushion_bps` once `breakeven_unlocked == true`, ratchets upward at `profit_lock_tiers` (`+15%->+4%`, `+22%->+10%`, `+30%->+18%`, `+40%->+28%`, `+55%->+42%`, `+75%->+60%`, `+100%->+80%`), and modifies Dhan's resting `SL-L` upwards in `LIVE` mode (`GUARDIAN_AUTO_TRAIL`). Guardian also caches `last_known_marks` so exit/EOD fills never silently fall back to stale entry price on a missing tick. Profit booking still **never** happens autonomously — it happens ONLY when CIO calls `manage_position` or explicitly pre-arms rules via `arm_exit` (directly or via `arm_trigger` exit plan).
- **Exact BSM trail cushion & breakeven unlock:** `trailing_guidance.option_atr_15m` is exact BSM adverse repricing across one 15m ATR (`adverse_option_move_pts`, bounded by option price; `gamma_contribution_pts` shows the convexity offset vs linear delta). Guardian `auto_trail` waits until both `gain >= +15%` (`profit_lock_tiers[0]`) and `mark - entry >= atr_cushion` (`breakeven_unlocked == true`) so early `< +15%` noise is never choked prematurely.
- **4 Broker Guards on `TRAIL_SL`:** `ATR_BREAKEVEN_VETO`, `ATR_CHANDELIER_VETO`, `GRADUATED_TRAIL_VETO`, `MICROSTRUCTURE_ENTRY_VETO`.
- **Overrides:** `new_sl <= current_sl` is **always** rejected (even with `FORCE`). `"FORCE"` in `reason` overrides the 4 trailing guards and spot-widening checks only; `EXIT` / `BOOK_PROFIT` / `PARTIAL_BOOK` have zero trail vetoes.

---

## 2B. HOLD / BOOK / EXIT IS ARITHMETIC (`position_math`)

Every `get_portfolio()` / `get_trade_pulse()` position now carries a `position_math` block from `execution/analytics/position_math.py`. Read it **before** deciding. It is advisory telemetry, not an autonomous exit — the machine still never books profit or cuts a trade on its own.

| Field | Meaning | How to use it |
| :--- | :--- | :--- |
| `ev_hold_inr` | EV of holding to the two order levels, minus theta paid until the hard flat. **Driftless** (no trend assumed). Expressed from the current mark, so "exit now" is exactly 0. | `> 0` means the geometry alone pays you to stay. `< 0` means you are holding because you believe in a trend — say which evidence. |
| `p_first_target` | P(target touched before stop) under the same driftless null. | Compare against `p_first_required`. |
| `p_first_required` | The break-even probability of touching target that justifies holding (solves the EV for p, including theta). | `p_first_target > p_first_required` = hold is free. A gap below means **your directional conviction is the only thing paying** — if you cannot name it, exit. |
| `theta_burn_inr_per_hour` | ₹ of premium decay per trading hour at the current mark. | The cost of "waiting one more candle". |
| `theta_budget_minutes` | Minutes of patience the current open profit buys before theta eats it all. | If it is shorter than the time your thesis needs, book — do not donate the gain to decay. |
| `one_sigma_option_move_pts` | One-sigma premium swing (delta + gamma) for a one-sigma spot move. | A stop closer than ~0.5× this is noise. Same number the entry gate uses. |
| `stop_distance_in_noise_units` | Distance from mark to stop, in those sigma units. | `< 1.0` means the stop sits inside one normal swing — expect a stop-out that says nothing about the thesis. |
| `target_spot_barrier` / `stop_spot_barrier` | The premium target/stop converted to **underlying levels** (inverse Black-Scholes; `spot_stop_loss` wins when supplied). | These are the levels to watch on the index, not the premium arithmetic. |
| `distance_to_target_atr` | Spot distance to target in 15m ATRs. | `< 0.8` = wall-fight zone (see §2 phase 3); `> 3` = the target is a hope, not a plan. |
| `r_multiple_open` | Open P&L in units of the trade's own initial risk. | `+1R` is where scaling decisions start; `-0.5R` with a broken thesis is where exits start. |
| `giveback_from_peak_pct` | How far the mark has fallen from its best print (`max_mark_seen`). | A large giveback while spot stalls is the cleanest "the move is over" tell. |

**Horizon rule:** `theta_cost_to_flat_inr`, `p_touch_*` and `ev_hold_inr` use **time remaining before the mandatory flat**, not the option's expiry — this book force-closes every day, so a barrier that "might be touched next week" is worthless today. `dte_days` still sets the greeks (decay/gamma/vega).

**What is deliberately NOT modelled:** drift. There is no measured intraday edge yet (tape AUC ≈ 0.5 until ~20 sessions exist), so the module refuses to invent one. `p_first_target` is what the market gives you for free; the gap to `p_first_required` is exactly the conviction you must supply.

### Book-level risk and greeks (the hidden single bet)

`get_portfolio()` also returns:

- **`book_risk.open_risk_inr`** — total loss if every stop fills at its current level; `remaining_risk_inr` is what is left of the daily limit (`daily_drawdown_hard_halt_pct` = `₹2,500.00` on `₹20,000` budget in `execution/strategy.yaml`). This is the number `BOOK_RISK_CAP_EXCEEDED` enforces at entry.
- **`portfolio_greeks`** — `net_delta`, `net_delta_inr_per_1pct`, `net_vega_inr_per_vol_pt`, `net_theta_inr_per_day`, and a `bias` (`LONG_DELTA` / `SHORT_DELTA` / `FLAT`), short hedge legs netted off.
  - Three "different" positions in the same direction are **one bet**. Check `net_delta_inr_per_1pct` before adding a fourth idea that is really the same idea; check `net_vega` before holding several long-premium positions into an IV-crush window; check `net_theta` to see the hourly rent the book pays for existing.

---

## 3. SCENARIO 2 — NOT MOVING IN OUR DIRECTION (PATIENCE VS EXIT)

**Iron Law:** **NEVER widen (lower) `stop_loss` underwater.** Allow for expected T=0 entry spread (`ask - bid`) + friction (~₹60–₹70 naked / double on spreads) right after entry before judging price action.

| Signal | HOLD PATIENCE (Normal Noise) | CUT EARLY (`EXIT` / `PARTIAL_BOOK`) |
| :--- | :--- | :--- |
| **Spot vs Structure** | Spot holds above `spot_stop_loss` & VWAP/20-EMA on shrinking pullback volume. | Decisive 5m close across VWAP/20-EMA on expanding volume toward `spot_stop_loss`. |
| **Generals (8) & Breadth** | Aligned (`>= 5/8` above VWAP on CE / `<= 3/8` on PE); `ad_ratio` supportive. | Heavyweights break VWAP against you; `ad_ratio` flips neutral/opposing. |
| **Orderflow** | Light passive pullback (`|nifty_fut_ofi_z| < 2.0`, or calm `spot_l1_imb` if the local pulse is unavailable). | Sustained aggressive sweep against trade (`|ofi_z| >= 2.0` or sharp `spot_l1_imb` reversal). |
| **OI Walls / GEX** | Target wall still `>= 0.8 atr_5m` away; writers supportive. | Heavy opposing `SHORT_BUILDUP` wall forms `< 0.8 atr_5m` away or GEX flips `LONG_GAMMA_PINNING`. |
| **Stagnation Clock** | `< 45 min` in active window (`< 25 min` on expiry). | `>= 45 min` elapsed (**`>= 25 min`** on `EXPIRY_DAY` — `cio_helper: stag_limit = 25 if is_expiry_day else 45`; Guardian also emits a one-time `STAGNATION_WARNING` alert) without reaching `+15%` / `+atr_cushion` -> exit early to stop theta bleed. |

- **Verdict Rules:**
  - **All/4+ Green:** **HOLD PATIENCE** — let Guardian's initial `stop_loss_option` & `spot_stop_loss` guard silently.
  - **Stalling / Generals Neutral:** Multi-lot -> `PARTIAL_BOOK` 50%; 1-lot stagnant `>= 45m` (`25–30m` 0-DTE) -> `EXIT` early, preserving 50%–75% of risk.
  - **Generals + VWAP + Flow Break:** Call `EXIT` immediately **before** full `HARD_OPTION_SL`.
  - **Stopped Out by Guardian:** Accept loss; wait **10–15 min** (2–3 completed 5m bars) for a fresh coiled structure, then re-enter only a clean fresh strike via `02_trade_selection.md`.

---

## 3A. ENTRY THESIS INVALIDATION — EXIT BEFORE THE STOP (2026-12-03)

Name the invalidation **when you enter**, then act on it as `EXIT` with `reason=THESIS_INVALIDATED` the moment it breaks. Waiting for the hard SL instead is how a small loss becomes a maximum loss.

- **What counts as the reason being gone:** spot on the wrong side of VWAP, the `six_generals` VWAP count flipping through 50 % (CE needs `>= 4/8` above), `ad_ratio` crossing 1.0, the target wall walking further away in ATR, or `position_math.ev_hold_inr < 0` with `p_first_target < p_first_required` while the structure that justified the trade is broken.
- **Worked record — `BAJFINANCE26DEC1120CE`, 2026-12-03:** entered ₹21.20 at 09:45 on a `FLOW_BREAKOUT`; by 09:51 spot was 1085.8 (below VWAP 1087.68), Generals `0/8` above VWAP, `AD 1.55 → 0.73`, hold EV −₹170, `R = −0.45`, `SL/σ = 0.61`. Cut on the invalidation rather than the stop.
- **Mark-to-fill gap is real:** the displayed mark was ₹20.20, the exit filled **₹19.35** — 0.85 pt of lag on a 750-lot. Treat the `Px: mark(bid)` line as **optimistic**; expect ₹0.4–0.9 pt worse on the fill at this size. The trade closed **net −₹1,469.96** (gross −₹1,387.50 + ₹82.46 friction) against a ₹1,650 maximum.
- **Reset is a boundary, not an eraser:** `python3 execution/core/reset_budget.py --capital <INR> --reset-ledger` archives the session's paper trades (`ARCHIVED`) and empties the day's PnL. Use it at a **new session boundary**; the archived rows stay queryable for the EOD review, so a red day cannot be hidden that way — only continued honestly.

---

## 4. SCENARIO 3 — MARKET CONDITIONS CHANGE MID-TRADE

| Regime / Clock Shift | Detection | Required Adjustment |
| :--- | :--- | :--- |
| **`MIDDAY_LULL` (`11:15–12:00`)** | `session.phase == "MIDDAY_LULL"`, breadth/IV compresses. | If `breakeven_unlocked`, lock `new_sl >= entry_avoid_band[1]` or tighten `spot_stop_loss` under 15m swing. Cancel weak `ARMED` triggers. |
| **Europe / LSE Opens (`12:00–13:30+`)** | `session.phase` transition + flow spike. | Hold if flow confirms direction; `EXIT` or `BOOK_PROFIT` immediately if opening sweep reverses against position. |
| **GEX Flip to Pin** | `gex_nuvama.gex_regime == "LONG_GAMMA_PINNING"` near `max_pain`. | Take `BOOK_PROFIT` earlier at wall / straddle boundary instead of holding for home runs. |
| **India VIX Spike (`> 22` or `+10%`)** | `india_vix` surges; spreads widen. | Scale out `>= 50%` of profitable naked longs into the IV pop (`PARTIAL_BOOK`/`BOOK_PROFIT`). New entries = Debit Spreads only. |
| **IV Crush / Theta Bleed** | Spot flat/slow grind, yet option `live_mark` drops steadily. | `Spot SL` will **not** catch IV crush. If option drops `> 1.25× option_atr_15m` off peak while spot stalls, `PARTIAL_BOOK` or `EXIT`. |
| **`14:40` & `14:55` Clocks** | `hhmm_ist >= "14:40"` or `EXPIRY_DAY` near `14:55`. | Cancel all remaining `ARMED` triggers at `14:40`. Guardian also forcibly squares off open `0-DTE` contracts at `14:55` (`EXPIRY_DAY_FLAT_1455` / `HARD_EOD_1455`); prefer booking cleanly before `14:55`. |
| **Stock `E-5` Delivery** | Non-index `trading_days_to_expiry <= 5`. | Close manually before `15:05 IST` (ahead of Guardian's `15:10` `HARD_E5_DELIVERY_EXIT`). |

- **Manual Override Audit & `mark(bid)` Optimism:** Any manual exit/entry outside the desk (`corr=NA` on Dhan or forced exit) must be journaled with `who / why / counterfactual` (example: 24 Dec `10:00` manual scratch `+₹3.25` gross cost `~₹60–₹71` statutory/charge drag). Always treat `Px: mark(bid)` as optimistic on size — expect `₹0.4–₹0.9` pt worse on fills when thin.

---

## 4A. STOP FILLS ARE AN EXECUTOR PROPERTY, NOT A MARKET PROPERTY

- `guardian.py` polls every `--poll` seconds (**default 4 s**) and sends a **market/marketable** exit order when triggered. In `PAPER` mode it does not rest an exchange order; in `LIVE` mode (`LiveDhanExecutionBroker`), single-leg entries immediately rest a SEBI-compliant protective `SL-L` on Dhan and `TRAIL_SL` / `GUARDIAN_AUTO_TRAIL` modifies that resting trigger upward while spot-stop and EOD exits remain Guardian-polled at 4 s. A 5-minute candle contains ~75 decision points, not one.
- The MC prices the stop fill for that executor: overshoot past the trigger scales with `sqrt(poll/bar)` (`executor_poll_seconds` in `strategy.yaml`), not with the whole bar's range. Setting it to `300` reproduces the old adversarial fill (stop priced halfway to the bar low) and overstates the loss.
- **Consequence:** `P(stop)` is nearly identical under both conventions (≈38.9% vs 38.7% on 0-DTE) but EV differs by ~₹240 per 2-lot trade. Detection was always right; only the **fill price** was wrong. Never diagnose an EV problem from probability shifts alone — check the exit price.
- Run `python execution/analytics/ev_parity.py --poll 4` after changing anything in the lifecycle. It reconciles the production engine against a fine-grid reference on the same trade: `AGREE` = gap inside one round-trip friction, `DIVERGENT` = the EV is a modelling artefact and must not be sized. `--poll` must equal the guardian `--poll` actually in service (and `strategy.yaml: executor_poll_seconds`); parity proves the *model*, not that the running daemon uses it.
- **Tape — the part parity cannot prove:** guardian appends every poll to `execution/runtime/tape/tape_<date>.db`. `./run_trader.sh tape-report` scores the setup detector and the lifecycle outcome per session (mean AUC ± spread; under 20 sessions it is advisory only). AUC ≈ 0.5 means the whole pipeline has no *measured* edge yet — every rupee of EV you size in that state is a ranking heuristic, not a validated edge. `./run_trader.sh selftest` is the fast gate (tape harness + EV parity + suite).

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
`execution/analytics/position_math.py`, `execution/trade/broker_execution.py` (`manage_position`),
`execution/trade/guardian.py`, `execution/cockpit/cio_helper.py` (`run_pulse`).
