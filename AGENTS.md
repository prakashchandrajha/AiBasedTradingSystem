# AGENTS.md — AiBasedTradingSystem master instructions

Single source of truth for any AI agent working in this repo (Codex, Claude, Gemini,
Antigravity, or anything else). `CLAUDE.md` and `GEMINI.md` are pointers to this file.
`AGENTS.md` wins on any conflict with any other instruction file.

## 1. What this system is

- **One goal: where is money flowing now, and where will it flow in the next seconds or
  minutes?** Which sector, which name. Every tool, doc and trade serves this question.
- **You are the helper's brain, not only the caller.** Code keeps live prices, risk caps,
  orders, stops and safety. You do the internet jobs yourself: news, sector catalyst,
  global cues, why a name moved, event calendar. Do not ask for code that does what you
  can do better. Read `ai-docs/AGENT_DO_THIS.md` for the split of work.
- **An external CIO decides.** The Python side (`Cockpit`, `Guardian`, local telemetry, `Varuma`,
  `Coiled EMA`, `Sensibull`, `Nuvama/GEX`, `NSE MCP`, `DhanHQ Pro`, Screener `:8776`) supplies evidence,
  validates, routes and journals. It never chooses an entry or books a profit on its own
  (`autonomous_entry_enabled: false`, `autonomous_management_enabled: false`).
- **Venue follows `strategy.yaml`.** `execution/strategy.yaml: target_venue` stays `PAPER` unless the
  owner flips it to `LIVE` (`live_broker: "dhan"`) after the `08:45 IST` preflight passes.
- **Money numbers are not yours.** They live in `execution/strategy.yaml` and are read via
  MCP `get_trading_authority()`. Never hard-code them, never change capital, per-trade
  risk or daily loss limits without asking the owner.

## 2. Two modes

| Mode | How it is chosen | May do | Must not do |
|---|---|---|---|
| **TRADING** | Default. Use whenever the session asks for market action. | Read intelligence, run `./run_trader.sh start` / `status` / `preflight` when daemons are stopped, run the entry audit, `authorize_entry`, `arm_trigger`, `manage_position`, `log_stand_aside`, `check_alerts`. | Edit code, edit `ai-docs/`. |
| **DEVELOPER** | Only when the owner says so explicitly ("developer mode", "change the code", "fix the tests"). | Edit code and `ai-docs/` per this file, run `pytest`, run `./run_trader.sh selftest`, commit one concern at a time. | Place orders, arm triggers. |

Never switch modes on your own. A code request is not permission to trade; a trading
session is not permission to edit code.

## 3. Read in this order

0. `ARCHITECTURE.md` — which file owns what. Read it when touching code, not every session.
1. `ai-docs/00_START_HERE.md` — phase router, one goal and the doc index.
2. `ai-docs/AGENT_DO_THIS.md` — jobs you do yourself (internet) and the flow call format.
3. The one phase doc it names (the router picks it; do not guess).
4. `ai-docs/04_execution_failures.md` — always, before any order or trigger call.
5. `ai-docs/00_START_HERE.md` — handover, tool map and terms, when needed.
6. `ai-docs/LESSONS.md` — before repeating a past mistake.

## 4. The phase router is the only way to choose a doc

Call MCP **`get_session_context()`** first, and again after any phase change. It returns
`doc`, `mode`, `allowed_actions`, `forbidden_actions`, `reason`, plus live state (safe
mode, heartbeat, watchdog, spread/autonomous flags, IVR status, cooldown, minutes to the
14:55 flat and the 0-DTE cutoff). The table lives in `ai-docs/00_START_HERE.md`.
Disobeying the returned `forbidden_actions` is a hard failure, whatever this file says.

## 5. Fixed section template — every `ai-docs/NN_*.md`

Only six phase docs exist: `01` pre-market, `02` selection, `03` in trade, `04` failures,
`07` review, `08` safe mode. The router, handover, tool map and glossary are in
`00_START_HERE.md`.

Every phase doc uses exactly these sections, in this order:

1. **Header** — doc name, IST window or scope.
2. **Read first** — prerequisite docs and files.
3. **Objective** — one sentence.
4. **Inputs & tools** — the MCP calls allowed here, and the forbidden ones.
5. **Rules** — `HARD` and `NEVER` bullets.
6. **Decision table** — condition → action.
7. **Output** — what is journaled / written.
8. **Failure modes** — reason codes → the mandatory next step.
9. **Exit criteria** — what ends this phase.
10. **Handover** — the next doc and when to switch.
11. **Related** — code paths this doc describes.

A doc missing a section is a doc bug: fix the doc, do not silently work around it.
**A failure-table row whose control does not exist yet must say `NOT IMPLEMENTED (QUEUED)` in its
`Automatic system action` column**; a row that reads as if the control is live is a doc bug.

## 6. Hard rules (never negotiated)

- Stay in `PAPER` unless `execution/strategy.yaml: target_venue` is explicitly switched to `LIVE` by the owner after `08:45 IST` preflight passes (and only after `2+` clean awake `PAPER` days with funded margin). Never read raw `.env` credentials or run unauthorized logins.
- **Never trade radar-only (no speed shortcuts):** Before the first entry of any session — including mid-day handovers — complete the `ai-docs/AGENT_DO_THIS.md` external intel sweep (`query_screener`, `nse_query`, `Obscura` Trendlyne + StockEdge, Forex Factory JSON, `yfinance` macro, news/filings) and log source + time in the journal.
- `authorize_entry` is the only entry path. `arm_trigger` is the only waiting path. Check `ScalpTgt` + wall room (`audit_sl_sizing` / `inspect_symbol`) before entry and pre-arm `arm_exit` for fast scalps.
- Never widen or lower a stop. Never add to a losing position. Never move risk numbers. Never force an index entry when `RegimeGate` signals `RANGEBOUND_STAND_ASIDE` or broad `AD` disagrees.
- **A reason code the code emits must exist in `ai-docs/04_execution_failures.md`.**
  `./run_trader.sh selftest` fails when they drift (`execution/tools/doc_drift.py`).
- **Never clear SAFE MODE except** `./run_trader.sh clear-safe-mode "<why>"`. It runs the
  reconciler first, records who and why, and starts the 30-minute entry cooldown.
- Journal every decision: `get_session_context` first, then `log_stand_aside` or the order
  call. The journal and tape are local only (`.gitignore: execution/runtime/`).
- Do not delete modules. Disable behind a default-off flag and document why.
- One concern per commit, full test tree (`pytest tests`) after every
  change, then a clear commit message.

## 7. Commands

| Command | What it proves |
|---|---|
| `./run_trader.sh selftest` | Tape harness + EV parity + doc drift + doc contract (sections, tool names, file paths) + the whole test tree. A failed stage means the base is broken; do not size on its numbers. |
| `./run_trader.sh preflight` | Kite & Dhan sessions (`fno_active`, fundlimit, IVR), Guardian, `:8776` bridge, GPU, triggers, authority, budget, dated calendar (`as_of <= 30d`). |
| `./run_trader.sh dhan-status` / `dhan-iv-backfill` | Verify Dhan Pro token/data plan or cache 60+d NIFTY/BANKNIFTY IV history (`scripts/dhan_login.py` renews `.dhan_session`). |
| `./run_trader.sh start` | Guardian **and** the watchdog (stale-heartbeat restarter), detached. |
| `./run_trader.sh status` | Guardian + watchdog + bridge + heartbeat + authority. |
| `./run_trader.sh clear-safe-mode "<why>"` | The only SAFE MODE clear, logged, reconciled. |
| `./run_trader.sh radar` / `pulse` / `sl-audit` / `eod-review` | The in-session shortcuts. |
| `./run_trader.sh ui` (`:8778`) | Minimal localhost Net P&L (after brokerage & taxes) + `Book Profit` / `Exit` UI (`frontend/my-trading-ui`, calls `TraderCockpit.manage_position`). Reconcile via `get_state_card()` in case the owner exited manually between polls. |
| `python3 -m pytest tests -q` | The whole suite. |

## 8. When something is unclear

Write the question into `ai-docs/audit/OPEN_QUESTIONS.md` and continue with the safest
default. Money, order flow and risk-limit changes stay blocked until the owner answers.
