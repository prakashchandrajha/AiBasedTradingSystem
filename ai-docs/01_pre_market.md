# 01 — PRE-MARKET PROTOCOL (08:30 – 09:25 IST)

**Authority:** `EXTERNAL_CIO_ONLY` — AI decides entries, holds, trails, and exits; Cockpit/Broker/Guardian validate, route, and enforce 4s hard safety floors.  
**SSOT Rule:** Numeric caps live in `execution/strategy.yaml` — always read live via `get_trading_authority()`: `demat_budget_inr`, `max_single_trade_risk_inr`, `max_concurrent_positions`, `executor_poll_seconds`, `hard_eod_square_off`. The ₹ daily halt (`daily_loss_limit_inr`) is **derived** (`daily_drawdown_hard_halt_pct × demat_budget_inr`), never a hand-edited number. Use `python3 execution/reset_budget.py --capital <INR> [--reset-ledger]` if refilling/resetting session ledger (`ARCHIVED`).

---

## 1. Header
Phase 01 · PRE-MARKET · 08:30 – 09:25 IST.

## 2. Read first
`AGENTS.md`, `ai-docs/00_START_HERE.md`, `ai-docs/04_execution_failures.md`,
`ai-docs/12_glossary.md`. Code: `execution/strategy.yaml`, `execution/guardian.py`.

## 3. Objective
Start the desk clean and read the pre-market facts once, so the first decision rests on
fresh data and enforced stops.

## 4. Inputs & tools
Allowed: `get_session_context`, `get_trading_authority`, `get_morning_prep`,
`get_compact_radar`, `preflight`, `cancel_trigger`.
Forbidden: `authorize_entry`, `arm_trigger`, `manage_position`.

## 5. Rules
- **HARD** §0 comes first: a failed `selftest` means the numbers below are not evidence.
- **NEVER** place, arm or manage anything in this phase, however good the pre-open looks.
- The detailed protocol is §0–§4 below; it is this section.

## 6. Decision table
The session-clock table in §3 below is the decision table for this phase.

## 7. Output
Write `ai-docs/journal/YYYY-MM-DD.md`: preflight verdict, Desk regime/VIX, Varuma
leaders, the clock, the watchlist, and anything that failed.

---

## 0. BASE INTEGRITY — WHAT YOUR EVIDENCE RESTS ON (once per session)

- **One-command gate:** `./run_trader.sh selftest` = 3 stages: 4 s tape harness (`execution/tape.py --selfcheck`), executor EV parity (`execution/ev_parity.py --poll 4` -> `AGREE` twice), and `tests/test_ai_trader_system.py`. A failed stage means the base is broken: do not size on its numbers until it passes.
- **Executor grid, not a market property:** `guardian.py --poll` (default `4.0` s) polls and sends **market** orders; it never rests an SL-L. `strategy.yaml: executor_poll_seconds` must equal that `--poll`, because `mcuda` prices the stop fill for a *polled* executor (`sqrt(poll/bar)` overshoot). If `--poll 4` runs while the yaml says `300`, the MC assumes a fill at the 5 m low and overstates losses ~2–3×.
- **MC input honesty:** `TradeCockpit` derives `daily_vol` from today's intraday realized variance (15 m RV scaled by `√252`), falling back to 15/75-bar closes when today has no bars. `calib.json` is produced by `python3 claude_files/desk_calibrate.py --csv <5-min CSV> --save calib.json`, but **no production module reads it yet** — so `expected_value_inr` / `p_win_target` are trustworthy for *ranking candidates*, not as absolute rupee forecasts.
- **Tape:** guardian appends every poll to `execution/runtime/tape/tape_<date>.db`. `./run_trader.sh tape-report` scores the detector per session (mean AUC ± spread, advisory under 20 sessions). AUC ≈ 0.5 = no measured edge yet.

---

## 1. PRE-FLIGHT SYSTEM CHECKS (08:30 – 09:00 IST)

- **One-shot health check:** Run `./run_trader.sh preflight` (`execution/cio_helper.py preflight`) -> verifies `.kite_session` (`valid=True`, `is_today=True`), Guardian & `:8776` Screener bridge, CUDA GPU, active `ARMED` triggers, `EXTERNAL_CIO_ONLY` authority, venue, budget limits, and the dated market calendar (`execution/market_calendar.yaml`) in one shot. A stale calendar (`status: STALE`, `as_of` older than 30 days) is a hard stop: confirm the expiry dates with the NSE holiday list before sizing any 0-DTE trade.
- If Guardian is `STOPPED`: launch it as a **supervised long-lived process**, never through the wrapper: `python3 -u execution/guardian.py --poll 4.0` (hosts the `:8776` Screener bridge + ~15 s `cockpit_briefing.json` refresh + the 4 s tape recorder). **`./run_trader.sh start` is not a daemon host** — it backgrounds the child from the calling shell, and that child is reaped when the shell exits (2026-12-03: the desk went dark while `:8776` still looked configured and the extension poll went silent). Prove a start with all three: `guardian.pid` exists, `:8776` returns `status: ok`, and `guardian_heartbeat.json` is seconds old with `extension_connected: true`. `oi_baseline_<date>.json` is persisted by `execution/live_kite_feed.py`, not by boot order — if it is missing, every `change_oi` degrades to session-relative noise.
- **Alarm clock, not a sleeping agent:** `python3 -u execution/session_clock.py --run --scan-every 30 --catch-up 15` wakes at `09:16` (open + 1 min), `09:25` (quarantine end), then every 30 min, plus `14:40`, `15:10`, `15:15`, `15:35`. It runs **read-only** commands only (`preflight`, `prep`, `radar`, `pulse --mark-read`, `eod-review`) — it never enters, arms, or manages a trade, so the CIO authority stays with the AI. `--catch-up 15` re-runs a checkpoint missed while the machine was off; `execution/runtime/session_clock.log` is the audit trail.
- If stale triggers remain from an earlier session: clear them via MCP `cancel_trigger()`.

---

## 2. PRE-MARKET INSTITUTIONAL INTEL (09:00 – 09:14 IST)

- Call `get_morning_prep(force_refresh_nse=true)` and extract:
  1. **Desk Macro (`desk`):** `macro_regime`, `india_vix` (viable band `10.5 – 28.0`), `daily_regime`, `open_desk_symbols` (collision mutex — never trade). *If Desk daemon is stopped, `desk` shows offline/cached values; Kite + official NSE MCP (`mcp.nseindia.in`) remain independent and live.*
  2. **Varuma (`varuma`):** `bullish_hopper_pool`, `bearish_hopper_pool`, `candidates`. Focus on T-1 high delivery + Call Auction `IEP` gap `0.2% – 2.5%` + `ATO` imbalance (reject gaps `> 3.5%` exhaustion risk; `:9192` Desk Chrome bridge is optional — Varuma falls back cleanly to bhavcopy/NSE MCP).
  3. **NSE MCP (`nse_mcp`):** `open_bell`, `call_auction`, `market_mood`, `sector_movers`.
     - **NSE is the exception, not the heartbeat.** Live price / quote / VWAP / 5 m bars come from **Kite** (`live_kite_feed`, 60 s cache). NSE is used only where nothing else can supply the fact: pre-open call-auction `ATO`/`IEP` (`cmmkt`), delivery % / OI baseline (`bhavcopy`), and open bell / mood / sector movers (cached 60–120 s). The guardian briefing rebuild (now every **60 s**) never forces a live auction call (`build_briefing(allow_live_auction=False)`); only an explicit `./run_trader.sh radar` or `get_morning_prep(force_refresh_nse=true)` may, and `get_call_auction` caches for **90 s**. A later prep reuses the last pre-open capture instead of re-polling. Never add an NSE call for data Kite already returns.
  4. **Screener (`screener`):** Cached `top_candidates`; avoid `risk_bucket == "BLOCKED"`.

---

## 3. SESSION CLOCK & MANDATORY CUTOFFS

| IST Window | `session.phase` | Entries Allowed | AI Operational Rule |
| :--- | :--- | :---: | :--- |
| `08:30 – 09:15` | `PRE_MARKET` / `OPEN_AUCTION` | NO | Health checks + `get_morning_prep()` watchlist only. |
| `09:15 – 09:25` | `OPENING_QUARANTINE` | NO | Mandatory freeze (`authorize_entry` rejects). Call `get_briefing(force_refresh=true)` after `09:20` for post-open flow. |
| `09:25 – 11:15` | `MORNING_FLOW` | YES | Primary momentum window (`02_trade_selection.md`). |
| `11:15 – 12:00` | `MIDDAY_LULL` | YES (Tight) | Chop/IV crush window. Require strong volume or Vertical Debit Spreads. |
| `12:00 – 13:30` | `PRE_EUROPE_SWEEP` / `EUROPEAN_PRE_MARKET` | YES | DST-aware Frankfurt/Europe flow pickup. |
| `13:30 – 14:40` | `EUROPEAN_CASH_EXPANSION` | YES | LSE/Xetra trend expansion up to cutoff. |
| `14:40+` | `ENTRY_CUTOFF_MANAGEMENT` | NO | Hard entry halt. Cancel all remaining `ARMED` triggers (`cancel_trigger`). |
| `14:55` (Expiry) | **0-DTE Rule (`EXPIRY_DAY`)** | NO | AI manually closes all 0-DTE index positions before pin/ITM STT risk. |
| `15:10` (Stock E-5) | **Delivery Rule** | NO | AI closes stock trades with `trading_days_to_expiry <= 5` before Guardian `15:10` auto-exit. |
| `eod_square_off` | `EOD_SQUARE_OFF` | NO | Guardian auto-squares all open trades (`15:15` pre-`2026-12-07`; `15:20` expiry / `15:25` normal from `2026-12-07`). |
| `15:30+` | `POST_MARKET_CLOSED` | NO | Run MCP `get_eod_review()` or `./run_trader.sh eod-review` to audit PnL, friction, hold times & triggers. |

---

## 4. STATUTORY FRICTION BASELINE (APRIL 2026 — `paper_ledger.py`)

- **Rates:** STT `0.15%` SELL turnover (rounded ₹1/sell leg) | NSE `0.03553%` both legs | Stamp `0.003%` BUY | Brokerage `₹20/order` | GST `18%` on brokerage + NSE + SEBI.
- **Single-leg (`2` orders):** `₹40` brokerage (~`₹60–₹70` total / ~`1` option pt on 1 NIFTY lot).
- **Vertical debit spread (`4` orders):** `₹80` brokerage + `0.15%` STT charged on **both** the short-entry sell leg and long-exit sell leg -> require larger net debit targets (`>= 3×` friction) on spreads.

## 8. Failure modes → reason codes
| Code | Mandatory next step |
|---|---|
| `SAFE_MODE_ACTIVE` | `08_safe_mode.md`; reduce risk only; never clear the latch yourself. |
| `RECONCILIATION_REQUIRED` | Reconcile the book; no entries until it passes. |
| `PRICE_SOURCE_DISAGREEMENT` | Re-check Kite against the cross-check feed; no order at a disputed price. |
| `OUTSIDE_ENTRY_WINDOW` | Wait for 09:25; this phase allows no entry. |
| `GUARDIAN_HEARTBEAT_MISSING` / `GUARDIAN_HEARTBEAT_STALE` | `./run_trader.sh start`, then re-read `get_session_context`. |

## 9. Exit criteria
09:25 IST reached (or an explicit open), preflight green, prep read, watchlist journaled.

## 10. Handover
`02_trade_selection.md` when flat with entries allowed; `03_trade_management.md` if a
position is already open; `08_safe_mode.md` on any fault.

## 11. Related
`execution/trader_cockpit.py` (`build_morning_prep`, `evaluate_session_clock`),
`execution/guardian.py`, `execution/session_clock.py`, `execution/reconciler.py`.
