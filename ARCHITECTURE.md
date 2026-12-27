# ARCHITECTURE.md — module map (what comes from where)

Read this to find which file owns a concern. It is a map, not a rulebook.
`AGENTS.md` and `ai-docs/` stay the source of truth for behaviour.

## 1. Folder layout (organized 2026-12-15)

```text
mcp_server.py                 MCP entry point (only place that registers tools)
run_trader.sh                 operator entry point (Guardian, status, selftest)
execution/
  __init__.py
  core/        policy, calendar, clock, safe mode, reconciler, regime, budget reset
  data/        Kite feed, Screener bridge, local telemetry, tape recorder
  analytics/   option math, GEX, technical lens, flow radar, position math,
               entry placement, EV parity
  trade/       paper ledger, armed triggers, broker execution, Guardian
  cockpit/     TraderCockpit facade, CIO helper CLI, session context router
  tools/       doc_contract, doc_drift (selftest checks)
  strategy.yaml, market_calendar.yaml, runtime/   config and local state
simulator/     mcuda, gpu_desk_mc, desk_calibrate
modules/       varuma, telemetry, coiled_ema, sensibull, execution engines
               (roles are in this file; stale per-module READMEs were removed 2026-12-15)
tests/         system and unit tests
tests/modules/ tests for the module engines and the telemetry bridge
```

Rules:
- A lower layer never imports a higher layer.
- Only `execution/trade/broker_execution.py` places orders.
- Money values come from `execution/strategy.yaml` only. No module hard-codes them.
- Imports use the full path, e.g. `from execution.data.live_kite_feed import ...`.
- Scripts add the project root to `sys.path`; nothing adds `execution/` itself.

## 2. Layers, top to bottom

| Layer | Role | Files |
|---|---|---|
| **L0 Policy** | The owner's numbers, calendar, session clock, safe-mode state | `execution/strategy.yaml`, `execution/market_calendar.yaml`, `execution/core/trading_policy.py`, `execution/core/trading_calendar.py`, `execution/core/session_clock.py`, `execution/core/regime_router.py` |
| **L1 Market data** | Raw evidence from outside the repo | `execution/data/live_kite_feed.py` (Kite), `execution/data/dhan_feed.py` (Dhan Pro read-only), `execution/data/dhan_depth_stream.py` (default-off 20-depth WS ring buffer), `execution/data/screener_bridge.py` (:8776), `execution/data/local_telemetry.py` (local pulse + session), `execution/data/tape.py` (tape DB) |
| **L2 Analytics (pure)** | No I/O, no orders; math only | `execution/analytics/options_analytics.py`, `execution/analytics/greeks_gex.py`, `execution/analytics/technical_lens.py`, `execution/analytics/position_math.py`, `execution/analytics/entry_placement.py`, `execution/analytics/ev_parity.py`, `execution/analytics/microstructure.py` (shadow CKS OFI/VPIN/spoof), `execution/analytics/offline_edge.py` (purged day CV, Brier/ECE/AUC, shadow `RemainingEdge`/`J(K)`) |
| **L2b Module engines** | Gate engines behind `modules/` | `modules/varuma/engine.py`, `modules/telemetry/engine.py` (local pulse + fees), `modules/coiled_ema/engine.py`, `modules/sensibull/engine.py` (rolling `ATM±3` 2nd-order Greek residuals), `modules/execution/engine.py` |
| **L3 State and control** | Ledger, triggers, safe mode, reconciler, alerts | `execution/trade/paper_ledger.py`, `execution/trade/armed_triggers.py`, `execution/trade/ignition_dsl.py` (default `shadow_only=True` `COIL→ABSORB→IGNITE→FIRE` DSL), `execution/core/reconciler.py`, `execution/core/safe_mode_control.py`, `execution/core/reset_budget.py` |
| **L4 Execution** | Gate checks, venue routing, Guardian loop | `execution/trade/broker_execution.py`, `execution/trade/dhan_execution.py`, `execution/trade/guardian.py` |
| **L5 Orchestration** | One facade for agents | `execution/cockpit/trader_cockpit.py` (`TraderCockpit`), `execution/cockpit/session_context.py`, `execution/cockpit/cio_helper.py` (CLI shortcuts) |
| **L6 Interfaces** | MCP tools, local Net PnL UI (:8778), and shell commands | `mcp_server.py`, `execution/cockpit/pnl_ui_server.py`, `run_trader.sh`, `scripts/run_mcp.sh` |
| **Support** | Docs and contract checks | `execution/tools/doc_contract.py`, `execution/tools/doc_drift.py`, `ai-docs/` |
| **Simulator** | Monte Carlo and calibration | `simulator/mcuda.py`, `simulator/gpu_desk_mc.py`, `simulator/desk_calibrate.py` |

## 3. What comes from where

| Piece of evidence / action | Source of truth | Read through |
|---|---|---|
| Executable price: LTP, bid, ask, 5-level depth, positions, orders | Kite | `execution/data/live_kite_feed.py` |
| Exchange IV, Greeks, day OI change, rolling IV history (IVR), 20-level depth, Market Movers & News | DhanHQ v2 Pro Data API | `execution/data/dhan_feed.py` |
| OI, option chain, spot cross-check, call auction | NSE MCP | `modules/varuma/engine.py` (`NseOfficialMcpClient`) |
| Pulse, macro, open symbols, friction | Our own Kite feed + paper ledger | `execution/data/local_telemetry.py` → `modules/telemetry/engine.py` |
| Fundamentals / news risk | Screener extension `:8776` | `execution/data/screener_bridge.py` |
| Delivery % and deliverable quantity | NSE bhavcopy CSV (cached locally) | `execution/data/nse_bhavcopy.py` |
| Pre-open call auction (IEP, ATO) | Official NSE MCP | `modules/varuma/engine.py` (`NseOfficialMcpClient`) |
| Capital, risk caps, cooldown, venue | `execution/strategy.yaml` | `execution/core/trading_policy.py` → `TraderCockpit.policy` |
| Session phase, cutoffs, square-off time | Policy + calendar + clock | `execution/cockpit/session_context.py` (`get_session_context`) |
| Open trades, P&L, decisions journal | Local SQLite | `execution/trade/paper_ledger.py` |
| Armed barriers, TTL, trigger events | Local JSON | `execution/trade/armed_triggers.py` |
| Safe mode, cooldown, reconciliation latch | Runtime JSON files | `execution/core/safe_mode_control.py` and readers in `trader_cockpit.py` |
| Alerts | `execution/runtime/alerts.jsonl` | `append_alert` / `check_alerts` in `trader_cockpit.py` |
| Market snapshots recorded for replay | `execution/runtime/tape/*.db` | `execution/data/tape.py` |
| Five gate scores (Varuma, local telemetry, Coiled EMA, Sensibull, Execution) | `modules/*/engine.py` | Imported by `trader_cockpit.py` |
| Entry placement (where in the leg) | `execution/analytics/entry_placement.py` | Log-only field from `analyze_symbol_setup` |
| Order placement | Paper or live broker adapter (Dhan/Kite) | `execution/trade/broker_execution.py`, `execution/trade/dhan_execution.py` |
| Ongoing protection loop | Guardian + watchdog | `execution/trade/guardian.py` |
| Monte Carlo price and probability | Simulator | `simulator/mcuda.py` |

## 4. Call path of a trade (one line each)

1. Agent calls MCP tool (`mcp_server.py`).
2. `get_session_context` picks the phase (`execution/cockpit/session_context.py` → `trader_cockpit.py`, `guardian.py` state).
3. Analysis comes from `TraderCockpit.analyze_symbol_setup` / `build_briefing` / `inspect_symbol`, which call L1 data + L2 modules.
4. `authorize_entry` validates policy, clock, thesis, book risk, then calls `execution/trade/broker_execution.py` to route to PAPER or LIVE.
5. `manage_position` and `execution/trade/guardian.py` trail stops or exit through the same broker path.
6. Every decision is written to `execution/trade/paper_ledger.py` and `alerts.jsonl`.

## 5. Known problems still open

| # | Problem | Where | Why it hurts | Fix phase |
|---:|---|---|---|---|
| 1 | `trader_cockpit.py` is a 2,700-line module: briefing, selection, authorization, management, alerts, safe-mode readers, formatting | `execution/cockpit/trader_cockpit.py` | Any edit risks the whole order path; agents must read too much | next |
| 2 | Circular dependency `broker_execution` ↔ `trader_cockpit` (lazy import) | `execution/trade/broker_execution.py`, `execution/cockpit/trader_cockpit.py` | Layer order is broken; import order is fragile | next |
| 3 | No boundary test in `selftest` | `run_trader.sh selftest` | Nothing stops a new layer violation | next |

Done on 2026-12-15: package layout moved into subfolders, bare `execution/` path hacks
removed, and the deprecated files deleted: old `modules/module-doc` copies, `modules/module_*`
shims, legacy `stock_scanner/` capital hopper coordinator and its tests, dead
`flow_radar.py`, old `gpu_enhanced_mc.py`, `claude_files/`, `archive/` and local caches.
Live module tests now live in `tests/modules/`.

The live SmartTrading Desk dependency was removed on 2026-12-15. `execution/data/local_telemetry.py`
now builds the pulse from our own Kite feed and reads open symbols from our own paper ledger.
The pinned `vendor/desk_snapshot/`, `desk_pin.py` and the Desk contract tests are gone.

## 6. Quick lookup for agents

| Need | Open |
|---|---|
| Behaviour rules and modes | `AGENTS.md`, `ai-docs/00_START_HERE.md` |
| Jobs the agent does itself (internet) vs code | `ai-docs/AGENT_DO_THIS.md` |
| Failure codes | `ai-docs/04_execution_failures.md` |
| Every MCP tool | `ai-docs/00_START_HERE.md` |
| Where a number comes from | `execution/strategy.yaml` → `execution/core/trading_policy.py` |
| Where an order is placed | `execution/trade/broker_execution.py` |
| Why Guardian acted | `execution/trade/guardian.py`, `execution/runtime/alerts.jsonl` |
| What the AI decided | `execution/trade/paper_ledger.py` decision journal, `execution/runtime/` |
