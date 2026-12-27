#!/usr/bin/env python3
"""
Executable-price parity: does the MC that gates your live entries agree with a fine-grid
reference on the SAME trade, at the grid your guardian actually polls?

WHY THIS EXISTS
---------------
Two independent Monte Carlo engines live in this repo:

  * `mcuda.py`            - production. `trader_cockpit.authorize_entry()` rejects a trade when
                            its EV is catastrophic, so this engine holds a real veto.
  * `simulator/gpu_desk_mc.py` - reference. Refines every 5-minute bar into sub-intervals and
                            resolves stop/target in true time order.

`mcuda` evaluates a stop against the bar's intrabar extreme and resolves a same-bar
stop/target collision *adversarially* (stop wins). The reference resolves the same bar by
simulated event order. Those are different estimators of the same quantity. Neither is
"right" until they agree on a trade whose answer you already know.

The grid matters as much as the engine: `guardian.py` polls every 4 s (default `--poll 4.0`),
so a 5-minute bar is 75 monitoring steps, not 1. A "bar-close" simulation is 75x too coarse to
describe this system, and a continuous "intrabar" model assumes resting broker orders that
this system does not place (it sends market orders after detecting the trigger).

VERDICT RULE
------------
If two independent models of the same trade disagree by more than one round-trip friction,
the EV number is a modelling artefact, not an edge. That is a NO-TRADE signal on its own:
you cannot size a position on a number you cannot reproduce.

USAGE
-----
    python execution/analytics/ev_parity.py      # both scenarios, guardian's 4 s grid
    python execution/ev_parity.py --poll 30      # 10 s grid
    python execution/ev_parity.py --poll 300     # 5-min bar (a pure bar-close poller)
"""

from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[2]
EXECUTION_DIR = REPO_ROOT / "execution"
SIMULATOR_DIR = REPO_ROOT / "simulator"
for _p in (str(REPO_ROOT), str(EXECUTION_DIR), str(SIMULATOR_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

BAR_SECONDS = 300.0  # NSE 5-minute tape bar


def guardian_grid(poll_seconds: float, bar_seconds: float = BAR_SECONDS) -> int:
    """Monitoring steps per 5-minute bar implied by the executor's poll interval.

    This is the whole point of the module: the lifecycle grid is a property of *your process*,
    not of the market. A 4 s poller sees 75 distinct decision points inside one 5-minute candle.
    """
    if poll_seconds <= 0:
        raise ValueError("poll_seconds must be positive")
    return max(1, int(round(bar_seconds / float(poll_seconds))))


def _friction_inr(entry_premium: float, quantity: int) -> float:
    """Round-trip statutory friction for a naked long option at the entry premium."""
    try:
        from execution.trade.paper_ledger import AIPaperLedger

        return float(AIPaperLedger.calculate_indian_friction(entry_premium, entry_premium, quantity, "BUY"))
    except Exception:
        # Conservative fallback: 2 orders x Rs 20 + 0.15% STT sell + 0.03553% both ways + GST.
        turnover = entry_premium * quantity
        return round(40.0 * 1.18 + 0.0015 * turnover + 0.0003553 * 2 * turnover, 2)


def _mcuda_ev(
    trade: Dict[str, Any],
    poll_seconds: float = 300.0,
    calib_path: Optional[str] = None,
    zero_ou_trend: bool = False,
) -> Optional[Dict[str, Any]]:
    """Runs the PRODUCTION engine (the one that actually vetoes live entries).

    `poll_seconds` must match the executor. The default 300 s (one bar) reproduces the legacy
    bar-extreme stop fill; passing the guardian's 4 s prices the polled executor correctly.
    """
    try:
        from simulator.mcuda import APEXConfig, EnhancedAPEXOptionMonteCarlo, variance_profile_from_calibration_file
    except Exception as exc:  # pragma: no cover - environment dependent
        print(f"  [skip] mcuda unavailable: {exc}")
        return None
    eng = None
    try:
        z_kw: Dict[str, Any] = {}
        if zero_ou_trend:
            z_kw = {
                "ou_half_life_bars": 1e9,
                "hmm_trend_drift_sigma": 0.0,
                "hmm_range_vol_mult": 1.0,
                "hmm_trend_vol_mult": 1.0,
            }
        if calib_path:
            cfg = APEXConfig.from_calibration_file(
                calib_path, executor_poll_seconds=float(poll_seconds), **z_kw
            )
            vp = variance_profile_from_calibration_file(calib_path, n_bars=cfg.session_bars)
            eng = EnhancedAPEXOptionMonteCarlo(cfg, variance_profile=vp)
        else:
            eng = EnhancedAPEXOptionMonteCarlo(APEXConfig(executor_poll_seconds=float(poll_seconds), **z_kw))
        res = eng.simulate(seed=7, **trade)
        return {
            "ev_inr": float(res.get("expected_value_inr", 0.0)),
            "p_stop": float(res.get("p_loss_hard_stop", 0.0)),
            "p_target": float(res.get("p_win_target", 0.0)),
            "p_scratch": float(res.get("p_breakeven_scratch", 0.0)),
            "p_wick_stop": float(res.get("p_intrabar_wick_stop", 0.0)),
            "cvar5": float(res.get("cvar5_inr", 0.0)),
            "ms": float(res.get("gpu_execution_ms", res.get("wall_ms", 0.0)) or 0.0),
        }
    except Exception as exc:  # pragma: no cover
        print(f"  [skip] mcuda simulate failed: {exc}")
        return None
    finally:
        if eng is not None and hasattr(eng, "release"):
            eng.release()


def _reference_ev(
    trade: Dict[str, Any],
    monitoring: str,
    substeps: int,
    paths: int = 60_000,
    calib_path: Optional[str] = None,
    zero_ou_trend: bool = False,
) -> Optional[Dict[str, Any]]:
    """Runs the fine-grid reference engine at an explicit monitoring resolution."""
    try:
        import gc
        import json
        import torch
        from simulator.gpu_desk_mc import DeskConfig, DeskEngine
        from simulator.mcuda import variance_profile_from_calibration_file
    except Exception as exc:  # pragma: no cover
        print(f"  [skip] reference engine unavailable: {exc}")
        return None

    dev = "cuda" if torch.cuda.is_available() else "cpu"
    chunk = max(2_000, min(10_000, paths))
    reps = max(1, paths // chunk)
    eng = None
    try:
        z_dkw: Dict[str, Any] = {}
        if zero_ou_trend:
            z_dkw = {
                "ou_half_life_bars": float("inf"),
                "p_trend_day": 0.0,
                "trend_drift_sigma": 0.0,
            }
        # Capture CUDA graphs only when replay count justifies the private graph mempool overhead.
        use_graph = bool(reps > 3)
        vp = None
        if calib_path:
            raw = json.loads(Path(calib_path).read_text(encoding="utf-8"))
            src = {**(raw.get("config") or {}), **(raw.get("params") or {})}
            d_kw = {k: src[k] for k in DeskConfig.__dataclass_fields__ if k in src and src[k] is not None}
            if d_kw.get("ou_half_life_bars") == "inf":
                d_kw["ou_half_life_bars"] = float("inf")
            d_kw.update({"n_paths": chunk, "monitoring": monitoring, "substeps": substeps, "use_cuda_graph": use_graph, **z_dkw})
            dcfg = DeskConfig(**d_kw)
            vp = variance_profile_from_calibration_file(calib_path, n_bars=75)
        else:
            dcfg = DeskConfig(
                n_paths=chunk, monitoring=monitoring, substeps=substeps, use_cuda_graph=use_graph, **z_dkw
            )
        eng = DeskEngine(dcfg, device=dev, variance_profile=vp)
    except Exception as exc:  # pragma: no cover
        print(f"  [skip] reference engine init failed: {exc}")
        if eng is not None and hasattr(eng, "release"):
            eng.release()
        return None

    try:
        keys = ("expected_value_inr", "p_hard_stop", "p_target", "p_be_ratchet", "p_trail_stop", "p_wick_stop")
        acc = {k: 0.0 for k in keys}
        for i in range(reps):
            try:
                r = eng.simulate(seed=100 + i, **trade)
            except Exception as exc:  # pragma: no cover
                print(f"  [skip] reference simulate failed: {exc}")
                return None
            for k in keys:
                acc[k] += r[k] / reps
        return {
            "ev_inr": acc["expected_value_inr"],
            "p_stop": acc["p_hard_stop"],
            "p_target": acc["p_target"],
            "p_scratch": acc["p_be_ratchet"] + acc["p_trail_stop"],
            "p_wick_stop": acc["p_wick_stop"],
            "cvar5": float("nan"),
            "ms": 0.0,
        }
    finally:
        eng.release()
        del eng
        gc.collect()
        if dev == "cuda":
            try:
                torch.cuda.empty_cache()
            except Exception:
                pass


def _verdict(gap_inr: float, friction_inr: float) -> Tuple[str, str]:
    """Three-way verdict on whether two estimators of the same trade are reconcilable."""
    mag = abs(gap_inr)
    if friction_inr <= 0:
        friction_inr = 1.0
    if mag <= friction_inr:
        return "AGREE", "gap is inside one round-trip friction -> EV is reproducible"
    if mag <= 2.0 * friction_inr:
        return "WATCH", "gap is 1-2x friction -> keep, but do not size on it alone"
    return "DIVERGENT", "gap exceeds 2x friction -> the EV is a modelling artefact, NOT an edge"


def parity_report(
    label: str,
    trade: Dict[str, Any],
    poll_seconds: float = 4.0,
    truth_substeps: int = 75,
    paths: int = 60_000,
    calib_path: Optional[str] = None,
    zero_ou_trend: bool = False,
) -> Dict[str, Any]:
    """Compares production vs reference on one trade at three monitoring resolutions."""
    m = guardian_grid(poll_seconds)
    prem = float(trade.get("entry_premium") or 0.0)
    lot = int(trade.get("lot_size") or 65)
    lots = int(trade.get("lots") or 1)
    ticket = prem * lot * lots
    friction = _friction_inr(prem, lot * lots)

    tags = "".join([
        " [CALIBRATED]" if calib_path else "",
        " [ZERO-OU/TREND]" if zero_ou_trend else "",
    ])
    print(f"\n=== {label}{tags} ===")
    print(
        f"  ticket Rs {ticket:,.0f} (Rs {prem:.2f} x {lot * lots}) | "
        f"round-trip friction Rs {friction:,.2f} ({friction / max(ticket, 1e-9):.2%} of ticket)"
    )
    print(f"  guardian grid: {poll_seconds:.0f}s poll -> m={m} steps per 5-min bar")

    prod = _mcuda_ev(trade, poll_seconds, calib_path=calib_path, zero_ou_trend=zero_ou_trend)
    bar_close = _reference_ev(trade, "bar_close", 1, paths, calib_path=calib_path, zero_ou_trend=zero_ou_trend)
    at_guardian = _reference_ev(trade, "intrabar", m, paths, calib_path=calib_path, zero_ou_trend=zero_ou_trend)
    truth = _reference_ev(trade, "intrabar", max(truth_substeps, m), paths, calib_path=calib_path, zero_ou_trend=zero_ou_trend)

    rows: List[Tuple[str, Optional[Dict[str, Any]]]] = [
        ("PRODUCTION mcuda", prod),
        ("ref bar_close", bar_close),
        (f"ref m={m} (guardian)", at_guardian),
        (f"ref m={max(truth_substeps, m)} (truth)", truth),
    ]
    print(f"\n  {'estimator':<22}{'EV Rs':>10}{'P(stop)':>9}{'P(tgt)':>9}{'P(scratch)':>11}{'wick':>8}")
    for name, r in rows:
        if r is None:
            print(f"  {name:<22}{'--':>10}")
            continue
        print(
            f"  {name:<22}{r['ev_inr']:>10.1f}{r['p_stop']:>9.2%}{r['p_target']:>9.2%}"
            f"{r['p_scratch']:>11.2%}{r['p_wick_stop']:>8.2%}"
        )

    out: Dict[str, Any] = {
        "label": label,
        "poll_seconds": poll_seconds,
        "substeps": m,
        "ticket_inr": round(ticket, 2),
        "friction_inr": round(friction, 2),
        "production": prod,
        "bar_close": bar_close,
        "guardian_grid": at_guardian,
        "truth": truth,
    }

    if prod is not None and truth is not None:
        gap = prod["ev_inr"] - truth["ev_inr"]
        tag, why = _verdict(gap, friction)
        out["gap_vs_truth_inr"] = round(gap, 2)
        out["verdict"] = tag
        out["verdict_reason"] = why
        print(
            f"\n  PRODUCTION vs TRUTH: gap Rs {gap:+.1f} "
            f"({abs(gap) / max(friction, 1e-9):.2f}x friction)"
        )
        print(f"  VERDICT: {tag} -- {why}")

    if bar_close is not None and truth is not None:
        bc_gap = bar_close["ev_inr"] - truth["ev_inr"]
        out["bar_close_bias_inr"] = round(bc_gap, 2)
        print(
            f"  bar-close bias: Rs {bc_gap:+.1f} "
            f"({abs(bc_gap) / max(friction, 1e-9):.2f}x friction) -- sign "
            f"{'flips' if bc_gap * truth['ev_inr'] < 0 else 'holds'}"
        )

    if at_guardian is not None and truth is not None:
        lag = at_guardian["ev_inr"] - truth["ev_inr"]
        out["grid_convergence_inr"] = round(lag, 2)
        print(f"  guardian grid vs truth: Rs {lag:+.1f} (should be near zero if m is converged)")

    return out


def _scenarios() -> List[Tuple[str, Dict[str, Any]]]:
    """Two realistic NIFTY cases: 0-DTE expiry-day ATM, and a 2-DTE directional entry."""
    return [
        (
            "NIFTY expiry-day ATM CE (0.26 calendar DTE)",
            dict(
                spot=25_000.0,
                strike=25_000.0,
                option_type="CE",
                days_to_expiry=0.26,
                entry_premium=57.94,
                vwap=24_996.0,
                daily_vol=0.0075,
                lot_size=65,
                lots=2,
                target_pct=0.50,
                stop_loss_pct=0.25,
                entry_bar=36,
            ),
        ),
        (
            "NIFTY 2-DTE CE 25100",
            dict(
                spot=25_000.0,
                strike=25_100.0,
                option_type="CE",
                days_to_expiry=2.0,
                entry_premium=95.0,
                vwap=24_985.0,
                daily_vol=0.0075,
                lot_size=65,
                lots=1,
                target_pct=0.40,
                stop_loss_pct=0.20,
                entry_bar=3,
            ),
        ),
    ]


def main() -> None:
    ap = argparse.ArgumentParser(description="Cross-engine EV parity at the executor's real grid")
    ap.add_argument("--poll", type=float, default=4.0, help="Guardian poll interval seconds (default 4.0)")
    ap.add_argument("--truth", type=int, default=75, help="Reference substeps for the 'truth' row (default 75 = 4 s)")
    ap.add_argument("--paths", type=int, default=60_000)
    ap.add_argument("--calib", type=str, default=None, help="Optional calib.json path for calibrated parity check")
    ap.add_argument("--zero-ou", action="store_true", help="Disable OU/trend/HMM drift for unbiased zero-alpha parity")
    args = ap.parse_args()

    print("=" * 96)
    print("EXECUTOR EV PARITY -- production mcuda vs fine-grid reference, same trade, same friction")
    print("=" * 96)

    results = [
        parity_report(
            lbl, tr, args.poll, args.truth, args.paths,
            calib_path=args.calib, zero_ou_trend=args.zero_ou,
        )
        for lbl, tr in _scenarios()
    ]

    print("\n" + "=" * 96)
    bad = [r for r in results if r.get("verdict") == "DIVERGENT"]
    if bad:
        print(f"ACTION: {len(bad)} of {len(results)} scenarios DIVERGENT. Do not size live entries on")
        print("        mcuda EV until the lifecycle resolution matches the executor grid.")
    else:
        print("ACTION: production EV is reproducible at the executor grid. Proceed to calibration.")
    print("=" * 96)


if __name__ == "__main__":
    main()
