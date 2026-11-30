# 02 — TRADE SELECTION & ENTRY CALIBRATION

**Universe:** **Indices** (`NIFTY`, `BANKNIFTY` in briefing; `FINNIFTY`, `MIDCPNIFTY` via `inspect_symbol`) + **~218 liquid NSE F&O stocks** (`NFO-OPT`).  
**Instruments:** Long `CE`, Long `PE`, or Vertical Debit Spread (`short_contract`). Short selling / naked writing is blocked.

---

## 1. IDENTIFY LIVE MONEY FLOW (`get_compact_radar()` or `./run_trader.sh radar`)

Prefer `get_compact_radar(force_refresh=true)` (~20-line hot digest) over raw `get_briefing()` (130 KB JSON). Verify freshness, then check flow:

| Signal Field | Bullish (`CE`) | Bearish (`PE`) | Neutral / Skip |
| :--- | :--- | :--- | :--- |
| **`six_generals`** (`regime`, `above_vwap_count`) | `STRONG`/`MILD_BULLISH`, `>= 5/8` above VWAP | `STRONG`/`MILD_BEARISH`, `<= 3/8` above VWAP | Flat / mixed (`NEUTRAL_CHOP`) |
| **`market_breadth.ad_ratio`** | `>= 1.3` | `<= 0.7` | `0.8 – 1.2` |
| **`desk_macro`** *(only if `desk_pulse_fresh == true`)* | `10.5 <= VIX <= 28`, positive `nifty_fut_ofi_z` / `aggressor_imb_z` | `10.5 <= VIX <= 28`, negative `nifty_fut_ofi_z` / `aggressor_imb_z` | `VIX < 10.5` or `ofi_z ~ 0` |
| **If `desk_pulse_fresh == false`** | Ignore stale `macro_regime` / `ofi_z`; lean on live `six_generals`, `ad_ratio`, `sector_heatmap`, `spot_l1_imb`. | Same — rely on Kite live quotes & NSE MCP. | — |
| **`sector_heatmap` & `nse_sector_snapshot`** | Strong `% chg` + high `₹ Cr` turnover in leading sector | Weak `% chg` + distribution turnover | Chop across sectors |

- **Candidate Filter:**
  - Pick `COILED_READY` or `FLOW_BREAKOUT` aligned with `six_generals` + leading sector.
  - **Reject:** `OVEREXTENDED` (`|chg_pct| >= 3.2%` or `z_vwap > 1.20`), `desk_open_symbols`, `screener.risk_bucket == "BLOCKED"`, or stocks with `delivery_blocked == true` (`E-4`).
  - **Sizing Discipline:** Stock 1-lot tickets above `tier_1_super_setup_budget_inr` or `max_single_trade_risk_inr` -> convert to **Vertical Debit Spread** (`short_contract`) or skip. *(In `LIVE` venue, hedge entry buys the long leg ~0.2s before selling the short leg, so ensure margin headroom for the long leg.)*

---

## 2. DEEP SETUP AUDIT (`inspect_symbol(symbol=..., query_nse_mcp=true)`)

Require **>= 4 of 5** pillars aligned (no critical vetoes):

1. **Coiled EMA (`coiled_ema` / `technicals`):** Ribbon `ribbon_width_atr <= 0.35`, `z_vwap <= 1.20` (or clean `FLOW_BREAKOUT` + aligned 9/20/40 fan slopes). Check `spot_l1_imb`.
2. **Sensibull OI Surface (`sensibull` — ATM ± 6 strikes / ~13 strikes):** Call/Put Wall distance normalized by **`atr_5m`** (`call_headroom_atr` / `put_headroom_atr`, prefer `>= 1.8`, code vetoes `< 0.80`). Remember `change_oi` is intraday vs session `oi_baseline_<date>.json` and deltas default to `±0.50` in Sensibull proxy.
3. **GEX Regime (`gex_nuvama`):** `SHORT_GAMMA_VOLATILITY` favors breakouts; `LONG_GAMMA_PINNING` near `max_pain` favors stand-aside; `TRANSITIONAL_NEUTRAL` requires strong spot/Generals alignment.
4. **Contract & Liquidity (`contracts`):** Long-leg spread `<= 2.5%` (hard reject `> 4.5%`). Entry fills at `ask` (`long_ask - short_bid`), while MTM values at `bid` (`long_bid - short_ask`) — expect immediate `-spread_width - friction` drag at entry. Target `>= 3× hurdle_3x_pts` (higher for 4-order spreads).
5. **CUDA Monte Carlo (`monte_carlo`):** `inspect_symbol` runs proxy `target=35% / sl=18%`; `authorize_entry` re-runs single-leg MC with **your exact `target_option` & `stop_loss_option`** and rejects catastrophic negative EV (`< -max(500, 0.75 * max_risk)`) — skipped cleanly for capped vertical spreads (`SKIPPED_VERTICAL_SPREAD`). Aim for `expected_value_inr > 0`.

---

## 3. PRE-ENTRY STRUCTURAL SL CALIBRATION (NEVER CHOKE NOISE)

- **One-shot shortcut:** Call hot MCP **`audit_sl_sizing(symbol, direction, spot_sl, strike, lots)`** or `./run_trader.sh sl-audit <SYMBOL> <CE|PE> --spot-sl <LEVEL>` -> deterministically computes Black-Scholes `delta`, `option_atr_15m`, `atr_cushion`, structural `RecSL`, `max_risk_inr` (`[OK]` / `EXCEEDS_RISK_CAP` / `SL_TOO_DEEP_FOR_STRIKE` / `INVALID_SPOT_SL_SIDE`), and direction-matched vertical debit spread alternative with 4-leg friction hurdle.
- **Invariant:** If structural room exceeds `max_single_trade_risk_inr`, **use Vertical Debit Spread (`short_contract`)**, cheaper liquid strike, or **`log_stand_aside`** — never fake a tight SL inside ATR noise.

---

## 4. EXECUTION ACTION

- **Spot waiting at barrier (`COILED_READY`):** `arm_trigger(symbol, direction, spot_condition="GTE"|"LTE", spot_trigger, contract, lots, max_ask_price, stop_loss_option, spot_stop_loss, target_option, ttl_minutes=45, thesis=...)`. **Always supply explicit `stop_loss_option`** (never omit). For spreads, `max_ask_price` checks `long_ask - short_bid` (plus optional `max_short_bid`).
- **Live confirmed breakout (`spread <= 2.5%`):** `authorize_entry(...)`.
- **No clean edge / `LONG_GAMMA_PINNING` / Caution band:** `log_stand_aside(symbol=..., reason=...)`.
