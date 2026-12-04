# Open Questions — Phase 0

Each item now carries a **DEFAULTED** recommendation (the safest option). Items that do not touch
money, order flow or risk limits are applied; the rest stay **BLOCKED** and are listed in the
report until the money/risk owner approves.

| # | Question | Status | DEFAULTED recommendation |
|---:|---|---|---|
| 0 | Thesis enforcement: reject or warn? | **ANSWERED** | **REJECT.** Implemented: `THESIS_REQUIRED`, `THESIS_TOO_SHORT` (40 chars), `THESIS_NO_INVALIDATION`; no auto-thesis; missing config key = true. |
| 1 | Spread legging failure protocol | **ANSWERED + IMPLEMENTED** | Long leg first, hedge leg re-priced ≤2 times in ≤10 s, then cancel + unwind + `RECONCILIATION_REQUIRED`; a partial hedge unwinds only the unmatched long quantity. Spreads stay blocked by `spread_entry_enabled: false`. See `ai-docs/04_execution_failures.md`. |
| 2 | Which price wins when Desk / NSE MCP / Kite disagree? | **BLOCKED** | Default would be: exchange (Kite) wins for the traded contract, Desk wins for the index tide, and any disagreement beyond one friction unit is NO-TRADE. Not applied: it changes which price an order is sized at (money). |
| 3 | Delete the autonomous coordinator or flag it off? | **ANSWERED** | **Flag off** (no deletion): `AUTONOMOUS_CAPITAL_HOPPER_ENABLED` must be true, default off. Implemented. |
| 4 | (superseded by 0) Thesis: reject or warn? | **ANSWERED** | See 0. |
| 5 | Is the 0-DTE 14:55 flat hard for index options too, or stocks only? | **BLOCKED** | Default would be: 14:55 hard flat for **0-DTE index** options, 15:15 for everything else, and the stricter of the two always wins. Not applied: it changes when positions are closed (money). |
| 6 | Does the 30-min cooldown also apply after a data failure? | **BLOCKED** | Default would be: **yes**, and the cooldown starts when data quality recovers, not when it broke. Not applied: it lengthens a risk block (money). |
| 7 | Who may read the decision journal and the tape? | **BLOCKED** | Default would be: the operator only, never inside prompts or third-party tools; the journal stores reason codes, not PnL, wherever a code is enough. Not applied: it is an access-policy change, so it needs a human decision. |
| 8 | Does the daily loss limit include rejected-order exposure? | **BLOCKED** | Default would be: **no** — the halt uses realised + unrealised only, because rejected orders never became exposure; rejected-order attempts are tracked separately as a risk signal. Not applied: it redefines the kill-switch threshold (money). |

## Applied vs blocked

- **Applied (no money / order flow / risk-limit change):** #0, #1, #3.
- **Blocked (needs your approval):** #2, #5, #6, #7, #8.
