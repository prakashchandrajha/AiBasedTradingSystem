# Open Questions — Phase 0

Questions raised during audit verification that cannot be answered from code alone. Nothing here has
been guessed at. Each item says what is blocked until it is answered.

| # | Question | Why it blocks | Answer |
|---:|---|---|---|
| 1 | When a 2-leg spread entry fills only the long leg, is the short leg retried and the naked long unwound? | Determines whether P0-2 needs a legging protocol and an immediate-unwind rule. Exit paths already sequence hedge-first, but the entry path was not traced end to end. | _pending_ |
| 2 | Which source wins when Desk, NSE MCP and Kite disagree on the same option price? | Needed before writing a disagreement veto (Q11). Guessing a hierarchy would change fills and risk. | _pending_ |
| 3 | Should `EXTERNAL_CIO_ONLY` be enforced by deleting the autonomous coordinator, or by keeping it behind a default-off flag? | Rule 3 forbids deleting modules, so the default is "flag off, documented". Confirm the flag name and that off-by-default is acceptable. | _pending_ |
| 4 | Is `require_written_thesis` meant to **reject** the order, or only warn? | Enforcing it changes live behaviour: today an empty thesis is silently defaulted at `execution/trader_cockpit.py:1980`. Rejecting will block entries the agent currently gets. | _pending_ |
| 5 | Is the 0-DTE "flat by 14:55" rule hard for index options too, or only for single stocks? | `strategy.yaml` has both `expiry_0_dte_mandatory_flat: 14:55` and `hard_eod_square_off: 15:15`; the precedence is unclear. | _pending_ |
| 6 | Should the two-loss 30-minute cooldown also apply after a data failure (stale feed, Guardian restart)? | Affects Q57. Currently cooldown is losses-only. | _pending_ |
| 7 | Who is allowed to read the decision journal and tape (contains account-level PnL)? | Affects Q64 and any future handover doc. | _pending_ |
| 8 | Does the daily loss limit include rejected-order exposure (Q54), or only realised + unrealised? | Changing the definition of the halt threshold touches the money rule, so it needs an explicit decision. | _pending_ |
