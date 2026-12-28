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
2. **System & Logins (`08:30–09:00 IST` — §1 below):** Run `./run_trader.sh preflight`; if `niftyIVR` is stale run `./run_trader.sh dhan-iv-backfill`; start/verify Guardian + Watchdog (`./run_trader.sh start` -> `./run_trader.sh status`) and `session_clock.py` (`--run --scan-every 15 --catch-up 15`); clear stale triggers (`cancel_trigger`).
3. **Project Intel (`09:00–09:14 IST` — §2.1–2.4 below):** Call `get_morning_prep(force_refresh_nse=true)` + `query_screener` (refresh live via `:8776` if stale) + `nse_query` (`open_bell`, `sector_movers`).
4. **External Web & Obscura Sweep (`08:30–09:14 IST` — §2.5 below):** Check Trendlyne (`/markets-today/` + FII/DII), StockEdge (`obscura` `/results` + `/deals`), Forex Factory JSON (`RED` events), `yfinance` 8 macro tickers, and NSE Reg-30 RSS/news. Log sources + timestamps in today's journal.
5. **Opening Quarantine (`09:15–09:25 IST`):** Do not trade. At `09:20–09:25` call `get_compact_radar(force_refresh=true)` to hand clean post-open breadth/flow into `02_trade_selection.md`.

---

## 1. PRE-FLIGHT SYSTEM CHECKS (08:30 – 09:00 IST)

- **One-shot health check:** Run `./run_trader.sh preflight` (`execution/cockpit/cio_helper.py preflight`) -> verifies `.kite_session` (`valid=True`, `is_today=True`), `.dhan_session` (`valid=True`, `tokenVerified=True`, `fno_active=True`, `dataPlan=Active`, fundlimit balance, `niftyIVR`), Guardian & `:8776` Screener bridge, CUDA GPU, active `ARMED` triggers, `EXTERNAL_CIO_ONLY` authority, venue (`PAPER` or `LIVE`), budget limits, and the dated market calendar (`execution/market_calendar.yaml`, fails when `as_of` > 30 days). Refresh expired Dhan token via `python3 scripts/dhan_login.py` and refresh IV cache via `./run_trader.sh dhan-iv-backfill` if needed.
- If Guardian or Watchdog is `STOPPED`: start both detached via **`./run_trader.sh start`** (uses `nohup` for Guardian + Watchdog — avoids the old 2026-12-03 foreground shell reap) and verify with `./run_trader.sh status` (`guardian.pid` + `guardian_watchdog.pid` running, `:8776` `status: ok`, `guardian_heartbeat.json` fresh with `extension_connected: true`). `oi_baseline_<date>.json` is persisted by `execution/data/live_kite_feed.py` — if missing, `change_oi` degrades to session-relative noise.
- **Alarm clock, not a sleeping agent:** `python3 -u execution/core/session_clock.py --run --scan-every 30 --catch-up 15` wakes at `09:16` (open + 1 min), `09:25` (quarantine end), then every 30 min, plus the policy cutoff (`14:40`), flat-5 min, flat (`15:25` normal / `15:20` expiry CAS; `15:15` pre-CAS), and flat+20 min. It runs **read-only** commands only (`preflight`, `prep`, `radar`, `pulse --mark-read`, `eod-review`) — it never enters, arms, or manages a trade, so the CIO authority stays with the AI. `--catch-up 15` re-runs a checkpoint missed while the machine was off; `execution/runtime/session_clock.log` is the audit trail. Keep this clock and Guardian running all session; the full no-sleep rules are in `AGENT_DO_THIS.md` §5.
- If stale triggers remain from an earlier session: clear them via MCP `cancel_trigger()`.

---

## 2. PRE-MARKET INSTITUTIONAL INTEL (09:00 – 09:14 IST)

- Call `get_morning_prep(force_refresh_nse=true)` and extract:
  1. **Local Telemetry Macro (`telemetry`):** `macro_regime`, `india_vix` (viable band `10.5 – 28.0`), `daily_regime`, `open_symbols` (collision mutex — never trade). *The pulse is built from Kite + Dhan Futures L2 depth (`OFI`) + paper ledger. Official NSE MCP (`mcp.nseindia.in`) remains independent.*
  2. **Varuma (`varuma`):** `bullish_hopper_pool`, `bearish_hopper_pool`, `candidates`. Focus on T-1 high delivery + Call Auction `IEP` gap `0.2% – 2.5%` + `ATO` imbalance (reject gaps `> 3.5%` exhaustion risk).
  3. **NSE MCP (`nse_mcp`):** `open_bell`, `call_auction`, `market_mood`, `sector_movers`.
     - **NSE is the exception, not the heartbeat.** Live price / quote / VWAP / 5 m bars come from **Kite** (`live_kite_feed`, 60 s cache), while **Dhan Pro** supplies `marketmovers`, `newsheadline`, and 20-level depth/OFI (`dhan_feed`). NSE is used only where nothing else can supply the fact: pre-open call-auction `ATO`/`IEP` (`cmmkt`), delivery % / OI baseline (`bhavcopy`), and open bell / mood / sector movers (cached 60–120 s). The async guardian briefing refresh never forces a live auction call (`build_briefing(allow_live_auction=False)`); only an explicit `./run_trader.sh radar` or `get_morning_prep(force_refresh_nse=true)` may, and `get_call_auction` caches for **90 s**.
  4. **Screener (`query_screener`) & Dhan News:** Never rely on stale prior-day Screener cache — verify `:8776` bridge health, call `query_screener` / live scan if cache is not from today (avoid `risk_bucket == "BLOCKED"`), and read overnight Dhan `newsheadline`.
  5. **Your own web/Obscura/NSE check (mandatory before first trade — full table in `AGENT_DO_THIS.md` §2A):**
     - **Trendlyne (`/markets-today/` + `/macro-data/fii-dii/latest/cash-pastmonth/`, via `read_url_content` or `obscura`):** **GIFT Nifty gap**, **5-day FII/DII Cash + FII Index Fut/Opt Net**, **"What's Happening" stock catalysts**, **Sector Heatmap**, + **Volume Shockers**. *(Pre-market/catalyst only — `1m` NSE delayed.)*
     - **Macro + Calendar (`1s–7s`):** **Forex Factory JSON** (`ff_calendar_thisweek.json`) **RED-folder (`impact: High`)** events for both `12:00–15:30 IST` and tonight `19:00–20:30 IST`; **`yfinance` global cues** (`^TNX`, `DX-Y.NYB`, `BZ=F`, `INR=X`, `ES=F`, `NQ=F`, `^N225`, `^HSI`).
     - **StockEdge (`obscura`):** `/results` (**today + tomorrow** earnings/ex-dates) + `/deals` (bulk/block/insider deals).
     - **NSE Filings + News RSS (`nseindia.com` / `nse_query`):** `Online_announcements.xml` (Reg-30 filings), live `nse_query` gainers/sectors, **NSE F&O Ban List (MWPL)**, Livemint/ET RSS, and Moneycontrol (*Stocks to Watch* `08:00–08:45 IST`). Never guess if gated.
     - Write every source + `HH:MM IST` in today's journal. Also verify `niftyIVR` `last=<date>` in preflight (if `STALE`, run `./run_trader.sh dhan-iv-backfill`).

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
