# Open Questions — Phase 0 → DECIDED 2026-12-04

Every question from the Phase 0 audit now has an owner decision. "DECIDED" means the
question is closed: the answer is the rule, and code/docs follow it. Where an answer needs
code that is not written yet, the row says so explicitly. Nothing here is a DEFAULTED guess
any more.

| # | Question | Status | DECIDED answer (2026-12-04) |
|---:|---|---|---|
| 0 | Thesis enforcement: reject or warn? | **DECIDED + IMPLEMENTED** | **REJECT.** `THESIS_REQUIRED`, `THESIS_TOO_SHORT` (40 chars), `THESIS_NO_INVALIDATION`; no auto-thesis; a missing config key means true. |
| 1 | Spread legging failure protocol | **DECIDED + IMPLEMENTED** | Long leg first, hedge leg re-priced ≤2 times in ≤10 s, then cancel + unwind + `RECONCILIATION_REQUIRED`; a partial hedge unwinds only the unmatched long quantity. `spread_entry_enabled: false`. See `ai-docs/04_execution_failures.md`. |
| 2 | Which price wins when Kite / NSE MCP / Desk disagree? | **DECIDED + IMPLEMENTED** | **Kite is the authority for anything executable**: LTP, bid/ask, depth, positions, orders, stops. **NSE MCP is second**, for OI, option chain and spot cross-check only. **Desk and Screener are analytics only**, never a price for an order or a stop. If Kite and the secondary spot source differ by more than `position_sizing_and_risk.price_source_max_skew_pct` (default `0.05` %), `authorize_entry` rejects with `PRICE_SOURCE_DISAGREEMENT` and appends an alert. |
| 3 | Is the 0-DTE 14:55 flat hard for index options too, or stocks only? | **DECIDED + IMPLEMENTED** | **EVERYTHING intraday, 0-DTE index options included**, is flat by 14:55. On expiry day, **no NEW 0-DTE index entries after `external_cio_authority.zero_dte_new_entry_cutoff`** (new key, default `14:30`) — enforced in `authorize_entry` as `ZERO_DTE_ENTRY_CUTOFF`. No existing risk number changes. |
| 4 | Does the cooldown apply after a data failure too? | **DECIDED + IMPLEMENTED** | **Yes.** Every SAFE MODE exit starts an account-wide `external_cio_authority.safe_mode_exit_cooldown_minutes` (new key, default `30`) entry cooldown, enforced in `authorize_entry` as `SAFE_MODE_EXIT_COOLDOWN`. Exits and risk reduction are always allowed. Clearing SAFE MODE is explicit and never automatic (`./run_trader.sh clear-safe-mode`). |
| 5 | Does the daily loss limit include rejected-order exposure? | **DECIDED + IMPLEMENTED** | **No.** The halt is realised + unrealised at the executable bid + all charges; a rejected order never became exposure, so it is **not** a loss. Rejected orders are alerted on every `LIVE_ORDER_REJECTED` outcome, and **3+ rejections inside 10 minutes latch SAFE MODE** (`ORDER_REJECTION_STREAK`, respecting post-clear timestamp cutoff) in `authorize_entry`. |
| 6 | Who may read the decision journal and the tape? | **DECIDED** | **Local only, never sent anywhere.** They live in `execution/runtime/` (`ai_cio_decisions` in the paper ledger, `tape/tape_<date>.db`), which `.gitignore` excludes. Any agent in this repo may read them. Tokens and account IDs are redacted before writing. |
| 7 | Who may read... (merged into 6) | CLOSED | See 6. |
| 8 | (merged into 5) | CLOSED | See 5. |
| 9 | Which book supplies the INDEX L1 imbalance, now that the index spot book has no size? | **DECIDED + IMPLEMENTED 2026-12-05** | **Option (a): the front-month index future.** `live_kite_feed._index_fut_l1` quotes `NFO:NIFTY26DECFUT` / `NFO:BANKNIFTY26DECFUT` (one quote per index per snapshot, not per 4 s tick) and uses its 5-level depth when the index spot book has no size; `LiveMarketSnapshot.l1_source` and the tape's `extra_json` say which book a row measured (`{"l1": "fut:..."}` only when it is not the spot book). **Coverage is the briefing snapshot rows only**: NIFTY/BANKNIFTY got 573/574 filled snapshot rows of 3,845 on 2026-12-03 and 470 of 6,085 on 2026-12-04; the 4 s `guardian._record_tape` rows (3,272 of 3,845 on 12-03) and every FINNIFTY row (3,842, never in `build_briefing`) still carry no index depth, and no report reads `extra_json` yet. **Scoring refined 2026-12-05**: `report` now scores only the rows that measured a field (`tape._measured_rows_mask`), so a 1-minute snapshot is no longer counted up to 75 times through the 4 s forward-fill, and it prints how many copied rows it left out. Measurement behind the decision: The tape **does** record `l1_imb`/`aggressor`: **4,582** rows on 2026-12-03 and **2,896** on 2026-12-04 (SBIN 292/292 and 262/370). **Only single stocks get them**: NIFTY / BANKNIFTY / FINNIFTY have 3,845 and 6,085 rows with **0** filled, while those same rows carry `vwap`/`bid`/`oi` (573 and 470) — so `record_snapshot` reaches the tape for indices and only the depth size is empty. `INDEX_SPOT_MAP` quotes the index itself (`NSE:NIFTY 50`), whose depth has no tradeable size, so `bid_qty5 = bid5 or None` stores NULL. Options: **(a)** record index depth from `NIFTY-FUT` / `BANKNIFTY-FUT` quotes (real sizes, one extra Kite quote per index per snapshot); **(b)** keep stocks only and never call the index rows an L1 signal. First real load on SBIN: `l1_imb` AUC 0.541 / 0.669, `aggressor` 0.286 / 0.377 — a hint, NOT evidence (2 sessions). |

## Implemented now vs queued

| Answer | Code | Test |
|---|---|---|
| 0 | `execution/cockpit/trader_cockpit.py` thesis gate | `tests/test_ai_trader_system.py` thesis tests |
| 1 | `execution/trade/broker_execution.py` legging path | 3 fault-injection tests |
| 2 | `TraderCockpit._check_price_source_skew` (`strategy.yaml`, `trading_policy.py`) | `tests/test_safety_guards.py` skew tests |
| 3 | `authorize_entry` `ZERO_DTE_ENTRY_CUTOFF` | `test_expiry_day_blocks_new_zero_dte_entries_after_the_cutoff` |
| 4 | `safe_mode_control.clear_safe_mode`, `SAFE_MODE_EXIT_COOLDOWN` | `test_clear_safe_mode_*`, cooldown test |
| 5 | `emit_live_order_rejected_alert` + `ORDER_REJECTION_STREAK` SAFE MODE latch | `tests/test_safety_guards.py` rejection-streak tests |
| 6 | `.gitignore: execution/runtime/` | n/a (config) |
| 9 | `live_kite_feed._index_fut_l1` + tape `SESSION_WINDOW` / `_drop_one_sided_depth` | `test_index_l1_depth_comes_from_the_front_month_future`, `test_index_fut_front_month_is_read_from_the_instruments_file`, `test_tape_tags_the_future_book_only_and_leaves_spot_rows_untagged`, `test_tape_drops_after_hours_rows_and_one_sided_depth` |
| 9 (scoring) | `tape.report` scores only measured rows (`tape._measured_rows_mask`) | `test_tape_report_scores_only_rows_that_measured_the_feature` |

## Open work created by these answers (Phase 2, not silently skipped)

1. ~~`PRICE_SOURCE_DISAGREEMENT` gate~~ **CLOSED (`P1.4b`)**: legacy spot fixtures aligned; gate live in `TraderCockpit.authorize_entry`.
2. ~~`ORDER_REJECTION_STREAK` latch~~ **CLOSED (`P1.4b`)**: `LIVE_ORDER_REJECTED` alerts emitted by Kite/Dhan live brokers and 3+ rejections in 10 minutes latch SAFE MODE (`ORDER_REJECTION_STREAK`).
3. ~~Index L1 depth source — see question 9~~ **CLOSED 2026-12-05**: the front-month index
   future supplies it. The two data defects measured with it are fixed in the tape recorder:
   rows outside 09:00..15:35 IST are refused (2026-12-04 had **4,971** after-close rows, up to
   17:21:56) and a depth row needs both sides (it had 3,415 `bid_qty5` vs 3,074 `ask_qty5`).
4. Index depth on the 4 s rows: `guardian._record_tape` calls `tape.tick()` with the spot LTP
   only, so 3,272 of 3,845 NIFTY rows on 2026-12-03 (85%) and every FINNIFTY row still have no
   `l1_imb`, and FINNIFTY is never a briefing snapshot (`build_briefing` inspects NIFTY and
   BANKNIFTY only). The next step is to add the index future to the *existing* batched
   `fetch_spot_ltps` quote (no extra Kite request) and let `_record_tape` store its depth.

## Open owner decisions from Step 1 audit (2026-12-25 — safest defaults active)

| # | Question | Safe default currently active | Owner decision needed |
|---:|---|---|---|
| 10 | Remove `1.05×` tolerance on `max_single_trade_risk_inr`? | Active in `strategy.yaml`: `max_single_trade_risk_inr: 1650.0` (`66%` of `₹2,500` daily limit), `max_concurrent_positions: 1` (post-Dec 27 hardening; `1.05×` ceiling still applies if explicitly overridden). | Provide conviction-tier `max_single_trade_risk_inr` values if per-setup sizing tiers are introduced later. |
| 11 | Low-premium floor (`₹25` index / `₹30` stock): shadow warning or hard block? | **DECIDED (`2026-12-26`)**: Keep `low_premium_hard_block: false` in `strategy.yaml` (shadow `LOW_PREMIUM_DRAG_WARN` only). | Closed. |
| 12 | `14:55` 0-DTE mandatory flat & trading-host AC uptime? | **`14:55` 0-DTE flat IMPLEMENTED** (`27174d0` in `guardian.py` + `d1abbb8` MC `eod_bar=68`). `23 Dec 14:23:05` `journalctl` proved lid-close suspend killed all daemons. | Confirm laptop stays awake on AC (`systemd-inhibit`/lid sleep off) for `09:00–15:45 IST` before `LIVE`. |
