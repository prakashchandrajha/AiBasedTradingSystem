# 04 — Execution failures

What the system does when an order does not behave. Every rule here is a **hard** rule: it
fails closed and never guesses.

## 1. Header
Phase 04 · ALL PHASES · read before any order, trigger or management call.

## 2. Read first
`AGENTS.md`, `ai-docs/00_START_HERE.md`, `execution/strategy.yaml`.

## 3. Objective
Given any failure or rejection code, know the meaning and the one mandatory next step.

## 4. Inputs & tools
Every entry/trigger/management call. This doc is consulted, never called.

## 5. Rules
- **HARD** a code you cannot find here is a hard stop: report it, do not improvise.
- **HARD** `execution/doc_drift.py --check` fails `selftest` if a code is missing here.
- **NEVER** retry a rejected order more than once without reading its code.

## 6. Decision table — reason code table

| Code | Meaning | Mandatory next step |
|---|---|---|
| `ALL_SQUARED_OFF` | Nothing is open. | None; manage nothing, start from `00_START_HERE.md`. |
| `AXIS_TOO_FLAT` | Time-spread axis is too flat to price. | Skip the spread; long premium only if the pillars pass. |
| `BARRIER_NOT_SOLVABLE` | The barrier cannot be inverted to a price. | No trigger on it; pick a barrier that converts. |
| `BARRIER_ON_WRONG_SIDE` | The barrier is already behind the market. | Re-derive the level; never chase it. |
| `BARRIER_THROUGH_MARK` | The barrier already sits through the mark. | Re-audit; a trigger there fires instantly. |
| `BRIEFING_REFRESH_ERROR` | The briefing rebuild failed. | Keep the cached briefing, note the age, retry once. |
| `BROKER_BOOK_UNAVAILABLE` | The broker position book cannot be read. | Not a clean reconcile; no live entries until it is readable. |
| `BULLISH_EXPANSION` | Regime label: bullish expansion. | Read `02`/`03` per the router; not an instruction by itself. |
| `CANCELLED_BY_MASTER` | You cancelled the trigger. | None; re-arm only from `02`. |
| `CLOSE_FAILED` | The exit did not complete. | The trade is still open: retry once, then alert and reconcile. |
| `CORRUPT_RECONCILIATION_FILE` | The reconciliation latch is unreadable. | Treat as latched: no entries; reconcile with the broker. |
| `CORRUPT_SAFE_MODE_CLEAR_FILE` | The clear record is unreadable. | Fail closed: charge the full cooldown. |
| `CORRUPT_SAFE_MODE_FILE` | The SAFE MODE latch is unreadable. | Treat as latched; a human inspects and clears. |
| `CROWDED_WITHOUT_WALL` | Position is crowded but no wall to trade against. | Stand aside; no entry without a wall. |
| `EMPTY_UNIVERSE` | The scan returned no symbols. | Report the feed; do not fabricate candidates. |
| `EXTENSION_CAPTURE_ERROR` | The Screener extension capture failed. | Use the cached intel and say it is stale. |
| `FIRST_POLL_OF_SESSION` | The first tape poll; no baseline yet. | Normal; wait for the next poll. |
| `FLOW_NOT_YET_ACCELERATING` | Flow exists but is not accelerating. | Do not force a breakout; wait for acceleration. |
| `FLOW_NO_LONGER_ARRIVING` | Flow has stopped. | If in trade: re-validate or exit; if flat: stand aside. |
| `HARD_DELIVERY_EXIT` | The E-4/E-5 delivery protection closed the trade. | Accept it; no re-entry on that stock. |
| `HARD_EOD_SQUARE_OFF` | Guardian squared off at the EOD cutoff. | Accept it; write the missed management clock into `LESSONS.md`. |
| `HARD_OPTION_SL` | The hard option stop filled. | Accept the loss; no re-entry for 10–15 min. |
| `HARD_SPOT_SL` | The hard spot stop filled. | Accept the loss; re-audit before any retry. |
| `HIGH_RISK` | A candidate scored high risk. | Smaller size, spread, or stand aside. |
| `INVALID_LOTS` | Lots is zero or negative. | Fix the call; never round up. |
| `INVALID_SPOT_TRIGGER` | The spot trigger is not a valid price. | Re-derive it from a completed bar. |
| `INVALID_SYMBOL` | The symbol is not in the master. | Do not trade it; re-read the universe. |
| `IVR_KNOWN` | IV percentile is known. | Use it as one more pillar, never alone. |
| `IVR_UNKNOWN` | No clean IV history. | Do not claim an IVR regime; lean on other pillars. |
| `LEG2_PARTIAL_UNWOUND` | The hedge leg partly filled and was unwound. | No new entries; check the ledger, then reconcile. |
| `LEG2_RECONCILIATION_REQUIRED` | The long leg could not be unwound. | Blocked until reconciled; reduce-only. |
| `LEG2_REJECTED_UNWOUND` | The hedge leg was rejected; the long leg was sold back. | Verify flat in the ledger, then re-audit before retrying. |
| `LIVE_EXCHANGE_EXIT` | Guardian closed a live position at the exchange. | Accept, journal, re-read the router. |
| `LIVE_EXIT_REJECTED` | The exchange rejected the exit. | Retry once, then alert; the position is unprotected. |
| `LIVE_KITE_BATCH` | Live breadth came from Kite in one batch. | Normal; not an error. |
| `LIVE_ORDER_REJECTED` | The broker rejected the order. | Read the typed reason; do not resubmit blindly. |
| `LIVE_PARTIAL_REJECTED` | A partial fill was rejected. | Reconcile quantity before any new order. |
| `LOGGED_STAND_ASIDE` | The no-trade decision was journaled. | None; that is the correct outcome. |
| `MC_ENGINE_NOT_AVAILABLE` | The Monte Carlo engine is unavailable. | Treat EV as unknown; never invent a number. |
| `MISSING_SYMBOL` | No symbol supplied. | Fix the call. |
| `MISSING_SYMBOL_OR_CONTRACT` | Symbol or contract missing. | Fix the call. |
| `NON_POSITIVE_INPUT` | A price or size input is not positive. | Re-read the live quote; never guess. |
| `NO_ACCELERATION_YET` | No flow acceleration yet. | Wait; do not force an entry. |
| `NO_ATR` | No ATR history. | Do not size a stop; fetch bars first. |
| `NO_CACHED_SCREENER_DATA` | No Screener cache at all. | Treat fundamentals as unknown, not neutral. |
| `NO_CANDIDATE_PASSED_FLOW_GATES` | Nothing passed the flow gates. | Stand aside; do not lower the gates. |
| `NO_FLOW_FOUND` | No institutional flow found. | Stand aside (`log_stand_aside`). |
| `NO_LIVE_FLOW_ROW` | No live flow row for the symbol. | Skip it; do not infer flow. |
| `NO_LIVE_SPOT_OR_ATR` | No live spot or ATR. | Skip; retry after the feed recovers. |
| `NO_MATCHING_ARMED_TRIGGER` | No armed trigger matched. | Arm one, or do nothing. |
| `NO_PREVIOUS_POLL` | No previous tape poll to compare with. | Wait for the next poll. |
| `NO_UNIVERSE` | No F&O universe returned. | Report the feed; no entries. |
| `OFFLINE_NO_LIVE_FEED` | The live feed is offline. | No orders; read `08_safe_mode.md`. |
| `OPENED_TRADE` | The entry filled and is open. | Switch to `03_trade_management.md`. |
| `PARTIAL_BOOKED` | Part of the position was booked. | Update the stop on the remainder; re-read `position_math`. |
| `PARTIAL_BOOK_FAILED` | The partial book did not execute. | The full position is still open: retry once, then alert. |
| `PARTIAL_PROFIT_BOOK_CIO` | A profit-taking partial was executed. | Trail the remainder; do not re-add. |
| `PARTIAL_SQUAREOFF_RETRY_NEEDED` | A partial square-off needs a retry. | Retry once; the remainder stays open. |
| `POSITIONS_CONSISTENT` | Ledger and broker agree. | Proceed; in PAPER this proves local consistency only. |
| `POSITIONS_MISMATCH` | Ledger and broker disagree. | `RECONCILIATION_REQUIRED`: reduce-only until they match. |
| `RANGEBOUND_STAND_ASIDE` | Regime D: range-bound. | Stand aside; no naked premium. |
| `RECONCILE_NO_LEDGER` | No ledger to reconcile against. | Fix the wiring; do not clear SAFE MODE. |
| `RED_LIGHT` | The generals gate says bearish. | Read `02`; CE needs a much stronger case. |
| `SKIPPED_VERTICAL_SPREAD` | Monte Carlo was skipped for a spread. | Expected: a spread's payoff is capped. |
| `SL_UPDATED` | The stop move was accepted. | None; continue managing. |
| `STALE_DATA` | The data is stale. | Do not act on it; note the age and retry. |
| `STAND_ASIDE` | A deliberate no-trade decision. | None; journal it and move on. |
| `TRADE_OPENED` | Alert: a trade opened. | Manage it per `03`. |
| `TRAIL_UPDATE_FAILED` | The stop update failed. | The old stop stands: retry once, then alert. |
| `TTL_EXPIRED` | The armed trigger expired. | Re-arm from `02` only if the setup still exists. |
| `UNKNOWN_REGIME` | The regime could not be classified. | Smaller size or stand aside. |
| `VERTICAL_DELTA_TOO_SMALL` | The spread's net delta is too small to pay. | Wider strikes or a single leg. |
| `VIX_VETO` | India VIX is outside the viable band. | Stand aside or spreads only. |
| `WAITING_SPOT_BARRIER` | The trigger is armed, waiting for spot. | Wait; re-audit the stop if older than 2 min. |
| `WARMING_UP` | The scan is still warming up. | Wait for the next cycle. |

## 7. Output
Every code above is written to `execution/runtime/alerts.jsonl` and/or the decision
journal with the trade, the price and the reason.

## 8. Failure modes
This document *is* the failure-mode list; §6 is authoritative.

## 9. Exit criteria
The code is understood, the mandatory next step is taken, and the outcome is journaled.

## 10. Handover
The phase doc named by `get_session_context`, or `08_safe_mode.md` for a latched fault.

## 11. Related
`execution/doc_drift.py`, `execution/trader_cockpit.py`, `execution/guardian.py`,
`execution/reconciler.py`.

---

## Spread legging

**When this is active:** every entry that carries a `short_contract` (a 2-leg debit spread).
**Current state:** spread entries are **BLOCKED**. `position_sizing_and_risk.spread_entry_enabled`
is `false` by default and `authorize_entry` rejects any spread with `SPREAD_ENTRIES_DISABLED`
until the protocol below is enabled deliberately.

### Why a protocol is needed

Both legs are separate exchange orders, so between them the position is only partly hedged. A
crash, a rejection, a partial fill or an API timeout in that window is what turns a defined-risk
debit spread into an undefined-risk position.

### THE RULES

1. **Long (hedge) leg first. NEVER the short leg first**, for any structure. The long leg is
   placed at `execution/broker_execution.py` (`LiveKiteExecutionBroker.execute_entry`), step 1.
2. **Second leg is a marketable limit** inside the existing LPP clamp — never a market order.
   It may be re-priced at most `spread_legging_chase_steps` times **within**
   `spread_legging_window_seconds` in total. The chase steps **one ₹0.05 tick lower per attempt**;
   it never widens the authorised limit.
3. **Not fully filled in that window:** cancel the remainder, unwind the first leg (reduce-only,
   marketable limit), latch `RECONCILIATION_REQUIRED`, and **block new entries** until it is
   reconciled. No timer ever clears the latch.
4. **Partial fill on the second leg:** unwind the **unmatched quantity only**, so the legs stay
   equal. `LEG2_PARTIAL_UNWOUND` reports `filled_qty` and `unwound_qty`.
5. **Never leave a naked short option open, for any reason.** The long-first rule plus rule 4
   means this code can only ever be net **long** while a spread is being built, so a naked short
   cannot be created here. If an unhedged short is ever detected from outside this path (manual
   intervention, a broker action), it must be flattened immediately; Guardian may do that without
   agent approval.

### Parameters (in `strategy.yaml`, never hard-coded)

| Key | Default | Meaning |
|---|---|---|
| `position_sizing_and_risk.spread_entry_enabled` | `false` | Master switch. Off = every spread entry is rejected. |
| `position_sizing_and_risk.spread_legging.chase_steps` | `2` | Max re-prices of the hedge leg (3 attempts total). |
| `position_sizing_and_risk.spread_legging.chase_window_seconds` | `10` | Total chase budget before the unwind. |

### Result statuses

| Status | Meaning | Position left open |
|---|---|---|
| `OPENED_TRADE` | Both legs fully filled. | Yes, the spread. |
| `LEG2_REJECTED_UNWOUND` | Hedge leg never filled; the long leg was sold back. | No |
| `LEG2_PARTIAL_UNWOUND` | Hedge partially filled; the unmatched long quantity was sold back. | No |
| `LEG2_RECONCILIATION_REQUIRED` | The long leg could **not** be unwound. | Yes — **blocked** until reconciled |

### Fault-injection tests (`tests/test_ai_trader_system.py`)

| Test | Injected failure | Expected |
|---|---|---|
| `test_legging_leg2_rejected_unwinds_the_long_leg` | Second leg `REJECTED` | `LEG2_REJECTED_UNWOUND`, 3 orders (BUY long, SELL hedge, SELL long), ledger flat |
| `test_legging_leg2_partial_unwinds_only_the_unmatched_quantity` | Second leg half filled, then rejected | `LEG2_PARTIAL_UNWOUND`, unwind of exactly the unmatched 250 |
| `test_legging_timeout_between_legs_requires_no_orphan_position` | `order_history` raises between legs | Leg unwound, or `RECONCILIATION_REQUIRED` blocking entries |

### NEVER

- NEVER place the short leg before the long leg.
- NEVER chase more than `chase_steps` times, or past `chase_window_seconds`.
- NEVER use a market order for either leg of an option spread.
- NEVER clear `RECONCILIATION_REQUIRED` automatically.
- NEVER enable `spread_entry_enabled` without the money/risk owner's approval.

---

## Other failure modes

Partial fills on single-leg entries, broker API outages, order rejections and duplicate commands
are recorded in `ai-docs/audit/VERIFICATION.md` (Q39–Q48). Partial fills and rejection bursts are
**open**: `ORDER_REJECTION_STREAK` is queued until broker rejections are alerted.
