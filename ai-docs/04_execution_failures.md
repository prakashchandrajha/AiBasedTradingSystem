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
- **HARD** `execution/tools/doc_drift.py --check` fails `selftest` if a code is missing here.
- **NEVER** retry a rejected order more than once without reading its code.
- **HARD** the table also carries emitted *labels* (`PRE_MARKET`, `IN_TRADE`, `LIVE_EXCHANGE`,
  `CATCH_UP`): they are reasons and tags, never a veto, and their row says so.
- **HARD** prefix matching is one-directional: a row may cover a longer dynamic suffix only
  for a prefix listed in `doc_drift.DYNAMIC_SUFFIX_PREFIXES`, and never the reverse.

## 6. Decision table — reason code table

| Code | Meaning | Mandatory next step |
|---|---|---|

| `ALL_SQUARED_OFF` | Nothing is open. | None; manage nothing, start from `00_START_HERE.md`. |
| `ALREADY_TRADED` | Dhan resting exchange `SL-L` order already executed on exchange. | Guardian reconciles the filled price and closes the local ledger without placing a duplicate sell. |
| `ASK_SLIPPAGE_VETO` | The option or hedge ask moved past the allowed slippage. | No order at that ask; re-arm only if the ask returns inside the cap. |
| `ATR_BREAKEVEN_VETO` | A trail to breakeven would land inside option ATR noise. | Keep the current stop; retry once the ATR band clears. |
| `ATR_CHANDELIER_VETO` | A chandelier trail would cross the live mark. | Keep the current stop; re-audit the band. |
| `AXIS_FLIPPED` | The time-spread axis flipped sign mid-trade. | Re-audit the spread; do not hold it on the old axis. |
| `AXIS_TOO_FLAT` | Time-spread axis is too flat to price. | Skip the spread; long premium only if the pillars pass. |
| `BARRIER_NOT_SOLVABLE` | The barrier cannot be inverted to a price. | No trigger on it; pick a barrier that converts. |
| `BARRIER_ON_WRONG_SIDE` | The barrier is already behind the market. | Re-derive the level; never chase it. |
| `BARRIER_THROUGH_MARK` | The barrier already sits through the mark. | Re-audit; a trigger there fires instantly. |
| `BOOK_RISK_CAP_EXCEEDED` | Open risk at the stops would exceed the daily limit. | No entry; trim or close before adding risk. |
| `BREADTH_EXHAUSTION_VETO` | Chasing non-pullback/non-coiled entry during extreme market breadth exhaustion (`AD <= 0.30` on `PE` or `AD >= 3.30` on `CE`, e.g. `#15`/`#17` bottom-ticking). | Stand aside or wait for an `EMA_PULLBACK`/`COILED_READY`/`AT_EXTREME` bounce retest via `arm_trigger`. |
| `BRIEFING_REFRESH_ERROR` | The briefing rebuild failed. | Keep the cached briefing, note the age, retry once. |
| `BROKER_BOOK_UNAVAILABLE` | The broker position book cannot be read. | Not a clean reconcile; no live entries until it is readable. |
| `BULLISH_EXPANSION` | Regime label: bullish expansion. | Read `02`/`03` per the router; not an instruction by itself. |
| `CANCELLED_BY_MASTER` | You cancelled the trigger. | None; re-arm only from `02`. |
| `CANNOT_REMOVE_SAFE_MODE_LATCH` | The latch file could not be removed. | Treat SAFE MODE as still latched; fix permissions, do not trade on it. |
| `CAS_EOD_SQUARE_OFF` | Guardian squared off on the CAS EOD schedule. | Accept it; journal the exit and re-read the router. |
| `CATCH_UP` | Session-clock log label: the loop was late and caught up. | None; it is a log label, not a refusal. |
| `CE_SPOT_SL` | A CE spot stop input was rejected by the broker. | Re-derive the stop from a completed bar. |
| `CIO_PARTIAL_BOOK` | A partial book failed; the remainder is still open. | Retry once, then alert and reconcile. |
| `CLOSE_FAILED` | The exit did not complete. | The trade is still open: retry once, then alert and reconcile. |
| `COOLDOWN_30M_ACTIVE` | Two consecutive losses latched the 30-minute cooldown. | No new entry until it clears; manage what is open. |
| `CORRUPT_RECONCILIATION_FILE` | The reconciliation latch is unreadable. | Treat as latched: no entries; reconcile with the broker. |
| `CORRUPT_SAFE_MODE_CLEAR_FILE` | The clear record is unreadable. | Fail closed: charge the full cooldown. |
| `CORRUPT_SAFE_MODE_FILE` | The SAFE MODE latch is unreadable. | Treat as latched; a human inspects and clears. |
| `COUNTER_TREND_STOCK_VETO` | Single-stock entry fought opposing broad `AD` breadth / `8 Generals` / futures flow with `MC EV <= ₹0`, fresh Screener `ELEVATED_RISK`+, or extreme 3-way macro headwind. | Stand aside on counter-trend stock; wait for market breadth alignment or an A+ `LOW_RISK` positive-EV catalyst. |
| `CROWDED_WITHOUT_WALL` | Position is crowded but no wall to trade against. | Stand aside; no entry without a wall. |
| `DAILY_DRAWDOWN_HARD_HALT` | Combined realised + unrealised PnL hit the daily loss limit. | Stand aside for the day; no new entry, exits only. |
| `DHAN_FNO_SEGMENT_INACTIVE` | Dhan `/v2/profile` activeSegment does not include Derivatives (`D`). | Activate F&O on Dhan or switch back to PAPER; fail closed. |
| `DHAN_SESSION_INVALID` | Dhan `/v2/profile` rejected the token or failed. | Refresh `.dhan_session` via `scripts/dhan_login.py` and verify preflight. |
| `DHAN_SESSION_MISSING` | No live Dhan client_id/access_token session available on disk/env. | Run `scripts/dhan_login.py` before switching to LIVE. |
| `TELEMETRY_COLLISION` | The symbol is open in Trader 2's book (collision firewall). | Do not trade it; pick another candidate. |
| `DUPLICATE_OPEN_UNDERLYING` | That underlying already has an open trade. | Manage the open one; no second position. |
| `EMPTY_UNIVERSE` | The scan returned no symbols. | Report the feed; do not fabricate candidates. |
| `EXCEEDS_DEMAT_BUDGET` | Deploying this ticket would exceed the Demat budget. | Smaller lots or stand aside; never borrow the reserve. |
| `EXCEEDS_MAX_TRADE_RISK` | Ticket risk at the stop exceeds `max_single_trade_risk_inr`. | Smaller lots or a tighter (never looser) stop. |
| `EXCHANGE_SL_ALREADY_TRADED` | Dhan resting `SL-L` already traded before a partial/manual exit arrived. | Reconcile filled SL price and close local ledger without double-selling. |
| `EXPIRY_DAY_FLAT_1455` | Expiry day: entries closed, the 14:55 flat is running. | Manage exits only; be flat by 14:55. |
| `EXTENSION_CAPTURE_ERROR` | The Screener extension capture failed. | Use the cached intel and say it is stale. |
| `FIRST_POLL_OF_SESSION` | The first tape poll; no baseline yet. | Normal; wait for the next poll. |
| `FLOW_NOT_YET_ACCELERATING` | Flow exists but is not accelerating. | Do not force a breakout; wait for acceleration. |
| `FLOW_NO_LONGER_ARRIVING` | Flow has stopped. | If in trade: re-validate or exit; if flat: stand aside. |
| `FLOW_STILL` | Institutional flow has not started. | Wait; do not force a breakout. |
| `GRADUATED_TRAIL_VETO` | One trail step would close more of the gap than the cap allows. | Move the stop in smaller steps. |
| `GUARDIAN_AUTO_TRAIL` | Deterministic upward stop-loss trail reason prefix emitted by Guardian. | None; protective stop moved up through broker validation. |
| `GUARDIAN_AUTO_TRAIL_SL` | Alert: Guardian locked breakeven+friction or profit-tier protective stop upward. | Monitor runner; never widen or lower the raised stop. |
| `GUARDIAN_HEARTBEAT_STALE` | The Guardian heartbeat is missing or older than 15 s. | Reduce-only until the heartbeat is fresh. |
| `GUARDIAN_OPT_SL` | Guardian closed the option at its hard stop. | Accept the loss; no re-entry for 10–15 min. |
| `GUARDIAN_SPOT_SL` | Guardian closed on the spot stop. | Accept the loss; re-audit before any retry. |
| `HARD_DELIVERY_EXIT` | The E-4/E-5 delivery protection closed the trade. | Accept it; no re-entry on that stock. |
| `HARD_E4_DELIVERY_EXIT` | E-4 delivery protection forced the exit. | Accept it; no current-month re-entry on that stock. |
| `HARD_E5_DELIVERY_EXIT` | E-5 delivery protection forced the exit. | Accept it; no current-month re-entry on that stock. |
| `HARD_EOD` | The hard EOD square-off ran. | Accept it; the book is 100% cash. |
| `HARD_EOD_1455` | Guardian forced square-off of an active 0-DTE position at `14:55` IST (`EXPIRY_DAY_FLAT_1455`). | Accept it; book 0-DTE winners before `14:55`. |
| `HARD_EOD_SQUARE_OFF` | Guardian squared off at the EOD cutoff. | Accept it; write the missed management clock into `LESSONS.md`. |
| `HARD_OPTION_SL` | The hard option stop filled. | Accept the loss; no re-entry for 10–15 min. |
| `HARD_SPOT_SL` | The hard spot stop filled. | Accept the loss; re-audit before any retry. |
| `HIGH_RISK` | A candidate scored high risk. | Smaller size, spread, or stand aside. |
| `HOLIDAY_CLOSED` | NSE market holiday from `execution/market_calendar.yaml`; trading disabled. | Write notes or review only; no orders or triggers. |
| `INVALID_DIRECTION` | Direction is not `CE` or `PE`. | Fix the call; nothing is routed. |
| `INVALID_JSON` | The Screener bridge received an invalid JSON payload. | Fix the payload; retry once. |
| `INVALID_LOTS` | Lots is zero or negative. | Fix the call; never round up. |
| `INVALID_OPTION_SL` | The option stop is missing, zero or not below the entry. | Re-derive the stop; never place it above entry. |
| `INVALID_RECLAIM_LEVEL` | Two-stage `reclaim_from_spot` sits on the wrong side of `spot_trigger` (`GTE` needs `< spot_trigger`; `LTE` needs `> spot_trigger`). | Set `reclaim_from_spot` strictly beyond the trigger on the touch side. |
| `INVALID_SPOT_CONDITION` | The spot condition cannot be parsed. | Re-derive it from a completed bar. |
| `INVALID_SPOT_SL` | The spot stop sits on the wrong side of the live spot. | Re-derive the spot stop from the bar. |
| `INSUFFICIENT_LIVE_MARGIN` | Live Dhan available margin is below the estimated capital needed for the order. | Reject entry before placing order; stand aside or resize down. |
| `INVALID_SPOT_TRIGGER` | The spot trigger is not a valid price. | Re-derive it from a completed bar. |
| `INVALID_SYMBOL` | The symbol is not in the master. | Do not trade it; re-read the universe. |
| `INVALID_TRAIL_SL` | The requested trail is looser than the current stop or sits through the mark. | Only tighten; re-derive it from the band. |
| `IN_TRADE` | Router label: an open position is being managed. | Manage it per `03_trade_management.md`. |
| `IVR_KNOWN` | IV percentile is known. | Use it as one more pillar, never alone. |
| `IVR_UNKNOWN` | No clean IV history. | Do not claim an IVR regime; lean on other pillars. |
| `LEG2_PARTIAL_UNWOUND` | The hedge leg partly filled and was unwound. | No new entries; check the ledger, then reconcile. |
| `LEG2_RECONCILIATION_REQUIRED` | The long leg could not be unwound. | Blocked until reconciled; reduce-only. |
| `LEG2_REJECTED_UNWOUND` | The hedge leg was rejected; the long leg was sold back. | Verify flat in the ledger, then re-audit before retrying. |
| `LIVE_EXCHANGE` | Source tag prefix for a live exchange fill. | None; it is a tag, not a refusal. |
| `LIVE_EXCHANGE_EXIT` | Guardian closed a live position at the exchange. | Accept, journal, re-read the router. |
| `LIVE_EXCHANGE_PARTIAL` | A live partial exit was placed. | Reconcile the quantity; the remainder is still open. |
| `LIVE_EXIT_REJECTED` | The exchange rejected the exit. | Retry once, then alert; the position is unprotected. |
| `LIVE_KITE_BATCH` | Live breadth came from Kite in one batch. | Normal; not an error. |
| `LIVE_ORDER_REJECTED` | The broker rejected the order. | Read the typed reason; do not resubmit blindly. |
| `LIVE_PARTIAL_REJECTED` | A partial fill was rejected. | Reconcile quantity before any new order. |
| `LIVE_SL_L_LPP_BOUND` | Initial/re-armed Dhan `SL-L` trigger sits at/below prevailing 30s `LPP_low` (`±₹20` `≤₹50`, `±40%` `>₹50`), raising gap post-trigger risk. | Tighten SL inside LPP band if thesis invalidates sooner, or expect Guardian software chase on sharp gap. |
| `LIVE_SL_L_REARMED` | Resting Dhan `SL-L` was rejected/cancelled on exchange (e.g. post-gap LPP shift) and Guardian re-armed a fresh resting `SL-L`. | Verify updated `exchange_sl_order_id` in portfolio/order book. |
| `LIVE_SL_L_UNPROTECTED` | Resting exchange `SL-L` could not be placed/re-armed (or `LiveKiteExecutionBroker` was used where `supports_exchange_sl_l=False`). | Position has software Guardian stops only; inspect broker order book or keep `live_broker: dhan`. |
| `LOGGED_STAND_ASIDE` | The no-trade decision was journaled. | None; that is the correct outcome. |
| `LONG_LEG_EXIT_FAILED_AFTER_SHORT_CLOSE` | The long leg could not be sold after the hedge leg closed. | Reduce-only until reconciled; the leg is unprotected. |
| `LOW_PREMIUM_DRAG` | Entry premium sits below the floor (`₹25` index / `₹30` stock) with `low_premium_hard_block: true`. | Pick a liquid closer-to-ATM strike or stand aside. |
| `LOW_PREMIUM_DRAG_WARN` | Shadow warning: entry premium sits below `₹25` index / `₹30` stock (`low_premium_hard_block: false`). | Review statutory friction drag vs expected move before scaling. |
| `LPP_SYNC` | Resting Dhan `SL-L` limit price drifted outside current 30s NSE `LPP_low` and was synced upward automatically. | Confirm updated resting `SL-L` order status/ID in portfolio. |
| `MARKET_CLOSED` | Router label: the market is closed (post-market, holiday, or weekend). | Write the day up; no orders. |
| `MAX_CONCURRENT_POSITIONS` | The concurrent-position cap is reached. | No new entry; manage what is open. |
| `MC_ENGINE_NOT_AVAILABLE` | The Monte Carlo engine is unavailable. | Treat EV as unknown; never invent a number. |
| `MICROSTRUCTURE_ENTRY_VETO` | A trail would land inside the exact-entry dead-zone. | Keep the current stop; re-audit the spread. |
| `MISSING_EXIT_QUOTE_FALLBACK` | Live quote dropped on exit/EOD; Guardian valued exit using last cached mark (or entry fallback). | Inspect alert and reconcile final broker fill before next entry. |
| `MISSING_SYMBOL` | No symbol supplied. | Fix the call. |
| `MISSING_SYMBOL_OR_CONTRACT` | Symbol or contract missing. | Fix the call. |
| `MODIFY_ERR` | Modifying the resting Dhan `SL-L` order raised/failed. | Previous stop trigger remains on exchange; reconcile via order book. |
| `NON_POSITIVE_INPUT` | A price or size input is not positive. | Re-read the live quote; never guess. |
| `NO_ACCELERATION_YET` | No flow acceleration yet. | Wait; do not force an entry. |
| `NO_ATR` | No ATR history. | Do not size a stop; fetch bars first. |
| `NO_CACHED_SCREENER_DATA` | No Screener cache at all. | Treat fundamentals as unknown, not neutral. |
| `NO_CANDIDATE_PASSED_FLOW_GATES` | Nothing passed the flow gates. | Stand aside; do not lower the gates. |
| `NO_FLOW_FOUND` | No institutional flow found. | Stand aside (`log_stand_aside`). |
| `NO_LIVE_FLOW_ROW` | No live flow row for the symbol. | Skip it; do not infer flow. |
| `NO_LIVE_QUOTE_FOR` | No live quote for the contract. | No order; retry after the feed recovers. |
| `NO_LIVE_SPOT_OR_ATR` | No live spot or ATR. | Skip; retry after the feed recovers. |
| `NO_MATCHING_ARMED_TRIGGER` | No armed trigger matched. | Arm one, or do nothing. |
| `NO_NEW_ENTRIES` | Router label: the clock forbids new entries, a position is open. | Manage only. |
| `NO_NEW_ENTRIES_FLAT` | Router label: flat, but the clock forbids entries. | Wait or stand aside; do not arm. |
| `NO_PREVIOUS_POLL` | No previous tape poll to compare with. | Wait for the next poll. |
| `NO_UNIVERSE` | No F&O universe returned. | Report the feed; no entries. |
| `OFFLINE_NO_LIVE_FEED` | The live feed is offline. | No orders; read `08_safe_mode.md`. |
| `OFI_OFFLINE` | Dhan futures 20-level L2 depth snapshot was unavailable (not a zero imbalance). | Treat OFI as unknown (never 0.0 drift); rely on spot/breadth/EMA pillars or retry after feed recovers. |
| `OPENED_TRADE` | The entry filled and is open. | Switch to `03_trade_management.md`. |
| `OPEN_TRADE_NOT_FOUND` | No open trade for that id. | Re-read `get_portfolio`; do not invent one. |
| `ORDER_REJECTION_STREAK` | 3+ `LIVE_ORDER_REJECTED` events within 10 minutes latched `SAFE_MODE` via `authorize_entry`. | Stop retrying; inspect broker/margin/LPP cause and clear with `./run_trader.sh clear-safe-mode "<why>"`. |
| `OUTSIDE_ENTRY_WINDOW` | The entry would fall outside the session window. | No order; wait for the window. |
| `PARTIAL_BOOKED` | Part of the position was booked. | Update the stop on the remainder; re-read `position_math`. |
| `PARTIAL_BOOK_FAILED` | The partial book did not execute. | The full position is still open: retry once, then alert. |
| `PARTIAL_EXIT_FILL` | A live `SELL` exit filled fewer units than requested (`PART_TRADED` / timeout cancel). | Close only filled lots in SQLite, keep remaining lots open, and re-arm `SL-L` immediately. |
| `PARTIAL_PROFIT_BOOK_CIO` | A profit-taking partial was executed. | Trail the remainder; do not re-add. |
| `PARTIAL_SQUAREOFF_RETRY_NEEDED` | A partial square-off needs a retry. | Retry once; the remainder stays open. |
| `PART_TRADED` | Dhan reported a partially filled active order leg. | Track actual filled quantity and unwind/cancel any unmatched leg. |
| `PE_SPOT_SL` | A PE spot stop input was rejected by the broker. | Re-derive the stop from a completed bar. |
| `POLL_AGE` | The tape pulse is older than `MAX_POLL_AGE_S`. | Treat the pulse as stale; wait for a fresh one. |
| `POSITIONS_CONSISTENT` | Ledger and broker agree. | Proceed; in PAPER this proves local consistency only. |
| `POSITIONS_MISMATCH` | Ledger and broker disagree. | `RECONCILIATION_REQUIRED`: reduce-only until they match. |
| `PRE_MARKET` | Router label: pre-market or opening quarantine. | Follow `01_pre_market.md`; no entries. |
| `PRICE_SOURCE_DISAGREEMENT` | Kite spot vs fresh secondary source (Telemetry/cross-check) differs by more than `price_source_max_skew_pct` (`0.05`%). | No order at a disputed price; re-check both feeds (Kite remains executable authority). |
| `PROMOTER_PLEDGE` | Screener risk flag: promoter pledged a share of the holding. | Smaller size or stand aside. |
| `RANGEBOUND_STAND_ASIDE` | Regime D range-bound chop (`rangebound_pin_hard_block`: flat `8 Generals`, neutral `AD 0.80–1.20`, plus `LONG_GAMMA_PINNING` / post-loss / `ER < 0.25`). | Stand aside on index; check rolled next-expiry sector stocks only if liquid & un-pinned. |
| `RECLAIM_ARMED` | Two-stage trigger event: spot touched `reclaim_from_spot` without buying a falling knife; barrier check is now live. | Wait for `spot_trigger` + `confirm_polls` confirmation bounce/break. |
| `RECLAIM_TOUCHED_WAIT_BOUNCE` | Armed trigger `status_reason` after `reclaim_from_spot` was touched, awaiting confirmation reclaim across `spot_trigger`. | Wait for buyers/sellers to reclaim `spot_trigger`. |
| `RECONCILE_NO_LEDGER` | No ledger to reconcile against. | Fix the wiring; do not clear SAFE MODE. |
| `RECONCILIATION_REQUIRED` | The ledger and the broker book are unreconciled. | Reconcile; no entries until they match. |
| `RED_LIGHT` | The generals gate says bearish. | Read `02`; CE needs a much stronger case. |
| `SAFE_MODE_ACTIVE` | SAFE MODE is latched. | Reduce risk; only the owner clears it. |
| `SAFE_MODE_EXIT_COOLDOWN` | The 30-minute post-clear entry cooldown is running. | No entries; exits and `manage_position` stay open. |
| `SCORE_DECAY` | The setup score decayed below its peak threshold. | Exit or stand aside; re-audit from scratch. |
| `SELECTION_OPEN` | Router label: flat and the clock allows a new entry. | Run the full audit in `02_trade_selection.md`. |
| `SEVERELY_NEGATIVE_MONTE_CARLO_EV` | Exact-SL/target Monte Carlo EV breached `-max(mc_max_negative_ev_inr, mc_max_negative_ev_risk_frac * max_risk)` (defaults `₹150` / `15%`). | No entry; inspect better strike/pivot or `log_stand_aside`. |
| `SHORT_BID_VETO` | The hedge leg's bid is outside the allowed band. | No spread at that bid; re-arm later. |
| `SKIPPED_VERTICAL_SPREAD` | Monte Carlo was skipped for a spread. | Expected: a spread's payoff is capped. |
| `SL_L_CANCEL_NOT_CONFIRMED` | Rotation aborted because cancelling the prior Dhan `SL-L` left the order in an active status (`PENDING`/`TRANSIT`/`PART_TRADED`); replacement placement skipped to prevent double-SELL. | Verify resting `SL-L` status in portfolio before modifying/re-rotating. |
| `SL_L_LPP_SYNCED` | Live `monitor_resting_sl_l` modified resting Dhan `SL-L` limit upward into current NSE `LPP_low` band (see `LPP_SYNC` alert). | Confirm updated `SL-L` limit price in order book. |
| `SL_L_MOD_ROTATED` | Resting Dhan `SL-L` approached the 25-modification cap (or rejected a mod); cancelled safely and placed a fresh `SL-L`. | Confirm replacement `exchange_sl_order_id` is open in ledger/order book. |
| `SL_L_MISSING_ORDER_ID` | Dhan accepted a resting `SL-L` but neither the response nor the order query returned an order id. | Treat the stop as unverified: inspect the broker order book and act on the `LIVE_SL_L_UNPROTECTED` alert. |
| `SL_L_REARMED` | Guardian detected a cancelled/rejected resting Dhan `SL-L` and re-armed a replacement order. | Verify `LIVE_SL_L_REARMED` alert and replacement `exchange_sl_order_id`. |
| `SL_L_REARM_FAILED` | Guardian detected a dead resting Dhan `SL-L` and re-arming failed (e.g., LPP band rejection). | Inspect `LIVE_SL_L_UNPROTECTED` alert; Guardian software stops remain active while manual order-book check runs. |
| `SL_L_ROTATE_CANCEL_PENDING` | Alert: Dhan `SL-L` rotation aborted because prior order stayed active after cancel/poll (`SL_L_CANCEL_NOT_CONFIRMED`). | Keep monitoring existing `exchange_sl_order_id`; never double-place until cancel is confirmed. |
| `SL_L_ROTATE_FAILED` | Resting Dhan `SL-L` was cancelled to rotate off the 25-mod limit, but placing the replacement failed. | Inspect `LIVE_SL_L_UNPROTECTED` alert; re-arm or manage manually immediately. |
| `SL_UPDATED` | The stop move was accepted. | None; continue managing. |
| `SNIPER_ASK_DEPTH_VETO` | Armed sniper saw zero ask depth on the option leg. | Keep trigger armed; wait for ask liquidity to return. |
| `SNIPER_EXHAUSTION_VETO` | Armed sniper saw 2-minute option rank above `max_2m_rank` (chasing spike top). | Keep trigger armed; wait for a pullback inside the rank cap. |
| `SNIPER_SPREAD_VETO` | Armed sniper saw option bid-ask spread exceed `max_spread_pct` (ask pull). | Keep trigger armed; wait for spread to tighten. |
| `SPREAD_ASK_SLIPPAGE` | The spread's net debit exceeded the ask cap. | No order; re-arm if the debit returns inside the cap. |
| `STAGNATION_WARNING` | Open trade exceeded `max_stagnation_minutes` (`45m`, or `25m` on expiry) below `+15%` peak gain. | Review flow via `get_trade_pulse`; cut early via `manage_position(EXIT)` unless flow just turned. |
| `STALE_DATA` | The data is stale. | Do not act on it; note the age and retry. |
| `STAND_ASIDE` | A deliberate no-trade decision. | None; journal it and move on. |
| `STARTUP_RECONCILE` | Guardian startup reconciliation ran. | Read its status; a mismatch latches SAFE MODE. |
| `STOP_INSIDE_OPTION_NOISE` | The stop is inside 0.5σ of option noise. | Widen the stop before entry; never widen it afterwards. |
| `STOP_INSIDE_SPOT_NOISE` | Entry `spot_stop_loss` is inside `0.65 × 15m` Spot ATR noise (`#24 MFSL` whip protection). | Widen `spot_stop_loss` to at least `0.65–1.25 × 15m` Spot ATR outside structure before entry. |
| `STOP_LOSS` | Guardian stop-loss exit message prefix. | Accept the exit; journal the reason. |
| `TRADE_OPENED` | Alert: a trade opened. | Manage it per `03`. |
| `TRAIL_UPDATE_FAILED` | The stop update failed. | The old stop stands: retry once, then alert. |
| `TTL_EXPIRED` | The armed trigger expired. | Re-arm from `02` only if the setup still exists. |
| `T_MINUS` | Physical-delivery T-minus ban (T-4 / T-5) for that stock. | No current-month entry on that stock. |
| `UNKNOWN_REGIME` | The regime could not be classified. | Smaller size or stand aside. |
| `UNSUPPORTED_ACTION` | The broker was asked for an action it does not implement. | Fix the call; do not retry blindly. |
| `VENUE_BROKER_MISMATCH` | `strategy.yaml: target_venue` disagrees with the instantiated broker class (e.g. `LIVE` YAML while MCP holds `PaperExecutionBroker`). | Restart MCP/Guardian after flipping `target_venue`; never trade across mismatched venue/broker. |
| `VERTICAL_DELTA_TOO_SMALL` | The spread's net delta is too small to pay. | Wider strikes or a single leg. |
| `VIX_VETO` | India VIX is outside the viable band. | Stand aside or spreads only. |
| `WAITING_BARRIER_CONFIRM` | Spot crossed barrier; waiting for `confirm_polls` consecutive holds. | Wait for the next poll; cancels if spot snaps back. |
| `WAITING_RECLAIM_TOUCH` | Two-stage trigger armed, awaiting initial touch of `reclaim_from_spot` before `spot_trigger` activates. | Wait; prevents falling-knife buys until support/resistance actually tests. |
| `WAITING_SPOT_BARRIER` | The trigger is armed, waiting for spot. | Wait; re-audit the stop if older than 2 min. |
| `WARMING_UP` | The scan is still warming up. | Wait for the next cycle. |
| `WATCHDOG_DEAD` | A dead watchdog: nothing would restart the Guardian. | No entries; start both and say so. |
| `WIDE_BID_ASK_SPREAD` | The bid-ask spread is wider than the cap. | No order; wait for liquidity. |
| `ZERO_DTE_ENTRY_CUTOFF` | A new 0-DTE index entry after 14:30 on expiry day. | No new 0-DTE entry; be flat by 14:55. |
| `ZERO_PRICE_FOR` | A zero price came back for the contract. | Re-read the quote; no order. |
| `ZERO_SHORT_BID_FOR` | A zero bid came back for the hedge leg. | No spread; re-read the quote. |
| `BAD_SIDE` | Entry-placement tag: the side was not `CE` or `PE`; no distance was measured. | Journal tag only, it rejects nothing. Pass `CE`/`PE`. |
| `EXTREME_IS_CURRENT_BAR` | Entry-placement tag: the leg extreme was set on the newest bar, so the push has not stopped. | Journal tag only, it rejects nothing. Read `entry_placement` in `02`; wait for the next bar. |
| `NO_HISTORY` | Entry-placement tag: fewer than 2 bars of history, so the placement is `UNKNOWN`. | Journal tag only, it rejects nothing. Do not read a placement from a cold window. |
| `NO_PRICE_OR_ATR` | Entry-placement tag: spot or ATR was missing, so the placement is `UNKNOWN`. | Journal tag only, it rejects nothing. Re-poll the snapshot. |
| `ENTRY_PLACEMENT_LATE` | The entry sits past its leg extreme (`VETO_ENABLED` only, default off). | No entry at that price; wait for the next extreme or the retest. |
| `ABORT_SPOT_BREACHED` | Ignition DSL abort level breached (shadow-only). | Script aborted and symbol cooldown started; re-audit structure before re-authoring. |
| `ABSORB_FADED` | Ignition DSL absorption OFI dropped below 25% of threshold. | Script reverted from `ABSORB` to `COIL`; wait for renewed flow. |
| `ABSORB_OFI` | Ignition DSL label: directional OFI confirmed absorption. | State label only (`COIL -> ABSORB`). |
| `ASK_SLIPPAGE` | Ignition DSL option ask exceeded `max_ask_price` cap. | Hold trigger without firing; wait for ask inside cap. |
| `BLOCKED_COOLDOWN` | Ignition DSL fire suppressed by per-symbol cooldown timer. | Wait until cooldown elapses; do not bypass. |
| `COIL_BROKEN_RANGE_EXPANDED` | Ignition DSL spot range exceeded `1.5× coil_range_max_pts`. | Script reverted from `COIL` to `IDLE`; wait for fresh compression. |
| `IGNITE_BARRIER` | Ignition DSL label: spot crossed `ignite_trigger` barrier. | State label only (`ABSORB -> IGNITE`), pending dwell + CUSUM confirm. |
| `IGNITE_RETEST_SLIP` | Ignition DSL spot slipped back behind `ignite_trigger` during confirmation. | Dwell and CUSUM reset (`IGNITE -> ABSORB`). |
| `NO_OP` | Ignition DSL fallback label when no transition matched. | None; inspect script state. |
| `NO_OP_TERMINAL` | Ignition DSL tick ignored because script already fired, aborted, or expired. | Idempotency guard; author a fresh script if needed. |
| `SYMBOL_COOLDOWN_ACTIVE` | Ignition DSL per-symbol post-fire/post-abort cooldown active. | Wait out cooldown before firing again. |
| `WAITING_CONFIRM` | Ignition DSL inside `IGNITE` awaiting `dwell_polls` and CUSUM threshold. | Wait for next poll; aborts automatically on break. |
| `WAIT_ASK` | Ignition DSL passed confirm checks but option ask is invalid or above `max_ask_price`. | Keep waiting within TTL without burning idempotency key. |
| `ARMED_EXIT` | Status: CIO exit rule persisted and armed in `execution/runtime/armed_exits.json`. | Monitor via `list_exits` or `get_trade_pulse`; Guardian enforces every 4s. |
| `AUTO_EXIT_ARMED_ON_FILL` | Alert: `arm_trigger` / `authorize_entry` fill automatically registered CIO exit rules in `armed_exits.json`. | Monitor via `list_exits` or `get_trade_pulse`. |
| `AUTO_EXIT_ARM_FAILED` | Alert: `arm_trigger` / `authorize_entry` fill opened position, but auto-arming its exit plan failed. | Call `arm_exit` / `manage_position` manually right away. |
| `EXIT_GIVEBACK_ARMED` | Peak open profit cleared `activate_profit_inr`; giveback floor is now active. | Let winner run; Guardian locks floor automatically on pullback. |
| `EXIT_RULE_EXECUTED` | Armed exit rule fired and executed via broker (`BOOK_PROFIT`/`PARTIAL_BOOK`/`EXIT`/`TRAIL_SL`). | Journal outcome and check `get_session_context`. |
| `EXIT_RULE_GIVEBACK_LOCK` | Armed exit giveback floor breached after peak profit; profit locked automatically. | Accept fill and journal peak vs locked profit. |
| `EXIT_RULE_REJECTED` | Armed exit rule fired but broker rejected execution. | Check `check_alerts`; cancel stale rule and manage manually via `manage_position`. |
| `EXIT_RULE_SPOT_BARRIER_HIT` | Spot crossed CIO-armed exit barrier across `confirm_polls`. | Accept fill or review remaining runner if partial. |
| `EXIT_RULE_TARGET_OPTION_HIT` | Option mark reached CIO-armed `target_option` level. | Accept fill or adjust runner rules if partial. |
| `GUARDIAN_ARMED_EXIT` | Exit reason prefix emitted when Guardian executes a pre-authorized `arm_exit` rule. | Record outcome; `03_trade_management.md`. |
| `INVALID_ACTIVATE_PROFIT` | `activate_profit_inr` was zero or negative. | Pass positive ₹ activation threshold. |
| `INVALID_CONFIRM_POLLS` | `confirm_polls` was zero or negative. | Pass integer `>= 1`. |
| `INVALID_EXIT_CONDITION` | `arm_exit` supplied neither `target_option`, `spot_target`, nor `activate_profit_inr`. | Supply at least one explicit exit trigger condition. |
| `INVALID_EXIT_LOTS` | `exit_lots` out of range (`<= 0` or `>= open_lots` on partial). | Fix `exit_lots` or use `BOOK_PROFIT`. |
| `INVALID_EXIT_TARGET` | `target_option` was non-positive or `<= entry_price` for profit-taking action. | Supply target strictly above entry price. |
| `INVALID_FLOOR_PROFIT` | `floor_profit_inr` was `>= activate_profit_inr`. | Set `floor_profit_inr` strictly below activation profit. |
| `INVALID_GIVEBACK_PCT` | `giveback_pct` outside `[0.05, 0.90]`. | Set `giveback_pct` inside `[0.05, 0.90]`. |
| `INVALID_SPOT_TARGET` | `spot_target` was zero or negative. | Pass valid positive underlying spot level. |
| `INVALID_TRADE_ID` | `trade_id` missing or non-positive. | Read `get_portfolio()` and pass valid open `trade_id`. |
| `INVALID_TTL_MINUTES` | `ttl_minutes` was zero or negative. | Pass positive duration in minutes. |
| `MISSING_TRAIL_LEVEL` | `TRAIL_SL` exit rule had neither `new_sl` nor `new_spot_sl`. | Supply at least one tighter SL value. |
| `NO_MATCHING_ARMED_EXIT` | `cancel_exit` found no matching active `ARMED` exit rule. | Verify via `list_exits()`. |
| `PARTIAL_REQUIRES_MULTI_LOT` | `PARTIAL_BOOK` armed on a single-lot trade (`lots < 2`). | Use `BOOK_PROFIT` or `EXIT` for 1-lot positions. |
| `PROFIT_GIVEBACK_WARN` | Alert: open trade peaked `>= +₹600` and slipped `>= 40%` off peak without closing. | Evaluate `BOOK_PROFIT` or tighten trail via `get_trade_pulse` immediately. |
| `PROFIT_MILESTONE_REACHED` | Alert: open trade crossed `+₹750`, `+₹1,500`, or `+₹2,500` open profit milestone. | Review `position_math` and wall proximity; consider `arm_exit` giveback lock or `BOOK_PROFIT`. |
| `SUPERSEDED_BY_CLOSE` | Remaining `ARMED` exit rules cancelled because position fully closed. | Normal cleanup; no action needed. |
| `TRADE_ALREADY_CLOSED` | Armed exit rule archived because `trade_id` is no longer open. | Normal cleanup; no action needed. |
| `WAITING_EXIT_CONDITIONS` | Initial `status_reason` of a persisted `arm_exit` rule waiting for trigger conditions. | Inspect via `list_exits` or `get_trade_pulse`. |
| `WAITING_EXIT_CONFIRM` | Exit barrier hit; waiting remaining `confirm_polls` before executing. | Resets if spot/mark pulls back before confirm finishes. |
| `DIRECT_FETCH_FAILED` | Pure-Python HTTP fetch of public Screener company HTML returned no valid ratios or timed out. | Falls back to `CACHED_SCREENER_INTEL`; treat stale cached ratios as advisory or verify symbol manually. |
| `EMPTY_SCREEN` | Screener bridge `screen` job returned 0 parseable rows; stale cache preserved untouched. | Inspect Chrome extension tab or query per-symbol `mode="company"` directly. |
| `EXTENSION_LOGIN_REQUIRED` | Screener `/screen/raw/` redirected to `/register` or `/login` in Chrome. | Log into `screener.in` in Chrome for custom screen queries, or use `mode="company"` (public). |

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
`execution/tools/doc_drift.py`, `execution/cockpit/trader_cockpit.py`, `execution/trade/guardian.py`,
`execution/core/reconciler.py`.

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
   placed at `execution/trade/broker_execution.py` (`LiveKiteExecutionBroker.execute_entry`), step 1.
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
are recorded in `ai-docs/audit/OPEN_QUESTIONS.md`. Partial fills are **open**; `ORDER_REJECTION_STREAK`
is **active**: Kite and Dhan entry rejections emit `LIVE_ORDER_REJECTED` alerts, and 3+ rejections inside
10 minutes latch `SAFE_MODE`.
