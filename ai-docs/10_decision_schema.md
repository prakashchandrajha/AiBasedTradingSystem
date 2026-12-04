# 10 — Decision schema (the written thesis)

## Header
Thesis contract · before every `authorize_entry`, in every phase.

## Read first
`AGENTS.md`, `ai-docs/02_trade_selection.md`, `ai-docs/04_execution_failures.md`.

## Objective
Make every entry reviewable: a thesis that names the setup, the evidence for and against,
the invalidation and the time budget — or no entry.

## Inputs & tools
Every entry call: `authorize_entry(..., thesis=..., stop_loss_option=..., target_option=...,
spot_stop_loss=...)` or `arm_trigger(..., thesis=...)`. The thesis travels with the call;
it is journaled and cannot be edited later.

## Rules
- **HARD** `require_written_thesis` is true and fails closed (a missing config key means
  true). No thesis → `THESIS_REQUIRED`, never a default string.
- **HARD** at least `thesis_min_chars` (40) characters.
- **HARD** an invalidation is required (`thesis_requires_invalidation: true`): a spot stop
  and/or an option stop, named in the text *and* passed as `spot_stop_loss` /
  `stop_loss_option`.
- **NEVER** auto-author a thesis, and never edit one after the entry.

## Decision table
| Request | Verdict | Code |
|---|---|---|
| Thesis missing or empty | Rejected | `THESIS_REQUIRED` |
| Thesis shorter than `thesis_min_chars` | Rejected | `THESIS_TOO_SHORT` |
| Thesis without an invalidation level | Rejected | `THESIS_NO_INVALIDATION` |
| Thesis with a level, a trigger and an invalidation | Accepted | — |

## Thesis template
```
SETUP:       <coiled | flow breakout | retest> on <underlying>, <strike><CE|PE>
DIRECTION:   <CE | PE> because <generals / breadth / VWAP / wall / GEX>
FOR:         <2–4 facts with numbers>
AGAINST:     <1–2 facts that argue the other way>
INVALIDATION: spot <level> (and/or option mark <level>) — thesis is dead below/above it
TARGET:      <option mark or spot barrier> by <time>
MAX HOLD:    <minutes> (and the 14:40 / 14:55 clock still wins)
NEXT REVIEW: <HH:MM or "on the next 5m close">
```

## Accepted example (passes every gate)
```
SETUP: coiled 0.28 ATR on RELIANCE, 1300CE
DIRECTION: CE, 8/8 generals above VWAP, AD 1.42, put wall 1250
FOR: ribbon 0.28 ATR, ER 0.31, spot 1300 above VWAP 1299.5, OFI z +1.4
AGAINST: call wall 1320 only 0.9 ATR away, midday lull reduces flow
INVALIDATION: spot 1292 (option mark 34.0) — thesis dead below 1292
TARGET: 1320 wall, option mark ~58 by 13:30
MAX HOLD: 45 minutes; hard flat 14:55
NEXT REVIEW: next 5m close
```
Passed with `stop_loss_option=34.0, spot_stop_loss=1292.0`.

## Rejected examples (each returns its exact code)
| Thesis | Code returned | Why |
|---|---|---|
| `""` (nothing passed) | `THESIS_REQUIRED` | No thesis at all; the gate fails closed before any price maths. |
| `"RELIANCE looks strong, buying calls"` (31 chars) | `THESIS_TOO_SHORT` | Under `thesis_min_chars=40`: not reviewable, no numbers, no invalidation. |
| A 120-character thesis ending "I will watch it" with no `spot_stop_loss` and no `stop_loss_option` | `THESIS_NO_INVALIDATION` | Long enough, but nothing says where the idea is wrong. |

## Output
The accepted thesis is stored with the trade and the decision (`ENTER`, `STAND_ASIDE`,
`TRAIL_SL`, `PARTIAL_BOOK`, `BOOK_PROFIT`, `EXIT`) in the local decision journal.

## Failure modes
| Code | Next step |
|---|---|
| `THESIS_REQUIRED` / `THESIS_TOO_SHORT` / `THESIS_NO_INVALIDATION` | Rewrite the thesis with numbers and an invalidation, or `log_stand_aside`. |
| Thesis invalidated mid-trade | `manage_position(action="EXIT", reason="THESIS_INVALIDATED")` now, not at the stop. |

## Exit criteria
An accepted thesis is journaled, or a stand-aside is journaled with the failing pillar named.

## Handover
`02_trade_selection.md` for the next candidate; `03_trade_management.md` once filled.

## Related
`execution/trader_cockpit.py` (`authorize_entry` thesis gate),
`execution/trading_policy.py` (`thesis_min_chars`, `thesis_requires_invalidation`),
`execution/paper_ledger.py` (`log_cio_decision`).
