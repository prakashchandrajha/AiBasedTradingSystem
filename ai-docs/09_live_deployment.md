# 09 — Live deployment (PAPER → LIVE)

## Header
LIVE deployment · never during a session; every blocker below is closed by a human.

## Read first
`AGENTS.md`, `ai-docs/00_START_HERE.md`, `ai-docs/08_safe_mode.md`,
`ai-docs/audit/VERIFICATION.md`, `ai-docs/audit/OPEN_QUESTIONS.md`.

## Objective
Make the only path from PAPER to real NFO orders explicit, and keep it blocked until a
human says otherwise.

## Inputs & tools
Allowed: `get_trading_authority`, `get_portfolio`, `./run_trader.sh selftest`,
`./run_trader.sh preflight`.
Forbidden: `authorize_entry` against a LIVE venue without the owner's explicit approval in
this session; anything that reads, copies or asks for Kite credentials or tokens.

## Rules
- **HARD** the venue changes only by editing `execution/strategy.yaml:
  external_cio_authority.target_venue` (`PAPER` → `LIVE`). Never at runtime, never by a
  tool argument, never by env var.
- **HARD** `./run_trader.sh selftest` must pass, including doc drift, before any live day.
- **HARD** a live day starts with a human `clear-safe-mode` if a latch exists, plus a
  reconcile pass, not with "just start trading".
- **NEVER** touch `.kite_session`, tokens, TOTP or login flows as an agent. The owner
  logs in; `preflight` only reads whether the session is valid today.
- **NEVER** enable live while `RECONCILIATION_REQUIRED` or a SAFE MODE latch is set.

## Decision table
| Task | Venue | Allowed |
|---|---|---|
| Any test, rehearsal or backtest | `PAPER` | Everything this repo does. |
| A code or policy change | PAPER only | Never while a session is live. |
| A real order | `LIVE` | Only after every blocker below is closed by a human. |
| Clearing a fault | `LIVE` | Only `./run_trader.sh clear-safe-mode "<why>"`. |

## Blockers (must be closed by a human before LIVE)
| # | Blocker | Why it blocks live |
|---|---|---|
| 1 | No broker-side protective order | A dead Guardian leaves stops unenforced |
| 2 | No automatic restart of Guardian | Covered since 2026-12-04 by the watchdog on `start`; must be proven with `status` |
| 3 | Reconciliation only at startup and clear | Post-order reconciliation is not wired yet |
| 4 | Portfolio greeks reported, not capped | Three positions remain one bet |
| 5 | Rejection-burst latch queued | A rejection storm would not latch SAFE MODE |
| 6 | No measured edge (`tape` AUC ≈ 0.5) | There is no evidence yet that the filters pay |

## Output
The go/no-go decision, the checks run, and who approved them, written to
`ai-docs/journal/YYYY-MM-DD.md`.

## Failure modes
| Code | Next step |
|---|---|
| `EXCEEDS_DEMAT_BUDGET` under live margin | Smaller size or a spread; do not raise the budget silently. |
| `OUTSIDE_ENTRY_WINDOW` | The clock, not the broker, is the block. |
| First live order rejected | Stop. `08_safe_mode.md`; never retry blindly. |

## Exit criteria
A human edited the venue, `selftest` passed, `preflight` is green, the book is reconciled,
and the decision is journaled.

## Handover
`01_pre_market.md` for the live day, and `06_agent_handover.md` for anyone joining.

## Related
`execution/strategy.yaml`, `execution/trading_policy.py`, `run_trader.sh`,
`ai-docs/audit/VERIFICATION.md`.
