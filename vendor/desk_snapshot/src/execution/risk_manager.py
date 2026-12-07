from __future__ import annotations

import datetime
import logging
import math
from dataclasses import dataclass
from typing import Any, Tuple
from src.core.config import (
    ADAPTIVE_TARGET_ENABLED,
    DAILY_MAX_LOSS,
    OPTIONS_MAX_CAPITAL_PER_TRADE,
    OPTIONS_MAX_LOTS,
    OPTIONS_MAX_RISK_PER_TRADE,
    PAPER_RISK_PROFILE,
    TRADING_MODE,
    get_risk_profile,
)
from src.math.trading_calcy import TradingCalcy

logger = logging.getLogger(__name__)

@dataclass
class RiskDecision:
    approved: bool
    quantity: int = 0
    reason: str = ""
    risk_amount: float = 0.0
    effective_entry: float = 0.0
    sl: float = 0.0
    target: float = 0.0

class RiskManager:
    """Ultra-fast, pure MIS Scalping risk manager."""

    def __init__(self):
        pass

    def check_daily_circuit_breaker(self, current_net_pnl: float = 0.0) -> Tuple[bool, str]:
        """Sovereign Daily Capital Shield: Prevents revenge trading."""
        profile = get_risk_profile(TRADING_MODE)
        capital = float(profile["deployable_capital"])
        max_loss_pct = float(profile["daily_drawdown_lockout_pct"]) * 100.0
        pct_loss_rupees = capital * (max_loss_pct / 100.0)
        max_loss_rupees = min(pct_loss_rupees, DAILY_MAX_LOSS) if DAILY_MAX_LOSS > 0 else pct_loss_rupees
        if current_net_pnl <= -max_loss_rupees:
            reason = f"🚨 REVENGE TRADING LOCKOUT: Daily Circuit Breaker Tripped! Today's net loss (₹{current_net_pnl:,.2f}) exceeds the daily drawdown limit (₹{-max_loss_rupees:,.2f}). Halting all new entries for today."
            return True, reason
        return False, ""

    @staticmethod
    def _validated_execution_depth(depth: Any) -> tuple[dict[str, Any] | None, str | None]:
        """Validate a complete executable book and return its inside market.

        Option execution plans must apply identical strict depth checks.
        In particular, do not silently discard
        malformed levels: a partial book cannot establish a safe whole-lot
        liquidity limit.
        """
        if depth is None:
            return None, "Invalid depth: market depth unavailable"
        if not isinstance(depth, dict):
            return None, "Invalid depth: depth must be a mapping"

        bids = depth.get("buy")
        asks = depth.get("sell")
        if not isinstance(bids, list) or not isinstance(asks, list) or len(bids) == 0 or len(asks) == 0:
            return None, "Invalid depth: both buy and sell book levels required"

        for side_name, levels in (("buy", bids), ("sell", asks)):
            previous_price = None
            for lvl in levels:
                if not isinstance(lvl, dict):
                    return None, f"Invalid depth: malformed {side_name} level (not a dict)"
                price = lvl.get("price")
                quantity = lvl.get("quantity")
                if isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0.0:
                    return None, f"Invalid depth: non-positive, non-finite, or boolean price in {side_name} book"
                if isinstance(quantity, bool) or not isinstance(quantity, (int, float)) or not math.isfinite(quantity) or quantity < 0.0:
                    return None, f"Invalid depth: negative, non-finite, or boolean quantity in {side_name} book"
                price_float = float(price)
                if previous_price is not None:
                    if side_name == "buy" and price_float >= previous_price:
                        return None, "Invalid depth: buy levels must be strictly descending"
                    if side_name == "sell" and price_float <= previous_price:
                        return None, "Invalid depth: sell levels must be strictly ascending"
                previous_price = price_float

        best_bid = float(bids[0]["price"])
        best_ask = float(asks[0]["price"])
        if best_ask <= best_bid:
            return None, f"Invalid depth: crossed book (best_ask {best_ask} <= best_bid {best_bid})"

        return {
            "bids": bids,
            "asks": asks,
            "best_bid": best_bid,
            "best_ask": best_ask,
            "spread": best_ask - best_bid,
        }, None

    def evaluate(
        self,
        ticker: str,
        entry: float,
        atr: float,
        direction: str,
        current_open_positions: int = 0,
        current_net_pnl: float = 0.0,
        depth: dict = None,
        lot_size: int = 1,
        instrument_type: str = "OPT",
        today_trade_count: int = 0,
        use_adaptive_target: bool = False,
        calibration_context: dict | None = None,
    ) -> RiskDecision:
        """Run pure scalping risk gates (exposure, sizing)"""

        if isinstance(entry, bool) or isinstance(atr, bool) or isinstance(lot_size, bool):
            return RiskDecision(False, reason="Invalid market inputs: boolean values rejected.")

        try:
            entry = float(entry)
            atr = float(atr)
        except (TypeError, ValueError, OverflowError):
            return RiskDecision(False, reason="Invalid market inputs: entry and ATR must be finite and positive.")

        if not math.isfinite(entry) or entry <= 0 or not math.isfinite(atr) or atr <= 0:
            return RiskDecision(False, reason="Invalid market inputs: entry and ATR must be finite and positive.")

        direction = str(direction).upper()
        if direction not in {"BUY", "SELL"}:
            return RiskDecision(False, reason="Invalid direction: expected BUY or SELL.")

        instrument_type = str(instrument_type).upper()
        if instrument_type in {"EQ", "EQUITY", "CASH"}:
            return RiskDecision(False, reason="REJECTED_NON_OPTION_INSTRUMENT: Full-Spectrum Moneyness Option Engine strictly rejects cash equity.")
        if instrument_type not in {"OPT", "FUT"}:
            return RiskDecision(False, reason=f"Invalid instrument type: {instrument_type}")
        if instrument_type != "OPT":
            return RiskDecision(False, reason="REJECTED_NON_OPTION_INSTRUMENT: Full-Spectrum Moneyness Option Engine strictly allows only OPT.")



        try:
            parsed_lot_size = int(lot_size)
        except (TypeError, ValueError, OverflowError):
            return RiskDecision(False, reason="Invalid lot size: expected a positive integer.")
        if parsed_lot_size <= 0 or parsed_lot_size != lot_size:
            return RiskDecision(False, reason="Invalid lot size: expected a positive integer.")
        lot_size = parsed_lot_size

        profile = get_risk_profile(TRADING_MODE)
        capital = float(profile["deployable_capital"])
        max_open_positions = int(profile["max_open_positions"])

        # 1. Portfolio Heat Guard
        if current_open_positions >= max_open_positions:
            return RiskDecision(False, reason=f"Portfolio Heat: {current_open_positions} open trades. Max capacity ({max_open_positions}).")

        # 1.5 Daily Trade Cap Guard (Active only when capped < 9000)
        max_daily_trades = int(profile.get("max_daily_trades", 9999))
        if 0 < max_daily_trades < 9000 and today_trade_count >= max_daily_trades:
            return RiskDecision(False, reason=f"Daily Trade Cap: {today_trade_count} trades executed today (max {max_daily_trades}). Halting new entries.")

        # 2. Daily Drawdown Kill Switch
        cb_tripped, cb_reason = self.check_daily_circuit_breaker(current_net_pnl)
        if cb_tripped:
            return RiskDecision(False, reason=cb_reason)

        # Calculate pure technical SL based on ATR to establish initial position size
        if direction == "BUY":
            technical_sl = entry - 1.0 * atr
        else:
            technical_sl = entry + 1.0 * atr

        # 3. Position Sizing
        start_risk_pct = float(profile["starting_risk_pct"])
        qty = TradingCalcy.calculate_position_size(
            capital=capital,
            risk_pct=start_risk_pct,
            entry_price=entry,
            stop_loss=technical_sl,
            direction=direction,
            lot_size=lot_size
        )
        
        # Cap qty by single position notional limit
        max_single_notional = capital * float(profile["max_single_position_exposure_pct"])
        if (qty * entry) > max_single_notional:
            qty = int(max_single_notional / entry)
        
        # 3.4 Depth Validation (Fail-Closed)
        book, depth_reason = self._validated_execution_depth(depth)
        if book is None:
            return RiskDecision(False, reason=depth_reason or "Invalid depth")
        bids = book["bids"]
        asks = book["asks"]
        best_bid = float(book["best_bid"])
        best_ask = float(book["best_ask"])
        validated_spread = float(book["spread"])
        tick_size = TradingCalcy.get_tick_size(entry, instrument_type="OPT")

        # 3.5 Liquidity Participation Limit (Q <= 0.2 * depth)
        exec_side_levels = asks if direction == "BUY" else bids
        total_qty_available = sum(float(lvl["quantity"]) for lvl in exec_side_levels[:5])
        max_liquidity_qty = int(total_qty_available * 0.2)

        # 3.6 Direction-aware entry adverse movement & future exit reserves
        # s_future = max(tick_size, 0.5 * validated_spread)
        s_future = max(tick_size, 0.5 * validated_spread)
        if direction == "BUY":
            adverse_entry = max(tick_size, best_ask - entry, 0.5 * validated_spread)
        else:
            adverse_entry = max(tick_size, entry - best_bid, 0.5 * validated_spread)
        adverse_target = s_future
        adverse_stop = s_future

        # Technical risk-based sizing upper bound
        start_risk_pct = float(profile["starting_risk_pct"])
        max_risk_rupees = capital * start_risk_pct
        max_single_notional = capital * float(profile["max_single_position_exposure_pct"])


        technical_stop_dist = abs(entry - technical_sl)
        effective_stop_per_unit = technical_stop_dist + adverse_entry + adverse_stop
        q_risk = int(max_risk_rupees / effective_stop_per_unit) if effective_stop_per_unit > 0 else 0
        q_notional = int(max_single_notional / entry)
        q_depth = max_liquidity_qty

        q_max = min(q_risk, q_notional, q_depth)
        if lot_size > 1:
            q_max = (q_max // lot_size) * lot_size

        if q_max <= 0:
            return RiskDecision(False, reason="Sizing: Qty zero after liquidity/exposure/lot-size caps.")

        # 3.7 Descending Quantity Frontier Search
        target_ratio = float(profile["min_reward_to_fee_ratio"])
        min_rr = float(profile["min_reward_risk_ratio"])
        min_notional = 5000.0

        best_candidate_metrics = None
        best_net_rr = 0.0
        best_q = 0
        friction_trap_reason = None
        friction_viability_failed = False
        fee_ratio_failed_info = None

        # Search frontier from q_max down to lot_size in steps of lot_size
        for q in range(q_max, 0, -lot_size):
            notional_value = q * entry
            if notional_value < min_notional:
                break

            sl, target = TradingCalcy.calculate_safe_entry_stops(
                entry_price=entry,
                direction=direction,
                atr=atr,
                qty=q,
                target_ratio=target_ratio,
                tick_size=tick_size,
                instrument_type=instrument_type,
            )

            actual_target_dist = abs(target - entry)
            if actual_target_dist > 5.0 * atr:
                if friction_trap_reason is None:
                    friction_trap_reason = f"REJECTED_FRICTION_TRAP: Target requires {actual_target_dist:.2f} move (> 5.0*ATR {5.0 * atr:.2f})"
                continue

            exec_breakdown = TradingCalcy.calculate_executable_risk_reward(
                entry_price=entry,
                stop_loss=sl,
                target_price=target,
                qty=q,
                direction=direction,
                instrument_type=instrument_type,
                adverse_entry=adverse_entry,
                adverse_target=adverse_target,
                adverse_stop=adverse_stop,
            )

            # Directive #004/005: Adaptive Target Expansion seam
            if ADAPTIVE_TARGET_ENABLED or use_adaptive_target:
                adaptive_res, adaptive_status = TradingCalcy.choose_adaptive_target(
                    entry=entry,
                    stop=sl,
                    atr=atr,
                    direction=direction,
                    qty=q,
                    instrument_type=instrument_type,
                    tick_size=tick_size,
                    adverse_entry=adverse_entry,
                    adverse_target=adverse_target,
                    adverse_stop=adverse_stop,
                    uncertainty_target=0.0,
                    uncertainty_stop=0.0,
                    calibration_context=calibration_context,
                    fee_ratio=float(profile["min_reward_to_fee_ratio"]),
                )
                if adaptive_res is not None:
                    target, actual_target_dist, exec_breakdown = adaptive_res
                    if actual_target_dist > 5.0 * atr:
                        continue

            L_exec = exec_breakdown["net_risk"]
            R_exec = exec_breakdown["net_reward"]
            rr_val = exec_breakdown["net_rr"]

            if rr_val > best_net_rr:
                best_net_rr = rr_val
                best_q = q
                best_candidate_metrics = exec_breakdown

            # Gate checks for candidate q:
            # 1. Budget gate: L_exec <= max_risk_rupees
            if L_exec > max_risk_rupees:
                continue

            # 2. Net reward gate: R_exec > 0
            if R_exec <= 0.0:
                continue

            # 3. Executable RR gate: rr_val >= min_rr
            if rr_val < min_rr:
                continue

            # 4. Executable Reward-to-Fee Ratio Gate (net_reward >= min_reward_to_fee_ratio * target_fees)
            min_fee_ratio = float(profile["min_reward_to_fee_ratio"])
            target_fees = float(exec_breakdown["target_fees"])
            if R_exec < min_fee_ratio * target_fees:
                if fee_ratio_failed_info is None:
                    fee_ratio_failed_info = (q, R_exec, target_fees, min_fee_ratio)
                continue

            # 5. Fee viability gate
            is_viable = TradingCalcy.check_fee_viability_gate(
                entry_price=entry,
                target_price=target,
                qty=q,
                instrument_type=instrument_type,
                direction=direction,
                spread=validated_spread,
            )
            if not is_viable:
                friction_viability_failed = True
                continue

            # Candidate q passed all constraints!
            return RiskDecision(
                approved=True,
                quantity=q,
                reason=f"Approved by RiskManager (frontier q={q}/{q_max})",
                risk_amount=L_exec,
                effective_entry=entry,
                sl=sl,
                target=target,
            )

        if fee_ratio_failed_info is not None and best_net_rr >= min_rr:
            failed_q, failed_r, failed_ft, failed_ratio = fee_ratio_failed_info
            actual_ratio = failed_r / failed_ft if failed_ft > 0 else 0.0
            return RiskDecision(
                False,
                reason=(
                    f"REJECTED_EXECUTABLE_FEE_RATIO: q={failed_q}, net_reward={failed_r:.2f}, "
                    f"target_fees={failed_ft:.2f}, required_ratio={failed_ratio:.1f}x (actual {actual_ratio:.2f}x)"
                ),
            )

        if friction_viability_failed:
            return RiskDecision(False, reason="REJECTED_FRICTION")

        if friction_trap_reason is not None and best_q == 0:
            return RiskDecision(False, reason=friction_trap_reason)

        # No candidate passed the frontier
        if best_candidate_metrics is not None and best_q > 0:
            return RiskDecision(
                False,
                reason=(
                    f"Risk-Reward: Net R:R {best_net_rr:.2f} is below min {min_rr} "
                    f"(REJECTED_EXECUTABLE_RR: q_max={q_max}, best_q={best_q}, best_net_rr={best_net_rr:.2f}, "
                    f"net_reward={best_candidate_metrics['net_reward']:.2f}, net_risk={best_candidate_metrics['net_risk']:.2f}, "
                    f"target_fees={best_candidate_metrics['target_fees']:.2f}, stop_fees={best_candidate_metrics['stop_fees']:.2f})"
                ),
            )
        else:
            return RiskDecision(
                False,
                reason=(
                    f"Risk-Reward: Net R:R 0.00 is below min {min_rr} "
                    f"(REJECTED_EXECUTABLE_RR: q_max={q_max}, best_q=0, best_net_rr=0.00, "
                    f"net_reward=0.00, net_risk=0.00, target_fees=0.00, stop_fees=0.00)"
                ),
            )

    def evaluate_option_plan(
        self,
        *,
        ticker: str,
        entry: float,
        stop_loss: float,
        target: float,
        quantity: int,
        lot_size: int,
        direction: str,
        current_open_positions: int = 0,
        current_net_pnl: float = 0.0,
        depth: dict | None = None,
        today_trade_count: int = 0,
        open_executable_risk: float = 0.0,
    ) -> RiskDecision:
        """Independently validate a shadow-approved long-option execution plan.

        The option shadow engine projects a premium stop and target from the
        underlying move.  Replacing those values with the index ATR in the
        generic sizing path can turn a valid one-lot plan into a zero quantity.
        This method keeps the plan immutable, but independently rechecks its
        geometry, whole-lot limits, current full book, executable friction,
        portfolio heat, aggregate risk, and risk budget.
        """
        raw_values = (
            entry,
            stop_loss,
            target,
            quantity,
            lot_size,
            current_open_positions,
            current_net_pnl,
            today_trade_count,
            open_executable_risk,
        )
        if any(isinstance(value, bool) for value in raw_values):
            return RiskDecision(False, reason="Invalid option plan: boolean values rejected.")

        try:
            entry = float(entry)
            stop_loss = float(stop_loss)
            target = float(target)
            quantity_value = float(quantity)
            lot_size_value = float(lot_size)
            open_positions_value = float(current_open_positions)
            net_pnl_value = float(current_net_pnl)
            trade_count_value = float(today_trade_count)
            open_risk_value = float(open_executable_risk)
        except (TypeError, ValueError, OverflowError):
            return RiskDecision(False, reason="Invalid option plan: non-numeric value.")

        if not all(
            math.isfinite(value)
            for value in (
                entry,
                stop_loss,
                target,
                quantity_value,
                lot_size_value,
                open_positions_value,
                net_pnl_value,
                trade_count_value,
                open_risk_value,
            )
        ) or open_risk_value < 0.0:
            return RiskDecision(False, reason="Invalid option plan: non-finite value.")
        if (
            quantity_value <= 0.0
            or lot_size_value <= 0.0
            or open_positions_value < 0.0
            or trade_count_value < 0.0
            or not quantity_value.is_integer()
            or not lot_size_value.is_integer()
            or not open_positions_value.is_integer()
            or not trade_count_value.is_integer()
        ):
            return RiskDecision(False, reason="Invalid option plan: quantities must be positive whole values.")

        quantity = int(quantity_value)
        lot_size = int(lot_size_value)
        current_open_positions = int(open_positions_value)
        today_trade_count = int(trade_count_value)

        direction = str(direction).upper()
        # This desk buys CE or PE premium only.  Short option plans need a
        # separate margin and assignment-risk model and therefore fail closed.
        if direction != "BUY":
            return RiskDecision(False, reason="Invalid option plan: only long-premium BUY plans are supported.")
        if not (entry > 0.0 and stop_loss > 0.0 and target > 0.0 and stop_loss < entry < target):
            return RiskDecision(False, reason="Invalid option plan: expected stop < entry < target.")
        if quantity % lot_size != 0:
            return RiskDecision(False, reason="Invalid option plan: quantity is not whole-lot aligned.")

        # Hard cap: reject anything over OPTIONS_MAX_LOTS regardless of session state.
        max_option_quantity = lot_size * OPTIONS_MAX_LOTS
        if quantity > max_option_quantity:
            return RiskDecision(
                False,
                reason=(
                    f"Option lot cap: requested {quantity} exceeds "
                    f"{OPTIONS_MAX_LOTS} lot(s) / {max_option_quantity} units."
                ),
            )

        profile = get_risk_profile(TRADING_MODE)
        capital = float(profile["deployable_capital"])

        # Capital preservation drawdown governor & Dynamic Conviction Sizing:
        # Full campaign sizing (up to OPTIONS_MAX_LOTS, e.g. 2-3 lots) is authorized
        # during normal trading ONLY when supported by high Net R:R conviction.
        # Sizing is strictly clamped to 1 lot whenever session net PnL is negative (drawdown),
        # preventing compounding losses on cheaper options.
        current_lots = quantity // lot_size if lot_size > 0 else 0
        max_allowed_lots = OPTIONS_MAX_LOTS
        pct_loss_rupees_check = capital * float(profile.get("daily_drawdown_lockout_pct", 0.08))
        daily_loss_budget_check = min(pct_loss_rupees_check, DAILY_MAX_LOSS) if DAILY_MAX_LOSS > 0 else pct_loss_rupees_check
        realized_loss_check = max(0.0, -net_pnl_value)

        if daily_loss_budget_check > 0.0 and realized_loss_check >= 0.50 * daily_loss_budget_check:
            max_allowed_lots = 1

        if current_lots > max_allowed_lots:
            quantity = max_allowed_lots * lot_size

        max_single_notional = capital * float(profile["max_single_position_exposure_pct"])
        max_allowed_outlay = min(max_single_notional, OPTIONS_MAX_CAPITAL_PER_TRADE)

        premium_outlay = entry * quantity
        if premium_outlay > max_allowed_outlay:
            cost_per_lot = entry * lot_size
            fitted_lots = int(max_allowed_outlay // cost_per_lot) if cost_per_lot > 0 else 0
            if fitted_lots >= 1:
                quantity = fitted_lots * lot_size
                premium_outlay = entry * quantity
            else:
                return RiskDecision(
                    False,
                    reason=(
                        f"Single-position exposure: ₹{premium_outlay:.2f} exceeds "
                        f"₹{max_allowed_outlay:.2f} (1 lot costs ₹{cost_per_lot:.2f})."
                    ),
                )
        max_open_positions = int(profile["max_open_positions"])
        if current_open_positions >= max_open_positions:
            return RiskDecision(
                False,
                reason=f"Portfolio Heat: {current_open_positions} open trades. Max capacity ({max_open_positions}).",
            )
        max_daily_trades = int(profile.get("max_daily_trades", 9999))
        if 0 < max_daily_trades < 9000 and today_trade_count >= max_daily_trades:
            return RiskDecision(
                False,
                reason=f"Daily Trade Cap: {today_trade_count} trades executed today (max {max_daily_trades}). Halting new entries.",
            )
        cb_tripped, cb_reason = self.check_daily_circuit_breaker(net_pnl_value)
        if cb_tripped:
            return RiskDecision(False, reason=cb_reason)

        book, depth_reason = self._validated_execution_depth(depth)
        if book is None:
            return RiskDecision(False, reason=depth_reason or "Invalid depth")
        bids = book["bids"]
        asks = book["asks"]
        spread = float(book["spread"])

        # A long premium trade needs liquidity at both entry (asks) and exit
        # (bids). Limit participation to 20% of the five visible levels on
        # the weaker side; this is deliberately stricter than the shadow's
        # inside-quote sizing and uses the full contract book received here.
        entry_available = sum(float(level["quantity"]) for level in asks[:5])
        exit_available = sum(float(level["quantity"]) for level in bids[:5])
        available_liquidity = min(entry_available, exit_available)
        if available_liquidity < quantity:
            return RiskDecision(
                False,
                reason=(
                    f"Option liquidity cap: requested {quantity} exceeds "
                    f"executable two-sided depth ({int(available_liquidity)})."
                ),
            )
        # Depth buffer requirement (F-004): book must have at least 2 full lots of two-sided depth
        # so that a single-lot trade does not consume more than 50% of the visible market.
        if available_liquidity < 2 * lot_size:
            return RiskDecision(
                False,
                reason=(
                    f"Option liquidity buffer: available two-sided depth ({int(available_liquidity)}) "
                    f"is below required 2-lot buffer ({2 * lot_size}). Book is too shallow."
                ),
            )
        max_liquidity_quantity = max(lot_size, int(available_liquidity * 0.2))
        if quantity > max_liquidity_quantity:
            return RiskDecision(
                False,
                reason=(
                    f"Option liquidity cap: requested {quantity} exceeds "
                    f"20% of executable two-sided depth ({max_liquidity_quantity})."
                ),
            )

        tick_size = TradingCalcy.get_tick_size(entry, instrument_type="OPT")
        if not math.isfinite(tick_size) or tick_size <= 0.0:
            return RiskDecision(False, reason="Invalid option plan: tick size unavailable.")
        if not math.isclose(entry / tick_size, round(entry / tick_size), rel_tol=1e-12, abs_tol=1e-9):
            return RiskDecision(False, reason="Invalid option plan: entry is not tick aligned.")

        # ``entry`` is already the shadow's ask-plus-one-tick worst-case fill.
        # Reserve a full current spread plus one tick for either exit, matching
        # the shadow engine's target/stop executable-exit construction without
        # double-counting an entry buffer.
        exit_reserve = spread + tick_size
        executable = TradingCalcy.calculate_executable_risk_reward(
            entry_price=entry,
            stop_loss=stop_loss,
            target_price=target,
            qty=quantity,
            direction="BUY",
            instrument_type="OPT",
            adverse_entry=0.0,
            adverse_target=exit_reserve,
            adverse_stop=exit_reserve,
        )
        net_risk = float(executable["net_risk"])
        net_reward = float(executable["net_reward"])
        net_rr = float(executable["net_rr"])
        # For options, risk is bounded by OPTIONS_MAX_RISK_PER_TRADE, but cannot
        # exceed the hard invariant cap of 5% of deployable capital.
        hard_cap = capital * 0.05
        max_risk_rupees = min(hard_cap, float(OPTIONS_MAX_RISK_PER_TRADE))
        if net_risk <= 0.0 or net_risk > max_risk_rupees:
            return RiskDecision(
                False,
                reason=(
                    f"Option risk budget: executable risk ₹{net_risk:.2f} "
                    f"outside (0, ₹{max_risk_rupees:.2f}]."
                ),
            )

        # Daily Loss Headroom: realised drawdown, reservations on open positions,
        # and this candidate's executable risk must all fit below the lockout.
        # Checking only open reservations lets a new trade breach the cap after
        # earlier losses have consumed most of the daily budget.
        max_loss_pct = float(profile.get("daily_drawdown_lockout_pct", 0.06)) * 100.0
        pct_loss_rupees = capital * (max_loss_pct / 100.0)
        daily_loss_budget = min(pct_loss_rupees, DAILY_MAX_LOSS) if DAILY_MAX_LOSS > 0 else pct_loss_rupees
        realized_loss = max(0.0, -net_pnl_value)
        committed_loss = realized_loss + open_risk_value + net_risk
        if committed_loss > daily_loss_budget:
            return RiskDecision(
                False,
                reason=(
                    f"Daily loss headroom: realized loss ₹{realized_loss:.2f} + existing open risk "
                    f"₹{open_risk_value:.2f} + candidate ₹{net_risk:.2f} exceeds daily loss budget "
                    f"₹{daily_loss_budget:.2f}."
                ),
            )

        if net_reward <= 0.0:
            return RiskDecision(False, reason="REJECTED_OPTION_NEGATIVE_EXECUTABLE_REWARD")

        min_rr = float(profile["min_reward_risk_ratio"])
        if net_rr < min_rr:
            return RiskDecision(
                False,
                reason=(
                    f"Risk-Reward: Option executable Net R:R {net_rr:.2f} "
                    f"is below min {min_rr:.2f}."
                ),
            )

        target_fees = float(executable["target_fees"])
        min_fee_ratio = float(profile["min_reward_to_fee_ratio"])
        if net_reward < min_fee_ratio * target_fees:
            return RiskDecision(
                False,
                reason=(
                    f"REJECTED_EXECUTABLE_FEE_RATIO: option net_reward={net_reward:.2f}, "
                    f"target_fees={target_fees:.2f}, required_ratio={min_fee_ratio:.1f}x"
                ),
            )
        if not TradingCalcy.check_fee_viability_gate(
            entry_price=entry,
            target_price=target,
            qty=quantity,
            instrument_type="OPT",
            direction="BUY",
            spread=spread,
        ):
            return RiskDecision(False, reason="REJECTED_FRICTION")

        return RiskDecision(
            approved=True,
            quantity=quantity,
            reason=f"Approved option plan (q={quantity}, net_rr={net_rr:.2f})",
            risk_amount=net_risk,
            effective_entry=entry,
            sl=stop_loss,
            target=target,
        )
