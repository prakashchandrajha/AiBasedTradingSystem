# 11 — Tool map (every MCP tool, when to use it)

## Header
Tools · before the first call of a session, and whenever a tool surprises you.

## Read first
`AGENTS.md`, `ai-docs/00_START_HERE.md`, `ai-docs/04_execution_failures.md`.

## Objective
Use the cheapest tool that answers the question, and never a heavy one in a fast loop.

## Inputs & tools
Server: `ai-trader`, launched by `scripts/run_mcp.sh` (repo-relative, see `.mcp.json`).

## Rules
- **HARD** `get_session_context` first in every session, and after every phase change.
- **HARD** `04_execution_failures.md` is read before any order or trigger call.
- **NEVER** loop `get_briefing` (≈130 KB JSON) when `get_compact_radar` (≈20 lines) answers
  the question.
- **NEVER** poll NSE for data Kite already returns.

## Decision table
| Question | Cheapest tool | Never |
|---|---|---|
| Which doc now? | `get_session_context` | Guess from the clock |
| Can I enter? | `authorize_entry` | A direct order path (`direct_order_mcp_enabled: false`) |
| What is open? | `get_portfolio` | The session's memory |
| Is the stop still right? | `get_trade_pulse`, `audit_sl_sizing` | Editing the stop by hand |
| Full picture? | `get_briefing` once | Looping it in a fast session |

## Tool table
| Tool | What it does | Cost | Use when |
|---|---|---|---|
| `get_session_context` | Phase doc, mode, allowed/forbidden actions, safe mode, heartbeats, flags, IVR (NOT IMPLEMENTED), cooldown, clocks | Tiny | Start of session and after any phase change |
| `get_trading_authority` | Authority contract, venue, budget and caps, session clock, Guardian rules | Small | Pre-market and before sizing |
| `get_morning_prep` | Desk morning intel + regime, Varuma delivery leaders, NSE open bell, Screener cache | Medium (NSE on force) | 09:00–09:14, once |
| `get_briefing` | Breadth + top-N deep synthesis | Heavy (≈130 KB) | Once for a full picture |
| `get_compact_radar` | ~20-line money flow + top candidates | Light | Every selection cycle |
| `inspect_symbol` | Full chain, walls, GEX, friction, MC proxy for one symbol | Medium | Deep audit of one candidate |
| `query_screener` | Screener cache, company page or screen | Medium | Fundamental context |
| `audit_sl_sizing` | ATR-synced option SL, risk cap, spread alternative | Light | Before every entry |
| `authorize_entry` | The only entry path: every gate, then routing | Medium | A ready entry |
| `arm_trigger` | Persistent spot barrier that fires `authorize_entry` | Light | Waiting for a level |
| `cancel_trigger` | Cancels armed triggers | Light | 14:40, or a regime flip |
| `list_triggers` | Lists armed triggers | Light | Before arming or cancelling |
| `manage_position` | `TRAIL_SL`, `PARTIAL_BOOK`, `BOOK_PROFIT`, `EXIT` | Medium | Every open position |
| `get_trade_pulse` | Compact in-trade monitoring + position math | Light | Every 2–4 min in trade |
| `get_portfolio` | MTM, book risk, portfolio greeks, decisions | Medium | Before any new risk |
| `check_alerts` | Guardian/execution alerts | Light | After any fill, stop or fault |
| `log_stand_aside` | Journals an explicit no-trade decision | Tiny | Whenever you skip |
| `nse_query` | Official NSE MCP passthrough | Medium | Only facts nothing else supplies |
| `get_eod_review` | Post-market review | Medium | After 15:15 |

## Output
Nothing here writes a trade except `authorize_entry` / `arm_trigger` / `manage_position`;
everything else is read-only or journalled.

## Failure modes
| Code | Next step |
|---|---|
| Tool error / timeout | Retry once, then report; do not fall back to a made-up number. |
| `EXTERNAL_CIO_ONLY` mismatch | Stop: the authority contract changed; read `09_live_deployment.md`. |
| Stale cache age in the answer | Treat the field as stale and say so. |

## Exit criteria
The tool called matches the question's cost, and its staleness is stated when relevant.

## Handover
The doc for the phase the tool belongs to (`01`–`08`).

## Related
`mcp_server.py`, `execution/cio_helper.py`, `execution/session_context.py`.
