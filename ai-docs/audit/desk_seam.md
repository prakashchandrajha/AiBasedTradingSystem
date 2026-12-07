# desk_seam.md — how we use SmartTrading (decision record, 2026-12-07)

Scope: `AiBasedTradingSystem` ←→ `SmartTrading`. Owner asked for one rule: **the two projects
must stay connected, and neither may disturb the other.** This is that rule.

## Decision

SmartTrading is our **read-only evidence provider and math vendor**. It is never a co-owner of
our decisions, and we never write into it. Three seams, and nothing else crosses:

| Seam | Direction | How | Guard |
|---|---|---|---|
| **Code (desk math)** | them → us, frozen | `vendor/desk_snapshot/` copied at a recorded commit; `execution/desk_pin.py` imports `src.*` from there and drops their desk root from `sys.path` | `tests/test_desk_contract.py` (tree hash, API surface, friction/Greeks goldens) |
| **Data (evidence)** | them → us, live, read-only | `common/connector/*` reads their JSON/JSONL, `smart_trading.db` in `mode=ro`, `/dev/shm/smart_trading/ltp_cache.db`, ZMQ **SUB** on 9897/9898/9899 | missing data degrades to neutral evidence, never a crash; contract test pins the keys/columns we read |
| **Control** | us → us only | our MCP tools (`authorize_entry`, `arm_trigger`, `manage_position`, …) on our own broker/ledger | they never import us, never call us, never read our journal |

## HARD rules

- **Never write into `SmartTrading/`.** No `write_text`, `json.dump`, `mkdir`, `unlink`, no sqlite
  write, no `.env` merge. `desk_pin` sets `_SMART_TRADING_NO_DOTENV=1` so their Kite API key/secret
  never enters our process.
- **Never bind their sockets** (9897/9898/9899/9192). SUB-only. `:8776` is ours (Screener bridge).
- **Never start, stop or restart their daemons**, and never edit their files or config.
- **Desk code is taken only from `vendor/desk_snapshot/`.** Re-vendor deliberately, as its own
  commit, only after their tree is green (`vendor/README.md`).
- **Never edit `common/` for a convenience** — it is shared and untracked. If the seam needs to
  move, move it inside this repo.
- **Their opinions are advisory.** `src/entry/entry_engine_v2`, `strike_selector`, v2 params,
  their scanner scores: evidence, not authority. Our gates and our risk numbers decide.

## Evidence inventory — what each source is allowed to say

| Source | Supplies | Authority |
|---|---|---|
| **SmartTrading desk (live)** | SHM LTP/depth for 51+ streams, `fut_ofi_z`, `aggressor_imb_z`, `velocity_persistence`, `frontier_policy.json` (z_vecm, dist_open/vwap bps, veto_ce/pe), `daily_regime.json` (DTE, nearest expiry), `decision_journal/*.jsonl`, `by_date/<date>/` intel (GIFT gap, FII net futures, delivery %, pre-open gappers, screener cache), collision mutex | **Only while `shm_age_sec <= 15`.** Older ⇒ every macro pillar is neutralised (`desk_pulse_fresh=false`), never trusted |
| **SmartTrading math (pinned)** | friction/STT/fees, breakeven, executable target, position size, Greeks, option resolver (expiry/lot/strike step), friction-aware contract selector, tiered ratchet, toxic-flow early cut, dual-book lead-lag | **Hard numbers.** Frozen goldens (e.g. friction ₹66.42 on 100→110 × 75) |
| **Varuma** | institutional pre-market candidates | Advisory: candidate universe, never an entry |
| **Sensibull** | option-chain positioning, OI structure | Advisory: confirms or doubts a strike, never gates |
| **Screener (:8776, our bridge)** | fundamentals, news risk, `intraday_use` watch/avoid | Advisory, and `is_stale` must be honoured |
| **NSE MCP** | official facts nobody else can supply (holidays, F&O ban, participant OI) | Authoritative for facts; used sparingly, never for curve-fitting |
| **Coiled EMA** | Stage-1 → Stage-2 coiled setups | Evidence pillar only |
| **Kite live feed (ours)** | spot/option quotes, our tape, `oi_baseline` | Authoritative for prices |
| **Ours (cockpit/guardian)** | A/D breadth, six generals, VIX band 10.5–28, CHOP/ER, 3.2% chase veto, risk ₹3,000 / demat ₹60,000 / tier-1 ₹20,000, trigger dispatch | **Authority.** Only these plus `authorize_entry` can block or allow |

## Conflict precedence (high → low)

1. Broker/money reality and our hard risk vetoes.
2. Our breadth + regime gates (A/D, generals/VWAP count, VIX band, ER/CHOP, chase veto).
3. Desk microstructure while fresh (OFI sign, aggressor imbalance, frontier vetoes).
4. Desk entry/strike opinions, Sensibull, Varuma, Screener narrative.

When a pillar is missing or stale it is *neutralised*: the remaining pillars must all pass and
sizing leans one notch smaller. Silence is never a yes.

## What this costs us

Desk improvements reach us only when we re-vendor; data-key renames surface as a failing test or a
neutralised pillar rather than a crash. Both are deliberate trades for "their refactor cannot take
our desk down at 09:15".
