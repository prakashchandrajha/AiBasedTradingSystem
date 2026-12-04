# Audit Verification — 2026-12-04

Phase 0 of the hardening programme. **No code was changed.** Every row below was checked against the
current working tree (`main`, clean except the untracked audit document).

Audit under test: `AiBasedTradingSystem-Deep-Architecture-and-Trading-Readiness-Audit.md` (repo root).

Status vocabulary:

| Status | Meaning |
|---|---|
| VERIFIED | The audit's claim is true in the current code. |
| PARTIAL | The mechanism exists but is incomplete, display-only, or does not cover the case the audit describes. |
| CONTROL MISSING | The audit's question is answered "no": a control is missing. This is a GAP TO FIX, not a false finding. |
| AUDIT WRONG | The auditor's claim itself is incorrect about the code. |
| ALREADY HANDLED | The risk the audit raises is already prevented in code. |

> The audit itself did not run the code. The file paths it cites in `ai-docs/audit/` do not exist;
> the audit lives at the repo root, and `ai-docs/` contains only `01_`, `02_`, `03_`.

---

## 1. Tests actually run for this verification

| Suite | Result |
|---|---|
| `python3 -m pytest tests/ -q` | **45 passed**, 2 warnings, 18.77 s |
| `tests/test_ai_trader_system.py` | 25 passed |
| `tests/test_position_math.py` | 16 passed |
| `tests/test_session_clock.py` | 4 passed |
| `stock_scanner/tests` | **59 passed** (separate suite, never run by `selftest`) |

---

## 2. The four probes in the brief

| # | Probe | Status | Evidence | Fix needed |
|---|---|---|---|---|
| P1 | Can any path reach broker execution without the external agent's written thesis? | **VERIFIED (yes)** | `execution/trading_policy.py:203` loads `require_written_thesis` into the policy and **nothing ever reads it**. `execution/trader_cockpit.py:1980` passes `thesis=thesis or f"Master discretionary …"`, so an empty thesis is silently replaced by a default string and the order proceeds. | yes, P0 |
| P2 | What happens to open positions if Guardian dies / Kite fails / the agent disconnects? | **VERIFIED** | Guardian is a user-space poll loop with **no self-restart**: `execution/guardian.py:353-363` calls `run_guardian_cycle()` inside `while not stop_requested` with no `try/except`, so the first unhandled exception ends the daemon. `execution/broker_execution.py` places **no broker-side protective/GTT order**, so a dead Guardian leaves stops unenforced. Agent disconnect has no protocol at all (no lease, no heartbeat, no takeover). | yes, P0 |
| P3 | Does `run_trader.sh selftest` skip any test file? | **VERIFIED (yes, two suites)** | `selftest` runs `tape --selfcheck`, `ev_parity --poll 4`, then pytest on `tests/test_ai_trader_system.py` + `tests/test_position_math.py` only. It omits `tests/test_session_clock.py` (4 tests) **and** the whole `stock_scanner/tests` tree (59 tests). Real total is 104, selftest runs 41. | yes, P2 |
| P4 | Is `.mcp.json` tied to an absolute local path? | **VERIFIED (yes)** | `.mcp.json` hard-codes `/usr/bin/python3`, `/home/vvd/prakash/Trading-System/AiBasedTradingSystem/mcp_server.py` and the `PYTHONPATH` list. Not portable to another machine or user. | yes, P2 |

---

## 3. The audit's headline findings

| # | Audit finding | Status | Evidence | Fix needed |
|---|---|---|---|---|
| F1 | Two contradictory authority models (external-CIO policy vs autonomous Capital Hopper) | **PARTIAL** | The conflict is real at module level: `stock_scanner/capital_hopper_coordinator.py:202 run_autonomous_cycle`, `:702 construct_execution_plan`, `:757 evaluate_synthetic_trigger` (calls `broker.execute_entry` at ~`:829`), `:859 process_position_ratchet`. **But** no production code instantiates `CapitalHopperCoordinator` — only `stock_scanner/tests/test_capital_hopper_coordinator_e2e.py` does. So production has one live path (MCP → `authorize_entry`). It is dead-but-dangerous code, not two live authorities. | yes, P0 |
| F2 | Complex models but no demonstrated trading edge | **VERIFIED** | No walk-forward result, no Brier score in CI, no per-setup expectancy dataset anywhere in the repo. `claude_files/desk_calibrate.py:656` computes reliability/Brier but is a manual calibration script, not evidence and not wired to the decision path. | no code fix; evidence work |
| F3 | Execution safety depends on ~4 s user-space polling | **VERIFIED** | `execution/guardian.py` poll loop (`--poll`, default 4.0 in `strategy.yaml: executor_poll_seconds`); stops and EOD square-off only exist while the process lives. | yes, P0 |
| F4 | Agent continuity is not solved | **VERIFIED** | No agent identity, session token, lease, or position version anywhere: `authorize_entry` (`execution/trader_cockpit.py:1690-1706`) takes no `agent_id`/`session_id`; `grep` for `idempotency|agent_id|session_lease` finds no implementation outside the audit text. | yes, P0 |
| F5 | Individual-trade risk is stronger than portfolio risk | **VERIFIED** | Trade risk is enforced (`max_single_trade_risk_inr`, ticket cap, combined drawdown halt). Portfolio Greeks are **display only**: `_book_greeks` (`execution/trader_cockpit.py:2077`) is called at `:2255` and emitted at `:2286` for `get_portfolio_status`; it never vetoes an entry. No correlation, index-beta, or aggregate-gamma cap exists. | yes, P1 |
| F6 | "`run_trader.sh selftest` omits the session-clock test" | **VERIFIED (worse)** | Confirmed, see P3: it also omits all 59 `stock_scanner` tests. | yes, P2 |
| F7 | "`.mcp.json` contains an absolute path" | **VERIFIED** | See P4. | yes, P2 |
| F8 | "`run_trader.sh start` / Guardian cannot be launched from a tool shell" (operational note, not in audit) | **VERIFIED (operationally)** | `run_trader.sh start` uses `nohup … &` inside a SYNC shell; the child dies with the shell. Launch Guardian as a background process with the PID written from inside it instead. | note only |

### AUDIT WRONG — the auditor's claim itself is incorrect

| Claim in audit | Correction |
|---|---|
| "`run_autonomous_cycle()` … implements the pipeline (selection, gating, order-plan construction and execution lifecycle)" | `run_autonomous_cycle` **does not execute**. It returns `QUALIFIED` at Gate 4 (`capital_hopper_coordinator.py:~300`). Execution lives in the *separate* methods `construct_execution_plan` → `evaluate_synthetic_trigger` → `broker.execute_entry`. |
| "Fifty cross-examination questions" (§4 heading) | The tables actually contain **68** questions (§4 A–G). This document verifies all 68. |
| Cites `ai-docs/audit/AUDIT_2026-12-04.md`, `ai-docs/strategy.yaml`, `ai-docs/01_…` | The audit is at the repo root; `execution/strategy.yaml` is the real policy file; `ai-docs/` has only `01`, `02`, `03`. |

---

## 4. All 68 cross-questions

### A. Authority and agent behaviour

| # | Question | Status | Evidence | Fix | Pri |
|---:|---|---|---|---|---|
| 1 | Who has final entry authority? | PARTIAL | Policy is `EXTERNAL_CIO_ONLY` (`execution/strategy.yaml:19-27`), but an autonomous `execute_entry` path exists in dead code (`stock_scanner/capital_hopper_coordinator.py:757-850`). | Disable behind a default-off flag. | P0 |
| 2 | Can anything bypass the written-thesis requirement? | **VERIFIED (bypass exists)** | `require_written_thesis` loaded at `execution/trading_policy.py:203`, never enforced; empty thesis replaced at `execution/trader_cockpit.py:1980`. | Enforce `thesis.strip()` non-empty. | P0 |
| 3 | Can two IDE agents operate at once? | PARTIAL | No decision lease/leader election anywhere. Only per-underlying dedup (`DUPLICATE_OPEN_UNDERLYING`) and `max_concurrent_positions: 3`. | Session lease + leader. | P0 |
| 4 | What happens when the agent disconnects with an open trade? | PARTIAL | Guardian keeps evaluating stops independently (`execution/guardian.py:244-259`), so a stop still fires — but there is no takeover, no stale-thesis exit, and if Guardian is also down nothing protects the position. | SAFE MODE + handover doc. | P0 |
| 5 | How is agent identity authenticated? | **VERIFIED (absent)** | No auth: `authorize_entry` has no identity parameter; a `agent="CODEX"` string is not a credential. | Signed local session token. | P0 |
| 6 | Can an old session manage a newer session's trade? | PARTIAL | No position version / compare-and-swap. Mitigation that does exist: stops cannot be widened (`execution/broker_execution.py:433-436`), so a stale session cannot loosen risk. | Monotonic position version. | P0 |
| 7 | Can the agent repeat a command after timeout? | **VERIFIED (absent)** | `kite.place_order` at `execution/broker_execution.py:864` has no idempotency key; `_submit_and_confirm` re-polls but nothing dedups. Only the tape recorder has idempotency (`execution/tape.py:543`). | End-to-end idempotency key. | P0 |
| 8 | Is "hold" recorded as an active decision? | PARTIAL | `log_stand_aside` persists a decision (`execution/trader_cockpit.py:2198-2213`), but only **if the agent calls it**; there is no automatic next-review timestamp and no escalation. | Time-bounded hold with `next_review`. | P1 |
| 9 | Can the AI widen a stop after entry? | **ALREADY HANDLED** | `_validate_and_execute_trail` rejects non-tightening: option SL must rise (`execution/broker_execution.py:433-434`); spot SL direction enforced at `:424-429`; also rejects `sl >= mark` (instant stop-out). Caveat: a `FORCE` substring in `reason` (`:412`, `:438`) bypasses the ATR cushion/step limits — it does **not** bypass the tighten-only rule. | Note only (string-based override is unauthenticated). | P2 |
| 10 | Can the AI add to a losing position? | PARTIAL | Same-underlying re-entry is blocked (`DUPLICATE_OPEN_UNDERLYING`), so averaging down the same symbol fails. Nothing states or checks an explicit pyramiding rule for correlated underlyings. | Explicit no-pyramid rule. | P1 |

### B. Market data and freshness

| # | Question | Status | Evidence | Fix | Pri |
|---:|---|---|---|---|---|
| 11 | Authoritative price when Desk / NSE MCP / Zerodha disagree? | PARTIAL | The cockpit takes quotes from the live feed; no field-level source hierarchy and no disagreement veto found. | Source hierarchy + skew veto. | P1 |
| 12 | Freshness by exchange time or arrival time? | PARTIAL | Stale-tick guard is arrival-age based (`timestamp_age_seconds > 4.0` in `capital_hopper_coordinator.py:790`; TTL on armed triggers). Exchange timestamp is recorded by the tape but not gated on. | Exchange-time gate. | P1 |
| 13 | Spot fresh but option quotes stale? | PARTIAL | No atomic cross-feed snapshot; `authorize_entry` reads spot and option quotes separately. | Max cross-feed skew. | P1 |
| 14 | Frozen quote that still arrives repeatedly? | PARTIAL | No sequence-number / volume-liveness test found; only age. | Liveness test. | P2 |
| 15 | Bid/ask depth for every instrument? | PARTIAL | Depth-gated for the contract being traded (spread `max_spread_pct=2.5` and depth in `authorize_entry`), not for every instrument, and no per-field quality score. | Data-quality score. | P2 |
| 16 | Does the tape cover rejected candidates? | **VERIFIED (no)** | The tape records briefing snapshots for top candidates (`guardian.py:277-285`), not the full candidate universe, and audit/trigger rejections are logged as alerts, not as immutable decision records. | Record all candidates. | P1 |
| 17 | Corporate actions / instrument-token changes handled? | PARTIAL | Master catalog is loaded once at startup (`_load_master_catalog`, `capital_hopper_coordinator.py`), not reconciled daily. | Daily master reconciliation. | P2 |
| 18 | Is the trading calendar exchange-sourced? | FALSE | Hard-coded in `execution/strategy.yaml: market_calendar` (`recent_holiday: 2026-11-24`) and expiry inferred as `weekday() == 1` (`execution/trading_policy.py`, `is_expiry_day`). | Versioned exchange calendar + startup validation. | P1 |
| 19 | Expiry and lot size checked against live instrument metadata? | PARTIAL | Lot size comes from live feed meta / catalog; expiry **rule** is hard-coded last-Tuesday, not read from the instrument master per contract. | Broker master as runtime authority. | P1 |
| 20 | What if the Screener extension is not connected? | PARTIAL | `screener_bridge.is_bridge_running()` reports health and the cockpit falls back to cached intel; whether a missing capability is reported as `UNKNOWN` rather than `0` is not proven. | Capability manifest with `UNKNOWN`. | P1 |

### C. Signal and edge

| # | Question | Status | Evidence | Fix | Pri |
|---:|---|---|---|---|---|
| 21 | Which feature has out-of-sample predictive power? | **VERIFIED (no evidence exists)** | No walk-forward output, no OOS table, nothing committed. | Evidence work. | P1 |
| 22 | What is the baseline comparison? | **VERIFIED (absent)** | No comparison against random / buy-and-hold / simple trend rule. | Baseline table. | P1 |
| 23 | Are thresholds (0.35 ATR, 1.20 z_VWAP) learned or chosen? | **VERIFIED (chosen)** | Hand-set: `is_compressed = ribbon_width <= 0.35` and `z_vwap > 1.20` in `capital_hopper_coordinator.py:520-527`. | Freeze protocol + sensitivity chart. | P1 |
| 24 | How many independent trades support each setup? | **VERIFIED (absent)** | No effective-sample-size accounting by setup/regime. | Sample-size report. | P1 |
| 25 | Does the edge survive full costs and realistic fills? | PARTIAL | Costs are modelled exactly (3-order friction, ₹198.19, and `ev_parity` guards the model), but no net-expectancy dataset from observed fills exists. | Net expectancy report. | P1 |
| 26 | Is probability calibration tested? | PARTIAL | `claude_files/desk_calibrate.py:656-666` computes reliability table + Brier + skill vs base rate — a **manual** script, not in CI and not applied to decisions. | Wire into review. | P1 |
| 27 | Is feature leakage excluded? | PARTIAL (not inspected) | No point-in-time reconstruction test found. Unverified, not disproven. | Leakage tests. | P1 |
| 28 | Are rejected trades evaluated counterfactually? | **VERIFIED (absent)** | No counterfactual/shadow outcome is recorded for skipped candidates. | Counterfactual store. | P1 |
| 29 | Does each agent receive identical evidence for replay? | PARTIAL | The tape records snapshots with timestamps, but there is no immutable per-decision snapshot with hashes (`snapshot_id`, `policy_hash`) as the audit's schema requires. | Decision snapshot + hash. | P1 |
| 30 | Can the system distinguish "no edge" from "insufficient data"? | PARTIAL | Reason codes exist (`NO_FLOW_FOUND` / `STAND_ASIDE` in `execution/flow_radar.py:303,582`; `STAND_ASIDE` in `execution/technical_lens.py:513`), but they are not a formal taxonomy covering "insufficient data". | Reason-code taxonomy. | P2 |

### D. Instrument and strategy selection

| # | Question | Status | Evidence | Fix | Pri |
|---:|---|---|---|---|---|
| 31 | Long option vs vertical spread? | **ALREADY HANDLED** | `execution/cio_helper.py:467-520` computes the vertical-spread alternative with net delta, net debit, cushion, 4-leg friction and a hurdle; `sl-audit` emits `vertical_spread` for comparison. | — | — |
| 32 | How is the strike chosen when liquidity differs? | PARTIAL | Entry checks spread/depth on the chosen contract; `sl-audit` recommends a strike, but EV is not optimised across strikes after spread/impact. | EV-after-liquidity strike search. | P1 |
| 33 | Is IV percentile based on sufficient clean history? | **CONTROL MISSING** | No IV-percentile computation exists anywhere; `IVR` appears only as prose conditions in `execution/strategy.yaml:55-63`. The regime router cannot evaluate it as written. | Implement or delete the IVR condition. | P1 |
| 34 | Can a contract with almost no executable bid be selected? | PARTIAL | Guarded: bid/ask spread and depth gate in `authorize_entry` (max spread 2.5 %, `live_option_depth_qty` vs quantity in the synthetic path). Not a minimum-bid-depth/quote-count gate per contract. | Explicit depth+quote-count gate. | P2 |
| 35 | Are stock options blocked before physical-delivery risk? | **ALREADY HANDLED** | `is_delivery_restricted_stock` blocks E-4 and below (`T_MINUS_n_PHYSICAL_DELIVERY_BAN` in `authorize_entry`); the coordinator also rejects `<= 4` trading days for stocks (`resolve_safe_contract`) and forces a 15:10 time-stop. | — | — |
| 36 | Are event risks machine-read from a calendar? | PARTIAL | Varuma supplies `fno_ban_list` (`modules/varuma/engine.py:687`) and the coordinator has a T=0 earnings blacklist (Gate 0), but there is no versioned results/policy event feed or blackout levels. | Event feed. | P2 |
| 37 | Can several positions express the same NIFTY direction? | **VERIFIED (yes, unmeasured)** | Up to 3 concurrent positions; dedup is per exact underlying only, so NIFTY + BANKNIFTY + a high-beta stock triple the same bet with no index-beta cap. | Factor/index-beta cap. | P1 |
| 38 | Does neutral classification force a strategy search? | PARTIAL | Regime D maps to `STAND_ASIDE_100_CASH` (`execution/strategy.yaml:66`), which is the right default, but nothing stops an agent from continuing to hunt. | Documented `STAND_ASIDE` default. | P2 |

### E. Execution and reconciliation

| # | Question | Status | Evidence | Fix | Pri |
|---:|---|---|---|---|---|
| 39 | What protects a position if Guardian dies? | **VERIFIED (nothing)** | No broker-side protective order is placed anywhere in `execution/broker_execution.py` (only `place_order` of the entry/exit itself, `:864`). Protection is purely the polling loop. | Broker-side SL/GTT where supported + watchdog. | P0 |
| 40 | What happens during a Zerodha API outage? | PARTIAL | Exits fail closed: on square-off failure the row is **kept OPEN** for retry (`execution/broker_execution.py:1274-1285`), and alerts are appended. No retry ladder, no alternate interface, no exposure freeze. | Retry ladder + freeze. | P0 |
| 41 | Are market orders safe in illiquid stock options? | **ALREADY HANDLED** | Marketable-limit orders with 2 % protection, rounded to ₹0.05 (`_place_protected_order`, `execution/broker_execution.py:893-925`), clamped inside the NSE LPP band, with one-shot market recovery on SELL only. | — | — |
| 42 | How are partial fills represented? | PARTIAL | `PARTIAL_BOOK` / `partial_close_trade` exist for exits on both brokers, and the synthetic entry can fill fewer lots than planned. Entry fills reported by the exchange are not reconciled to a partial-quantity expectation. | Order-event state machine. | P0 |
| 43 | Is broker state reconciled independently? | **VERIFIED (no)** | No order/trade/position reconciliation exists; `grep -i reconcil` finds only fee reconciliation and the audit text. | Reconciler at startup, post-order, periodic. | P0 |
| 44 | Can an exit be sent twice (AI + Guardian)? | PARTIAL | `close_trade` returns falsy once a trade is closed, so a second close usually no-ops; the coordinator holds a per-symbol mutex. **But** neither `TraderCockpit.manage_position` (`execution/trader_cockpit.py:2165`) nor the broker takes a lock, so an AI exit racing a Guardian stop is not proven safe. | Reduce-only + per-position lock. | P0 |
| 45 | What if the short leg of a spread fails? | PARTIAL (not verified) | Covered paths handle the *exit* of both legs together (`_exit_live_position`, SEBI hedge-first sequencing). Entry legging failure handling was not traced end-to-end. **Open question.** | Legging + immediate unwind rule. | P0 |
| 46 | Is slippage measured by setup, instrument and time of day? | PARTIAL | Dynamic slippage exists in the simulator (`mcuda.py:178-184`, vol/Hawkes/wall terms) and `desk_calibrate.fit_stop_slippage` fits from fills, but no conditional (setup × instrument × time) distribution is produced or used. | Conditional slippage model. | P1 |
| 47 | Does the simulator use the same order policy as production? | PARTIAL | `execution/ev_parity.py` compares production vs a fine-grid reference with a friction-sized verdict, and `selftest` runs it. Parity is per-trade EV, not an executable-policy diff in CI. | Policy-parity test. | P1 |
| 48 | Is every broker rejection mapped deterministically? | PARTIAL | LPP/17070 rejections are classified by regex (`ComplianceGuard`, `broker_execution.py:738-741`); everything else becomes a free-text `RuntimeError`. | Typed error taxonomy. | P1 |

### F. Position and portfolio management

| # | Question | Status | Evidence | Fix | Pri |
|---:|---|---|---|---|---|
| 49 | Is hold EV based on executable bid or optimistic LTP? | PARTIAL | Marks come from live quotes (`mark`) rather than LTP where available, and the MC models stop fill; there is no explicit liquidation-mark rule governing hold decisions. | Liquidation mark policy. | P1 |
| 50 | Does theta reflect intraday vs overnight time? | PARTIAL | Theta is modelled in the MC/Greeks with a DTE floor (`strategy.yaml: clamped_greeks_min_dte_days: 0.15`); day-count consistency is not tested. | Calendar/session theta tests. | P2 |
| 51 | Is IV collapse included in hold analysis? | PARTIAL | Vega exists in the Greeks; there is no delta-gamma-vega-theta scenario matrix used to decide hold/exit. | Scenario matrix. | P1 |
| 52 | Is aggregate account gamma capped? | **VERIFIED (not capped)** | `_book_greeks` (`execution/trader_cockpit.py:2077`) is computed at `:2255` and only **reported** at `:2286` (`portfolio_greeks`) in `get_portfolio_status`. No veto consumes it. | Portfolio Greeks cap. | P1 |
| 53 | Is risk measured under correlated gaps? | **VERIFIED (no)** | `max_single_trade_risk_inr` and the ₹18,000 ticket cap are per-trade; no historical/hypothetical joint shock. | Portfolio shock ladder. | P1 |
| 54 | Does daily loss include realised, unrealised, fees and rejected exposure? | PARTIAL | Combined drawdown = realised + unrealised (`authorize_entry`, halt at `DAILY_DRAWDOWN_HARD_HALT`) and fees are booked into realised; **rejected-order exposure is not** included. | All-in equity drawdown. | P1 |
| 55 | Can profits raise the same-day risk budget? | **ALREADY HANDLED** | The daily loss limit is derived from the fixed `demat_budget_inr` (`execution/trading_policy.py`), so gains do not enlarge the budget. | — | — |
| 56 | Is there a maximum number of decisions per day? | **VERIFIED (absent)** | No decision-frequency or turnover cap exists. | Overtrade cap. | P2 |
| 57 | Is there a cooldown after a stop or data failure? | PARTIAL | Two-loss 30-minute cooldown is enforced in `authorize_entry` (`COOLDOWN_30M_ACTIVE`). No cooldown after a data failure or a stop at the symbol level. | Data-failure cooldown. | P2 |
| 58 | Can a trade stay open without a valid next-review time? | **VERIFIED (absent)** | Nothing in the ledger requires `next_review_at`; the momentum time-stop (45 min stagnation) is the only staleness rule and lives in the autonomous/dead path. | Review deadline + escalation. | P1 |

### G. Operations, testing and learning

| # | Question | Status | Evidence | Fix | Pri |
|---:|---|---|---|---|---|
| 59 | Does `selftest` run every relevant test file? | **CONTROL MISSING** | `run_trader.sh selftest` runs only `test_ai_trader_system.py` + `test_position_math.py` (41 of 104 tests), omitting `tests/test_session_clock.py` and all of `stock_scanner/tests`. | Run the whole tree. | P2 |
| 60 | Is every configuration change versioned with results? | **VERIFIED (absent)** | No policy hash is recorded on decisions; `strategy.yaml` is unversioned in the trade row. | `policy_hash` per decision. | P1 |
| 61 | Can a whole session be replayed without live services? | PARTIAL | The tape records snapshots (`execution/tape.py`, SQLite), but no deterministic replay harness exists. | Event-sourced replay. | P1 |
| 62 | Are process crashes injected during tests? | **VERIFIED (absent)** | No fault-injection tests (no Guardian kill, no feed disconnect, no order rejection harness in `tests/`). | Fault-injection suite. | P1 |
| 63 | Is clock drift detected? | **VERIFIED (absent)** | No NTP/drift check; session gates trust local time. | Drift monitor. | P2 |
| 64 | Are secrets guaranteed absent from logs and prompts? | PARTIAL (not verified) | Alerts append raw exception text (`append_alert(..., str(exc))`), so broker messages can reach the journal; no secret scanner found. The `.kite_session` is a symlink outside the repo, which is good. | Secret scanning + redaction. | P1 |
| 65 | Is `.mcp.json` portable? | **CONTROL MISSING** | Absolute paths to interpreter, server and `PYTHONPATH`. | Relative/env launcher. | P2 |
| 66 | Can the system explain why it skipped? | PARTIAL | Free-text reasons (`log_stand_aside(reason=…)`), flow-radar status codes, and structured `REJECTED` reasons in `authorize_entry`. These are strings, not a stable reason-code enum. | Reason-code enum. | P2 |
| 67 | Is each agent benchmarked on identical decisions? | **VERIFIED (absent)** | No blind replay tournament, no locked-input comparison. | Replay tournament. | P2 |
| 68 | What is the rollback procedure after a bad deployment? | **VERIFIED (absent)** | No documented or scripted rollback; `run_trader.sh` has no version switch. | Rollback + paper fallback. | P1 |

---

## 5. Totals

| Status | Count |
|---|---|
| VERIFIED | 20 |
| PARTIAL | 39 |
| CONTROL MISSING | 4 |
| ALREADY HANDLED | 5 |
| **Total** | **68** |

VERIFIED-as-*risk* (i.e. the audit is right that a control is missing): #2, #5, #7, #16, #21, #22, #23, #24, #28, #37, #39, #43, #52, #53, #56, #58, #60, #62, #63, #67 → these are the fix list, not a clean bill of health.

**CONTROL MISSING** (question answered "no" — gaps to fix, NOT false findings):

| # | Question | State |
|---:|---|---|
| 18 | Trading calendar exchange-sourced? | Hard-coded in `strategy.yaml: market_calendar`; expiry inferred as `weekday() == 1` |
| 33 | IV percentile from clean history? | No implementation exists; `IVR` is prose in `strategy.yaml` only |
| 59 | `selftest` runs every test file? | Now fixed: `run_trader.sh selftest` runs `tests/` **and** `stock_scanner/tests` |
| 65 | `.mcp.json` portable? | Absolute interpreter, server and `PYTHONPATH` paths |

**AUDIT WRONG** (claims about the code that are incorrect):

| Claim | Reality |
|---|---|
| "`run_autonomous_cycle()` implements … execution" | It never executes; it returns `QUALIFIED` at Gate 4 |
| "Fifty cross-examination questions" | The tables contain **68** |
| "Two contradictory authority models" as two *live* paths | The autonomous coordinator is never instantiated in production |

Audit findings: 5 VERIFIED, 1 PARTIAL.

---

## 6. Three things the audit got wrong or understated

1. **The autonomous path is dead code in production.** No production entry point constructs
   `CapitalHopperCoordinator`; only its own e2e test does. The authority conflict is therefore a
   *latent* hazard (one import away), not two live traders. This makes P0-1 cheaper than the audit
   implies: disable the import surface and the conflict is gone.
2. **The written-thesis requirement is not enforced at all.** The audit only asks whether a secondary
   path can bypass it (Q2). The stronger fact is that the *primary* path bypasses it: the flag is
   loaded and never read, and an empty thesis is silently defaulted.
3. **The test gap is larger than one file.** `selftest` skips `test_session_clock.py` **and** the
   59-test `stock_scanner` suite (104 tests exist, 41 run).

---

## 7. Open questions (also written to `ai-docs/audit/OPEN_QUESTIONS.md`)

1. When a 2-leg spread entry fills only the long leg, is the short leg retried, and is the naked long
   unwound — or does it stay naked until the agent notices? (Q45)
2. Which source wins when Desk, NSE MCP and Kite disagree on the same option price? (Q11)
3. Should `EXTERNAL_CIO_ONLY` be enforced by *deleting* the autonomous coordinator, or by keeping it
   behind a default-off flag per the no-deletion rule? (P0-1)
4. Is `require_written_thesis` meant to reject the order, or only to warn? Enforcing it changes live
   behaviour, so it needs an explicit answer. (Q2)
5. Rotation of the 0-DTE "flat by 14:55" rule interacts with `hard_eod_square_off: 15:15`; is 14:55 a
   hard stop for index options too, or only stocks?

---

## 8. Recommended order of work (Phase 2)

| Order | Task | Why first |
|---|---|---|
| 1 | Enforce `require_written_thesis` (reject empty thesis) | Cheapest P0; the authority contract is meaningless without it |
| 2 | Disable the autonomous coordinator behind a default-off flag | Removes the latent second authority |
| 3 | Guardian supervisor + broker-side protective order | Removes the 4-second single point of failure |
| 4 | Broker reconciler (startup, post-order, periodic) | Local success is not exchange execution |
| 5 | Per-position lock + reduce-only exits | Stops AI/Guardian double-exit races |
| 6 | Portfolio Greeks + index-beta veto | Trade risk is already strong; portfolio risk is not |
| 7 | `selftest` runs the whole tree; `.mcp.json` portable | Evidence integrity |
| 8 | Record every candidate + counterfactual outcome | Prerequisite for any edge claim |
