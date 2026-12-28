# 01 — PRE-MARKET PROTOCOL (08:30 – 09:25 IST)

**Authority:** `EXTERNAL_CIO_ONLY` — AI decides entries, holds, trails, and exits; Cockpit/Broker/Guardian validate, route, and enforce 4s hard safety floors.  
**SSOT Rule:** Numeric caps live in `execution/strategy.yaml` — always read live via `get_trading_authority()`: `demat_budget_inr`, `max_single_trade_risk_inr`, `max_concurrent_positions`, `executor_poll_seconds`, `hard_eod_square_off`. The ₹ daily halt (`daily_loss_limit_inr`) is **derived** (`daily_drawdown_hard_halt_pct × demat_budget_inr`), never a hand-edited number. Use `python3 execution/core/reset_budget.py --capital <INR> [--reset-ledger]` if refilling/resetting session ledger (`ARCHIVED`).

---

## 1. Header
Phase 01 · PRE-MARKET · 08:30 – 09:25 IST.

## 2. Read first
`AGENTS.md`, `ai-docs/00_START_HERE.md`, `ai-docs/04_execution_failures.md`,
`ai-docs/00_START_HERE.md` (terms). Code: `execution/strategy.yaml`, `execution/trade/guardian.py`.

## 3. Objective
Start the session clean and read the pre-market facts once, so the first decision rests on
fresh data and enforced stops.

## 4. Inputs & tools
Allowed: `get_session_context`, `get_trading_authority`, `get_morning_prep`, `get_compact_radar`, `query_screener`, `nse_query`, `preflight`, `cancel_trigger` (plus `obscura`, `read_url_content`, `search_web`, `yfinance` for §2.5 external intel).
Forbidden: `authorize_entry`, `arm_trigger`, `manage_position`.

## 5. Rules
- **HARD** complete ALL 4 Runbook steps below (`§0 -> §1 -> §2 -> 09:20` post-open radar) before market selection opens — never skip external intel (`query_screener`, `nse_query`, `Obscura`, `yfinance`, Forex Factory) for speed.
- **NEVER** place, arm, or manage a trade in `08:30–09:25 IST` (`PRE_MARKET` / `OPENING_QUARANTINE`), however good the pre-open looks.
- **NEVER** invent news or rely on a prior-day Screener cache when live/fresh sources are available.

## 6. Decision table
Follow the 4-step Pre-Market Runbook below (`§0` -> `§1` -> `§2`) and the `§3` Session Clock table.

## 7. Output
Write `ai-docs/journal/YYYY-MM-DD.md`: preflight verdict, telemetry regime/VIX, Varuma leaders, FII/DII + global cues + Forex Factory RED events + StockEdge `/results` & `/deals` (with exact source + `HH:MM IST`), today's Screener risks, and watchlist.

---

## 0. BASE INTEGRITY & PRE-MARKET RUNBOOK (DO IN ORDER — ZERO SKIPS)

1. **Base check (whenever code changed or base integrity is unverified):** Run `./run_trader.sh selftest` (`tape.py` + `ev_parity.py` + `doc_drift.py` + `doc_contract.py` + `pytest tests`). A failed stage means stop — do not trust or size on broken code.
2. **System & Logins (`08:30–09:00 IST` — §1 below):**
   - Run `./run_trader.sh preflight`.
   - Renew Dhan if expired/invalid: `python3 scripts/dhan_login.py --check` or headless `python3 scripts/dhan_login.py --totp` (if `.env` is in sibling desk directory, pass its `--env-file` path). Refresh Kite via sibling desk login if `.kite_session` is stale.
   - If `niftyIVR` is stale -> `./run_trader.sh dhan-iv-backfill`.
   - If `Guardian` or `Watchdog` stopped -> `./run_trader.sh start`, then prove with `./run_trader.sh status` and launch `python3 -u execution/core/session_clock.py --run --scan-every 15 --catch-up 15`.
   - Clear stale triggers: `list_triggers()` -> `cancel_trigger(trigger_id="...")`.
3. **Project Intel (`09:00–09:14 IST`):**
   - `get_morning_prep(force_refresh_nse=True)` (Telemetry macro/VIX, Varuma gap/delivery pool, NSE open bell, Dhan news).
   - `query_screener(mode="screen")` (refreshes cache via `:8776` so Screener is fresh today).
   - `nse_query(tool_name="cm_get_open_bell")` and `nse_query(tool_name="cm_get_live_indices")`.
4. **External Web & Obscura Sweep (`08:30–09:14 IST`):**
   - `obscura`: `browser_navigate` → `browser_wait_for(selector="body")` → `browser_markdown(max_chars=4000)` on `https://web.stockedge.com/results`, `https://web.stockedge.com/deals`, `https://trendlyne.com/markets-today/`, and `https://trendlyne.com/macro-data/fii-dii/latest/cash-pastmonth/`, then `browser_close()`.
   - `read_url_content`: `https://nfs.faireconomy.media/ff_calendar_thisweek.json` (RED-folder High impact only) and `https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml`.
   - `yfinance`: run 1-liner `python3 -c 'import yfinance as yf; [print(s, round(yf.Ticker(s).history(period="2d")["Close"].iloc[-1], 3)) for s in ["^TNX","DX-Y.NYB","BZ=F","INR=X","ES=F","NQ=F","^N225","^HSI"]]'`.
   - `search_web`: morning *Stocks to Watch* / overnight catalysts; write sources + `HH:MM IST` to today's journal.
5. **Opening Quarantine (`09:15–09:25 IST`):** Do not trade. At `09:20–09:25` call `get_compact_radar(force_refresh=True)` to hand clean post-open breadth/flow into `02_trade_selection.md`.

---

## 1. PRE-FLIGHT SYSTEM NOTES (08:30 – 09:00 IST)

- `./run_trader.sh preflight` verifies `.kite_session` (`valid=True`, `is_today=True`), `.dhan_session` (`valid=True`, `tokenVerified=True`, `fno_active=True`, `dataPlan=Active`, fundlimit balance, `niftyIVR`), Guardian & `:8776` Screener bridge, CUDA GPU, active `ARMED` triggers, `EXTERNAL_CIO_ONLY` authority, venue (`PAPER` or `LIVE`), budget limits, and `execution/market_calendar.yaml` (`as_of <= 30d`).
- `./run_trader.sh start` starts Guardian + Watchdog detached; `execution/data/live_kite_feed.py` persists the session OI baseline (`oi_baseline` missing degrades `change_oi` to session-relative noise). Keep `execution/core/session_clock.py` alive per `AGENT_DO_THIS.md` §5; audit file is `execution/runtime/session_clock.log`.

---

## 2. PRE-MARKET SOURCE DETAILS (09:00 – 09:14 IST)

- **`get_morning_prep(force_refresh_nse=True)` pulls:**
  1. **Local Telemetry Macro (`telemetry`):** `macro_regime`, `india_vix` (viable band `10.5 – 28.0`), `daily_regime`, `open_symbols` (never duplicate).
  2. **Varuma (`varuma`):** `bullish_hopper_pool`, `bearish_hopper_pool`, `candidates` (focus on T-1 high delivery + Call Auction `IEP` gap `0.2% – 2.5%`, reject gaps `> 3.5%` exhaustion risk).
  3. **NSE (`nse_mcp`):** `open_bell`, `call_auction`, `market_mood`, `sector_movers` (async Guardian refreshes leave `allow_live_auction=False`; explicit radar/prep caches auction `90s`).
  4. **Screener (`query_screener`) & Dhan News:** avoid `risk_bucket == "BLOCKED"` and read overnight Dhan `newsheadline`.
  5. **Web / Obscura (`AGENT_DO_THIS.md` §2A):** record GIFT Nifty gap, 5-day FII/DII Cash & FII Index Fut/Opt Net, StockEdge `/results` (today + tomorrow) & `/deals`, `12:00–15:30` & `19:00–20:30` RED events, global cues (`^TNX`, `DX-Y.NYB`, `BZ=F`, `INR=X`), and Reg-30 filings in today's journal with `HH:MM IST`. Also verify `niftyIVR` `last=<date>` (`./run_trader.sh dhan-iv-backfill` if `STALE`).

---

## 3. SESSION CLOCK & MANDATORY CUTOFFS

| IST Window | `session.phase` | Entries Allowed | AI Operational Rule |
| :--- | :--- | :---: | :--- |
| `08:30 – 09:15` | `PRE_MARKET` / `OPEN_AUCTION` | NO | Health checks + `get_morning_prep()` watchlist only. |
| `09:15 – 09:25` | `OPENING_QUARANTINE` | NO | Mandatory freeze (`authorize_entry` rejects). Call `get_briefing(force_refresh=true)` after `09:20` for post-open flow. |
| `09:25 – 09:45` | `MORNING_FLOW` *(Observe/Arm)* | YES (Discretionary Freeze) | **Observe & arm only** — do not market-chase opening IV crush / wide spreads (`0W/4L = −₹5,568` in DB before `09:45`). Arm a retest barrier only on an A+ catalyst. |
| `09:45 – 11:15` | `MORNING_FLOW` *(Primary)* | YES | Primary first-trade window (`3/3` winning trades entered `09:46–10:08`; `02_trade_selection.md`). |
| `11:15 – 12:00` | `MIDDAY_LULL` | YES (Tight) | Chop/IV crush window. Require strong volume or Vertical Debit Spreads. |
| `12:00 – 13:30` | `PRE_EUROPE_SWEEP` / `EUROPEAN_PRE_MARKET` | YES | DST-aware Frankfurt/Europe flow pickup. |
| `13:30 – 14:40` | `EUROPEAN_CASH_EXPANSION` | YES | LSE/Xetra trend expansion up to cutoff. |
| `14:40+` | `ENTRY_CUTOFF_MANAGEMENT` | NO | Hard entry halt. Cancel all remaining `ARMED` triggers (`cancel_trigger`). |
| `14:55` (Expiry) | **0-DTE Rule (`EXPIRY_DAY`)** | NO | Hard Guardian flat (`EXPIRY_DAY_FLAT_1455` / `HARD_EOD_1455`) closes active 0-DTE positions at `14:55`. |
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
09:25 IST reached, `preflight` green, Guardian + Watchdog + `session_clock.py` running, `get_morning_prep` + `query_screener` + `Obscura` (`Trendlyne` / `StockEdge`) + `nse_query` + macro sources verified & journaled, and post-open `get_compact_radar` checked (`09:20+`).

## 10. Handover
`02_trade_selection.md` when flat with entries allowed; `03_trade_management.md` if a
position is already open; `08_safe_mode.md` on any fault.

## 11. Related
`execution/cockpit/trader_cockpit.py` (`build_morning_prep`, `evaluate_session_clock`),
`execution/trade/guardian.py`, `execution/core/session_clock.py`, `execution/core/reconciler.py`.
