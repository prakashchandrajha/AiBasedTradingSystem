# 08 — Safe mode and component failure

## Header
Faults · any time; this doc outranks every phase doc while a fault is latched.

## Read first
`AGENTS.md`, `ai-docs/00_START_HERE.md`, `ai-docs/04_execution_failures.md`.

## Objective
When a component dies, reduce risk and say so — never add new risk, never clear a latch
by yourself.

## Inputs & tools
Allowed: `get_session_context`, `check_alerts`, `get_portfolio`, `manage_position`
(EXIT / PARTIAL_BOOK only).
Forbidden: `authorize_entry`, `arm_trigger`, and clearing SAFE MODE from inside a session.

## Rules
- **HARD** SAFE MODE latches after 3 consecutive Guardian cycle failures or on a startup
  reconciliation mismatch.
- **HARD** a latched SAFE MODE blocks **every** new entry and trigger with
  `SAFE_MODE_ACTIVE:<reason>`; exits and risk reduction always pass.
- **HARD** only `./run_trader.sh clear-safe-mode "<why>"` clears it: reconciler runs first,
  operator and reason are recorded, then a 30-minute entry cooldown starts.
- **HARD** while the cooldown runs the router returns `NO_ENTRIES` with
  `SAFE_MODE_EXIT_COOLDOWN:<minutes>m`, and `authorize_entry` rejects with the same
  reason. Exits and `manage_position` stay open.
- **NEVER** clear it automatically, on a timer, or "because the telemetry looks fine now".
- **NEVER** widen a stop, or add a position, while a component is unhealthy.

## Decision table
| Fault state | Mode | Entries | Exits |
|---|---|---|---|
| SAFE MODE latched | `REDUCE_ONLY` | Forbidden | Allowed |
| Reconciliation required | `REDUCE_ONLY` | Forbidden | Allowed |
| Heartbeat stale or missing | `REDUCE_ONLY` | Forbidden | Allowed |
| Watchdog dead, Guardian alive | `NO_ENTRIES` | Forbidden | Allowed |
| Post-clear cooldown | `NO_ENTRIES` | Forbidden | Allowed |
| Every component healthy and reconciled | Router's doc | Allowed | Allowed |

## Failure table
| Failure | Detection | Automatic system action | Agent must do | How to exit |
|---|---|---|---|---|
| Local pulse unavailable | `pulse_fresh == false` | Evidence pillar neutralised; no veto on its own | Lean on Kite + NSE MCP; smaller size or stand aside | Kite feed returns → fresh pulse |
| Screener extension down | `:8776` health probe fails | Uses cached intel; marks it stale | Do not treat cached intel as live; note the age | Extension reconnects |
| NSE MCP down | `nse_query` errors | Kite facts still served; pre-open facts cached | Do not invent auction/OI facts; skip auction-dependent setups | NSE answers again |
| Kite down | quote/position calls fail | Entries and exits fail closed, alerts appended | Stop new entries; report; do not guess prices | Kite answers and reconcile passes |
| Dhan session or F&O inactive | `DHAN_FNO_SEGMENT_INACTIVE`, `DHAN_SESSION_INVALID` | Live entry blocked fail-closed; `17070` exit LPP falls back to marketable limit | Renew via `python3 scripts/dhan_login.py --check` / `--totp` or stay `PAPER` | `preflight` confirms `fno_active=True` |
| Guardian dead | heartbeat missing or > 15 s | Watchdog restarts it | Assume stops were unenforced in the gap; reconcile | Heartbeat fresh + reconcile passes |
| Watchdog dead, Guardian alive | watchdog PID missing, heartbeat < 15 s | `WATCHDOG_DEAD` → `NO_ENTRIES`; exits still pass | Say so; treat the next Guardian crash as unenforced | Run `./run_trader.sh start` |
| Watchdog dead, heartbeat stale | watchdog PID missing, age > 15 s | `WATCHDOG_DEAD` + `GUARDIAN_HEARTBEAT_STALE` → `REDUCE_ONLY` | Assume stops were unenforced in the gap; reconcile | Run `./run_trader.sh start` & verify |
| Heartbeat stale | age > 15 s | Watchdog restart path | Reduce-only until fresh | Fresh heartbeat |
| Price disagreement | Kite vs Telemetry skew exceeds cap | Entry rejected with `PRICE_SOURCE_DISAGREEMENT` + `WARN` alert | Re-check both feeds; no order at a disputed price | Feeds agree |
| Reconciliation mismatch | ledger vs broker book differ | `RECONCILIATION_REQUIRED` blocks entries | Reconcile with the broker; do not clear it to trade | Books match |
| Agent disconnect | no session update in the journal | NOT IMPLEMENTED (QUEUED): Guardian still enforces stops | On return: `00_START_HERE.md` (Handover) in order | Handover done |
| Rejection burst | 3+ `LIVE_ORDER_REJECTED` alerts in 10 min | `ORDER_REJECTION_STREAK` latches `SAFE_MODE` (`CRITICAL` alert) | Stop retrying; fix the order policy | Human clear + cooldown |

## Output
Every latch, clear and reconcile is logged in alerts (`check_alerts`) and the decision journal with operator, reason and reconcile status.

## Failure modes
| Code | Next step |
|---|---|
| `SAFE_MODE_ACTIVE` | Follow the table above; reduce risk; ask the owner before clearing. |
| `SAFE_MODE_EXIT_COOLDOWN` | Wait out the cooldown; exits still allowed. |
| `RECONCILE_MISMATCH` | Fix the book, or clear with `--force` and a written reason. |
| `CORRUPT_SAFE_MODE_FILE` | Treated as latched; ask the owner to inspect and clear. |

## Exit criteria
Every component healthy, the book reconciled, the latch cleared by a human with a written
reason, and the 30-minute cooldown elapsed.

## Handover
`00_START_HERE.md` (Handover) for the full re-entry sequence, then the router's doc.

## Related
Commands: `./run_trader.sh start` · `./run_trader.sh stop` · `./run_trader.sh status` · `./run_trader.sh clear-safe-mode "<why>"` · Code paths (DEVELOPER mode only): `ARCHITECTURE.md`.
