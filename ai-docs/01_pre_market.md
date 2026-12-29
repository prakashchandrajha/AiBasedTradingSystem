# 01 — PRE-MARKET PROTOCOL (08:30 – 09:25 IST)

**Authority:** `EXTERNAL_CIO_ONLY` — AI decides entries, holds, trails, and exits; Cockpit/Broker/Guardian validate, route, and enforce 4s hard safety floors.  
**SSOT Rule:** Numeric caps live in `execution/strategy.yaml` — always read live via `get_trading_authority()`: `demat_budget_inr`, `max_single_trade_risk_inr`, `max_concurrent_positions`, `executor_poll_seconds`, `hard_eod_square_off`. The ₹ daily halt (`daily_loss_limit_inr`) is **derived** (`daily_drawdown_hard_halt_pct × demat_budget_inr`), never a hand-edited number. Use `python3 execution/core/reset_budget.py --capital <INR> [--reset-ledger]` if refilling/resetting session ledger (`ARCHIVED`).

---

## 1. Header
Phase 01 · PRE-MARKET · 08:30 – 09:25 IST.

## 2. Read first
`AGENTS.md`, `ai-docs/00_START_HERE.md`, `ai-docs/04_execution_failures.md`.

## 3. Objective
Start the session clean and read the pre-market facts once, so the first decision rests on
fresh data and enforced stops.

## 4. Inputs & tools
Allowed: `get_session_context`, `get_trading_authority`, `get_morning_prep`, `get_compact_radar`, `query_screener`, `nse_query`, `preflight`, `cancel_trigger` (plus `obscura`, `read_url_content`, `search_web`, `yfinance` for Step 4 external intel).
Forbidden: `authorize_entry`, `arm_trigger`, `manage_position`.

## 5. Rules
- **HARD** complete ALL Runbook steps below (`§0 -> §1 -> §2 -> 09:20` post-open radar) before market selection opens — never skip external intel (`query_screener`, `nse_query`, `obscura`, `yfinance`, Forex Factory) for speed.
- **NEVER** place, arm, or manage a trade in `08:30–09:25 IST` (`PRE_MARKET` / `OPENING_QUARANTINE`), however good the pre-open looks.
- **NEVER** invent news or rely on a prior-day Screener cache when live/fresh sources are available.

## 6. Decision table
Follow the Pre-Market Runbook (`§0` -> `§1` -> `§2`) and the `§3` Session Clock table.

## 7. Output
Write `ai-docs/journal/YYYY-MM-DD.md`: preflight verdict, telemetry regime/VIX, Varuma leaders, FII/DII + global cues + Forex Factory RED events + StockEdge `/results` & `/deals` (with exact source + `HH:MM IST`), today's Screener risks, and watchlist.

---

## 0. BASE INTEGRITY & PRE-MARKET RUNBOOK (DO IN ORDER — ZERO SKIPS)

1. **Base check (whenever code changed or base integrity is unverified):** Run `./run_trader.sh selftest`. A failed stage means stop — do not trust or size on broken checks.
2. **System & Logins (`08:30–09:00 IST`):**
   - Run `./run_trader.sh preflight`.
   - Renew Dhan if expired/invalid: `python3 scripts/dhan_login.py --check` or headless `python3 scripts/dhan_login.py --totp` (if `.env` is in sibling desk directory, pass its `--env-file` path). Refresh Kite via sibling desk login if `.kite_session` is stale.
   - If `niftyIVR` is stale -> `./run_trader.sh dhan-iv-backfill`.
   - If `Guardian` or `Watchdog` stopped -> `./run_trader.sh start`, then verify with `./run_trader.sh status` and launch `python3 -u execution/core/session_clock.py --run --scan-every 15 --catch-up 15`.
   - Clear stale triggers: `list_triggers()` -> `cancel_trigger(trigger_id="...")`.
3. **Project Intel (`09:00–09:14 IST`):**
   - `get_morning_prep(force_refresh_nse=True)` (Telemetry macro/VIX, Varuma gap/delivery pool, NSE open bell, Dhan news).
   - `query_screener(mode="screen")` (filters pre-warmed F&O cache in Python, or pulls custom Chrome query if `:8776` extension is logged in) and `query_screener(mode="company", symbol="<SYM>")` (fetches live Screener HTML ratios/pledges/filings + RSS news directly in Python without Chrome).
   - `nse_query(tool_name="cm_get_open_bell")` and `nse_query(tool_name="cm_get_live_indices")`.
4. **External Web & Obscura Sweep (`08:30–09:14 IST`):**
   - `obscura`: `browser_navigate` → `browser_wait_for(selector="body")` → `browser_markdown(max_chars=4000)` on `https://web.stockedge.com/results`, `https://web.stockedge.com/deals`, `https://trendlyne.com/markets-today/`, and `https://trendlyne.com/macro-data/fii-dii/latest/cash-pastmonth/`, then `browser_close()`.
   - `read_url_content`: `https://nfs.faireconomy.media/ff_calendar_thisweek.json` (RED-folder High impact only) and `https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml`.
   - `yfinance`: run 1-liner `python3 -c 'import yfinance as yf; [print(s, round(yf.Ticker(s).history(period="2d")["Close"].iloc[-1], 3)) for s in ["^TNX","DX-Y.NYB","BZ=F","INR=X","ES=F","NQ=F","^N225","^HSI"]]'`.
   - `search_web`: morning *Stocks to Watch* / overnight catalysts; write sources + `HH:MM IST` to today's journal.
5. **Opening Quarantine (`09:15–09:25 IST`):** Do not trade. At `09:20–09:25` call `get_compact_radar(force_refresh=True)` to hand clean post-open breadth/flow into `02_trade_selection.md`.

---

## 1. WHAT PREFLIGHT & START CHECK

- **`./run_trader.sh preflight` verifies:** Kite & Dhan logins (`valid=True`, `fno_active=True`, `dataPlan=Active`, balance, `niftyIVR`), Guardian & `:8776` Screener bridge, CUDA GPU, active `ARMED` triggers, `EXTERNAL_CIO_ONLY` authority, venue (`PAPER`/`LIVE`), budget limits, and holiday calendar (`as_of <= 30d`).
- **`./run_trader.sh start`:** Starts Guardian + Watchdog in background and locks in today's OI baseline. Keep `session_clock.py` running in background (audit log: `execution/runtime/session_clock.log`). If `preflight` warns OI baseline is missing, treat `change_oi` as session-relative only.

---

## 2. HOW TO READ `get_morning_prep(force_refresh_nse=True)`

1. **Macro (`telemetry`):** Check `macro_regime`, `india_vix` (viable `10.5 – 28.0`), `daily_regime`, and `open_symbols` (never duplicate).
2. **Varuma (`varuma`):** Check `bullish_hopper_pool`, `bearish_hopper_pool`, and `candidates` (prefer T-1 high delivery + Call Auction `IEP` gap `0.2% – 2.5%`; skip gaps `> 3.5%` exhaustion).
3. **NSE (`nse_mcp`):** `open_bell`, `call_auction`, `market_mood`, `sector_movers` (auction call caches `90s`; pass `force_refresh_nse=True` once here).
4. **Screener (`query_screener`) & Dhan News:** Skip `risk_bucket == "BLOCKED"` (`build_morning_prep` and `query_screener(mode="company")` fetch Screener HTML ratios/pledges/filings directly in Python and fuse real-time ET/LiveMint RSS news ahead of Screener's `5–15 min` filing lag); never trust stale `>24h` entries. Note overnight Dhan `newsheadline`.
5. **External Intel Summary:** Log GIFT Nifty gap, 5-day FII/DII Cash & Index Fut/Opt Net, StockEdge `/results` + `/deals`, `12:00–15:30` & `19:00–20:30` RED events, global cues, and Reg-30 filings in today's journal with `HH:MM IST`. If `niftyIVR` is `STALE`, run `./run_trader.sh dhan-iv-backfill`.

---

## 3. SESSION CLOCK & MANDATORY CUTOFFS

| IST Window | `session.phase` | Entries Allowed | AI Operational Rule |
| :--- | :--- | :---: | :--- |
| `08:30 – 09:15` | `PRE_MARKET` / `OPEN_AUCTION` | NO | Health checks + `get_morning_prep()` watchlist only. |
| `09:15 – 09:25` | `OPENING_QUARANTINE` | NO | Mandatory freeze (`authorize_entry` rejects). Call `get_briefing(force_refresh=true)` after `09:20` for post-open flow. |
| `09:25 – 11:15` | `MORNING_FLOW` *(Golden Window 1)* | YES | Opening golden window (`execution/strategy.yaml`: `golden_window_1` = `09:26 - 11:15`, active right after `09:25` quarantine). Enter A+ pullbacks / `COILED_READY` breaks (`Z_VWAP <= 1.20`, `Placement != LATE`, spread `<= 2%`, 3/3 pillars aligned) — `arm_trigger` if spreads are briefly wide right at `09:25`. |
| `11:15 – 12:00` | `MIDDAY_LULL` | YES (Tight) | Chop/IV crush window. Require strong volume or Vertical Debit Spreads. |
| `12:00 – 13:30` | `PRE_EUROPE_SWEEP` / `EUROPEAN_PRE_MARKET` | YES | DST-aware Frankfurt/Europe flow pickup. |
| `13:30 – 14:40` | `EUROPEAN_CASH_EXPANSION` | YES | LSE/Xetra trend expansion up to cutoff. |
| `14:40+` | `ENTRY_CUTOFF_MANAGEMENT` | NO | Hard entry halt. Cancel all remaining `ARMED` triggers (`cancel_trigger`). |
| `14:55` (Expiry) | **0-DTE Rule (`EXPIRY_DAY`)** | NO | Hard Guardian flat (`EXPIRY_DAY_FLAT_1455` / `HARD_EOD_1455`) closes active 0-DTE positions at `14:55`. |
| `15:10` (Stock E-5) | **Delivery Rule** | NO | Close stock trades with `trading_days_to_expiry <= 5` before `15:10` auto-exit. |
| `eod_square_off` | `EOD_SQUARE_OFF` | NO | Auto-squares all open trades (`15:15` pre-`2026-12-07`; `15:20` expiry / `15:25` normal from `2026-12-07`). |
| `15:30+` | `POST_MARKET_CLOSED` | NO | Run MCP `get_eod_review()` or `./run_trader.sh eod-review` to audit PnL, friction, hold times & triggers. |

---

## 4. STATUTORY FRICTION BASELINE (APRIL 2026)

- **Rates:** STT `0.15%` SELL turnover (rounded ₹1/sell leg) | NSE `0.03553%` both legs | Stamp `0.003%` BUY | Brokerage `₹20/order` | GST `18%` on brokerage + NSE + SEBI.
- **Single-leg (`2` orders):** `₹40` brokerage (~`₹60–₹70` total / ~`1` option pt on 1 NIFTY lot).
- **Vertical debit spread (`4` orders):** `₹80` brokerage + `0.15%` STT on **both** the short-entry sell leg and long-exit sell leg -> require larger net debit targets (`>= 3×` friction) on spreads.

## 8. Failure modes → reason codes
| Code | Mandatory next step |
|---|---|
| `SAFE_MODE_ACTIVE` | `08_safe_mode.md`; reduce risk only; never clear the latch yourself. |
| `RECONCILIATION_REQUIRED` | Reconcile the book; no entries until it passes. |
| `PRICE_SOURCE_DISAGREEMENT` | Re-check Kite against the cross-check feed; no order at a disputed price. |
| `OUTSIDE_ENTRY_WINDOW` | Wait for 09:25; this phase allows no entry. |
| `GUARDIAN_HEARTBEAT_MISSING` / `GUARDIAN_HEARTBEAT_STALE` | `./run_trader.sh start`, then re-read `get_session_context`. |

## 9. Exit criteria
09:25 IST reached, `preflight` green, Guardian + Watchdog + `session_clock.py` running, `get_morning_prep` + `query_screener` + `obscura` (`Trendlyne` / `StockEdge`) + `nse_query` + macro sources verified & journaled, and post-open `get_compact_radar` checked (`09:20+`).

## 10. Handover
`02_trade_selection.md` when flat with entries allowed; `03_trade_management.md` if a
position is already open; `08_safe_mode.md` on any fault.

## 11. Related
Operator router: `ai-docs/00_START_HERE.md` · Code paths (DEVELOPER mode only): `ARCHITECTURE.md`.
