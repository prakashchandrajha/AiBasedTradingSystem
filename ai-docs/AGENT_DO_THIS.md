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
| Why a stock or sector moved | Web search, last 5–15 min | No "why moved" engine |
| Global cues: US close, Asia, crude, dollar, yields | Web search | No macro feed module |
| FII/DII, bulk and block deals | `nse_query` + StockEdge FII/DII page + web search | No scraper |
| Event calendar for a symbol (result date, ex-date, expiry event) | Web search | No calendar sync job |
| Fundamentals and news risk | `query_screener` + web search | Do not trust `risk_bucket` alone |
| Post-market review prose and next-day lessons | `get_eod_review` + journal | No report generator |
| Handover summary and thesis text | Your own words | No auto-thesis |

If a task is in the second table, **do it directly**. If you see code that
does it, prefer your own check and write the fact and its source in the
journal. Do not add a Python module for a job you can do with a search.

## 2A. Web sources for money flow (manual `[MD]` check — zero scrapers)

Use these pages with your own browser or web-search tool. Read them for facts and
reasons only. They never set a price, stop or size. If a StockEdge/Moneycontrol tab is
login- or paywall-gated, **say so and use the free fallback** — never guess.

| Source | Page / Specific Section | Pull Exactly This |
|---|---|---|
| **Forex Factory** | https://www.forexfactory.com/calendar | **RED-folder events only** (USD/EUR/JPY/INR + Fed/ECB/BOJ) in **both** windows: intraday `12:00–15:30 IST` (Europe) **and** tonight `19:00–20:30 IST` (US CPI/PCE/NFP — drives pre-event pinning/hedging) |
| **Moneycontrol** | https://www.moneycontrol.com/news/business/markets/ | (1) *Global Markets* (GIFT Nifty, Dow/Nasdaq fut, Brent, USD/INR), (2) *Stocks to Watch* (`08:00–08:45 IST`: overnight orders, broker upgrades/downgrades, SEBI/RBI, block deals), (3) *F&O Buzzers* (OI buildup/unwinding) |
| **ET / Livemint Markets** | https://economictimes.indiatimes.com/markets | Free backup to Moneycontrol *Stocks to Watch* when paywalled or confirming an overnight catalyst |
| **GIFT Nifty** | `nseix.com` / Investing.com / Moneycontrol | Pre-`09:00` gap cue before NSE Call Auction (`09:00–09:08 IST`) |
| **Macro Dashboard** | Investing.com / TradingView | **US 10Y yield, DXY, Brent crude, USD/INR, Nikkei/Hang Seng** — primary drivers of FII cash selling and sector rotation |
| **NSE Official Free Data** | https://www.nseindia.com/ (or `nse_query`) | **F&O Ban List (MWPL ≥ 95%)** and **Participant-wise OI CSV** (exact FII/Client/Pro long-short positioning; free fallback if StockEdge gates) |
| **StockEdge FII/DII** | https://web.stockedge.com/fii-activity | **5-day FII/DII cash trend** (not just 1 day) + **FII Index Futures Long/Short %** (crowded-short squeeze risk) + FPI sector flows |
| **StockEdge Sectors / Deals** | https://web.stockedge.com/sectors · `/deals` | Sector leadership list + bulk/block/insider deals |
| **StockEdge Results / Updates** | https://web.stockedge.com/results · `/daily-updates` | **Today + tomorrow** results / ex-dates (never buy options blindly into earnings/ex-dividend) + breaking announcements |
| **StockEdge Trending** | https://web.stockedge.com/trending-stocks | What is taking attention now |

**Noise — DO NOT add or check:** X / Telegram retail tips, YouTube live streams, TradingView
community ideas, and 2-minute news scrolling *while holding an open trade* (causes panic exits).

## 3. How to make the call (separate diagnosis from timing)

**Lag reality:** Kite 5m bars cache **`60s`**, NSE sectors cache **`60–120s`**, and Dhan L2 depth20 is a one-shot snapshot (`1.5s`) — plus LLM thinking adds `10–30s` (`30–90s` total). **Never use `get_compact_radar()` to market-chase an already-moving bar.** Use it for *side & instrument*, and use `arm_trigger()` for *timing*.

1. `get_state_card()` (or `get_session_context()`) — phase doc, forbidden actions, venue/broker match, open book, alerts, freshness (`ofi_status`, `iv_last_date`).
2. `get_compact_radar()` — sector heatmap, breadth, generals, `FlowNow`/`d5`/`d15`, Dhan `OFI`, Pro movers.
   This is the numbers half of the answer.
3. `nse_query` — official NSE sector movers, live indices, gainers, volume.
   Use only for facts the radar does not carry.
4. Web search — the reason half: GIFT Nifty, US 10Y/DXY/Brent, Forex Factory RED folders, Moneycontrol *Stocks to Watch*, and FII Index-Fut L/S %. Record source name and time.
5. **On `E4_BAN` days (stock F&O `<= 4` trading days to expiry):** `Varuma`, `Screener`, and `nse_query` sector movers still guide the entry — they show which constituent leaders (`8 Generals` / Banks / IT) are pulling **`NIFTY`** (#1 liquid choice) or **`BANKNIFTY`** (#2 when Banks lead cleanly). BSE `SENSEX` is not in the book (`NSE-only`).
6. Answer in one line each:
   - **FLOW NOW:** sector + leader + numbers (the radar facts).
   - **FLOW NEXT:** sector + name + catalyst + time window (your judgement).
   - **INVALIDATION:** what fact or level kills this call.
7. Then follow the phase doc. If `02_trade_selection.md` gates do not pass,
   call `log_stand_aside` with the failed pillar.

## 3A. Reduce the time to find flow

- **Before the open:** build a short list of 2–3 sector leaders from
  `get_morning_prep`, `nse_query` and your StockEdge/news check. Do not wait for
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
`ai-docs/03_trade_management.md` (in trade), `mcp_server.py` (`nse_query`).
