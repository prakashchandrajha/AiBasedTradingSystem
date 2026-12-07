"""Comparative ITM_1 vs ATM executable strike selector with full L1-L5 sweep & fees."""
from __future__ import annotations

from datetime import date, datetime
import math
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from src.entry.flow_features import OptionQuoteTracker
from src.entry.models import FlowFeaturesSnapshot, StrikeCandidateEval
from src.entry.opportunity_remaining import OpportunityRemainingScorer
from src.math.greeks import GreeksCalculator, MIN_T
from src.math.trading_calcy import TradingCalcy
from src.microstructure.fast500_audit import SECONDS_PER_YEAR, sweep_book_levels

IST = ZoneInfo("Asia/Kolkata")
TARGET_NET_RS = 500.0
LOT_QTY = 65
NIFTY_STRIKE_STEP = 50.0


class ComparativeStrikeSelector:
    """Compare Spot ATM and Spot ITM_1 on real execution, cost, delta speed, and health."""

    def __init__(
        self,
        *,
        qty: int = LOT_QTY,
        target_net_rs: float = TARGET_NET_RS,
        capital_limit_rs: float = 50_000.0,
        max_quote_age_sec: float = 5.0,
        min_opt_health: float = 0.60,
        min_move_feasibility: float = 0.30,
        default_bias: str = "ITM_1",
        risk_free_rate: float = 0.065,
        default_iv: float = 0.15,
    ) -> None:
        self.qty = int(qty)
        self.target_net_rs = float(target_net_rs)
        self.capital_limit_rs = float(capital_limit_rs)
        self.max_quote_age_sec = float(max_quote_age_sec)
        self.min_opt_health = float(min_opt_health)
        self.min_move_feasibility = float(min_move_feasibility)
        self.default_bias = str(default_bias)
        self.risk_free_rate = float(risk_free_rate)
        self.default_iv = float(default_iv)

    @staticmethod
    def resolve_strikes(spot_ltp: float, option_type: str, step: float = NIFTY_STRIKE_STEP) -> tuple[float, float]:
        """Return (atm_strike, itm1_strike) for CE or PE."""
        atm = round(float(spot_ltp) / step) * step
        itm1 = (atm - step) if option_type == "CE" else (atm + step)
        return float(atm), float(itm1)

    @staticmethod
    def compute_target_move_and_fees(
        *,
        entry_ask_sweep: float,
        entry_bid_sweep: float,
        qty: int = LOT_QTY,
        target_net_rs: float = TARGET_NET_RS,
    ) -> tuple[float, float]:
        """Compute exact option bid move from entry ask + fees to hit +₹500 net cleanly."""
        buy_fee = float(TradingCalcy.calculate_fo_leg_fees(entry_ask_sweep, qty, "BUY", "OPT")["total_friction"])
        # Estimate target exit bid, compute sell fee at target, then refine once (2 fixed-point steps)
        est_exit = max(0.05, entry_ask_sweep + (target_net_rs + buy_fee * 2.2) / max(1, qty))
        sell_fee = float(TradingCalcy.calculate_fo_leg_fees(est_exit, qty, "SELL", "OPT")["total_friction"])
        target_exit_bid = entry_ask_sweep + (target_net_rs + buy_fee + sell_fee) / max(1, qty)
        sell_fee = float(TradingCalcy.calculate_fo_leg_fees(target_exit_bid, qty, "SELL", "OPT")["total_friction"])
        target_exit_bid = entry_ask_sweep + (target_net_rs + buy_fee + sell_fee) / max(1, qty)
        # Required improvement from executable bid sweep (includes entry bid-ask sweep spread + fees + +500)
        req_opt_pts = max(0.5, target_exit_bid - entry_bid_sweep)
        return round(req_opt_pts, 4), round(buy_fee + sell_fee, 2)

    @staticmethod
    def solve_required_futures_move(
        *,
        target_prem_pts: float,
        delta: float,
        gamma: float,
        theta_per_min: float,
        horizon_min: float = 2.5,
    ) -> float:
        """Invert 2nd-order Taylor option expansion conservatively with theta reserve."""
        d_abs = max(0.10, abs(float(delta)))
        g = max(0.0, float(gamma))
        theta_res = max(0.0, abs(float(theta_per_min)) * float(horizon_min))
        need = float(target_prem_pts) + theta_res
        if g > 1e-6:
            disc = d_abs * d_abs + 2.0 * g * need
            dF = (-d_abs + math.sqrt(max(0.0, disc))) / g
            return round(max(1.0, dF), 4)
        return round(max(1.0, need / d_abs), 4)

    def _estimate_greeks(
        self,
        *,
        spot: float,
        strike: float,
        option_type: str,
        mid_price: float,
        ts: float,
        expiry_date: date | None,
    ) -> tuple[float, float, float]:
        if expiry_date is not None:
            exp_dt = datetime(expiry_date.year, expiry_date.month, expiry_date.day, 15, 30, 0, tzinfo=IST)
            t_yr = max(MIN_T, (exp_dt.timestamp() - ts) / SECONDS_PER_YEAR)
        else:
            t_yr = max(MIN_T, (2.0 * 6.25 * 3600.0) / SECONDS_PER_YEAR)

        iv = self.default_iv
        try:
            inv = GreeksCalculator.implied_volatility(
                market_price=mid_price,
                spot=spot,
                strike=strike,
                time_to_expiry_years=t_yr,
                option_type=option_type,
                risk_free_rate=self.risk_free_rate,
            )
            if inv is not None and math.isfinite(inv) and 0.05 <= inv <= 1.80:
                iv = float(inv)
        except (TypeError, ValueError, OverflowError, ArithmeticError):
            pass

        try:
            g = GreeksCalculator.calculate_greeks(
                spot=spot,
                strike=strike,
                time_to_expiry_years=t_yr,
                risk_free_rate=self.risk_free_rate,
                volatility=iv,
                option_type=option_type,
            )
            return abs(float(g.delta)), float(g.gamma), float(g.theta_per_min)
        except (TypeError, ValueError, OverflowError, ArithmeticError):
            fallback_delta = 0.62 if ((option_type == "CE" and spot > strike) or (option_type == "PE" and spot < strike)) else 0.50
            return fallback_delta, 0.0015, -0.05

    def evaluate_strike(
        self,
        *,
        strike_mode: str,
        symbol: str | None,
        option_type: str,
        strike: float,
        features: FlowFeaturesSnapshot,
        opt_tracker: OptionQuoteTracker,
        opt_health_score: float,
        opt_health_reason: str,
        expiry_date: date | None = None,
        use_option_response: bool = True,
    ) -> StrikeCandidateEval:
        def _fail(reason: str, *, age: float = 999.0, bid_l1: float = 0.0, ask_l1: float = 0.0, spread: float = 0.0) -> StrikeCandidateEval:
            return StrikeCandidateEval(
                strike_mode=strike_mode,
                symbol=symbol or "",
                option_type=option_type,
                strike=strike,
                available=False,
                unavailable_reason=reason,
                quote_age_sec=round(age, 3),
                opt_health_score=round(float(opt_health_score), 4),
                opt_health_reason=str(opt_health_reason),
                bid_l1=bid_l1,
                ask_l1=ask_l1,
                spread_pts=spread,
                entry_ask_sweep_65=0.0,
                entry_bid_sweep_65=0.0,
                outlay_rs=0.0,
                rt_fees_rs=0.0,
                l1_ask_qty=0.0,
                l5_ask_qty=0.0,
                delta=0.0,
                gamma=0.0,
                theta_per_min=0.0,
                opt_change_10s=0.0,
                opt_change_30s=0.0,
                opt_change_60s=0.0,
                opt_change_120s=0.0,
                expected_opt_change_30s=0.0,
                option_response_ratio=0.0,
                volume_delta_60s=0.0,
                oi_delta_60s=0.0,
                target_premium_move_pts=0.0,
                required_futures_move_pts=999.0,
                expected_response_speed_pts_per_s=0.0,
                move_feasibility=0.0,
                score=0.0,
            )

        if not symbol:
            return _fail("MISSING_SYMBOL")
        m = opt_tracker.metrics_at(symbol, features.ts)
        if m is None:
            return _fail("NO_OPTION_SNAPSHOTS")
        age = float(m["age_sec"])
        if age > self.max_quote_age_sec:
            return _fail("STALE_OPTION_QUOTE", age=age, bid_l1=m["b0"], ask_l1=m["a0"], spread=m["spread_pts"])
        if float(opt_health_score) < self.min_opt_health:
            return _fail(f"LOW_OPTION_HEALTH_{opt_health_score:.2f}", age=age, bid_l1=m["b0"], ask_l1=m["a0"], spread=m["spread_pts"])
        if float(m["l5_qty"]) < self.qty:
            return _fail("INSUFFICIENT_L5_DEPTH", age=age, bid_l1=m["b0"], ask_l1=m["a0"], spread=m["spread_pts"])

        ask_ex = float(m["ask_ex"])
        bid_ex = float(m["bid_ex"])
        outlay = round(ask_ex * self.qty, 2)
        if outlay > self.capital_limit_rs:
            return _fail("EXCEEDS_CAPITAL_CAP", age=age, bid_l1=m["b0"], ask_l1=m["a0"], spread=m["spread_pts"])

        tgt_pts, rt_fees = self.compute_target_move_and_fees(
            entry_ask_sweep=ask_ex,
            entry_bid_sweep=bid_ex,
            qty=self.qty,
            target_net_rs=self.target_net_rs,
        )
        delta_abs, gamma, theta_min = self._estimate_greeks(
            spot=features.spot_ltp,
            strike=strike,
            option_type=option_type,
            mid_price=float(m["mid"]),
            ts=features.ts,
            expiry_date=expiry_date,
        )
        req_fut = self.solve_required_futures_move(
            target_prem_pts=tgt_pts,
            delta=delta_abs,
            gamma=gamma,
            theta_per_min=theta_min,
        )
        feas = OpportunityRemainingScorer.estimate_move_feasibility(
            required_futures_move_pts=req_fut,
            dte_bucket=features.dte_bucket,
            time_bucket=features.time_bucket,
            realized_range_60s=features.realized_range_60s,
        )

        # Signed delta-adjusted option response vs futures change over active 30s move
        sign = 1.0 if option_type == "CE" else -1.0
        fut_move_30 = sign * features.disp_30s
        if fut_move_30 > 0.5:
            exp_opt_30 = delta_abs * fut_move_30 + 0.5 * gamma * (fut_move_30 * fut_move_30)
            resp_ratio = max(0.0, float(m["chg_30s"]) / max(0.5, exp_opt_30))
        else:
            exp_opt_30 = 0.0
            resp_ratio = 0.75 if float(m["chg_10s"]) >= 0.0 else 0.35

        fut_speed = max(0.10, abs(features.vel_10s), abs(features.vel_5s))
        resp_speed = delta_abs * fut_speed
        spread_pen = max(0.0, (ask_ex - bid_ex) / max(1.0, tgt_pts))

        if feas < self.min_move_feasibility:
            return StrikeCandidateEval(
                strike_mode=strike_mode,
                symbol=symbol,
                option_type=option_type,
                strike=strike,
                available=False,
                unavailable_reason=f"INFEASIBLE_TARGET_MOVE (req={req_fut:.1f}pts, feas={feas:.2f})",
                quote_age_sec=round(age, 3),
                opt_health_score=round(float(opt_health_score), 4),
                opt_health_reason=str(opt_health_reason),
                bid_l1=m["b0"],
                ask_l1=m["a0"],
                spread_pts=round(m["spread_pts"], 4),
                entry_ask_sweep_65=ask_ex,
                entry_bid_sweep_65=bid_ex,
                outlay_rs=outlay,
                rt_fees_rs=rt_fees,
                l1_ask_qty=m["l1_qty"],
                l5_ask_qty=m["l5_qty"],
                delta=round(delta_abs, 4),
                gamma=round(gamma, 6),
                theta_per_min=round(theta_min, 4),
                opt_change_10s=m["chg_10s"],
                opt_change_30s=m["chg_30s"],
                opt_change_60s=m["chg_60s"],
                opt_change_120s=m["chg_120s"],
                expected_opt_change_30s=round(exp_opt_30, 4),
                option_response_ratio=round(resp_ratio, 4),
                volume_delta_60s=m["vol_delta_60s"],
                oi_delta_60s=m["oi_delta_60s"],
                target_premium_move_pts=tgt_pts,
                required_futures_move_pts=req_fut,
                expected_response_speed_pts_per_s=round(resp_speed, 4),
                move_feasibility=feas,
                score=0.0,
            )

        resp_component = min(1.0, resp_ratio) if use_option_response else 0.70
        bias_bonus = 0.03 if strike_mode == self.default_bias else 0.0
        comp_score = max(
            0.0,
            0.42 * feas
            + 0.25 * min(1.0, resp_speed / 0.35)
            + 0.18 * float(opt_health_score)
            + 0.15 * resp_component
            - 0.30 * spread_pen
            + bias_bonus,
        )

        return StrikeCandidateEval(
            strike_mode=strike_mode,
            symbol=symbol,
            option_type=option_type,
            strike=strike,
            available=True,
            unavailable_reason="",
            quote_age_sec=round(age, 3),
            opt_health_score=round(float(opt_health_score), 4),
            opt_health_reason=str(opt_health_reason),
            bid_l1=m["b0"],
            ask_l1=m["a0"],
            spread_pts=round(m["spread_pts"], 4),
            entry_ask_sweep_65=ask_ex,
            entry_bid_sweep_65=bid_ex,
            outlay_rs=outlay,
            rt_fees_rs=rt_fees,
            l1_ask_qty=m["l1_qty"],
            l5_ask_qty=m["l5_qty"],
            delta=round(delta_abs, 4),
            gamma=round(gamma, 6),
            theta_per_min=round(theta_min, 4),
            opt_change_10s=m["chg_10s"],
            opt_change_30s=m["chg_30s"],
            opt_change_60s=m["chg_60s"],
            opt_change_120s=m["chg_120s"],
            expected_opt_change_30s=round(exp_opt_30, 4),
            option_response_ratio=round(resp_ratio, 4),
            volume_delta_60s=m["vol_delta_60s"],
            oi_delta_60s=m["oi_delta_60s"],
            target_premium_move_pts=tgt_pts,
            required_futures_move_pts=req_fut,
            expected_response_speed_pts_per_s=round(resp_speed, 4),
            move_feasibility=feas,
            score=round(comp_score, 4),
        )

    def select_best(
        self,
        *,
        atm_eval: StrikeCandidateEval | None,
        itm1_eval: StrikeCandidateEval | None,
    ) -> tuple[StrikeCandidateEval | None, str]:
        """Pick highest executable opportunity score between ATM and ITM_1, or reject both."""
        cands = [e for e in (itm1_eval, atm_eval) if e is not None and e.available]
        if not cands:
            reasons = []
            if itm1_eval is not None:
                reasons.append(f"ITM_1:{itm1_eval.unavailable_reason}")
            if atm_eval is not None:
                reasons.append(f"ATM:{atm_eval.unavailable_reason}")
            return None, "BOTH_STRIKES_UNAVAILABLE_OR_INFEASIBLE(" + ";".join(reasons) + ")"
        cands.sort(key=lambda e: (e.score, e.move_feasibility, -e.required_futures_move_pts), reverse=True)
        winner = cands[0]
        if len(cands) == 1:
            loser = atm_eval if winner.strike_mode == "ITM_1" else itm1_eval
            why = f"FALLBACK_ONLY_VALID ({loser.strike_mode if loser else 'ALT'} unavailable: {loser.unavailable_reason if loser else 'NONE'})"
        else:
            why = f"COMPARATIVE_WIN(score={winner.score:.3f}, req_fut={winner.required_futures_move_pts:.1f}pts, feas={winner.move_feasibility:.2f})"
        return winner, why
