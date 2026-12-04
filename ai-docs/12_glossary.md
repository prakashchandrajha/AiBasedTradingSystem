# 12 — Glossary

## Header
Vocabulary · any time a term, code or unit is unclear.

## Read first
`AGENTS.md`, `ai-docs/00_START_HERE.md`.

## Objective
One place that pins down every term, code and unit this repo uses, so two agents cannot
mean different things by the same word.

## Inputs & tools
None. This doc is read-only vocabulary.

## Rules
- **HARD** a term used in a doc but missing here is a doc bug: add it here, not in a chat.
- **NEVER** invent a synonym for an existing term (it breaks doc drift and the reason-code
  check).

## Decision table
| You need | Look in |
|---|---|
| The meaning of a reason code | `04_execution_failures.md` (this doc only names it) |
| A phase, or which doc to read | `00_START_HERE.md` |
| A tool and its cost | `11_tool_map.md` |
| A unit, rate or price rule | The doc that owns it, then this table |

## Terms
| Term | Meaning |
|---|---|
| **0-DTE** | A contract expiring today; the fastest gamma, and the 14:55 flat rule. |
| **ATR cushion** | Move the mark must make before a trail/breakeven is allowed (`atr_trail_multiple`). |
| **arm (trigger)** | Persist a spot barrier that later fires `authorize_entry`; it expires (TTL) and can go stale. |
| **book risk** | Sum of every open trade's remaining loss at its **current** stop. |
| **CAS** | SEBI's 2026 close-auction settlement change; moves the square-off clock (2026-12-07). |
| **combined daily P&L** | realised today + unrealised at the executable bid; the halt uses this. |
| **cooldown** | 30-minute entry block after two losses, and after a SAFE MODE clear. |
| **Desk** | Telemetry module: macro regime, VIX, futures OFI z, open desk symbols (collision mutex). |
| **E-4 / E-5** | Physical-delivery protection for stock options: no entries inside 4 trading days, exit by 15:10 at 5. |
| **friction** | STT + NSE + stamp + brokerage + GST for the round trip, in ₹. |
| **generals (8)** | HDFCBANK, RELIANCE, ICICIBANK, INFY, TCS, BHARTIARTL, ITC, LT — ≈49.65 % of NIFTY. |
| **GTT** | Broker-side good-till-triggered order; available for NFO F&O, NRML only. |
| **IVR** | Implied-volatility percentile; **NOT IMPLEMENTED**: no history is kept, so `get_session_context` reports `ivr_status_unimplemented: true` and `regime_router` returns `IVR_UNKNOWN`. |
| **legging** | Placing the two legs of a spread; long leg first, hedge leg chased ≤2 times in ≤10 s. |
| **LPP** | NSE's limit price protection band; marketable limits stay inside it. |
| **mark** | The price a decision uses: bid for holds/exits, ask for entries. |
| **MWPL** | Market-wide position limit; blocked at 85 % (`fut_eq_mwpl_ban_buffer`). |
| **NRML** | Overnight product; required for F&O and for hedge margin. |
| **one-sigma move** | Option premium swing for a one-sigma spot move (`delta + 0.5·gamma·dS²`). |
| **RECONCILIATION_REQUIRED** | Latch: the ledger and the broker book disagree (or legging failed); no new entries. |
| **SAFE MODE** | Latch: a component is unhealthy; every new entry and trigger is rejected. |
| **SL-L / SL-M** | Exchange stop-limit / stop-market. `SL-L` is used, `SL-M` is blocked for index options. |
| **thesis** | The written decision schema (`10_decision_schema.md`): setup, evidence, invalidation, target, hold. |
| **ticket** | Premium × quantity for one trade, in ₹. |
| **VWAP** | Volume-weighted average price; the flow reference, in ATR and in σ units (two different scales). |

## Reason codes
Every code the code emits is listed in `ai-docs/04_execution_failures.md` with its meaning
and the mandatory next step. `execution/doc_drift.py` fails `selftest` if that drifts.

## Output
None.

## Failure modes
| Situation | Next step |
|---|---|
| A doc uses a term absent here | Add the term and its meaning in this file. |
| Two docs describe the same code differently | `04_execution_failures.md` wins; fix the other doc. |

## Exit criteria
The term is defined before it is used in a decision.

## Handover
Back to the phase doc that sent you here.

## Related
`ai-docs/00_START_HERE.md`, `ai-docs/04_execution_failures.md`, `execution/strategy.yaml`.
