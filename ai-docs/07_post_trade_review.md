# 07 — Post-trade review (after the flat)

## Header
Review · after EOD square-off (`15:25` normal / `15:20` expiry CAS) → 08:30 IST, before the next pre-market.

## Read first
`AGENTS.md`, `ai-docs/04_execution_failures.md`, `ai-docs/LESSONS.md`, today's journal.

## Objective
Score the session on filter quality and friction, not only on P&L, and turn it into one
lesson.

## Inputs & tools
Allowed: `get_eod_review`, `get_portfolio`, `check_alerts`, `get_session_context`.
Forbidden: `authorize_entry`, `arm_trigger`, `manage_position` (nothing is open).

## Rules
- **HARD** complete these 5 Post-Market Closeout steps in order once `eod_square_off` (`15:25` normal / `15:20` expiry CAS) passes:
  1. Call `get_portfolio()` and confirm `open_trades == 0` and `armed_triggers == 0`.
  2. Call `get_eod_review(target_date="YYYY-MM-DD", as_json=True)` (or `./run_trader.sh eod-review`) to audit net PnL, friction, hold times, MFE/MAE, and credited `STAND_ASIDE` skips.
  3. Call `check_alerts(limit=25, mark_read=True)` to confirm zero unhandled `ERROR` / `CRITICAL` alerts.
  4. Run `./run_trader.sh dhan-iv-backfill` (refresh daily rolling IV history for next morning) and confirm today's `execution/runtime/tape/` file recorded cleanly.
  5. Journal summary + next-day checklist in `ai-docs/journal/YYYY-MM-DD.md` (and one row in `ai-docs/LESSONS.md` if anything broke or lost discipline); after `15:45 IST` close, stop desk daemons cleanly via `./run_trader.sh stop`.
- **HARD** include friction and hold time, not just gross P&L.
- **NEVER** rewrite history: archived trades and decisions stay queryable. A red day is
  reported, not hidden.
- **NEVER** start a new trade from this doc. Not even a "good" one.

## Decision table
| Question | Read | If bad |
|---|---|---|
| Did the filters work (no-trade credit)? | `ai_cio_decisions` (`STAND_ASIDE` reasons vs later spot move) | Credit good skips; tighten failing pillar, not sizing |
| Did friction eat the edge? | `eod_review` friction vs gross | Raise the target bar, or cut tiny flat scratches |
| Did holds run too long? | minutes open vs `theta_budget_minutes` | Shorter stagnation clock, earlier invalidation exit |
| Were stops noise stops? | exit reason + `stop_distance_in_noise_units` | Widen structurally, not arbitrarily |
| Was thesis `CONFIDENCE %` calibrated (Brier)? | `CONFIDENCE` vs realized `1/0` win across `50+` trades (`offline_edge.brier_score`) | Overconfident guesses → shrink size until Brier beats `0.25` |
| Were any manual overrides (`corr=NA`) taken? | Broker order book vs desk journal | Log `who / why / counterfactual` net of statutory drag |
| Did two decisions contradict? | decisions timeline | One rule, written into `LESSONS.md` |

## Output
1. `ai-docs/journal/YYYY-MM-DD.md`: trades, decisions (including credited no-trades), manual-override counterfactuals, friction, hold times, `dhan-iv-backfill` status, and next-day checklist.
2. One row in `ai-docs/LESSONS.md` if anything went wrong today.
3. An `OPEN_QUESTIONS.md` row if a rule is still unclear.

## Failure modes
| Code | Next step |
|---|---|
| `HARD_EOD_SQUARE_OFF` fired on a live position | The management clock was missed; write it as a lesson, fix the timing rule. |
| `RECONCILIATION_REQUIRED` still latched | Reconcile before tomorrow; do not clear it to trade today. |
| Closed trades missing from the review | Report it as a data bug; do not reconstruct numbers by hand. |

## Exit criteria
Book flat (`0` open, `0` triggers), EOD review + friction + hold times journaled, at most one new lesson row added, `dhan-iv-backfill` checked, and background daemons cleanly stopped via `./run_trader.sh stop` after `15:45 IST` close.

## Handover
Nothing runs until the next pre-market. Then `01_pre_market.md`.

## Related
`execution/cockpit/cio_helper.py` (`run_eod_review`), `execution/trade/paper_ledger.py`
(`ai_cio_decisions`, `ai_order_fees`), `ai-docs/LESSONS.md`.
