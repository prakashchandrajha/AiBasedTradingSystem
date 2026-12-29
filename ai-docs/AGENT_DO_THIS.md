# AGENT_DO_THIS.md — jobs you do yourself, not code

The project is your helper. It does what an agent cannot do. You do what an
agent does better. Read this before you ask for new code.

## 1. ONE GOAL

Answer two questions, every cycle:

1. **Where is money flowing now?** Which sector, which name.
2. **Where will money flow in the next seconds or minutes?** Which sector,
   which name, and why.

Money is always in the market. The job is to find the sector (XYZ, PQM, ...)
that is taking it now, and the sector that will take it next. A trade is only
a way to use that answer.

**Use both, in this order.** Flow now is the evidence (measured by the radar and
NSE). Flow next is the reason to enter (your judgement from news, sector and
flow). Flow now alone is a late chase. Flow next alone is a guess. No clear
answer to both means stand aside.

## 2. Split of work

**Code does (you cannot do this):**

- Live price, bid, ask, L2 depth, `OFI`, `5m`/`15m` flow deltas (`d5`/`d15`), Dhan Pro market movers/news (`get_compact_radar`, `inspect_symbol`).
- `110`-day calibrated GPU Monte Carlo EV (`mc_ev_0drift_inr` + flow-adjusted EV), risk caps, stops, `20k` strike sizing, and routing (`authorize_entry`, `arm_trigger`, `manage_position`).
- 4 s Guardian loop (including upward-only `guardian_auto_trail` ratchets and Live Dhan resting `SL-L` sync), EOD square-off, delivery exit, SAFE MODE, reconciler.
- Journal rows and the doc/reason-code checks.

**You do (code must not do this):**

| Job | How you do it | Do not ask for code |
|---|---|---|
| Sector flow reason | Web search + `nse_query` sector indices | No sector-news scraper |
| News, results, orders, block deals, management, regulatory action | Web search | No news API module |
| Why a stock or sector moved | Trendlyne "What's Happening", NSE filings RSS, web search (last 5–15 min) | No "why moved" engine |
| Global cues: US close, Asia, crude, dollar, yields | `yfinance` 8-ticker macro check + Trendlyne GIFT Nifty + web search | No macro feed module |
| FII/DII, bulk and block deals | `nse_query` + Trendlyne FII/DII + StockEdge `/deals` (`obscura`) | No scraper |
| Event calendar for a symbol (result date, ex-date, expiry event) | Forex Factory JSON + StockEdge `/results` (`obscura`) + web search | No calendar sync job |
| Fundamentals and news risk | `query_screener` + web search | Do not trust `risk_bucket` alone |
| Post-market review prose and next-day lessons | `get_eod_review` + journal | No report generator |
| Handover summary and thesis text | Your own words | No auto-thesis |

If a task is in the second table, **do it directly**. If you see code that
does it, prefer your own check and write the fact and its source in the
journal. Do not add a Python module for a job you can do with a search.

## 2A. Web sources for money flow (manual `[MD]` check — zero scrapers)

Use these **verified live/fast** sources via `read_url_content`, **Obscura** (`obscura`), or
`search_web` in **`08:00–08:55 IST` pre-market** or calm midday catalyst diagnosis. Read
them for facts and reasons only — they never set a price, stop, or size. If any Pro/login
tab is gated, **say so and use the free fallback** — never guess.

| Source | Page / Feed & Tool | Pull Exactly This (Pre-Market / Catalyst Only) |
|---|---|---|
| **Trendlyne Markets Today** | https://trendlyne.com/markets-today/ (`read_url_content` or `obscura`) | One-page dashboard: **GIFT Nifty + gap vs Nifty 50**, **Sector Heatmap**, **"What's Happening" timestamped stock catalysts** (orders, blocks, SEBI/policy), + (`obscura`) **Volume Shockers / 52W High-Low**. *(Site footer: NSE `1m` / BSE `5m` delayed → NEVER for live `09:25–14:40` entry timing.)* |
| **Trendlyne FII/DII History** | https://trendlyne.com/macro-data/fii-dii/latest/cash-pastmonth/ (`read_url_content`) | Exact 30-day **FII/DII Cash Net** (**5-day trend**) **+ FII Index Futures & Index Options Net** (crowded positioning cue) |
| **Forex Factory JSON** | https://nfs.faireconomy.media/ff_calendar_thisweek.json (`read_url_content`) | **RED-folder (`impact: High`) events only** (USD/EUR/JPY/GBP/INR + Fed/ECB/BOJ) in both `12:00–15:30 IST` (Europe) **and** tonight `19:00–20:30 IST` (US CPI/PCE/NFP) — `~1s` JSON avoids HTML `403` |
| **Global Macro (`yfinance`)** | Python `yfinance` (`^TNX`, `DX-Y.NYB`, `BZ=F`, `INR=X`, `ES=F`, `NQ=F`, `^N225`, `^HSI`) | **1-call overnight macro cues:** US 10Y yield, DXY, Brent crude, USD/INR, S&P/Nasdaq fut, Nikkei/Hang Seng (`~2–7s`) |
| **StockEdge (`Obscura`)** | https://web.stockedge.com/results · `/deals` (`obscura`) | **Today + tomorrow** upcoming earnings / ex-dates (never buy options blindly into results) + bulk/block/insider deals *(Angular SPA — requires Obscura JS)* |
| **NSE Filings & Official Data** | https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml + https://www.nseindia.com/ (or `nse_query`) | Live official **Reg-30 exchange filings RSS** (ahead of portals) + **F&O Ban List (MWPL ≥ 95%)** + Participant-wise OI CSV fallback |
| **ET / Livemint RSS & Moneycontrol** | `livemint.com/rss/markets` · `economictimes.indiatimes.com/markets/stocks/rssfeeds/2146842.cms` · https://www.moneycontrol.com/news/business/markets/ | Live overnight headlines (*Global Markets*, *Stocks to Watch* `08:00–08:45 IST`, *F&O Buzzers*). *(Do NOT use dead `moneycontrol.com/rss/marketreports.xml`.)* |

**Noise — DO NOT add or check:** X / Telegram retail tips, YouTube live streams, TradingView
community ideas, and 2-minute news scrolling *while holding an open trade* (causes panic exits).

### Exact copy-paste calls (zero schema lookup)
- **Screener (`query_screener`):** `query_screener(mode="company", symbol="<SYM>")` (fetches Screener HTML ratios/pledges/filings + real-time ET/LiveMint RSS news directly in Python without Chrome) · `query_screener(mode="screen")` (ranks cached F&O companies locally in Python, or Chrome `:8776` if logged in) · `query_screener(mode="cached")`
- **Obscura (`obscura` MCP — StockEdge & Trendlyne):** `browser_navigate(url=...)` → `browser_wait_for(selector="body")` → `browser_markdown(max_chars=4000)` → `browser_close()`
- **NSE MCP (`nse_query`):** `nse_query(tool_name="cm_get_live_gainers")` · `nse_query(tool_name="cm_get_live_indices")` · `nse_query(tool_name="nse_get_market_movers")` · `nse_query(tool_name="get_market_mood")` · `nse_query(tool_name="cm_get_open_bell")`
- **Global Macro (`yfinance`):** `python3 -c 'import yfinance as yf; [print(s, round(yf.Ticker(s).history(period="2d")["Close"].iloc[-1], 3)) for s in ["^TNX","DX-Y.NYB","BZ=F","INR=X","ES=F","NQ=F","^N225","^HSI"]]'`
- **Calendar & Reg-30 (`read_url_content`):** `https://nfs.faireconomy.media/ff_calendar_thisweek.json` · `https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml`

## 3. How to make the call (separate diagnosis from timing)

**Lag reality:** Kite 5m bars refresh automatically across 5m candle closes and overlay live spot ticks onto the forming bar, NSE sector movers query concurrently (`60–120s` cache), Dhan L2 depth20 is a one-shot snapshot (`1.5s`), and Trendlyne is explicitly `1m` NSE-delayed — plus LLM thinking adds `10–30s`. **Never use `get_compact_radar()` or web dashboards to market-chase an already-moving bar.** Use them for *side & instrument*, and use `arm_trigger()` for *timing*.

1. `get_state_card()` (or `get_session_context()`) — phase doc, forbidden actions, venue/broker match, open book, alerts, freshness (`ofi_status`, `iv_last_date`).
2. `get_compact_radar()` — sector heatmap, breadth, generals, `FlowNow`/`d5`/`d15`, Dhan `OFI`, Pro movers.
   This is the numbers half of the answer. **Never skip Steps 3–4 just because the radar already looks busy.**
3. `nse_query` + `query_screener` — official NSE sector movers, live gainers/volume (`cm_get_live_gainers`), and Screener fundamentals/pledges/announcements + real-time RSS headlines directly in Python (`query_screener(mode="company", symbol=...)`, NO Chrome hang). Screener's own portal announcements lag `5–15 min` intraday (so ET/Mint RSS + Dhan + `nse_query` cover real-time catalysts).
4. `Obscura` + Web/feed check (**mandatory before first entry even on mid-day starts**) — Trendlyne (`/markets-today/` + FII/DII), StockEdge `/results`+`/deals` (`obscura`), `yfinance` macro, Forex Factory JSON RED folders, and NSE filings RSS. Record source name and `HH:MM IST` in the journal; re-check when a sector spike or stock catalyst breaks.
5. **On `E4_BAN` days (stock F&O `<= 4` trading days to front expiry):** `authorize_entry` blocks front-month banned stock contracts, while `get_briefing` / `get_compact_radar` / `inspect_symbol` automatically roll single-stock scans to the next non-banned expiry when liquid quotes exist. Check **both** rolled next-month sector leaders (`spread <= 1.5%`, `ScalpTgt` feasible, risk `<= ₹1,650`) **and** `NIFTY` (#1) / `BANKNIFTY` (#2) when indices pin in chop. BSE `SENSEX` is not in the book (`NSE-only`).
6. Answer in one line each:
   - **FLOW NOW:** sector + leader + numbers (the radar facts).
   - **FLOW NEXT:** sector + name + catalyst + time window (your judgement).
   - **INVALIDATION:** what fact or level kills this call.
7. Then follow the phase doc (`02_trade_selection.md`). If `RegimeGate` or any hard/quality gate fails,
   call `log_stand_aside` with the failed pillar.

## 3A. Reduce the time to find flow

- **Before the open:** build a short list of 2–3 sector leaders from
  `get_morning_prep`, `nse_query` and your Trendlyne/StockEdge/news check. Do not wait for
  the open to learn the sector names.
- **Scan faster:** start the session clock with `--scan-every 5` (minimum is 5)
  or `10` instead of 30. Use `get_compact_radar(force_refresh=true)` for the scan;
  never call `get_briefing` in a fast loop.
- **Timebox the web check:** one search for the sector, one for the leader, one
  for the market cue. If the reason is not found in that, say unknown.
- **Turn waiting into a trigger:** when the level is clear, call `arm_trigger`.
  Guardian checks every 4 s, so the entry no longer waits for your next turn.
- **Know the clock floor:** Kite 5 m bars are cached for 60 s and the radar reads
  them. A move inside 60 s is caught only by the 4 s trigger/Guardian path or by
  `inspect_symbol` on a chosen name, not by a fresh 5 m bar.
- **Do not add code for speed.** Use the clock, the radar and the trigger you
  already have.

## 4. Rules

- **HARD** A fact from the web must carry its source and time. No source, no fact.
- **HARD** The web never sets a price, a stop or a size. Kite and
  `execution/strategy.yaml` own those numbers.
- **HARD** If the internet is down, say so. Do not guess news. If the thesis
  needs the missing fact, stand aside.
- **NEVER** write code for a job in the "You do" table.
- **NEVER** spend many cycles searching while a position is open. Management
  first; flow check second.

## 5. Scheduler — do not sleep in market hours

The market does not wait for a chat turn. Keep three clocks alive every session:

1. **Guardian + watchdog** — the 4 s safety loop. Start it once per morning:
   `./run_trader.sh start`. Check `./run_trader.sh status`.
2. **Session alarm clock** — the read-only wake plan. Start it in the background:
   `python3 -u execution/core/session_clock.py --run --scan-every 15 --catch-up 15`.
   It wakes at `09:16`, `09:25`, every 15 min, the cutoff, 5 min before the flat,
   the flat, and +20 min for the EOD review. It runs only `preflight`, `prep`,
   `radar`, `pulse`, `eod-review` and writes
   `execution/runtime/session_clock.log`. It never enters, arms or manages.
3. **Yourself** — never end a turn in market hours without a next wake point.

### Agent rules (HARD)

- **HARD** At session start, prove all three: `./run_trader.sh status` shows
  Guardian and watchdog RUNNING, `python3 execution/core/session_clock.py --plan`
  shows today's checkpoints, and `get_session_context()` is fresh.
- **HARD** Before you end any turn between `09:15` and `15:30` IST, write one of:
  - the armed trigger that will wake the trade (`arm_trigger`), or
  - the failed pillar and `log_stand_aside`, or
  - the next review time (`HH:MM` or next 5 m close) in today's journal.
- **HARD** On every wake or handover, read `execution/runtime/session_clock.log`
  for missed checkpoints, then `get_trade_pulse()` and `check_alerts()`. Use
  `--catch-up 15` so a missed checkpoint runs once after the gap.
- **NEVER** let the session alarm clock place, arm or manage a trade. It is a
  clock, not a trader; the decision stays with you.
- **NEVER** assume a closed agent chat wakes itself. If the IDE session is closed,
  Guardian still protects stops, EOD and armed triggers, but no new decision
  happens. Say this to the owner at handover.

### Recovery if a clock stops

| Problem | Check | Fix |
|---|---|---|
| Guardian stopped | `./run_trader.sh status`, heartbeat age | `./run_trader.sh start` |
| Watchdog stopped | `guardian_watchdog.pid` | `./run_trader.sh start` |
| Session clock stopped | `session_clock.log` last line time | start the `--run` command again with `--catch-up 15` |
| Missed checkpoint | log gap and `get_session_context` clock | run the read-only check now, journal it, continue |

## 6. Journal line

Write one line per flow call into today's journal:
`HH:MM | FLOW | sector= | leader= | why= | source= | next= | invalidation=`

## 7. Related

`ai-docs/00_START_HERE.md` (phase map, tools), `ai-docs/01_pre_market.md`
(morning facts), `ai-docs/02_trade_selection.md` (candidate gates),
`ai-docs/03_trade_management.md` (in trade).
