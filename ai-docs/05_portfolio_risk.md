# 05 — Portfolio risk (book, not trade)

## Header
Portfolio · whenever an entry, exit or partial changes the book; re-read
`get_portfolio` first.

## Read first
`AGENTS.md`, `ai-docs/00_START_HERE.md`, `ai-docs/04_execution_failures.md`,
`execution/position_math.py`, `execution/trader_cockpit.py` (`get_portfolio_status`).

## Objective
Stop three "different" positions from being one bet, and stop the book paying theta it
cannot afford.

## Inputs & tools
Allowed: `get_portfolio`, `get_session_context`, `get_trade_pulse`, `audit_sl_sizing`.
Forbidden: any entry call without a `get_portfolio` read in the same decision cycle.

## Rules
- **HARD** the per-trade cap (`max_single_trade_risk_inr`), the ticket cap
  (`tier_1_super_setup_budget_inr`) and `BOOK_RISK_CAP_EXCEEDED` all apply before entry.
- **HARD** `book_risk.open_risk_inr` is the sum of every open trade's remaining loss at its
  **current** stop; `remaining_risk_inr` is what is left of the daily limit.
- **NEVER** treat long NIFTY + long BANKNIFTY + high-beta stock CE as three ideas: check
  `portfolio_greeks.net_delta_inr_per_1pct` first, and cap the total.
- **NEVER** hold several long-premium positions into an IV-crush window without checking
  `net_vega_inr_per_vol_pt`.
- Portfolio greeks are **reported, not enforced**, until a cap exists in code. Say so when
  you rely on them.

## Decision table
| Check | Read | If it fails |
|---|---|---|
| New trade fits book risk | `book_risk.open_risk_inr` + new `max_risk` | trail an existing stop, cut lots, or a debit spread |
| Same direction as the book | `portfolio_greeks.bias` | smaller size, or a hedge — not a fourth copy |
| Same index beta | `net_delta_inr_per_1pct` | pick an uncorrelated underlying or stand aside |
| Theta rent | `net_theta_inr_per_day` | book profit on the weakest long-premium leg |
| Vega into an event | `net_vega_inr_per_vol_pt` | scale out before the event, not after |

## Output
Journal the book numbers you read (`open_risk_inr`, `remaining_risk_inr`,
`net_delta_inr_per_1pct`) with the decision, so a review can see the bet you actually had.

## Failure modes
| Code | Next step |
|---|---|
| `BOOK_RISK_CAP_EXCEEDED` | Reduce risk first (trail, cut lots, spread), then retry once. |
| `MAX_CONCURRENT_POSITIONS` | Manage the open book; do not close a winner to open a copy. |
| `DUPLICATE_OPEN_UNDERLYING` | Choose another underlying or stand aside. |

## Exit criteria
The book risk and greeks are read, and the decision (entry / spread / stand aside / reduce)
is journaled with those numbers.

## Handover
Back to `03_trade_management.md` with open positions, or `02_trade_selection.md` when flat.

## Related
`execution/trader_cockpit.py` (`_book_greeks`, `get_portfolio_status`),
`execution/position_math.py` (`open_risk_inr`), `execution/strategy.yaml`
(`max_concurrent_positions`, `daily_drawdown_hard_halt_pct`).
