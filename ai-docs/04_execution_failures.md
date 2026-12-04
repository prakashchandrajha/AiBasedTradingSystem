# 04 — Execution failures

What the system does when an order does not behave. Every rule here is a **hard** rule: it
fails closed and never guesses.

Read first: `AGENTS.md`, `ai-docs/00_START_HERE.md`, `execution/strategy.yaml`.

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
   reconciled. `recursion` never clears the latch on a timer.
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

## Other failure modes (not yet specified here)

Partial fills on single-leg entries, broker API outages, order rejections and duplicate commands
are recorded in `ai-docs/audit/VERIFICATION.md` (Q39–Q48) and remain **open**. Do not invent
behaviour for them in code; add a section here first.
