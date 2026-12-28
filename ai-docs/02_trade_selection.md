# 02 — TRADE SELECTION & ENTRY CALIBRATION

**Universe:** **NSE-only Indices** (`NIFTY`, `BANKNIFTY`, `FINNIFTY`, `MIDCPNIFTY`; **BSE `SENSEX` / `BFO` is NOT traded**) + **~218 liquid NSE F&O stocks** (`NFO-OPT`). During nearest-expiry stock `E4_BAN` (`<= 4` trading days to front expiry), `authorize_entry` still blocks front-month contracts under the T-4 physical delivery ban, while `get_briefing` and `inspect_symbol` roll stock scans to the next non-banned expiry when liquid option quotes exist alongside `NIFTY` (#1) and `BANKNIFTY` (#2).  
**Instruments:** Long `CE`, Long `PE`, or Vertical Debit Spread (`short_contract` — currently disabled via `spread_entry_enabled: false`). Short selling / naked writing is blocked.

---

## 1. Header
Phase 02 · TRADE SELECTION · 09:25 – 14:40 IST (entries only).

## 2. Read first
`AGENTS.md`, `ai-docs/00_START_HERE.md`, `ai-docs/04_execution_failures.md`,
`ai-docs/03_trade_management.md` (portfolio risk).

## 3. Objective
Answer the one goal — where money is flowing now and where it will flow next (which
sector, which name) — then find one candidate whose evidence survives the audit, price a
stop outside the noise, and write the thesis — or stand aside. Do the internet half
(sector catalyst, news, global cues) yourself per `AGENT_DO_THIS.md`.

## 4. Inputs & tools
Allowed: `get_session_context`, `get_compact_radar`, `inspect_symbol`, `audit_sl_sizing`,
`nse_query`, `query_screener`, `get_portfolio`, `arm_trigger`, `authorize_entry`, `log_stand_aside`.
Forbidden: placing orders during `09:15–09:25` quarantine or without a written §5A thesis and structural stop.

## 5. Rules
- **HARD** Step 1 → Step 4 below run in order for every candidate; never skip an audit step for speed.
- **HARD** Pre-Market / Handover intel must already be in today's journal (otherwise finish `01_pre_market.md` steps 3–4 via `00_START_HERE.md` Handover step 6 first).
- **HARD** write the thesis using §5A before any entry call, and verify `RecSL` + `ScalpTgt` + wall room (`wallBoxed` → `log_stand_aside`).
- **NEVER** enter `NIFTY` / `BANKNIFTY` against chop (`RegimeGate: RANGEBOUND_STAND_ASIDE`, or `AD < 1.25` on CE / `AD > 0.80` on PE with flat `8 Generals`), or force a box trade within `15 min` before `12:30` Frankfurt / `13:30` LSE opens — inspect rolled next-expiry sector stocks or wait.
- **NEVER** relax a pillar, widen a stop, or raise a target to make EV look positive.

## 6. Decision table
Follow the 4-step Selection Workflow immediately below plus the flow, veto, and failure tables in §1–§8.

## 7. Output
Either an accepted entry/trigger (`authorize_entry` / `arm_trigger` with thesis journaled) or `log_stand_aside` naming the pillar that failed.

---

## 1. SELECTION WORKFLOW (STEPS 1 → 4) & LIVE MONEY FLOW

1. **Scan market & tradability:** Call `get_compact_radar(force_refresh=True)` (or `./run_trader.sh radar`). Check `RegimeGate` (`RANGEBOUND_STAND_ASIDE`), `eight_generals`, `AD`, `FlowNow` (`d5`/`d15`), Dhan `OFI`, and rolled next-expiry stocks under `E4_BAN`.
2. **Confirm symbol catalyst:** Run `nse_query(tool_name="cm_get_live_gainers")` / `nse_query(tool_name="cm_get_live_indices")`, `query_screener(mode="company", symbol="<SYM>")` (on stocks), and a quick `search_web` on why the shortlisted sector/name is moving now and where money flows next.
3. **Audit risk, wall room & EV:** Call `inspect_symbol(symbol="<SYM>", query_screener_live=False, query_nse_mcp=True)` (pass `query_screener_live=True` on stocks to pull live Screener flags) + `audit_sl_sizing(symbol="<SYM>", direction="CE"|"PE", spot_sl=<LEVEL>, strike=<STRIKE>, lots=1)` (`RecSL <= ₹1,650`, `ScalpTgt` net ₹ inside `85%` wall room, spread `<= 2.5%`, `>= 3` evidence pillars, CUDA MC EV).
4. **Execute or skip:** Arm `arm_trigger(...)` (`confirm_polls >= 2`, `max_2m_rank <= 0.85`) at the pivot/retest — or `authorize_entry(...)` on confirmed breakouts — **attaching `arm_target_exit=True` (`target_option=<ScalpTgt>`, optional `exit_giveback_activate_inr >= +18%`)**, OR call `log_stand_aside(symbol="<SYM>", reason="...")`.

Prefer `get_compact_radar(force_refresh=true)` (~20-line hot digest) over raw `get_briefing()` (~196 KB JSON). Verify freshness, then evaluate flow:

| Signal Field | Bullish (`CE`) | Bearish (`PE`) | Neutral / Skip |
| :--- | :--- | :--- | :--- |
| **`six_generals`** (`regime`, `above_vwap_count` as `n/8`) | `STRONG_INSTITUTIONAL_BULLISH` (`weighted_avg_chg_pct >= +0.35` **and** `>= 5` of 8 above VWAP) else `MILD_BULLISH_BIAS` (any `> 0`) | `STRONG_INSTITUTIONAL_BEARISH` (`<= -0.35` **and** `<= 3` above VWAP) else `MILD_BEARISH_BIAS` (`< 0`) | `NEUTRAL_CHOP` (exactly `0.00`) |
| **`market_breadth.ad_ratio`** | `>= 1.3` | `<= 0.7` | `0.8 – 1.2` |
| **Flow & Orderflow (`d5`/`d15`, `OFI`, `Imb`)** | `FlowNow` rising (`d5 > 0`, `d15 > 0`), `10.5 <= VIX <= 28`, positive `nifty_fut_ofi_z` (or Dhan Futures L2 `OFI`/`Imb`) | `FlowNow` rising on short side or dropping (`d5 < 0`, `d15 < 0`), `10.5 <= VIX <= 28`, negative `ofi_z` / `OFI` | `VIX < 10.5`, `d15 ~ 0`, or `ofi_z ~ 0` |
| **If `pulse_fresh == false`** | Ignore stale local `macro_regime`; lean on live `six_generals`, `ad_ratio`, `d5`/`d15`, Dhan Futures L2 `OFI`, `spot_l1_imb`, and NSE MCP. | Same — rely on Kite, Dhan Pro & NSE MCP. | — |
| **`sector_heatmap` & `nse_sector_snapshot`** | Strong `% chg` + high `₹ Cr` turnover in leading sector (and Pro `marketmovers`) | Weak `% chg` + distribution turnover | Chop across sectors |

- **Generals are 8, not 6:** `HDFCBANK, ICICIBANK, RELIANCE, BHARTIARTL, LT, SBIN, INFY, AXISBANK` with Nov 30, 2026 factsheet percent weights `11.09 / 9.99 / 7.65 / 5.40 / 4.07 / 3.98 / 3.46 / 3.31` = ≈ 48.95 % of NIFTY (the briefing label "6 Generals ~42 %" is a legacy string). The executed source is `trader_cockpit.generals_weights`; `strategy.yaml: macro_the_6_generals` now mirrors the same 8 names and weights, so either read agrees.

- **Candidate Filter:**
  - Pick `COILED_READY` (`coiled.is_compressed and not coiled.is_overextended`), `FLOW_BREAKOUT`, or `EMA_PULLBACK` aligned with `six_generals` + leading sector.
  - `FLOW_BREAKOUT` additionally requires `|z_vwap| <= 1.8` on the **σ scale** (`technical_lens.z_vwap`, i.e. `(spot - vwap) / max(6 × ATR_5m, 0.9 % × spot)` — *not* the coiled ATR-unit `Z_VWAP`), price on the trade side of VWAP, slope-fan open **or** `gamma_squeeze_score >= 55`, and (`bars < 12` **or** `efficiency_ratio >= 0.25` **or** `gamma_squeeze_score >= 60`).
  - `EMA_PULLBACK` rescues clean afternoon trend continuations that are > `1.20 ATR` from `09:15` VWAP (`|chg_pct| < 3.2 %`, `vwap_aligned == true`, `ER >= 0.25`, stacked `9/20/40` EMAs with aligned `slope_20`, and spot hugging the `9/20` EMA within `1.25 ATR` of `ema_20` and `<= 0.85 ATR` beyond `ema_9`).
  - **Reject `OVEREXTENDED` — three thresholds on two different scales; never compare them:**
    - `Z_VWAP > 1.20` where `Z_VWAP = |spot - vwap| / max(ATR_5m, 0.001 × spot)` — **ATR units**; enforced by the Coiled EMA Gate 2 (`Climax Overextension Veto`, `modules/coiled_ema/engine.py`), overridden only when the setup qualifies as `EMA_PULLBACK` (pullback into `9/20` EMA, never a vertical blow-off).
    - `|chg_pct| >= 3.2 %` — `authorize_entry`.
    - `|vwap_distance_pct| > 2.5 %` or `|z_vwap| > 3.2` where `z_vwap = (spot - vwap) / max(6 × ATR_5m, 0.009 × spot)` — **σ units, ~6× finer than the ATR unit** (`technical_lens.py`); it is **reported only — `trader_cockpit`'s reject uses the coiled flag and `chg_pct`, not this one**.
    - Also reject `telemetry_open_symbols`, `screener.risk_bucket == "BLOCKED"`, `delivery_blocked == true` (`E-4`).
  - **Sizing Discipline (`₹20,000` Live Budget):** Use `max_affordable_lots` and `friction_pct` from `inspect_symbol` so the ticket stays within `tier_1_super_setup_budget_inr` (`₹20,000`) and risk stays within `max_single_trade_risk_inr` (`₹1,650`, `max_concurrent_positions: 1`). Note `spread_entry_enabled` is currently **`false`** in `execution/strategy.yaml` — only single-leg `CE`/`PE` entries are permitted until spread legging is verified; skip setups whose single-leg risk exceeds `₹1,650`. *(When `spread_entry_enabled` is enabled later in `LIVE`, entry is SEBI hedge-first: BUY long leg, then SELL short leg.)*

- **Entry Placement (where in the leg am I buying?) — `entry_placement.py`, LOG ONLY:**
  - `analyze_symbol_setup` now returns `entry_placement` with `verdict` (`AT_EXTREME` / `LATE` / `UNKNOWN`), `d_atr` (distance from the 30-min leg extreme, in ATR units), `max_distance_atr`, `bars_since_extreme`, `premium_at_extreme` and `overpay_pct`.
  - **Measured from the leg extreme, not from VWAP.** A put bottom is a spot HIGH, which is the opposite side of the `z_vwap` the `OVEREXTENDED` veto uses; that veto fires only at the END of a leg and cannot time an entry.
  - The distance cap scales with the market shape (Kaufman `efficiency_ratio` of the same window): `ROTATING 0.5` / `BALANCED 0.8` / `TRENDING 1.2` ATR, so a trend day is not vetoed for the reason a rotating day is. `overpay_pct` is the premium paid above `premium_at_extreme` (delta-linear), capped at `8 %`.
  - **Control implemented: `RANK_PENALTY_ONLY`.** A `LATE` verdict costs **15 score points** (`LATE_SCORE_PENALTY`), so it ranks below an `AT_EXTREME` setup. It does **not** block: `authorize_entry` does not read `verdict`. A hard block exists as `placement_veto_reason()` behind `VETO_ENABLED = False` and turns on only after a replay over stored sessions shows it moves the entry distribution closer to the extreme without cutting the trigger count to zero. `UNKNOWN` costs 0 — a cold window is not evidence of a late entry.
  - The briefing bucket line and `inspect_symbol` show `Place=<verdict> dATR=<d>/<cap> overpay=<%>`, so the operator sees the placement before clicking.
  - Evidence it is aimed at a real loss: desk trade 682 (2026-12-14, `NIFTY26D1525900PE`) entered ₹120.50 at spot 25,851.8, which is 56.1 pts (9.9 ATR) below the day high and `+40 %` over the contract's own low of ₹86.00.

- **Low-Volatility / No-Payoff Regime Gate (applies BEFORE any candidate audit):**
  - If `india_vix <= 12.5` OR every flow-aligned candidate repeatedly shows negative proxy MC EV with `p_win_target < 5%` across 2+ scan cycles, the session has **direction without velocity** *(CIO policy — no code branch reads VIX ≤ 12.5; the only VIX gate in code is the telemetry band `10.5 ≤ VIX ≤ 28.0`)* — naked long premium is structurally unprofitable in this regime (theta + friction dominate any realistic move).
  - Required response: **stand aside** (`log_stand_aside`) or trade **Vertical Debit Spreads only** (defined risk, cheaper theta exposure). Do **not** keep re-scanning for a naked entry or loosen a pillar to force a trade.
  - Regime exits the gate when VIX expands `> 12.5` or a candidate shows `expected_value_inr > 0` at realistic levels.

- **Intraday Flow-Flip Rule (regime transition, e.g. BEARISH -> BULLISH):**
  - On a regime flip, the first positive-EV candidate is almost always the most **overextended** one (index/leader already several ATR beyond VWAP). **Never chase the breakout bar.**
  - Wait for the first pullback / retest: at least one completed 5m bar holding the flipped side of VWAP, then `arm_trigger` at the retest barrier (e.g. `GTE` prior swing, or set `reclaim_from_spot=<support>` + `spot_trigger=<bounce>` to buy confirmed dip reclaims without catching a falling knife) instead of a market entry.
  - An `OVEREXTENDED` rejection (coiled `Z_VWAP > 1.20 ATR`) on the flip bar is not a signal to relax — it means the payable entry is the retest, later.
  - Cancel any `ARMED` triggers whose direction opposes the new regime.

- **Rangebound Chop, Breadth Floor & Pre-Open Transition Gate (learned `2026-12-28` `#22`/`#23`):**
  - **`RegimeGate` (`RANGEBOUND_STAND_ASIDE`):** When `get_compact_radar` or `authorize_entry` detects flat 8 Generals (`|weighted_avg_chg_pct| <= 0.25%`) + neutral breadth (`0.80 <= AD <= 1.20`) + (`LONG_GAMMA_PINNING`, negative `realized_today`, or `AD in [0.85, 1.15]` with `ER < 0.25`), `authorize_entry` hard-rejects (`RANGEBOUND_STAND_ASIDE`). Do **not** force index entries; scan rolled next-expiry sector stocks (`spread <= 1.5%`, clean catalyst, `ScalpTgt` feasible) or `log_stand_aside`.
  - **Index Breadth Floor:** Index `CE` requires `AD >= 1.25` and `Generals >= 5/8`; `PE` requires `AD <= 0.80` and `Generals <= 3/8`. After any red session trade (`today_realized_pnl < 0`), raise bar to `AD >= 1.35` / `<= 0.65`, `Generals >= 6/8` / `<= 2/8`, `ER >= 0.35`.
  - **Transition Blackout (`12:15–12:30` Frankfurt, `13:15–13:30` Xetra/LSE):** Do not enter a midday box trade inside 15 minutes before these opens; wait for post-open 5m confirmation or arm a high-conviction retest trigger.

---

## 2. DEEP SETUP AUDIT (`inspect_symbol(symbol=..., query_nse_mcp=true)`)

**Pillar hierarchy — two tiers:**

- **HARD VETO pillars (cannot be outvoted; a fail here = no trade, regardless of the others):**
  - **Liquidity (4):** long-leg spread `<= 2.5%` (hard-enforced default `max_spread_pct=2.5%` in `authorize_entry`).
  - **OI Wall headroom (2):** directional wall `>= 0.80 ATR` away (`CallWall >= Spot`, `PutWall <= Spot`; `code` vetoes `< 0.80`).
- **EVIDENCE pillars (require >= 3 of 3 aligned):** Coiled EMA (`coiled_ema` + `ER >= 0.25` + Spot/VWAP alignment), GEX Regime (`gex_nuvama` + `RV/IV`), flow/momentum alignment (sector + NSE sectoral indices + Generals).

A missing/stale data source (e.g. `pulse_fresh == false`, `screener.is_stale == true`) neutralizes that evidence pillar — it is not a fail, but then the remaining evidence pillars must **all** pass and sizing leans one notch smaller (or Vertical Debit Spread).

1. **Coiled EMA (`coiled_ema` / `technicals`):** Ribbon `ribbon_width_atr <= 0.35` (`MAX_RIBBON_WIDTH_ATR`; the lens field is named `ribbon_spread_atr`) and VWAP distance `Z_VWAP <= 1.20 ATR` (hard veto). `trader_cockpit`'s pillar gate is `|z_vwap| <= 1.8`, but it reads that field name from **either** `coiled_ema` (ATR units) **or** `technical_lens` (σ units) — so recompute VWAP distance in ATR yourself instead of trusting the mixed number. Or take a clean `FLOW_BREAKOUT` with `vwap_aligned == true`, `ER >= 0.25`, and aligned fan slopes. Check `spot_l1_imb`.
2. **Sensibull OI Surface (`sensibull`):** Directional walls (`CallWall >= Spot`, `PutWall <= Spot`) normalized by **`atr_5m`** (`call_headroom_atr` / `put_headroom_atr`, prefer `>= 1.8`, code vetoes `< 0.80`). Remember `change_oi` is intraday vs session `oi_baseline_<date>.json` and deltas default to `±0.50` in Sensibull proxy.
3. **GEX Regime (`gex_nuvama`):** `SHORT_GAMMA_VOLATILITY` favors breakouts; `LONG_GAMMA_PINNING` near `max_pain` favors stand-aside; `TRANSITIONAL_NEUTRAL` requires strong spot/Generals alignment. Check `rv_iv_ratio` (`> 1.0` supports long premium).
4. **Contract & Liquidity (`contracts`):** Entry fills at `ask` (`long_ask - short_bid`), while MTM values at `bid` (`long_bid - short_ask`) — expect immediate `-spread_width - friction` drag at entry. Target `>= 3× hurdle_3x_pts` and check `friction_to_debit_pct` on 4-order spreads (avoid spreads where 4-leg fees exceed ~3% of net debit unless target room is wide).
5. **CUDA Monte Carlo (`monte_carlo` — measure at the levels you will actually trade):**
   - `inspect_symbol` runs a **fixed proxy** (`target=+35% / sl=-18%` per lot using live `effective_dte_days`, calibrated 110-day `calib.json`, and intraday realized daily vol) and reports both `mc_ev_0drift_inr` (driftless null) and live flow-adjusted EV. A negative **proxy** EV is a *screening* result, not a final verdict when all structural pillars pass.
   - **Recalibrate before rejecting:** re-run the payoff at your **actual** intended levels — regime-scaled target (e.g. `target_option ≈ entry + 1.5–2.5 × option_atr_15m` rather than a fixed %, and `stop_loss_option` at the structural spot-barrier-implied level; use `audit_sl_sizing` to derive it).
   - **Machine veto (MC & Regime D):** `authorize_entry` re-runs single-leg MC with your exact `target_option` / `stop_loss_option` (no arbitrary 30% minimum target clamp) using bounded flow drift and rejects when `expected_value_inr < -max(mc_max_negative_ev_inr, mc_max_negative_ev_risk_frac × max_risk)` (defaults `₹150` and `0.15 × max_risk` in `execution/strategy.yaml`; `SEVERELY_NEGATIVE_MONTE_CARLO_EV`). When `rangebound_pin_hard_block` is `true` and live briefing breadth/Generals + pin/post-loss/low-ER confirm Regime D chop, `authorize_entry` enforces `RANGEBOUND_STAND_ASIDE`. Vertical spreads skip MC entirely (`SKIPPED_VERTICAL_SPREAD`) because their payoff is capped — the machine has **no** EV opinion on a spread.
   - **Machine veto (book risk) — `BOOK_RISK_CAP_EXCEEDED`:** the sum of every open trade's *remaining* loss at its **current** stop, plus this trade's risk, must fit inside `daily_loss_limit_inr` (currently `₹2,500.00` = `12.5%` of `₹20,000` budget in `execution/strategy.yaml`). A trailed stop reduces its own contribution automatically. If you hit this, trail an existing stop, cut lots, or use a debit spread — do **not** shrink the stop to sneak under the cap.
   - **Machine veto (stop noise) — `STOP_INSIDE_OPTION_NOISE`:** on a single leg, a stop closer than **0.5 × one-sigma 15-minute option move** (computed from live IV with `delta + 0.5·gamma·dS²`, `position_math.one_sigma_option_move_pts`) is rejected. That risk distance is inside normal premium swing, so the trade is a coin-flip loss by construction. Fix it with a wider structural stop, a cheaper strike, or a vertical. The gate only arms when real 5m history exists (ATR known); with synthetic/absent history it is skipped, not guessed.
   - **CIO bar (two valid payoff regimes — never violate hard vetoes):**
     - **Runner / Trend Target (`>= 2.2 × risk`):** require `expected_value_inr > 0`, `>= round-trip friction`, and `p_win_target >= 15 %`.
     - **Intraday Momentum Scalp (`₹1,000–₹2,000` / `>= 1.25 × risk` and `>= 3× hurdle_3x_pts`):** in driftless mode (`mc_ev_0drift_inr`), OU pull toward VWAP, friction, and a 45m time-stop often leave modest negative zero-drift EV on active setups. When taking an intraday momentum scalp: (1) all hard vetoes must pass (`spread <= 2.5%`, wall headroom `>= 0.80 ATR`, no `OVEREXTENDED` chase unless `EMA_PULLBACK` / retest), (2) live Generals + sector flow + `ER >= 0.25` (or `COILED_READY`) + `Sensibull`/`GEX` align (`>= 2 of 3` evidence pillars, none opposing hard), (3) `authorize_entry` passes its policy MC gate (`expected_value_inr >= -max(mc_max_negative_ev_inr, mc_max_negative_ev_risk_frac * max_risk)`, default `₹150` / `15%`), and (4) book/trail profits promptly via `manage_position` (`BOOK_PROFIT` / `PARTIAL_BOOK` / `TRAIL_SL`) at `+₹1,000–₹2,000` instead of holding for `+40%`.

---

## 2A. POINTS PLAN — EVERY TRADE HAS A POINT TARGET

A direction (good for CE or PE) is not a trade. Before every entry, write the point
plan, in option premium points and spot points:

- **Entry:** live ask (single leg) or `long_ask - short_bid` (spread).
- **Risk in points:** `entry - stop_loss_option` (net debit risk on a spread).
- **Target in points:** `target_option - entry`. Read `recommended_target` from
  `audit_sl_sizing` for runners, or set a realistic barrier/scalp target (`₹1,000–₹2,000`
  per trade on liquid index/stock options); verify it is achievable inside the hold window.
- **Friction hurdle:** the target must clear `hurdle_3x_pts` (3× round-trip friction)
  and be at least `1.25 × risk_per_share` for momentum scalps (`2.2 ×` for runners). A 3, 5 or 8 point target is valid only if it
  clears that barrier; if it does not, the trade loses to fees — skip it.
- **EV in ₹ and win chance:** run `inspect_symbol` / `authorize_entry` at YOUR target
  and stop. Require `authorize_entry`'s machine MC gate to pass (and `expected_value_inr > 0`, `p_win_target >= 15 %` for runner targets).
- **Spot move needed:** target spot barrier − entry spot, in points and in ATR. If the
  move needs more than the 45 min hold or `theta_budget_minutes`, skip it.

Do not fix a target to 50 points. Each opportunity has its own target (3, 5, 8, 15,
20, 100 ...). The size of the target comes from structure and ATR, and the smaller
targets are tested against friction and win chance before entry. Write the point plan
in the thesis TARGET line.

## 3. PRE-ENTRY STRUCTURAL SL CALIBRATION (NEVER CHOKE NOISE)

- **One-shot shortcut:** Call hot MCP **`audit_sl_sizing(symbol, direction, spot_sl, strike, lots)`** or `./run_trader.sh sl-audit <SYMBOL> <CE|PE> --spot-sl <LEVEL>` -> deterministically computes live-IV Black-Scholes `delta` (`effective_dte_days`), `option_atr_15m`, `atr_cushion`, the one-sigma premium swing (`one_sigma_move_pts`) and the smallest stop the machine will accept (`min_noise_stop_pts` = 0.5σ, `STOP_INSIDE_OPTION_NOISE`), structural `RecSL`, wall-aware **`ScalpTgt`** (`1.25× risk / 1.5× option_atr_15m` capped inside `85%` of Sensibull wall room with exact net ₹ profit after 2026 friction, `wallCapped` / `wallBoxed` flags, and optional `gb@+₹...` hint above the `+15%` noise floor), `RunnerTgt` (`2.2× risk`), `max_risk_inr` (`[OK]` / `EXCEEDS_RISK_CAP` / `SL_TOO_DEEP_FOR_STRIKE` / `INVALID_SPOT_SL_SIDE`), and direction-matched vertical debit spread alternative with 4-leg friction % of debit & hurdle.
- **Invariant:** If structural room exceeds `max_single_trade_risk_inr`, **use Vertical Debit Spread (`short_contract`)**, cheaper liquid strike, or **`log_stand_aside`** — never fake a tight SL inside ATR noise.

---

## 4. EXECUTION ACTION

- **Spot waiting at barrier (`COILED_READY`):** `arm_trigger(symbol, direction, spot_condition="GTE"|"LTE", spot_trigger, contract, lots, max_ask_price, stop_loss_option, spot_stop_loss, target_option, ttl_minutes=45, confirm_polls=2, max_2m_rank=None, arm_target_exit=False, exit_giveback_activate_inr=None, exit_giveback_pct=0.40, thesis=...)`. **Always supply explicit `stop_loss_option`** (never omit; keep `confirm_polls >= 2` so 2 consecutive 4s confirmation polls filter single-tick wicks like Trade #19). Pass `max_2m_rank` (e.g. `0.85`) when you want the trigger to refuse chasing the top of a 2m spike, and attach `arm_target_exit=True` at `ScalpTgt` (`scalp_target`) + `exit_giveback_activate_inr` (`>= +18%` ticket from `audit_sl_sizing`, never `< +15%`) so any fill immediately books wall-room scalps at 4s speed (`arm_exit`). For spreads, `max_ask_price` checks `long_ask - short_bid` (plus optional `max_short_bid`).
- **Live confirmed breakout (`spread <= 2.5%`):** `authorize_entry(symbol="<SYM>", direction="CE"|"PE", contract="<TSYM>", lots=1, stop_loss_option=<SL>, spot_stop_loss=<SPOT_SL>, target_option=<ScalpTgt>, short_contract=None, arm_target_exit=True, exit_giveback_activate_inr=<GB_INR>, exit_giveback_pct=0.40, exit_spot_condition="GTE"|"LTE", exit_spot_target=<SPOT_TGT>, thesis="...")` — pass realistic `target_option` (`ScalpTgt` for intraday scalps or `RunnerTgt` only when `RV/IV >= 1.0` & broad trend clears `>= 2.2R` room) and arm 4s exit rules atomically on fill (`exit_giveback_activate_inr` `>= +18%` ticket from `audit_sl_sizing`).
- **No clean edge / `LONG_GAMMA_PINNING` / `wallBoxed` / Caution band:** `log_stand_aside(symbol=..., reason=...)`.

---

## 4A. FILL-TIME FRESHNESS — ARM LEVELS GO STALE (2026-12-03)

An `ARMED` trigger is a **hypothesis with an expiry**, not a standing order. Its levels are computed from live IV/ATR and flow at arm time; both move before the fill.

- **Re-audit any arm older than ~2 minutes** (`sl-audit` again) before you trust its stop. 2026-12-03 BAJFINANCE: audited 09:40 with option 15m ATR ₹2.05, fired 09:42:54 with ATR **₹6.04** — the ₹1.35 risk was inside the fresh ₹3.42 noise band, so the guardian rejected it (`STOP_INSIDE_OPTION_NOISE`). Two minutes were enough to invalidate the stop.
- **Flow must be re-confirmed AT FILL, not inherited from arm time.** Same session: armed with Generals `8/8` above VWAP and `AD 1.55`; filled 7 minutes later with **`0/8`** and `AD 0.73`. The breakout was already over, and the position was −4.7% within minutes. A CE fill requires **current** spot above VWAP and current `above_vwap_count >= 4/8` (PE the mirror); otherwise **cancel the trigger instead of letting it fill**.
- **First-trade timing discipline (`09:25–09:45` = observe & arm only):** In the real 20-trade ledger, `09:15–09:45` is **`0W/4L (−₹5,568.43)`** while `09:45–10:30` holds **all `3` wins** (`#10`, `#14`, `#21`). Let opening IV crush and dealer re-hedging settle; avoid market entries before `09:45` unless an A+ catalyst holds a completed `5m` retest.
- **Radar = diagnosis, `arm_trigger` = timing (no chasing 60s-cached bars):** Kite 5m bars cache **`60s`**, NSE sectors cache **`60–120s`**, and Dhan L2 depth20 is a one-shot snapshot (`1.5s`) while Step 3 streaming WS / `IgnitionStateMachine` stay default-off until `2+` clean `PAPER` sessions. Also note `max_2m_rank` warms up **only after** arming (blind during the first ~2 minutes), and Guardian does **not** yet auto-veto `Generals`/`AD` flips at fill time — so re-audit triggers older than ~2 min yourself.
- **Buy the delta you need, not the one you can afford.** A `Δ ≈ 0.38` 5-DTE strike needing 3–4 ATR to reach target cannot be fast — that is a lottery ticket with theta rent. When the `Δ >= 0.5` strike breaks `tier_1_super_setup_budget_inr`, the correct vehicle is the **vertical debit spread** (or no trade), never the cheap OTM leg that happens to fit the wallet.
- **Theta pace test:** ₹15,900 ticket at `theta ≈ ₹76/h` burns **1.8 %/hour** before the spot does anything. If the target needs more hours than `theta_budget_minutes` allows, the setup is slow by construction — skip it. Speed comes from **0-DTE index gamma** (`NIFTY`/`BANKNIFTY`); on a day both indices are `OVEREXTENDED`, there is no fast trade and standing aside is the answer.

---

## 5. SESSION DISCIPLINE (QUALITY GATE — APPLIES EVERY DAY)

- **Loss-streak quality gate:** After **3 consecutive stopped-out entries** in one session, only **A+ setups** may be taken for the rest of the day: all hard vetoes pass + all 3 evidence pillars pass + recalibrated MC EV `> 0` with `p_win_target >= 15%` + flow alignment. If no A+ setup exists, the correct P&L for the day is **no more trades**. Waiting is not a wasted cycle; forced trades in no-payoff regimes are the fastest way to convert a small red day into a deep one.
- **Entry frequency cap:** Do not exceed **3 discretionary entries before 13:00 IST** unless every entry met the full §2 audit at arm/fire time. A pattern of entries that fail the audit *moments later* (instant `OVEREXTENDED`, wall too close, spread blowout) means the radar filter is degraded — stop, re-verify data freshness, and re-run `get_morning_prep` / Screener before the next attempt.
- **Every stand-aside is journalable evidence (no-trade credit):** Standing aside cleanly on a choppy/negative-edge session counts as a **winning discipline decision** — `log_stand_aside` should name the *pillar that failed* so `eod-review` scores filter quality, not just PnL.
- **Anti-revenge self-check:** Before re-entering after any red trade or owner override, write one line confirming: *(1) is this a fresh structure (≥2 completed 5m bars since exit), (2) am I sizing normally inside `₹1,650`, and (3) would I take this trade if today's P&L were `₹0`?* If any answer is no → `log_stand_aside`.
- **Never negotiate with a veto:** If a hard veto (liquidity, wall headroom, overextension) blocks a trade you "feel" is good, the answer is a **different strike/spread or no trade** — never a wider SL, a bigger target "to make the EV work", or a FORCE.

## 5A. THESIS SCHEMA — BEFORE EVERY `authorize_entry`

- **HARD** `require_written_thesis` is true and fails closed (a missing config key means
  true). No thesis → `THESIS_REQUIRED`, never a default string.
- **HARD** at least `thesis_min_chars` (40) characters.
- **HARD** an invalidation is required (`thesis_requires_invalidation: true`): a spot stop
  and/or an option stop, named in the text *and* passed as `spot_stop_loss` /
  `stop_loss_option`.
- **NEVER** auto-author a thesis, and never edit one after the entry.

```
SETUP:        <coiled | flow breakout | retest> on <underlying>, <strike><CE|PE>
DIRECTION:    <CE | PE> because <generals / breadth / VWAP / wall / GEX>
CONFIDENCE:   <0–100>% (tracked for Brier calibration in EOD review)
SOURCE:       <radar + inspect + web source name & HH:MM, or "tape-only">
FOR:          <2–4 facts with numbers>
COUNTER-FACT: <1–2 strongest facts arguing the other way>
INVALIDATION: spot <level> (and/or option mark <level>) — thesis is dead below/above it
TARGET:       <option mark> (+<points> option pts, spot <level> = +<points> spot pts) by <time>
MAX HOLD:     <minutes> (and the 14:40 / EOD clock still wins)
NEXT REVIEW:  <HH:MM or "on the next 5m close">
```

Accepted example (passes every gate):
```
SETUP: coiled 0.28 ATR on RELIANCE, 1300CE
DIRECTION: CE, 8/8 generals above VWAP, AD 1.42, put wall 1250
FOR: ribbon 0.28 ATR, ER 0.31, spot 1300 above VWAP 1299.5, OFI z +1.4
AGAINST: call wall 1320 only 0.9 ATR away, midday lull reduces flow
INVALIDATION: spot 1292 (option mark 34.0) — thesis dead below 1292
TARGET: 1320 wall, option mark ~58 by 13:30
MAX HOLD: 45 minutes; hard flat 14:55
NEXT REVIEW: next 5m close
```
Passed with `stop_loss_option=34.0, spot_stop_loss=1292.0`.

| Request | Verdict | Code |
|---|---|---|
| Thesis missing or empty | Rejected | `THESIS_REQUIRED` |
| Thesis shorter than `thesis_min_chars` | Rejected | `THESIS_TOO_SHORT` |
| Thesis without an invalidation level | Rejected | `THESIS_NO_INVALIDATION` |
| Thesis with a level, a trigger and an invalidation | Accepted | — |

## 8. Failure modes → reason codes
| Code | Mandatory next step |
|---|---|
| `THESIS_REQUIRED` / `THESIS_TOO_SHORT` / `THESIS_NO_INVALIDATION` | Rewrite the thesis per §5A, or `log_stand_aside`. |
| `STOP_INSIDE_OPTION_NOISE` | Wider structural stop, cheaper strike, or a vertical — never a fake tight stop. |
| `BOOK_RISK_CAP_EXCEEDED` | Reduce book risk first; see `03_trade_management.md` (Portfolio risk). |
| `EXCEEDS_MAX_TRADE_RISK` / `EXCEEDS_DEMAT_BUDGET` | Smaller size or a debit spread; never raise the budget. |
| `WIDE_BID_ASK_SPREAD` | Choose a liquid strike or wait; never chase a wide book. |
| `SPREAD_ENTRIES_DISABLED` | Spreads stay off until the owner enables them (`04_execution_failures.md`). |
| `ZERO_DTE_ENTRY_CUTOFF` | Past 14:30 on expiry day: no new 0-DTE entries; manage or stand aside. |
| `DUPLICATE_OPEN_UNDERLYING` / `MAX_CONCURRENT_POSITIONS` / `TELEMETRY_COLLISION` | Another underlying, or manage the open book. |
| `T_MINUS_<n>_PHYSICAL_DELIVERY_BAN` | Front-month stock option too close to delivery: inspect rolled next-expiry chain or skip. |
| `RANGEBOUND_STAND_ASIDE` | Regime D chop (`Generals` flat + neutral `AD` + pin/post-loss/`ER < 0.25`): do not force index entries. |
| `SEVERELY_NEGATIVE_MONTE_CARLO_EV` | Exact SL/target EV below `-max(mc_max_negative_ev_inr, mc_max_negative_ev_risk_frac * max_risk)`: pass tighter strike/wall-aligned `ScalpTgt` or `log_stand_aside`. |

## 9. Exit criteria
An entry is accepted with its thesis, or `log_stand_aside` names the pillar that failed.

## 10. Handover
`03_trade_management.md` when filled; `02` again for the next candidate; `08_safe_mode.md`
on any fault.

## 11. Related
`execution/cockpit/trader_cockpit.py` (`authorize_entry`, `inspect_symbol`),
`execution/trade/armed_triggers.py`, `execution/cockpit/cio_helper.py` (`run_sl_audit`).
