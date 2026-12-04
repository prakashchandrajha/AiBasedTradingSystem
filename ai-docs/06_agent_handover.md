# 06 — Agent handover (joining mid-session)

## Header
Handover · mid-session, whenever an agent joins a desk that may already
have open positions.

## Read first
`AGENTS.md`, `ai-docs/00_START_HERE.md`, `ai-docs/04_execution_failures.md`,
`ai-docs/08_safe_mode.md`, today's journal (`ai-docs/journal/YYYY-MM-DD.md`) if it exists.

## Objective
Join a live session without re-entering what is open, exiting what is protected, or trusting
a stale thesis.

## Inputs & tools
Allowed: `get_session_context`, `get_portfolio`, `get_trade_pulse`, `check_alerts`,
`inspect_symbol`, `get_briefing`.
Forbidden: `authorize_entry`, `arm_trigger`, `manage_position` until steps 4–5 are done.

## Rules
- **HARD** do these in this exact order. No shortcuts, no reordering.
- **NEVER** manage a position before re-reading its thesis.
- **NEVER** assume the previous agent's state is current: the tape and journal are history,
  not permission.

## Decision table
| Observed state | Next step |
|---|---|
| The router names `08_safe_mode.md` | Stop; `08_safe_mode.md`; only the owner re-arms entries. |
| `RECONCILIATION_REQUIRED` | Reconcile with the broker book before anything else. |
| Heartbeat stale or missing | Assume the Guardian is dead; `./run_trader.sh start` and say so. |
| Thesis missing from the journal | Treat the position as unowned: re-derive it or exit it. |
| Every thesis re-validated | Manage per `03_trade_management.md`. |

## Handover sequence
| # | Step | Tool | Why |
|---|---|---|---|
| 1 | Read the router state | `get_session_context` | Which doc, which mode, what is forbidden |
| 2 | Read today's journal | `ai-docs/journal/YYYY-MM-DD.md` (every `log_cio_decision` appends a line) | What was already decided, and why |
| 3 | Reconcile the book | `get_portfolio` + `check_alerts` | Ledger vs broker, latched faults |
| 4 | Re-validate each open thesis against current data | `inspect_symbol`, `get_trade_pulse` | The thesis may already be invalidated |
| 5 | Only now manage | `manage_position` | Exit/partial on an invalidated thesis, trail on a valid one |
| 6 | New entries | `02_trade_selection.md` | The full audit, never a partial one |

## Output
Write one line to today's journal: `HANDOVER: took over at HH:MM, N positions,
thesis re-validated / invalidated per trade`.

## Failure modes
| State | Next step |
|---|---|
| Safe mode latched | Stop. `08_safe_mode.md`; clears only by a human. |
| `RECONCILIATION_REQUIRED` | Stop new entries; reconcile with the broker book first. |
| Heartbeat stale / no heartbeat | Assume Guardian is dead; restart via `./run_trader.sh start` and say so. |
| Thesis missing from the journal | Treat the position as unowned: re-derive it or exit it, do not hold it blindly. |

## Exit criteria
Journal entry written, book reconciled, every open thesis re-validated, and the router is
re-read after each change.

## Handover
`03_trade_management.md` (open positions) or `02_trade_selection.md` (flat).

## Related
`ai-docs/journal/`, `ai-docs/audit/OPEN_QUESTIONS.md`, `execution/trader_cockpit.py`.
