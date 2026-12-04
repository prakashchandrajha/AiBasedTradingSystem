# 00 — START HERE (phase router)

Read `AGENTS.md` first. Then call MCP **`get_session_context()`** and open the doc it
names. Do not pick a doc from the clock yourself: the router knows the safe-mode,
heartbeat, reconciliation and cooldown state the clock does not.

## Phase router table

| Phase | IST window | State trigger | Doc | Allowed | Forbidden | Exit when |
|---|---|---|---|---|---|---|
| Safe mode / fault | any | SAFE MODE latched, reconciliation required, heartbeats stale (> 15 s), watchdog dead (`NO_ENTRIES`, or `REDUCE_ONLY` if the heartbeat is stale too) | `08_safe_mode.md` | `get_session_context`, `manage_position` (EXIT / PARTIAL_BOOK), `check_alerts` | `authorize_entry`, `arm_trigger` | latch cleared by a human + 30-min cooldown elapsed |
| Post-clear cooldown | any, flat | `cooldown_remaining_minutes > 0` after a SAFE MODE clear | `08_safe_mode.md` (`NO_ENTRIES`) | `get_session_context`, `manage_position` (EXIT), `check_alerts` | `authorize_entry`, `arm_trigger` | cooldown elapsed (30 min) |
| Post-market | 15:15 → 08:30 | flat, market closed / weekend | `07_post_trade_review.md` | `get_eod_review`, `get_portfolio`, `check_alerts`, `get_session_context` | `authorize_entry`, `arm_trigger` | next session pre-market |
| Pre-market | 08:30 → 09:25 | entries not allowed yet, incl. opening quarantine | `01_pre_market.md` | `get_session_context`, `get_morning_prep`, `get_trading_authority`, `get_compact_radar`, `cancel_trigger` | `authorize_entry`, `arm_trigger` | 09:25 or an explicit open |
| In-trade | 09:25 → 15:15 | ≥ 1 open position | `03_trade_management.md` | `get_trade_pulse`, `manage_position`, `get_portfolio`, `check_alerts`, `get_eod_review` | `arm_trigger` | flat |
| Closing | 14:40 → 15:15, 14:55 on expiry | open position, entries not allowed | `03_trade_management.md` (EXIT_ONLY) | `manage_position` (EXIT), `check_alerts` | `authorize_entry`, `arm_trigger` | flat |
| Selection | 09:25 → 14:40 | flat, entries allowed | `02_trade_selection.md` | `get_compact_radar`, `inspect_symbol`, `audit_sl_sizing`, `arm_trigger`, `authorize_entry`, `log_stand_aside` | — | entry opened or stand-aside logged |

The router returns `doc`, `mode` (`NORMAL` / `MANAGE_ONLY` / `EXIT_ONLY` /
`REDUCE_ONLY`), `allowed_actions`, `forbidden_actions`, `reason`. Honour them.

## Doc index

| Doc | Purpose |
|---|---|
| `01_pre_market.md` | Boot, system checks, pre-market institutional intel, session clock. |
| `02_trade_selection.md` | Money flow, setup audit, SL calibration, entry or stand aside. |
| `03_trade_management.md` | Hold / trail / partial / exit, position math, thesis invalidation. |
| `04_execution_failures.md` | Every failure mode and every reason code → mandatory next step. |
| `05_portfolio_risk.md` | Book risk, portfolio greeks, correlated bets, drawdown ladder. |
| `06_agent_handover.md` | Joining mid-session: what to do, in order. |
| `07_post_trade_review.md` | Session review, friction, hold times, filter quality. |
| `08_safe_mode.md` | Every failure → detection, system action, agent action, exit. |
| `09_live_deployment.md` | The only path from PAPER to LIVE, and its blockers. |
| `10_decision_schema.md` | The written-thesis template, accepted and rejected examples. |
| `11_tool_map.md` | Every MCP tool: what it does, what it costs, when to use it. |
| `12_glossary.md` | Terms, reason codes, file names, units. |
| `LESSONS.md` | Dated mistakes and the rule that prevents a repeat. |
| `audit/OPEN_QUESTIONS.md` | Decisions and still-open questions. |

## Non-negotiables

- PAPER only. `authorize_entry` is the only entry path.
- `ai-docs/04_execution_failures.md` is read before any order call.
- A reason code missing from that doc fails `./run_trader.sh selftest`.
