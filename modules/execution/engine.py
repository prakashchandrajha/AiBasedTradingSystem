"""modules.execution.engine — Synthetic Spot-Triggered Execution & Ratchet Lifecycle Engine.

Gates 4 & 5 of Capital Hopper AI Trading System:
Gate 4: Synthetic Spot-Triggered Order Placement:
- Bypasses option-wick stop hunts by evaluating entry trigger strictly on underlying spot price barriers:
  - CE: live_spot >= spot_ceiling
  - PE: live_spot <= spot_floor
- Enforces slippage threshold: live_option_ask <= authorized_limit_price (ask + 1 tick).

Gate 5: Profit Ratchet & Partial Exit Lifecycle:
- Multi-tier dynamic profit ratchet:
  - +15% Gain: Locks Stop Loss to Breakeven (0% downside risk).
  - +25% Gain: Books 50% pro-rata profit and trails remaining stop loss to +15%.
  - +35% Gain: Liquidates remaining 50% position for full profit capture.
  - Initial Risk Limit: Hard stop loss at -10% to -15% on premium, or spot barrier violation.

Physical Delivery Guard (SEBI E-4 Rule):
- Enforces mandatory exit 4 trading days prior to monthly expiry (E-4) for single-stock F&O options
  to eliminate physical delivery margin spikes (100% of contract value).
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timedelta
import logging
import math
from typing import Any, Dict, List, Optional, Tuple, Union
from zoneinfo import ZoneInfo

logger = logging.getLogger("ModuleExecution")
IST = ZoneInfo("Asia/Kolkata")


def round_nse_tick(price: float, tick: float = 0.05) -> float:
    """Rounds an option premium to the nearest NSE ₹0.05 tick."""
    if price <= 0:
        return 0.05
    return max(0.05, round(round(price / tick) * tick, 2))


@dataclass
class SyntheticOrderPlan:
    """Represents a validated synthetic spot trigger execution plan."""
    underlying: str
    target_contract: str
    option_type: str             # CE or PE
    spot_trigger_price: float    # Spot ceiling for CE, Spot floor for PE
    spot_stop_loss: float
    lot_size: int
    lots: int
    quantity: int
    reference_ask: float
    authorized_limit_price: float
    stop_loss_option: float
    target_option: float
    stt_hurdle_pts: float
    expiry_date: str
    created_at: str = field(default_factory=lambda: datetime.now(IST).isoformat())

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class RatchetEvaluationResult:
    """Decision output of the Gate 5 dynamic profit ratchet."""
    action: str                  # NONE, TRAIL_SL, PARTIAL_BOOK, EXIT
    reason: str
    current_gain_pct: float
    exit_lots: Optional[int] = None
    new_sl: Optional[float] = None
    is_terminal: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DeliveryProtectionResult:
    """Output of SEBI physical delivery calendar protection check."""
    is_safe: bool
    trading_days_to_expiry: int
    action_required: str         # NONE, FORCE_EXIT, BLOCK_ENTRY
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class ExecutionEngine:
    """
    Gates 4 & 5 Execution Engine:
    Handles spot-triggered fills, dynamic profit ratchets, delivery protection, and broker routing.
    """

    DEFAULT_INDEX_SYMBOLS = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY"}

    def __init__(
        self,
        broker: Optional[Any] = None,
        tier1_trail_pct: float = 0.15,      # +15% gain -> SL to Breakeven
        tier2_book_pct: float = 0.25,       # +25% gain -> Book 50%, trail to +15%
        tier3_exit_pct: float = 0.35,       # +35% gain -> Full exit
        max_loss_pct: float = 0.15,         # -15% max initial stop loss
        delivery_cutoff_days: int = 4,      # E-4 delivery cutoff
    ) -> None:
        self.broker = broker
        self.tier1_trail_pct = float(tier1_trail_pct)
        self.tier2_book_pct = float(tier2_book_pct)
        self.tier3_exit_pct = float(tier3_exit_pct)
        self.max_loss_pct = float(max_loss_pct)
        self.delivery_cutoff_days = int(delivery_cutoff_days)

    # -------------------------------------------------------------------------
    # Gate 4: Synthetic Spot-Trigger Evaluation
    # -------------------------------------------------------------------------
    def evaluate_synthetic_trigger(
        self,
        plan: SyntheticOrderPlan,
        live_spot_tick: float,
        live_option_ask: float,
        clock: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Evaluates underlying spot tick against synthetic barriers.
        If triggered and slippage guard holds, executes order via broker.
        """
        is_triggered = False
        dir_clean = plan.option_type.upper().strip()

        if dir_clean == "CE":
            if live_spot_tick >= plan.spot_trigger_price:
                is_triggered = True
        elif dir_clean == "PE":
            if live_spot_tick <= plan.spot_trigger_price:
                is_triggered = True

        if not is_triggered:
            return None

        # Slippage guard: option ask must not blow past authorized limit price
        if live_option_ask > plan.authorized_limit_price:
            logger.warning(
                "Trigger aborted on %s %s: live ask ₹%.2f exceeded limit ₹%.2f",
                plan.underlying,
                plan.target_contract,
                live_option_ask,
                plan.authorized_limit_price,
            )
            return None

        if not self.broker:
            # Simulated trigger fill dictionary
            return {
                "status": "TRIGGERED",
                "symbol": plan.underlying,
                "contract": plan.target_contract,
                "direction": plan.option_type,
                "spot_trigger_px": live_spot_tick,
                "exec_px": live_option_ask,
                "lots": plan.lots,
                "lot_size": plan.lot_size,
                "quantity": plan.quantity,
                "sl": plan.stop_loss_option,
                "target": plan.target_option,
            }

        fill_px = min(live_option_ask, plan.authorized_limit_price)
        res = self.broker.execute_entry(
            symbol=plan.underlying,
            direction=plan.option_type,
            contract=plan.target_contract,
            lots=plan.lots,
            lot_size=plan.lot_size,
            exec_px=fill_px,
            sl=plan.stop_loss_option,
            target=plan.target_option,
            thesis=f"Synthetic Spot Trigger (Spot {live_spot_tick} vs barrier {plan.spot_trigger_price})",
            clock=clock or {"hour": 9, "minute": 20},
            max_risk=float(plan.stop_loss_option * plan.quantity),
            ticket=float(fill_px * plan.quantity),
            spot_stop_loss=plan.spot_stop_loss,
        )
        return res

    # -------------------------------------------------------------------------
    # Gate 5: Dynamic Profit Ratchet & Position Lifecycle
    # -------------------------------------------------------------------------
    def evaluate_ratchet(
        self,
        trade: Dict[str, Any],
        live_mark: float,
        live_spot: Optional[float] = None,
    ) -> RatchetEvaluationResult:
        """
        Manages the lifecycle of an open position with monotonic profit trailing:
        - Gain >= +35%: Full exit
        - Gain >= +25%: Partial book 50%, trail remaining SL to +15%
        - Gain >= +15%: Trail SL to Breakeven
        - Mark <= SL or Spot violates spot_stop_loss: Emergency exit
        """
        entry_px = float(trade.get("entry_price") or trade.get("exec_px") or 0.0)
        if entry_px <= 0 or live_mark <= 0:
            return RatchetEvaluationResult(action="NONE", reason="INVALID_PRICES", current_gain_pct=0.0)

        current_sl = float(trade.get("stop_loss") or trade.get("sl") or 0.0)
        remaining_lots = int(trade.get("remaining_lots") or trade.get("lots") or 1)
        direction = str(trade.get("direction") or "CE").upper()
        spot_sl = trade.get("spot_stop_loss")

        gain_pct = (live_mark - entry_px) / entry_px

        # 1. Spot Stop Loss Violation Check
        if live_spot is not None and spot_sl is not None:
            spot_sl_val = float(spot_sl)
            if direction == "CE" and live_spot <= spot_sl_val:
                return RatchetEvaluationResult(
                    action="EXIT",
                    reason=f"SPOT_STOP_LOSS_HIT: Spot {live_spot} breached ceiling SL {spot_sl_val}",
                    current_gain_pct=gain_pct,
                    exit_lots=remaining_lots,
                    is_terminal=True,
                )
            elif direction == "PE" and live_spot >= spot_sl_val:
                return RatchetEvaluationResult(
                    action="EXIT",
                    reason=f"SPOT_STOP_LOSS_HIT: Spot {live_spot} breached floor SL {spot_sl_val}",
                    current_gain_pct=gain_pct,
                    exit_lots=remaining_lots,
                    is_terminal=True,
                )

        # 2. Premium Stop Loss Check
        if current_sl > 0 and live_mark <= current_sl:
            return RatchetEvaluationResult(
                action="EXIT",
                reason=f"EMERGENCY_STOP_LOSS_HIT: Mark ₹{live_mark:.2f} <= SL ₹{current_sl:.2f}",
                current_gain_pct=gain_pct,
                exit_lots=remaining_lots,
                is_terminal=True,
            )

        # 3. Tier 3: +35% Full Profit Liquidation
        if gain_pct >= self.tier3_exit_pct:
            return RatchetEvaluationResult(
                action="EXIT",
                reason=f"FULL_TARGET_REACHED: Gain {gain_pct * 100:.1f}% >= {self.tier3_exit_pct * 100:.0f}%",
                current_gain_pct=gain_pct,
                exit_lots=remaining_lots,
                is_terminal=True,
            )

        # 4. Tier 2: +25% Partial Profit Booking (50% lots) & Trail SL to +15%
        partial_booked = bool(trade.get("partial_booked", False))
        if gain_pct >= self.tier2_book_pct and not partial_booked:
            book_lots = max(1, math.ceil(remaining_lots / 2.0))
            new_sl = round_nse_tick(entry_px * (1.0 + self.tier1_trail_pct))
            return RatchetEvaluationResult(
                action="PARTIAL_BOOK",
                reason=f"PARTIAL_BOOK_50PCT: Gain {gain_pct * 100:.1f}% >= {self.tier2_book_pct * 100:.0f}%",
                current_gain_pct=gain_pct,
                exit_lots=book_lots,
                new_sl=new_sl,
                is_terminal=False,
            )

        # 5. Tier 1: +15% Breakeven Lock
        if gain_pct >= self.tier1_trail_pct:
            if current_sl < entry_px:
                return RatchetEvaluationResult(
                    action="TRAIL_SL",
                    reason=f"TRAIL_TO_BREAKEVEN: Gain {gain_pct * 100:.1f}% >= {self.tier1_trail_pct * 100:.0f}%",
                    current_gain_pct=gain_pct,
                    new_sl=round_nse_tick(entry_px),
                    is_terminal=False,
                )

        return RatchetEvaluationResult(
            action="NONE",
            reason=f"HOLDING_ACTIVE: Gain {gain_pct * 100:.1f}% within normal bounds",
            current_gain_pct=gain_pct,
        )

    # -------------------------------------------------------------------------
    # Physical Delivery Protection (SEBI E-4 Rule)
    # -------------------------------------------------------------------------
    def count_trading_days(
        self,
        start_date: date,
        end_date: date,
        holidays: Optional[frozenset[date]] = None,
    ) -> int:
        """Counts business days (excluding weekends and NSE holidays)."""
        if start_date >= end_date:
            return 0
        h_set = holidays or frozenset()
        curr = start_date + timedelta(days=1)
        cnt = 0
        while curr <= end_date:
            if curr.weekday() < 5 and curr not in h_set:
                cnt += 1
            curr += timedelta(days=1)
        return cnt

    def evaluate_delivery_protection(
        self,
        symbol: str,
        expiry_date_str: str,
        current_date: Optional[date] = None,
        holidays: Optional[frozenset[date]] = None,
    ) -> DeliveryProtectionResult:
        """
        Enforces SEBI physical delivery margin protection:
        Index options (NIFTY/BANKNIFTY) are cash-settled and exempt.
        Single stock options must exit or block entry within E-4 days of expiry.
        """
        sym_clean = symbol.upper().strip()
        if sym_clean in self.DEFAULT_INDEX_SYMBOLS:
            return DeliveryProtectionResult(
                is_safe=True,
                trading_days_to_expiry=999,
                action_required="NONE",
                reason="Cash-settled index option (exempt from physical delivery margin).",
            )

        try:
            exp_date = datetime.strptime(expiry_date_str, "%Y-%m-%d").date()
        except Exception:
            return DeliveryProtectionResult(
                is_safe=False,
                trading_days_to_expiry=0,
                action_required="BLOCK_ENTRY",
                reason=f"Invalid expiry date string '{expiry_date_str}'",
            )

        today = current_date or datetime.now(IST).date()
        days_left = self.count_trading_days(today, exp_date, holidays)

        if days_left <= self.delivery_cutoff_days:
            return DeliveryProtectionResult(
                is_safe=False,
                trading_days_to_expiry=days_left,
                action_required="FORCE_EXIT",
                reason=f"E-{days_left} delivery margin window active (cutoff is E-{self.delivery_cutoff_days}). Mandatory exit to prevent 100% margin block.",
            )

        return DeliveryProtectionResult(
            is_safe=True,
            trading_days_to_expiry=days_left,
            action_required="NONE",
            reason=f"Sufficient trading days ({days_left} > {self.delivery_cutoff_days}) before monthly expiry.",
        )
