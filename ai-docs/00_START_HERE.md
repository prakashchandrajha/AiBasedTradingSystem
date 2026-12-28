# 00 — START HERE (one page for the agent)

Read `AGENTS.md` first. Then call MCP **`get_session_context()`** and open the one phase
doc it names. Do not pick a doc from the clock yourself: the router knows the safe-mode,
heartbeat, reconciliation and cooldown state the clock does not.

## One goal

**Where is money flowing now, and where will it flow in the next seconds or minutes?**
Which sector, which name. Every report, scan and trade serves this one question.

The project is your helper: it supplies live numbers, risk limits and safety. You do the
internet jobs yourself (news, sector catalyst, global cues, why a stock moved). Read
`ai-docs/AGENT_DO_THIS.md` for the split of work and the flow call format.

## Phase map — what to do, when

| Phase | IST window / trigger | Doc | You may do | You must not do |
|---|---|---|---|---|
| Pre-market | 08:30 → 09:25, or before the open | `01_pre_market.md` | `get_session_context`, `get_trading_authority`, `get_morning_prep`, `get_compact_radar`, `cancel_trigger`, `preflight` | `authorize_entry`, `arm_trigger`, `manage_position` |
| Before trade / selection | 09:25 → 14:40, flat, entries allowed | `02_trade_selection.md` | `get_compact_radar`, `inspect_symbol`, `audit_sl_sizing`, `arm_trigger`, `authorize_entry`, `log_stand_aside` | Any entry without a written thesis |
| In trade | 09:25 → 15:25 (15:20 expiry), at least one open position | `03_trade_management.md` | `get_trade_pulse`, `manage_position`, `arm_exit`, `cancel_exit`, `list_exits`, `get_portfolio`, `check_alerts`, `get_eod_review` | `arm_trigger` |
| Closing | 14:40 → 15:25 (15:20 expiry; 14:55 0-DTE) | `03_trade_management.md` (`EXIT_ONLY`) | `manage_position` (EXIT / PARTIAL_BOOK), `arm_exit`, `cancel_exit`, `list_exits`, `check_alerts` | `authorize_entry`, `arm_trigger` |
| Post-market | EOD flat (15:25 / 15:20) → 08:30, flat | `07_post_trade_review.md` | `get_eod_review`, `get_portfolio`, `check_alerts`, `get_session_context` | `authorize_entry`, `arm_trigger`, `manage_position`, `arm_exit` |
| Safe mode / fault | any time | `08_safe_mode.md` | `get_session_context`, `manage_position` (EXIT / PARTIAL_BOOK), `arm_exit`, `cancel_exit`, `list_exits`, `check_alerts` | `authorize_entry`, `arm_trigger`, clearing the latch |

The router returns `doc`, `mode` (`NORMAL` / `MANAGE_ONLY` / `EXIT_ONLY` /
`REDUCE_ONLY`), `allowed_actions`, `forbidden_actions`, `reason`. Honour them.
The router's `forbidden_actions` always win.

## Failure codes

Read `04_execution_failures.md` **before any order, trigger or management call**. Every
code the code emits is in its reason-code table. A code missing there is a hard stop:
report it, do not improvise. `./run_trader.sh selftest` fails on doc drift.

## Handover — joining a live session

0. Check the clocks: `./run_trader.sh status` and the last line of
   `execution/runtime/session_clock.log`. Fix a stopped clock before trading
   (`AGENT_DO_THIS.md` §5).
1. **`get_state_card()`** — 1-call wake sync: phase doc, mode, forbidden actions,
   `target_venue` vs `running_broker` mismatch, open trades, armed triggers, derived clock
   minutes, unread alerts (ERROR/CRITICAL first), freshness (`ofi_status`, `briefing_age_s`,
   `iv_last_date`), journal path, and last 3 decisions.
2. Read today's journal `ai-docs/journal/YYYY-MM-DD.md`.
3. Only if positions/triggers exist or alerts need detail: `get_portfolio` + `check_alerts`.
4. Re-validate every open thesis with `inspect_symbol` and `get_trade_pulse`.
5. Only then `manage_position`.
6. **Before entering `02_trade_selection.md` on a mid-day handover:** if today's journal lacks `01_pre_market.md` external intel (`query_screener`, `nse_query`, `Obscura` Trendlyne/StockEdge, Forex Factory, `yfinance`), complete `01_pre_market.md` steps 2–3 and log them first — never skip straight into radar-only entries.
7. New entries only through `02_trade_selection.md`.

Write one line to today's journal: `HANDOVER: took over at HH:MM, N positions,
thesis re-validated / invalidated per trade`.
If the thesis is missing from the journal, treat the position as unowned: re-derive it or
exit it. If the router names `08_safe_mode.md`, stop; only the owner re-arms entries.

## Tool map — cheapest tool for the question

| Question | Use | Never |
|---|---|---|
| Wake / sync state? | `get_state_card` | 5–6 manual wake calls |
| Which doc now? | `get_session_context` | Guess from the clock |
| Can I enter? | `authorize_entry` | A direct order path |
| What is open? | `get_portfolio` | The session's memory |
| Is the stop still right? | `get_trade_pulse`, `audit_sl_sizing` | Editing the stop by hand |
| Full picture? | `get_briefing` once | Looping it in a fast session |
| Money flow + candidates | `get_compact_radar` | `get_briefing` every cycle |
| One candidate deep audit | `inspect_symbol` | A second full briefing |
| Fundamental context | `query_screener` | NSE for data Kite already gives |
| Wait for an entry level | `arm_trigger` | Naked watching without a trigger |
| Auto-book target / giveback lock | `arm_exit` | Waiting 3m blind for AI polling to catch a spike |
| Log a no-trade | `log_stand_aside` | Silence |

| Tool | What it does | Cost | Use when |
|---|---|---|---|
| `get_state_card` | 1-call wake sync (phase, venue/broker match, book, triggers, alerts, freshness, last 3 decisions) | Tiny | First call on every wake or handover |
| `get_session_context` | Phase doc, mode, allowed/forbidden actions, safe mode, heartbeats, flags, cooldown, clocks | Tiny | Start of session and after any phase change |
| `get_trading_authority` | Authority contract, venue, budget and caps, session clock, Guardian rules | Small | Pre-market and before sizing |
| `get_morning_prep` | Local telemetry pulse + regime, Varuma delivery leaders, NSE open bell, Screener cache, Dhan news | Medium (NSE on force) | 09:00–09:14, once |
| `get_briefing` | Breadth + top-N deep synthesis | Heavy (≈196 KB) | Once for a full picture |
| `get_compact_radar` | ~20-line money flow (`FlowNow`, `d5`/`d15`, Dhan `OFI`/`Imb`, Pro movers, `mc_ev_0drift_inr`) | Light | Every selection cycle |
| `inspect_symbol` | Full chain, walls, GEX, friction, MC proxy for one symbol (inherits cached `macro_flow_ctx`) | Medium | Deep audit of one candidate |
| `query_screener` | Screener cache, company page or screen | Medium | Fundamental context |
| Web search (your own tool) | Forex Factory, Moneycontrol, StockEdge FII/DII, news, global cues | — | The reason half of the money-flow call; see `AGENT_DO_THIS.md` §2A |
| `audit_sl_sizing` | ATR-synced option SL, `₹1,650` single-trade risk cap (`₹2,500` daily limit), spread alternative | Light | Before every entry |
| `authorize_entry` | The only entry path: every gate, routing, and optional atomic `arm_exit` exit plan | Medium | A ready entry |
| `arm_trigger` | Persistent spot barrier (`confirm_polls`, optional `max_2m_rank`, `reclaim_from_spot`) that fires `authorize_entry` | Light | Waiting for a level |
| `cancel_trigger` | Cancels armed triggers | Light | 14:40, or a regime flip |
| `list_triggers` | Lists armed triggers | Light | Before arming or cancelling |
| `manage_position` | `TRAIL_SL`, `PARTIAL_BOOK`, `BOOK_PROFIT`, `EXIT` | Medium | Every open position |
| `arm_exit` | Pre-authorized 4s exit/trail rule (`target_option`, `spot_condition`+`spot_target`, post-threshold `activate_profit_inr`+`giveback_pct`) | Light | Right after entry on scalp targets or runner giveback locks |
| `cancel_exit` | Cancels armed exit rules | Light | When closing or replacing plan |
| `list_exits` | Lists armed exit rules | Light | Before arming or modifying exits |
| `get_trade_pulse` | Compact in-trade monitoring + position math | Light | Every 1–2 min in active trade / 0-DTE |
| `get_portfolio` | MTM, book risk, portfolio greeks, decisions | Medium | Before any new risk |
| `check_alerts` | Guardian/execution alerts (unread-first, `ERROR`/`CRITICAL` pinned) | Light | After any fill, stop or fault |
| `log_stand_aside` | Journals an explicit no-trade decision | Tiny | Whenever you skip |
| `nse_query` | Official NSE MCP passthrough | Medium | Only facts nothing else supplies |
| `get_eod_review` | Post-market review | Medium | After EOD flat (`15:25` / `15:20` CAS) |

## Terms — short glossary

| Term | Meaning |
|---|---|
| **0-DTE** | A contract expiring today; fastest gamma. `14:30` new-entry cutoff is enforced; Guardian also enforces the `14:55` hard flat (`EXPIRY_DAY_FLAT_1455` / `HARD_EOD_1455`). |
| **ATR cushion** | Move the mark must make before a trail/breakeven is allowed (`atr_trail_multiple`). |
| **arm (trigger)** | Persist a spot barrier that later fires `authorize_entry`; it has a TTL. |
| **book risk** | Sum of every open trade's remaining loss at its **current** stop. |
| **CAS** | SEBI's 2026 close-auction settlement change; moves the square-off clock. |
| **combined daily P&L** | Realised today + unrealised at the executable bid; the halt uses this. |
| **cooldown** | 30-minute entry block after two losses, and after a SAFE MODE clear. |
| **Local telemetry** | Macro regime, VIX and open symbols from our own Kite feed and ledger. |
| **E-4 / E-5** | Physical-delivery protection for stock options: `authorize_entry` blocks front-month stocks inside 4 trading days (`get_briefing` / `inspect_symbol` roll scans to next non-banned expiry); exit by `15:10` at `<= 5`. |
| **friction** | STT + NSE + stamp + brokerage + GST for the round trip, in ₹. |
| **generals (8)** | HDFCBANK, ICICIBANK, RELIANCE, BHARTIARTL, LT, SBIN, INFY, AXISBANK (48.95% NIFTY weight). |
| **owner UI (`:8778`)** | `./run_trader.sh ui` (`frontend/my-trading-ui`, `execution/cockpit/pnl_ui_server.py`): shows live Net P&L after charges with one-click `BOOK_PROFIT` / `EXIT`. |
| **IVR** | Implied-volatility percentile (`regime_router`). Returns `IVR_UNKNOWN` until ≥60 sessions are cached via `./run_trader.sh dhan-iv-backfill` (`dhan_feed.py`). |
| **legging** | Placing the two legs of a spread; long leg first, hedge leg chased ≤2 times in ≤10 s. |
| **LPP** | NSE's limit price protection band; marketable limits stay inside it. |
| **mark** | The price a decision uses: bid for holds/exits, ask for entries. |
| **MWPL** | Market-wide position limit; blocked at 85 % (`fut_eq_mwpl_ban_buffer`). |
| **NRML** | Overnight product; required for F&O and hedge margin. |
| **RECONCILIATION_REQUIRED** | Latch: ledger and broker book disagree; no new entries. |
| **SAFE MODE** | Latch: a component is unhealthy; every new entry and trigger is rejected. |
| **SL-L / SL-M** | Exchange stop-limit / stop-market. `SL-L` is used, `SL-M` is blocked for index options. |
| **thesis** | The written decision schema in `02_trade_selection.md`: setup, evidence, invalidation, target, hold. |
| **ticket** | Premium × quantity for one trade, in ₹. |
| **VWAP** | Volume-weighted average price; the flow reference. |
| **NSE-only universe** | Indices (`NIFTY`, `BANKNIFTY`, `FINNIFTY`, `MIDCPNIFTY`) + ~218 NFO stocks; BSE `SENSEX` is **not** traded. |

Every code the code emits is listed in `ai-docs/04_execution_failures.md` with its meaning
and the mandatory next step.

## Read budget

One phase doc per phase: the one `get_session_context()` returns. Never open all docs in
one pass. Use the phase map above, `04_execution_failures.md` for a code, and this page
for handover, tools and terms.

## Non-negotiables

- Venue follows `execution/strategy.yaml: target_venue` (`PAPER` unless flipped to `LIVE` by the owner after `08:45 IST` preflight). Never read raw `.env` credentials.
- `authorize_entry` is the only entry path. `arm_trigger` is the only waiting path.
- Never widen or lower a stop. Never add to a losing position. Never move risk numbers.
- `ai-docs/04_execution_failures.md` is read before any order or trigger call.
- Journal every decision: `get_session_context` first, then `log_stand_aside` or the order call.
