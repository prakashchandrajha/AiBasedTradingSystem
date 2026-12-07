"""Trading calculations used by the paper execution path.

Fee arithmetic deliberately lives in this module.  The entry gate, paper
ledger, live reconciliation, and end-of-day report all consume the same
component breakdown so they cannot silently disagree about friction.
"""

from __future__ import annotations

import logging
logger = logging.getLogger(__name__)


import math
from numbers import Integral, Real
from typing import Dict, Optional

from src.core.config import (
    FO_BROKERAGE_PER_LEG,
    FO_FUTURES_STT_SELL_RATE,
    FO_OPTIONS_STT_SELL_RATE,
    FO_STAMP_DUTY_BUY_RATE,
    GST_RATE,
    NSE_FUT_TRANSACTION_CHARGE_RATE,
    NSE_OPT_TRANSACTION_CHARGE_RATE,
    REWARD_TO_FEE_MIN,
    SEBI_TURNOVER_CHARGE_RATE,
    CO_MAX_STOP_DISTANCE_PCT,
    TRADING_MODE,
    get_risk_profile,
)


class TradingCalcy:
    """Pure price, sizing, and friction calculations."""

    _FEE_COMPONENTS = (
        "brokerage",
        "stt",
        "exchange_txn_charge",
        "sebi_charges",
        "stamp_duty",
        "gst",
    )

    @classmethod
    def get_tick_size(cls, price: float, instrument_type: Optional[str] = None) -> float:
        """
        Returns tick size. For NSE derivatives (OPT, FUT, NFO) or options architecture,
        tick size is 0.05. For unspecified or legacy bands, applies the price bands.
        """
        if instrument_type is not None:
            itype = str(instrument_type).upper()
            if itype in ("OPT", "OPTION", "OPTIONS", "CE", "PE", "FUT", "FUTURE", "FUTURES", "FNO", "NFO"):
                return 0.05
        if price <= 250:
            return 0.01
        elif price <= 1000:
            return 0.05
        elif price <= 5000:
            return 0.10
        elif price <= 10000:
            return 0.50
        elif price <= 20000:
            return 1.00
        else:
            return 5.00

    @classmethod
    def normalize_tick_size(cls, price: float, instrument_type: Optional[str] = None) -> float:
        """
        Normalizes a price to the correct tick size (0.05 for derivatives/options).
        """
        tick = cls.get_tick_size(price, instrument_type=instrument_type)
        return round(round(price / tick) * tick, 2)

    @staticmethod
    def _validate_fee_inputs(price: float, qty: int) -> None:
        if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
            raise ValueError("qty must be a positive integer")
        if not math.isfinite(float(price)):
            raise ValueError("price and qty must be finite")
        if price <= 0:
            raise ValueError("price and qty must be positive")

    @staticmethod
    def _normalize_side(side: str) -> str:
        normalized = str(side).upper()
        if normalized not in {"BUY", "SELL"}:
            raise ValueError("side must be BUY or SELL")
        return normalized



    @classmethod
    def calculate_fo_stt_and_friction(
        cls,
        entry_price: float,
        exit_price: float,
        qty: int,
        instrument_type: str = "FUT",
        direction: str = "BUY",
    ) -> Dict[str, float]:
        """Compatibility schedule for legacy non-CO callers.

        CO entries never use this method.  Its rates are named in config
        so even the compatibility path has no scattered fee constants.
        """
        cls._validate_fee_inputs(entry_price, qty)
        cls._validate_fee_inputs(exit_price, qty)
        direction = cls._normalize_side(direction)
        instrument_type = "FUT" if str(instrument_type).upper() == "FUT" else "OPT"


        turnover = (float(entry_price) + float(exit_price)) * int(qty)
        brokerage = FO_BROKERAGE_PER_LEG * 2.0
        sell_price = exit_price if direction == "BUY" else entry_price
        buy_price = entry_price if direction == "BUY" else exit_price
        stt_rate = (
            FO_FUTURES_STT_SELL_RATE
            if instrument_type == "FUT"
            else FO_OPTIONS_STT_SELL_RATE
        )
        stt = float(sell_price) * int(qty) * stt_rate
        stamp_duty = float(buy_price) * int(qty) * FO_STAMP_DUTY_BUY_RATE
        nse_txn_rate = (
            NSE_FUT_TRANSACTION_CHARGE_RATE
            if instrument_type == "FUT"
            else NSE_OPT_TRANSACTION_CHARGE_RATE
        )
        exchange_txn_charge = turnover * nse_txn_rate
        sebi_charges = turnover * SEBI_TURNOVER_CHARGE_RATE
        gst = (brokerage + exchange_txn_charge + sebi_charges) * GST_RATE
        total_friction = (
            brokerage
            + stt
            + exchange_txn_charge
            + sebi_charges
            + stamp_duty
            + gst
        )

        return {
            "brokerage": brokerage,
            "stt": stt,
            "exchange_txn_charge": exchange_txn_charge,
            "sebi_charges": sebi_charges,
            "stamp_duty": stamp_duty,
            "gst": gst,
            "total_friction": total_friction,
            "turnover": turnover,
        }

    @classmethod
    def calculate_fo_leg_fees(
        cls,
        price: float,
        qty: int,
        side: str,
        instrument_type: str = "OPT",
    ) -> Dict[str, float]:
        """Return the exact NSE F&O charges for one exchange leg.

        ``side`` is BUY or SELL. For options (OPT), STT is assessed only on SELL
        and stamp duty only on BUY. Brokerage is flat Rs 20 per leg.
        """
        cls._validate_fee_inputs(price, qty)
        side = cls._normalize_side(side)
        instrument_type = "FUT" if str(instrument_type).upper() == "FUT" else "OPT"


        turnover = float(price) * int(qty)
        brokerage = FO_BROKERAGE_PER_LEG
        stt_rate = (
            FO_FUTURES_STT_SELL_RATE
            if instrument_type == "FUT"
            else FO_OPTIONS_STT_SELL_RATE
        )
        stt = turnover * stt_rate if side == "SELL" else 0.0
        stamp_duty = (
            turnover * FO_STAMP_DUTY_BUY_RATE
            if side == "BUY"
            else 0.0
        )
        nse_txn_rate = (
            NSE_FUT_TRANSACTION_CHARGE_RATE
            if instrument_type == "FUT"
            else NSE_OPT_TRANSACTION_CHARGE_RATE
        )
        exchange_txn_charge = turnover * nse_txn_rate
        sebi_charges = turnover * SEBI_TURNOVER_CHARGE_RATE
        gst = (brokerage + exchange_txn_charge + sebi_charges) * GST_RATE
        total_friction = (
            brokerage
            + stt
            + exchange_txn_charge
            + sebi_charges
            + stamp_duty
            + gst
        )

        return {
            "brokerage": brokerage,
            "stt": stt,
            "exchange_txn_charge": exchange_txn_charge,
            "sebi_charges": sebi_charges,
            "stamp_duty": stamp_duty,
            "gst": gst,
            "total_friction": total_friction,
            "turnover": turnover,
        }

    @classmethod
    def calculate_break_even_move(
        cls,
        entry_price: float,
        exit_price: float,
        qty: int,
        direction: str = "BUY",
        instrument_type: str = "OPT",
    ) -> float:
        friction = cls.calculate_fo_stt_and_friction(
            entry_price, exit_price, qty, instrument_type=instrument_type, direction=direction
        )
        return float(friction["total_friction"]) / int(qty)

    calculate_break_even_price_move = calculate_break_even_move

    @classmethod
    def calculate_executable_target(
        cls,
        entry_price: float,
        direction: str,
        atr: float,
        qty: int,
        target_ratio: float = 0.0,
        tick_size: float = 0.05,
        instrument_type: str = "OPT",
        adverse_entry: float | None = None,
        adverse_target: float | None = None,
        adverse_stop: float | None = None,
        fee_ratio: float = REWARD_TO_FEE_MIN,
        min_rr: float = 1.5,
        max_atr_multiple: float = 5.0,
        uncertainty_reserve_target: float = 0.0,
        uncertainty_reserve_stop: float = 0.0,
    ) -> dict:
        """Find the first executable, tick-aligned target within the ATR cap.

        The legacy target formula estimated fees at ``exit_price == entry``.
        This helper evaluates the actual executable equations at each bounded
        target tick instead: target fees use the candidate exit price, and
        reward/risk include the direction-aware adverse buffers.  It is pure
        arithmetic, makes no probability or fill claim, and returns a
        structured rejection diagnostic when no candidate is safe.

        ``None`` adverse buffers mean the minimum one-tick execution reserve;
        an explicit zero is still accepted for a zero-buffer model.  The
        established production floors (4x reward-to-fee, 1.5 RR, and 5x ATR)
        remain hard floors/caps even when a lower value is supplied.
        """
        zero_breakdown = {
            "gross_reward": 0.0,
            "gross_risk": 0.0,
            "target_fees": 0.0,
            "stop_fees": 0.0,
            "slippage_reserve": 0.0,
            "net_reward": 0.0,
            "net_risk": 0.0,
            "net_rr": 0.0,
        }

        def result(status: str, **values: object) -> dict:
            breakdown = values.pop("breakdown", None)
            if breakdown is None:
                breakdown = dict(zero_breakdown)
            target_price = values.get("target_price")
            target_distance = values.pop("target_distance", None)
            return {
                "ok": status == "OK",
                "safe": status == "OK",
                "status": status,
                "reason": values.pop("reason", status),
                "entry_price": values.pop("entry_price", None),
                "direction": values.pop("direction", None),
                "instrument_type": values.pop("instrument_type", None),
                "qty": values.pop("qty", None),
                "stop_loss": values.pop("stop_loss", None),
                "target_price": target_price,
                "target": target_price,
                "target_distance": target_distance,
                "target_dist": target_distance,
                "breakdown": breakdown,
                "exec_breakdown": breakdown,
                "tick_size": values.pop("tick_size", None),
                "min_distance": values.pop("min_distance", None),
                "max_distance": values.pop("max_distance", None),
                "min_ticks": values.pop("min_ticks", None),
                "max_ticks": values.pop("max_ticks", None),
                "required_distance": values.pop("required_distance", None),
                "fee_ratio": values.pop("fee_ratio", None),
                "min_rr": values.pop("min_rr", None),
                "max_atr_multiple": values.pop("max_atr_multiple", None),
                "adverse_entry": values.pop("adverse_entry", None),
                "adverse_target": values.pop("adverse_target", None),
                "adverse_stop": values.pop("adverse_stop", None),
                "uncertainty_reserve_target": values.pop("uncertainty_reserve_target", None),
                "uncertainty_reserve_stop": values.pop("uncertainty_reserve_stop", None),
                **values,
            }

        raw_numeric = (
            entry_price,
            atr,
            qty,
            target_ratio,
            tick_size,
            fee_ratio,
            min_rr,
            max_atr_multiple,
            uncertainty_reserve_target,
            uncertainty_reserve_stop,
        )
        if any(isinstance(value, bool) for value in raw_numeric):
            return result("TARGET_MATH_INVALID_INPUTS", reason="BOOLEAN_INPUT")
        if not isinstance(qty, Integral) or qty <= 0:
            return result("TARGET_MATH_INVALID_INPUTS", reason="INVALID_QUANTITY")
        if any(not isinstance(value, Real) for value in raw_numeric):
            return result("TARGET_MATH_INVALID_INPUTS", reason="NON_NUMERIC_INPUT")
        if not isinstance(direction, str):
            return result("TARGET_MATH_INVALID_INPUTS", reason="INVALID_DIRECTION")
        if not isinstance(instrument_type, str):
            return result("TARGET_MATH_INVALID_INPUTS", reason="INVALID_INSTRUMENT")

        raw_buffers = (adverse_entry, adverse_target, adverse_stop)
        if any(
            value is not None and (isinstance(value, bool) or not isinstance(value, Real))
            for value in raw_buffers
        ):
            return result("TARGET_MATH_INVALID_INPUTS", reason="INVALID_BUFFER")
        if any(value is None for value in (uncertainty_reserve_target, uncertainty_reserve_stop)):
            return result("TARGET_MATH_INVALID_INPUTS", reason="INVALID_RESERVE")

        try:
            entry = float(entry_price)
            atr_value = float(atr)
            qty_value = int(qty)
            target_ratio_value = float(target_ratio)
            tick = float(tick_size)
            requested_fee_ratio = float(fee_ratio)
            requested_min_rr = float(min_rr)
            requested_max_atr_multiple = float(max_atr_multiple)
            uncertainty_target = float(uncertainty_reserve_target)
            uncertainty_stop = float(uncertainty_reserve_stop)
            normalized_direction = cls._normalize_side(direction)
            normalized_instrument = instrument_type.upper()
        except (TypeError, ValueError, OverflowError):
            return result("TARGET_MATH_INVALID_INPUTS", reason="UNCOERCIBLE_INPUT")

        if not all(math.isfinite(value) for value in (
            entry,
            atr_value,
            target_ratio_value,
            tick,
            requested_fee_ratio,
            requested_min_rr,
            requested_max_atr_multiple,
            uncertainty_target,
            uncertainty_stop,
        )):
            return result("TARGET_MATH_INVALID_INPUTS", reason="NON_FINITE_INPUT")
        if entry <= 0.0 or atr_value <= 0.0 or tick <= 0.0:
            return result("TARGET_MATH_INVALID_INPUTS", reason="NON_POSITIVE_ENTRY_ATR_OR_TICK")
        canonical_entry_tick = cls.get_tick_size(entry)
        if not math.isclose(
            tick,
            canonical_entry_tick,
            rel_tol=1e-12,
            abs_tol=1e-9,
        ):
            return result("TARGET_MATH_INVALID_INPUTS", reason="TICK_SIZE_MISMATCH")

        entry_tick_ratio = entry / tick
        if not math.isclose(
            entry_tick_ratio,
            round(entry_tick_ratio),
            rel_tol=1e-12,
            abs_tol=1e-9,
        ):
            return result("TARGET_MATH_INVALID_INPUTS", reason="ENTRY_NOT_TICK_ALIGNED")
        if any(value < 0.0 for value in (
            target_ratio_value,
            requested_fee_ratio,
            requested_min_rr,
            uncertainty_target,
            uncertainty_stop,
        )):
            return result("TARGET_MATH_INVALID_INPUTS", reason="NEGATIVE_THRESHOLD_OR_RESERVE")
        if requested_max_atr_multiple <= 0.0:
            return result("TARGET_MATH_INVALID_INPUTS", reason="NON_POSITIVE_ATR_CAP")
        if normalized_instrument not in ("OPT", "FUT"):
            return result("TARGET_MATH_INVALID_INPUTS", reason="INVALID_INSTRUMENT")

        # Do not permit this helper to lower the executable gate or bypass the
        # existing 5*ATR rejection.  A caller may choose stricter values.
        effective_fee_ratio = max(REWARD_TO_FEE_MIN, requested_fee_ratio)
        effective_min_rr = max(1.5, requested_min_rr)
        effective_max_atr_multiple = min(5.0, requested_max_atr_multiple)

        buffers: dict[str, float] = {}
        for name, value in (
            ("adverse_entry", adverse_entry),
            ("adverse_target", adverse_target),
            ("adverse_stop", adverse_stop),
        ):
            parsed = tick if value is None else float(value)
            if not math.isfinite(parsed) or parsed < 0.0:
                return result("TARGET_MATH_INVALID_INPUTS", reason="NON_FINITE_OR_NEGATIVE_BUFFER")
            buffers[name] = parsed

        try:
            break_even_move = cls.calculate_break_even_move(
                entry_price=entry,
                exit_price=entry,
                qty=qty_value,
                direction=normalized_direction,
                instrument_type=normalized_instrument,
            )
        except (TypeError, ValueError, OverflowError, ArithmeticError):
            return result("TARGET_MATH_INVALID_INPUTS", reason="STOP_FLOOR_UNAVAILABLE")
        if not math.isfinite(break_even_move) or break_even_move < 0.0:
            return result("TARGET_MATH_INVALID_INPUTS", reason="INVALID_BREAK_EVEN_MOVE")

        def ceil_ticks(distance: float) -> int:
            # Decimal-looking values such as 0.30 / 0.05 should remain six
            # ticks despite binary floating point noise.
            tolerance = 1e-12 * max(1.0, abs(distance / tick))
            return max(1, int(math.ceil(distance / tick - tolerance)))

        stop_distance_floor = max(atr_value, 1.5 * break_even_move)
        stop_ticks = ceil_ticks(stop_distance_floor)
        stop_distance = stop_ticks * tick
        stop_loss = entry - stop_distance if normalized_direction == "BUY" else entry + stop_distance
        stop_loss = round(stop_loss, 12)
        if not math.isfinite(stop_loss) or stop_loss <= 0.0:
            return result("TARGET_MATH_INVALID_INPUTS", reason="STOP_OUT_OF_PRICE_DOMAIN")

        # Preserve the old 2*ATR and target-ratio*break-even floors.  The
        # executable equations can only increase this distance.
        min_distance = max(2.0 * atr_value, target_ratio_value * break_even_move)
        max_distance = effective_max_atr_multiple * atr_value
        min_ticks = ceil_ticks(min_distance)
        max_ticks = int(math.floor(max_distance / tick + 1e-12))
        common = dict(
            entry_price=entry,
            direction=normalized_direction,
            instrument_type=normalized_instrument,
            qty=qty_value,
            stop_loss=stop_loss,
            tick_size=tick,
            min_distance=min_distance,
            max_distance=max_distance,
            min_ticks=min_ticks,
            max_ticks=max_ticks,
            fee_ratio=effective_fee_ratio,
            min_rr=effective_min_rr,
            max_atr_multiple=effective_max_atr_multiple,
            adverse_entry=buffers["adverse_entry"],
            adverse_target=buffers["adverse_target"],
            adverse_stop=buffers["adverse_stop"],
            uncertainty_reserve_target=uncertainty_target,
            uncertainty_reserve_stop=uncertainty_stop,
        )

        if min_ticks > max_ticks:
            return result(
                "REJECTED_FRICTION_TRAP_UNREACHABLE_D_MIN",
                reason="MINIMUM_TARGET_DISTANCE_EXCEEDS_ATR_CEILING",
                **common,
            )

        def align_target(raw_price: float, *, upper_bound: bool) -> float | None:
            """Align a target to the venue tick at its *target* price.

            The NSE tick size is price-band dependent.  Using the entry tick for
            every candidate creates invalid prices when a target crosses 5,000,
            10,000, or another band boundary.  Lower-bound candidates round away
            from entry so their realised distance is never below the requested
            distance; the upper-bound probe rounds toward entry so it remains
            inside the ATR ceiling.
            """
            if not math.isfinite(raw_price) or raw_price <= 0.0:
                return None
            target_tick = cls.get_tick_size(raw_price)
            ratio = raw_price / target_tick
            tolerance = 1e-12 * max(1.0, abs(ratio))
            if normalized_direction == "BUY":
                tick_count = (
                    math.floor(ratio + tolerance)
                    if upper_bound
                    else math.ceil(ratio - tolerance)
                )
            else:
                tick_count = (
                    math.ceil(ratio - tolerance)
                    if upper_bound
                    else math.floor(ratio + tolerance)
                )
            aligned = round(tick_count * target_tick, 12)
            if not math.isfinite(aligned) or aligned <= 0.0:
                return None
            canonical_tick = cls.get_tick_size(aligned)
            if not math.isclose(
                aligned / canonical_tick,
                round(aligned / canonical_tick),
                rel_tol=1e-12,
                abs_tol=1e-9,
            ):
                return None
            return aligned

        def candidate(distance: float, *, upper_bound: bool = False) -> tuple[float, float, dict, float, bool] | None:
            if not math.isfinite(distance) or distance <= 0.0:
                return None
            raw_target = (
                entry + distance
                if normalized_direction == "BUY"
                else entry - distance
            )
            target_price = align_target(raw_target, upper_bound=upper_bound)
            if target_price is None:
                return None
            actual_distance = (
                target_price - entry
                if normalized_direction == "BUY"
                else entry - target_price
            )
            if (
                not math.isfinite(actual_distance)
                or actual_distance < min_distance - 1e-9
                or actual_distance > max_distance + 1e-9
            ):
                return None

            breakdown = cls.calculate_executable_risk_reward(
                entry_price=entry,
                stop_loss=stop_loss,
                target_price=target_price,
                qty=qty_value,
                direction=normalized_direction,
                instrument_type=normalized_instrument,
                adverse_entry=buffers["adverse_entry"],
                adverse_target=buffers["adverse_target"],
                adverse_stop=buffers["adverse_stop"],
                uncertainty_reserve_target=uncertainty_target,
                uncertainty_reserve_stop=uncertainty_stop,
            )
            target_fees = float(breakdown["target_fees"])
            net_reward = float(breakdown["net_reward"])
            net_risk = float(breakdown["net_risk"])
            net_rr = float(breakdown["net_rr"])
            passes = (
                net_reward > 0.0
                and net_risk > 0.0
                and net_reward >= effective_fee_ratio * target_fees
                and net_rr >= effective_min_rr
            )

            # D_req is the exact max of the fee and executable-RR distances
            # for this candidate's exit-price-dependent fees.
            target_buffer = buffers["adverse_entry"] + buffers["adverse_target"]
            stop_buffer = buffers["adverse_entry"] + buffers["adverse_stop"]
            d_fee = target_buffer + (
                (effective_fee_ratio + 1.0) * target_fees + uncertainty_target
            ) / qty_value
            d_rr = target_buffer + effective_min_rr * (stop_distance + stop_buffer) + (
                target_fees
                + effective_min_rr * float(breakdown["stop_fees"])
                + uncertainty_target
                + effective_min_rr * uncertainty_stop
            ) / qty_value
            return target_price, actual_distance, breakdown, max(d_fee, d_rr), passes

        def passes(item: tuple[float, float, dict, float, bool] | None) -> bool:
            return item is not None and item[4]

        # Probe the largest venue-valid target inside the ATR ceiling.  The
        # lower-bound candidate is monotone in requested distance, so a bounded
        # floating-point search finds the first passing canonical price without
        # iterating over every 0.01 tick in a wide price band.
        upper = candidate(max_distance, upper_bound=True)
        if not passes(upper):
            if upper is None:
                return result(
                    "REJECTED_FRICTION_TRAP_UNREACHABLE_D_MAX",
                    reason="MAXIMUM_TARGET_DISTANCE_INVALID",
                    **common,
                )
            return result(
                "REJECTED_FRICTION_TRAP_UNREACHABLE_D_MAX",
                reason="EXECUTABLE_TARGET_REQUIREMENT_EXCEEDS_ATR_CEILING",
                breakdown=upper[2],
                required_distance=upper[3],
                **common,
            )

        lo, hi = min_distance, max_distance
        for _ in range(64):
            mid = (lo + hi) / 2.0
            if passes(candidate(mid)):
                hi = mid
            else:
                lo = mid

        selected = candidate(hi)
        if selected is None or not passes(selected):
            # A final one-tick-equivalent nudge handles a canonical band edge
            # where the floating search lands just below the first valid price.
            selected = candidate(hi + max(tick, 1e-9))
        if not passes(selected):
            return result(
                "REJECTED_FRICTION_TRAP_UNREACHABLE_D_MAX",
                reason="TARGET_SEARCH_FAILED_CLOSED",
                **common,
            )
        target_price, target_distance, breakdown, required_distance, _ = selected
        return result(
            "OK",
            target_price=target_price,
            target_distance=target_distance,
            breakdown=breakdown,
            required_distance=required_distance,
            **common,
        )

    # Discoverable alias; the historical two-value API remains below.
    calculate_safe_executable_target = calculate_executable_target

    @classmethod
    def calculate_safe_entry_stops(
        cls,
        entry_price: float,
        direction: str,
        atr: float,
        qty: int,
        target_ratio: float,
        tick_size: float = 0.05,
        instrument_type: str = "OPT",
        adverse_entry: float | None = None,
        adverse_target: float | None = None,
        adverse_stop: float | None = None,
        fee_ratio: float | None = None,
        min_rr: float = 1.5,
        max_atr_multiple: float = 5.0,
        uncertainty_reserve_target: float = 0.0,
        uncertainty_reserve_stop: float = 0.0,
        use_executable_target: bool = False,
    ) -> tuple[float, float]:
        """Calculate the historical friction-aware stop/target tuple.

        ``calculate_executable_target`` is a separate, explicit diagnostic
        because it searches for a larger target under additional adverse-fill
        assumptions.  The production tuple remains conservative and unchanged
        by default; callers that have separately reviewed those assumptions may
        opt into the diagnostic with ``use_executable_target=True``.  This
        prevents an uncalibrated target search from silently loosening the
        authoritative paper risk gate.
        """
        if not isinstance(use_executable_target, bool):
            return float("nan"), float("nan")
        if use_executable_target:
            target_result = cls.calculate_executable_target(
                entry_price=entry_price,
                direction=direction,
                atr=atr,
                qty=qty,
                target_ratio=target_ratio,
                tick_size=tick_size,
                instrument_type=instrument_type,
                adverse_entry=adverse_entry,
                adverse_target=adverse_target,
                adverse_stop=adverse_stop,
                fee_ratio=target_ratio if fee_ratio is None else fee_ratio,
                min_rr=min_rr,
                max_atr_multiple=max_atr_multiple,
                uncertainty_reserve_target=uncertainty_reserve_target,
                uncertainty_reserve_stop=uncertainty_reserve_stop,
            )
            if target_result.get("ok"):
                return float(target_result["stop_loss"]), float(target_result["target_price"])
            # Explicit opt-in is fail-closed: do not silently fall back to the
            # historical target after a caller requested the executable solver.
            return float("nan"), float("nan")

        if any(isinstance(value, bool) for value in (entry_price, atr, qty, target_ratio, tick_size)):
            return float("nan"), float("nan")
        for buffer_value in (
            adverse_entry,
            adverse_target,
            adverse_stop,
            fee_ratio,
            min_rr,
            max_atr_multiple,
            uncertainty_reserve_target,
            uncertainty_reserve_stop,
        ):
            if buffer_value is None:
                continue
            if isinstance(buffer_value, bool):
                return float("nan"), float("nan")
            try:
                if not math.isfinite(float(buffer_value)) or float(buffer_value) < 0.0:
                    return float("nan"), float("nan")
            except (TypeError, ValueError, OverflowError):
                return float("nan"), float("nan")
        try:
            entry = float(entry_price)
            atr_value = float(atr)
            target_ratio_value = float(target_ratio)
            tick = float(tick_size)
            if not isinstance(qty, Integral) or int(qty) <= 0:
                return float("nan"), float("nan")
            normalized_direction = cls._normalize_side(direction)
            normalized_instrument = str(instrument_type).upper()
            if normalized_instrument not in ("OPT", "FUT"):
                return float("nan"), float("nan")
            if (
                not all(math.isfinite(value) for value in (entry, atr_value, target_ratio_value, tick))
                or entry <= 0.0
                or atr_value <= 0.0
                or target_ratio_value < 0.0
                or tick <= 0.0
                or not (
                    math.isclose(tick, cls.get_tick_size(entry, instrument_type=normalized_instrument), rel_tol=1e-12, abs_tol=1e-9)
                    or math.isclose(tick, cls.get_tick_size(entry), rel_tol=1e-12, abs_tol=1e-9)
                )
                or not math.isclose(entry / tick, round(entry / tick), rel_tol=1e-12, abs_tol=1e-9)
            ):
                return float("nan"), float("nan")
            break_even_move = cls.calculate_break_even_move(
                entry_price=entry,
                exit_price=entry,
                qty=qty,
                direction=normalized_direction,
                instrument_type=normalized_instrument,
            )
            min_sl_dist = 1.5 * break_even_move
            min_target_dist = target_ratio_value * break_even_move
            actual_sl_dist = max(atr_value, min_sl_dist)
            actual_target_dist = max(2.0 * atr_value, min_target_dist)
            if normalized_direction == "BUY":
                raw_sl = float(entry_price) - actual_sl_dist
                raw_target = float(entry_price) + actual_target_dist
            else:
                raw_sl = float(entry_price) + actual_sl_dist
                raw_target = float(entry_price) - actual_target_dist
            return round(round(raw_sl / tick) * tick, 2), round(round(raw_target / tick) * tick, 2)
        except (TypeError, ValueError, OverflowError, ArithmeticError):
            return float("nan"), float("nan")

    @classmethod
    def calculate_safe_trailing_stop(
        cls,
        entry_price: float,
        ltp: float,
        direction: str,
        atr: float,
        qty: int,
        tick_size: float = 0.05,
        instrument_type: str = "OPT"
    ) -> float | None:
        """Calculates a monotonically safe friction-aware trailing stop.
        Implements a Breakeven Floor: once profit > 1R, stop locks at breakeven.
        Returns None if no safe trail is possible yet.
        """
        break_even_move = cls.calculate_break_even_move(
            entry_price=entry_price,
            exit_price=ltp,
            qty=qty,
            direction=direction,
            instrument_type=instrument_type
        )
        min_sl_dist = 1.0 * break_even_move
        
        # 1R distance: once profit reaches 0.5 ATR or breakeven move, floor at BE
        r_dist = max(0.5 * atr, min_sl_dist)
        
        # Distance to trail from LTP
        trail_dist = max(1.0 * atr, min_sl_dist)
        
        # Calculate breakeven floor exactly
        from src.core.friction import breakeven_px
        be_px = breakeven_px(entry_price, qty, direction, tick_size=tick_size, instrument_type=instrument_type)
        
        # Be slightly above/below BE to guarantee friction is covered
        be_pad = 2 * tick_size
        
        if direction == "BUY":
            profit_dist = ltp - entry_price
            safe_be = be_px + be_pad
            
            # Trailing stop only arms after confirming escape velocity (profit >= 1R)
            if profit_dist >= r_dist:
                # We have hit +1R! Floor the stop at safe breakeven
                potential_sl = max(ltp - trail_dist, safe_be)
                return cls.normalize_tick_size(potential_sl)
            else:
                # Not at 1R yet. Do not suffocate trade inside the Brownian noise floor.
                return None
                
        else:
            profit_dist = entry_price - ltp
            safe_be = be_px - be_pad
            
            if profit_dist >= r_dist:
                potential_sl = min(ltp + trail_dist, safe_be)
                return cls.normalize_tick_size(potential_sl)
            else:
                return None
                
    @classmethod
    def calculate_position_size(
        cls,
        capital: float,
        risk_pct: float,
        entry_price: float,
        stop_loss: float,
        direction: str = "BUY",
        lot_size: int = 1,
    ) -> int:
        risk_amount = capital * risk_pct
        stop_distance = abs(entry_price - stop_loss)

        if stop_distance <= 0:
            return 0

        raw_qty = int(risk_amount / stop_distance)

        if lot_size > 1:
            raw_qty = (raw_qty // lot_size) * lot_size

        return max(0, raw_qty)

    @classmethod
    def calculate_executable_risk_reward(
        cls,
        entry_price: float,
        stop_loss: float,
        target_price: float,
        qty: int,
        direction: str = "BUY",
        instrument_type: str = "OPT",
        adverse_entry: float = 0.0,
        adverse_target: float = 0.0,
        adverse_stop: float = 0.0,
        uncertainty_reserve_target: float = 0.0,
        uncertainty_reserve_stop: float = 0.0,
    ) -> Dict[str, float]:
        """Calculates conservative executable Risk-Reward separating theoretical
        fill prices from direction-aware execution buffers, depth impact, and fee reserves.

        Fail-closed: Rejects NaN/infinite inputs, negative buffers, non-positive/non-integral
        quantities, and inverted target/stop geometry.

        R_exec = q * max(0, D_T - s_E - s_T) - F_T(q) - U_T
        L_exec = q * (D_S + s_E + s_S) + F_S(q) + U_S
        RR_exec = R_exec / L_exec  (if R_exec > 0 and L_exec > 0 else 0.0)

        Returns dict breakdown:
        gross_reward, gross_risk, target_fees, stop_fees,
        slippage_reserve, net_reward, net_risk, net_rr
        """
        zero_breakdown = {
            "gross_reward": 0.0,
            "gross_risk": 0.0,
            "target_fees": 0.0,
            "stop_fees": 0.0,
            "slippage_reserve": 0.0,
            "net_reward": 0.0,
            "net_risk": 0.0,
            "net_rr": 0.0,
        }

        # 1. Reject booleans explicitly (bool is a subclass of int in Python)
        raw_inputs = (
            entry_price, stop_loss, target_price, qty,
            adverse_entry, adverse_target, adverse_stop,
            uncertainty_reserve_target, uncertainty_reserve_stop
        )
        if any(isinstance(v, bool) for v in raw_inputs):
            return zero_breakdown

        # 2. Type and finiteness validation
        try:
            entry_price = float(entry_price)
            stop_loss = float(stop_loss)
            target_price = float(target_price)
            qty_float = float(qty)
            s_E = float(adverse_entry)
            s_T = float(adverse_target)
            s_S = float(adverse_stop)
            U_T = float(uncertainty_reserve_target)
            U_S = float(uncertainty_reserve_stop)
        except (TypeError, ValueError):
            return zero_breakdown

        all_vals = (entry_price, stop_loss, target_price, qty_float, s_E, s_T, s_S, U_T, U_S)
        if not all(math.isfinite(v) for v in all_vals):
            return zero_breakdown

        # 3. Non-negative buffers & reserves, positive prices
        if entry_price <= 0.0 or stop_loss <= 0.0 or target_price <= 0.0:
            return zero_breakdown
        if s_E < 0.0 or s_T < 0.0 or s_S < 0.0 or U_T < 0.0 or U_S < 0.0:
            return zero_breakdown

        # 4. Integral and positive quantity
        if qty_float <= 0.0 or not qty_float.is_integer():
            return zero_breakdown
        qty_int = int(qty_float)

        # 5. Direction normalization
        try:
            direction = cls._normalize_side(direction)
        except ValueError:
            return zero_breakdown

        instrument_type = str(instrument_type).upper()
        if instrument_type not in ("OPT", "FUT"):
            return zero_breakdown

        # 6. Directional geometry validation (no abs() masking of inverted levels!)
        if direction == "BUY":
            # For BUY: target must be strictly above entry, stop must be strictly below entry
            if target_price <= entry_price or stop_loss >= entry_price:
                return zero_breakdown
            D_T = target_price - entry_price
            D_S = entry_price - stop_loss
        elif direction == "SELL":
            # For SELL: target must be strictly below entry, stop must be strictly above entry
            if target_price >= entry_price or stop_loss <= entry_price:
                return zero_breakdown
            D_T = entry_price - target_price
            D_S = stop_loss - entry_price
        else:
            return zero_breakdown

        gross_reward = qty_int * D_T
        gross_risk = qty_int * D_S

        # 7. Centralized fee calculation (Pure Options Architecture)
        fees_target = float(cls.calculate_fo_stt_and_friction(
            entry_price, target_price, qty_int, instrument_type=instrument_type, direction=direction
        )["total_friction"])
        fees_stop = float(cls.calculate_fo_stt_and_friction(
            entry_price, stop_loss, qty_int, instrument_type=instrument_type, direction=direction
        )["total_friction"])

        # 8. Executable net reward and net risk
        net_reward = (qty_int * max(0.0, D_T - s_E - s_T)) - fees_target - U_T
        net_risk = (qty_int * (D_S + s_E + s_S)) + fees_stop + U_S
        slippage_reserve = qty_int * (s_E + s_T + s_S)

        if net_risk <= 0.0 or net_reward <= 0.0:
            net_rr = 0.0
        else:
            net_rr = net_reward / net_risk

        return {
            "gross_reward": gross_reward,
            "gross_risk": gross_risk,
            "target_fees": fees_target,
            "stop_fees": fees_stop,
            "slippage_reserve": slippage_reserve,
            "net_reward": net_reward,
            "net_risk": net_risk,
            "net_rr": net_rr,
        }

    @classmethod
    def calculate_risk_reward(
        cls,
        entry_price: float,
        stop_loss: float,
        target_price: float,
        qty: int | None = None,
        direction: str = "BUY",
        instrument_type: str = "OPT",
    ) -> float:
        # Reject booleans
        if any(isinstance(v, bool) for v in (entry_price, stop_loss, target_price, qty)):
            return 0.0

        try:
            entry_price = float(entry_price)
            stop_loss = float(stop_loss)
            target_price = float(target_price)
            direction = cls._normalize_side(direction)
        except (TypeError, ValueError) as exc:
            logger.debug("Suppressed %s in fallback: %s", type(exc).__name__, exc)
            return 0.0

        if not (math.isfinite(entry_price) and math.isfinite(stop_loss) and math.isfinite(target_price)):
            return 0.0
        if entry_price <= 0.0 or stop_loss <= 0.0 or target_price <= 0.0:
            return 0.0

        # Validate directional geometry (fail-closed, no abs() masking!)
        if direction == "BUY":
            if target_price <= entry_price or stop_loss >= entry_price:
                return 0.0
            reward = target_price - entry_price
            risk = entry_price - stop_loss
        elif direction == "SELL":
            if target_price >= entry_price or stop_loss <= entry_price:
                return 0.0
            reward = entry_price - target_price
            risk = stop_loss - entry_price
        else:
            return 0.0

        if instrument_type not in ("OPT", "FUT"):
            return 0.0

        if qty is not None:
            if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
                return 0.0
            breakdown = cls.calculate_executable_risk_reward(
                entry_price=entry_price,
                stop_loss=stop_loss,
                target_price=target_price,
                qty=qty,
                direction=direction,
                instrument_type=instrument_type,
            )
            return float(breakdown["net_rr"])

        if risk <= 0:
            return 0.0
        return reward / risk

    @classmethod
    def check_fee_viability_gate(
        cls,
        entry_price: float,
        target_price: float,
        qty: int,
        instrument_type: str = "OPT",
        direction: str = "BUY",
        spread: float = None,
        is_fno: bool | None = None,
    ) -> bool:
        """Return whether target profit clears the dynamic friction and spread hurdle.
        Rejects trades where the expected ATR cannot overcome fixed flat fees + spread crossing.
        """

        if spread is None:
            spread = cls.get_tick_size(entry_price)
            
        friction = cls.calculate_fo_stt_and_friction(
            entry_price, target_price, qty, instrument_type=instrument_type, direction=direction
        )

        target_profit_per_contract = abs(float(target_price) - float(entry_price))
        friction_per_contract = float(friction["total_friction"]) / float(qty)
        
        # Dynamic Hurdle: We must cover the spread (entering and exiting at market/worse)
        # plus the absolute friction costs, with a multiplier of 1.5x for safety margin.
        dynamic_hurdle_per_contract = (friction_per_contract + spread) * 1.5
        
        return target_profit_per_contract >= dynamic_hurdle_per_contract

    @classmethod
    def calculate_exit_pnl(
        cls,
        entry_price: float,
        exit_price: float,
        qty: int,
        direction: str,
        instrument_type: str = "OPT",
    ) -> Dict[str, float]:
        direction = cls._normalize_side(direction)
        if direction == "BUY":
            gross_pnl = (exit_price - entry_price) * qty
        else:
            gross_pnl = (entry_price - exit_price) * qty

        friction = cls.calculate_fo_stt_and_friction(
            entry_price, exit_price, qty, instrument_type=instrument_type, direction=direction
        )

        total_friction = float(friction["total_friction"])
        net_pnl = gross_pnl - total_friction
        pnl_pct = (net_pnl / (entry_price * qty)) * 100 if entry_price > 0 else 0.0

        return {
            "gross_pnl": gross_pnl,
            "net_pnl": net_pnl,
            "pnl_pct": pnl_pct,
            "friction": total_friction,
        }

    @classmethod
    def validate_cover_order_stop(
        cls,
        entry: float,
        stop_loss: float,
        direction: str,
        qty: int,
        product_type: str = "CO",
    ) -> bool:
        """Validate the local CO trigger range before an order is submitted.

        Kite remains the final authority for its dynamic venue range.  This
        guard rejects invalid side/price/quantity combinations and obviously
        unsafe stops before either broker can place an entry.
        """
        if str(product_type).upper() != "CO":
            return False
        try:
            entry = float(entry)
            stop_loss = float(stop_loss)
            direction = cls._normalize_side(direction)
        except (TypeError, ValueError) as exc:
            logger.debug("Suppressed %s in fallback: %s", type(exc).__name__, exc)
            return False
        if isinstance(qty, bool) or not isinstance(qty, Integral) or qty <= 0:
            return False
        qty = int(qty)
        if not math.isfinite(entry) or not math.isfinite(stop_loss):
            return False
        if entry <= 0 or stop_loss <= 0 or qty <= 0:
            return False
        if direction == "BUY" and stop_loss >= entry:
            return False
        if direction == "SELL" and stop_loss <= entry:
            return False
        return abs(entry - stop_loss) / entry <= CO_MAX_STOP_DISTANCE_PCT

    # Public aliases used by broker adapters and focused tests.
    validate_co_stop = validate_cover_order_stop
    is_valid_cover_order_stop = validate_cover_order_stop

    @staticmethod
    def fee_floor_distance(
        q: int | float,
        target_fees: float,
        adverse_entry: float,
        adverse_target: float,
        uncertainty_target: float = 0.0,
        fee_ratio: float = 4.0,
    ) -> float:
        """Computes exact per-unit fee clearance distance in INR/unit (Directive #004)."""
        if any(isinstance(v, bool) for v in (q, target_fees, adverse_entry, adverse_target, uncertainty_target, fee_ratio)):
            return float("nan")
        try:
            q_val = float(q)
            if q_val <= 0.0 or not math.isfinite(q_val):
                return float("nan")
            tf = float(target_fees)
            ae = float(adverse_entry)
            at = float(adverse_target)
            ut = float(uncertainty_target)
            fr = float(fee_ratio)
            if any(not math.isfinite(v) or v < 0.0 for v in (tf, ae, at, ut, fr)):
                return float("nan")
            return ae + at + (((fr + 1.0) * tf + ut) / q_val)
        except (TypeError, ValueError):
            return float("nan")

    @classmethod
    def choose_adaptive_target(
        cls,
        *,
        entry: float,
        stop: float,
        atr: float,
        direction: str,
        qty: int,
        instrument_type: str = "OPT",
        tick_size: float = 0.05,
        adverse_entry: float = 0.0,
        adverse_target: float = 0.0,
        adverse_stop: float = 0.0,
        uncertainty_target: float = 0.0,
        uncertainty_stop: float = 0.0,
        calibration_context: dict | None = None,
        fee_ratio: float = 4.0,
    ) -> tuple[tuple[float, float, dict] | None, str]:
        """Pure bounded candidate search; RiskManager remains the final gate (Directive #004/005).
        Returns: ((target_price, target_distance, breakdown), status_code)
        """
        if any(isinstance(v, bool) for v in (
            entry, stop, atr, qty, tick_size, adverse_entry, adverse_target,
            adverse_stop, uncertainty_target, uncertainty_stop, fee_ratio,
        )):
            return None, "TARGET_MODEL_INVALID_INPUTS"

        if calibration_context is None or not isinstance(calibration_context, dict):
            return None, "TARGET_MODEL_NOT_READY"

        required_context_keys = (
            "model_version", "training_range", "feature_schema_hash",
            "horizon_seconds", "p_threshold", "target_touch_probability",
            "fill_probability", "source_manifest_hash"
        )
        if any(k not in calibration_context for k in required_context_keys):
            return None, "TARGET_MODEL_NOT_READY"

        target_touch_probability = calibration_context.get("target_touch_probability")
        fill_probability = calibration_context.get("fill_probability")
        if not callable(target_touch_probability) or not callable(fill_probability):
            return None, "TARGET_MODEL_NOT_READY"

        p_threshold = calibration_context.get("p_threshold", 0.50)
        horizon_seconds = calibration_context.get("horizon_seconds", 60)
        kernel_context = calibration_context.get("kernel_context")

        try:
            p_threshold = float(p_threshold)
            horizon_seconds = float(horizon_seconds)
        except (TypeError, ValueError, OverflowError):
            return None, "TARGET_MODEL_INVALID_CONTEXT"
        if (
            not math.isfinite(p_threshold)
            or p_threshold < 0.0
            or p_threshold > 1.0
            or not math.isfinite(horizon_seconds)
            or horizon_seconds <= 0.0
        ):
            return None, "TARGET_MODEL_INVALID_CONTEXT"

        if not isinstance(qty, int) or qty <= 0:
            return None, "TARGET_MODEL_INVALID_QTY"

        try:
            entry = float(entry)
            stop = float(stop)
            atr = float(atr)
            tick_size = float(tick_size)
            adverse_entry = float(adverse_entry)
            adverse_target = float(adverse_target)
            adverse_stop = float(adverse_stop)
            uncertainty_target = float(uncertainty_target)
            uncertainty_stop = float(uncertainty_stop)
            fee_ratio = float(fee_ratio)
        except (TypeError, ValueError, OverflowError):
            return None, "TARGET_MODEL_INVALID_INPUTS"

        if not all(math.isfinite(v) for v in (
            entry, stop, atr, tick_size, adverse_entry, adverse_target,
            adverse_stop, uncertainty_target, uncertainty_stop, fee_ratio,
        )):
            return None, "TARGET_MODEL_NON_FINITE"

        if entry <= 0.0 or stop <= 0.0 or atr <= 0.0 or tick_size <= 0.0:
            return None, "TARGET_MODEL_INVALID_ATR"
        if any(v < 0.0 for v in (
            adverse_entry, adverse_target, adverse_stop,
            uncertainty_target, uncertainty_stop, fee_ratio,
        )):
            return None, "TARGET_MODEL_INVALID_INPUTS"

        instrument_type = str(instrument_type).upper()
        if instrument_type not in ("OPT", "FUT"):
            return None, "TARGET_MODEL_INVALID_INSTRUMENT"

        try:
            direction = cls._normalize_side(direction)
        except ValueError:
            return None, "TARGET_MODEL_INVALID_DIRECTION"

        lo = max(2.0 * atr, tick_size)
        hi = 5.0 * atr

        min_ticks = math.ceil(lo / tick_size)
        max_ticks = math.floor(hi / tick_size)
        if min_ticks > max_ticks:
            return None, "REJECTED_FRICTION_TRAP_UNREACHABLE_D_MIN"

        candidates = []
        for ticks in range(min_ticks, max_ticks + 1):
            distance = ticks * tick_size
            cand_target = entry + distance if direction == "BUY" else entry - distance

            # Compute candidate-specific target round-trip fees (Pure Options Architecture)
            fees_cand = float(cls.calculate_fo_stt_and_friction(
                entry, cand_target, qty, instrument_type=instrument_type, direction=direction
            )["total_friction"])

            # Candidate-specific fee floor distance
            d_fee = cls.fee_floor_distance(
                qty, fees_cand, adverse_entry, adverse_target, uncertainty_target=uncertainty_target, fee_ratio=fee_ratio
            )
            if math.isnan(d_fee) or d_fee > hi:
                continue

            if distance < max(lo, d_fee):
                continue

            # Normalize tick size and recompute actual post-normalization distance
            norm_target = cls.normalize_tick_size(cand_target)
            actual_dist = abs(norm_target - entry)
            if actual_dist <= 0.0 or actual_dist > hi:
                continue

            breakdown = cls.calculate_executable_risk_reward(
                entry_price=entry,
                stop_loss=stop,
                target_price=norm_target,
                qty=qty,
                direction=direction,
                instrument_type=instrument_type,
                adverse_entry=adverse_entry,
                adverse_target=adverse_target,
                adverse_stop=adverse_stop,
                uncertainty_reserve_target=uncertainty_target,
                uncertainty_reserve_stop=uncertainty_stop,
            )

            if (
                actual_dist < max(lo, d_fee)
                or breakdown["net_reward"] < fee_ratio * breakdown["target_fees"]
                or breakdown["net_rr"] < 1.5
            ):
                continue

            try:
                p_touch = float(target_touch_probability(actual_dist, kernel_context, horizon_seconds))
                p_fill = float(fill_probability(actual_dist, kernel_context, horizon_seconds))
            except Exception as exc:
                logger.debug("Suppressed %s in fallback: %s", type(exc).__name__, exc)
                continue

            if not math.isfinite(p_fill) or not math.isfinite(p_touch):
                continue
            if p_fill < p_threshold or p_fill > 1.0 or p_touch <= 0.0 or p_touch > 1.0:
                continue

            expected = (p_touch * p_fill * breakdown["net_reward"]) - ((1.0 - p_touch * p_fill) * breakdown["net_risk"])
            candidates.append((expected, -actual_dist, norm_target, actual_dist, breakdown))

        if not candidates:
            return None, "TARGET_MODEL_NO_SAFE_CANDIDATE"

        _, _, best_target, best_dist, best_breakdown = max(candidates)
        return (best_target, best_dist, best_breakdown), "OK"

    @classmethod
    def evaluate_geometric_candidate(
        cls,
        entry_price: float,
        stop_loss: float,
        target_price: float,
        qty: int,
        direction: str = "BUY",
        instrument_type: str = "OPT",
        atr: float = 0.0,
        adverse_entry: float = 0.0,
        adverse_target: float = 0.0,
        adverse_stop: float = 0.0,
        uncertainty_target: float = 0.0,
        uncertainty_stop: float = 0.0,
        fee_ratio: float = 4.0,
        min_rr: float = 1.5,
        research_min_rr: float = 2.0,
        tick_size: float = 0.05,
        provenance: Optional[dict] = None,
    ) -> dict:
        """
        Directive #008 & Directive #009 Section 1 / 9:
        Pure candidate evaluator for geometric (vacuum/wall) candidates.
        Implements exact necessary and sufficient condition:
        D_req = max(D_RR, D_fee) = b_T + (F_T + U_T + max(r*L, f*F_T)) / q
        where:
        D_RR = b_T + r*(D_S + b_S) + (F_T + r*F_S + U_T + r*U_S) / q
        D_fee = b_T + ((f + 1)*F_T + U_T) / q
        Computes exact executable breakdown, checks 5x ATR ceiling, and applies gates.
        Does not infer probabilities or assume wall stability.
        trade_authorized is ALWAYS False.
        """
        zero_breakdown = {
            "gross_reward": 0.0,
            "gross_risk": 0.0,
            "target_fees": 0.0,
            "stop_fees": 0.0,
            "slippage_reserve": 0.0,
            "net_reward": 0.0,
            "net_risk": 0.0,
            "net_rr": 0.0,
        }

        def rejected_input(reason: str, failing: list[str]) -> dict:
            return {
                "approved": False,
                "status": reason,
                "exec_breakdown": zero_breakdown,
                "fee_floor_distance": float("nan"),
                "target_dist": float("nan"),
                "geometry_valid": False,
                "arithmetic_pass": False,
                "R": 0.0,
                "L": 0.0,
                "RR": 0.0,
                "F_T": 0.0,
                "F_S": 0.0,
                "D_req": float("nan"),
                "D_fee": float("nan"),
                "D_RR": float("nan"),
                "failing_constraints": failing,
                "model_status": "OFFLINE_RESEARCH_ONLY",
                "trade_authorized": False,
            }

        # Validate the raw research contract before arithmetic.  In particular,
        # do not let a malformed ATR silently disable the 5*ATR ceiling or let a
        # string/boolean quantity reach a fee calculation through coercion.
        if any(isinstance(v, bool) for v in (
            entry_price, stop_loss, target_price, qty, atr, adverse_entry,
            adverse_target, adverse_stop, uncertainty_target, uncertainty_stop,
            fee_ratio, min_rr, research_min_rr, tick_size,
        )):
            return rejected_input("REJECTED_INVALID_INPUT", ["BOOLEAN_INPUT"])
        if any(not isinstance(v, (int, float)) for v in (
            entry_price, stop_loss, target_price, qty, atr, adverse_entry,
            adverse_target, adverse_stop, uncertainty_target, uncertainty_stop,
            fee_ratio, min_rr, research_min_rr, tick_size,
        )):
            return rejected_input("REJECTED_INVALID_INPUT", ["NON_NUMERIC_INPUT"])

        try:
            numeric_values = {
                "entry": float(entry_price),
                "stop": float(stop_loss),
                "target": float(target_price),
                "qty": float(qty),
                "atr": float(atr),
                "s_E": float(adverse_entry),
                "s_T": float(adverse_target),
                "s_S": float(adverse_stop),
                "U_T": float(uncertainty_target),
                "U_S": float(uncertainty_stop),
                "fee_ratio": float(fee_ratio),
                "min_rr": float(min_rr),
                "research_min_rr": float(research_min_rr),
                "tick_size": float(tick_size),
            }
        except (TypeError, ValueError, OverflowError):
            return rejected_input("REJECTED_INVALID_INPUT", ["NON_NUMERIC_INPUT"])

        if not all(math.isfinite(v) for v in numeric_values.values()):
            return rejected_input("REJECTED_INVALID_INPUT", ["NON_FINITE_INPUT"])

        if numeric_values["qty"] <= 0.0 or not numeric_values["qty"].is_integer():
            return rejected_input("REJECTED_INVALID_INPUT", ["INVALID_QUANTITY"])
        if (
            numeric_values["entry"] <= 0.0
            or numeric_values["stop"] <= 0.0
            or numeric_values["target"] <= 0.0
            or numeric_values["atr"] <= 0.0
            or numeric_values["tick_size"] <= 0.0
        ):
            return rejected_input("REJECTED_INVALID_INPUT", ["NON_POSITIVE_PRICE_OR_ATR"])
        if any(numeric_values[name] < 0.0 for name in (
            "s_E", "s_T", "s_S", "U_T", "U_S", "fee_ratio", "min_rr",
            "research_min_rr",
        )):
            return rejected_input("REJECTED_INVALID_INPUT", ["NEGATIVE_BUFFER_OR_THRESHOLD"])

        try:
            normalized_direction = cls._normalize_side(direction)
        except (TypeError, ValueError):
            return rejected_input("REJECTED_INVALID_INPUT", ["INVALID_DIRECTION"])
        normalized_instrument = str(instrument_type).upper()
        if normalized_instrument not in ("OPT", "FUT"):
            return rejected_input("REJECTED_INVALID_INPUT", ["INVALID_INSTRUMENT"])

        # A candidate evaluator receives an already-normalized candidate.  A
        # half-tick target/stop must not be rounded into a different trade after
        # the fee and RR equations have been evaluated.
        tick = numeric_values["tick_size"]
        for name in ("entry", "stop", "target"):
            price = numeric_values[name]
            nearest_tick = round(price / tick) * tick
            if not math.isclose(price, nearest_tick, rel_tol=1e-12, abs_tol=1e-9):
                return rejected_input("REJECTED_INVALID_INPUT", ["PRICE_NOT_TICK_ALIGNED"])

        entry_price = numeric_values["entry"]
        stop_loss = numeric_values["stop"]
        target_price = numeric_values["target"]
        qty = int(numeric_values["qty"])
        atr = numeric_values["atr"]
        adverse_entry = numeric_values["s_E"]
        adverse_target = numeric_values["s_T"]
        adverse_stop = numeric_values["s_S"]
        uncertainty_target = numeric_values["U_T"]
        uncertainty_stop = numeric_values["U_S"]
        fee_ratio = numeric_values["fee_ratio"]
        min_rr = numeric_values["min_rr"]
        research_min_rr = numeric_values["research_min_rr"]
        direction = normalized_direction
        instrument_type = normalized_instrument

        exec_breakdown = cls.calculate_executable_risk_reward(
            entry_price=entry_price,
            stop_loss=stop_loss,
            target_price=target_price,
            qty=qty,
            direction=direction,
            instrument_type=instrument_type,
            adverse_entry=adverse_entry,
            adverse_target=adverse_target,
            adverse_stop=adverse_stop,
            uncertainty_reserve_target=uncertainty_target,
            uncertainty_reserve_stop=uncertainty_stop,
        )

        failing_constraints = []
        geometry_valid = True

        # Input and geometry validity check
        if exec_breakdown["net_risk"] <= 0.0 or exec_breakdown["gross_reward"] <= 0.0:
            geometry_valid = False
            failing_constraints.append("INVERTED_OR_ZERO_GEOMETRY")

        qty_val = float(qty)

        if direction == "BUY":
            target_dist = target_price - entry_price
            stop_dist = entry_price - stop_loss
        else:
            target_dist = entry_price - target_price
            stop_dist = stop_loss - entry_price
        F_T = float(exec_breakdown["target_fees"])
        F_S = float(exec_breakdown["stop_fees"])
        R = float(exec_breakdown["net_reward"])
        L = float(exec_breakdown["net_risk"])
        RR = float(exec_breakdown["net_rr"])

        b_T = adverse_entry + adverse_target
        b_S = adverse_entry + adverse_stop
        U_T = uncertainty_target
        U_S = uncertainty_stop
        r = research_min_rr
        f = fee_ratio

        # Directive #009 exact formula:
        if qty_val > 0.0:
            D_RR = b_T + r * (stop_dist + b_S) + (F_T + r * F_S + U_T + r * U_S) / qty_val
            D_fee = b_T + ((f + 1.0) * F_T + U_T) / qty_val
            D_req = max(D_RR, D_fee)
        else:
            D_RR = float("nan")
            D_fee = float("nan")
            D_req = float("nan")

        status = "OK"
        approved = True

        if not geometry_valid:
            approved = False
            status = "REJECTED_INVALID_GEOMETRY"
        elif atr > 0.0 and target_dist > 5.0 * atr:
            approved = False
            status = "REJECTED_EXCEEDS_5X_ATR_CEILING"
            failing_constraints.append("TARGET_BEYOND_5ATR")
        elif target_dist < D_req:
            approved = False
            status = "REJECTED_BELOW_REQUIRED_DISTANCE"
            failing_constraints.append("BELOW_D_REQ")
        elif R < f * F_T:
            approved = False
            status = "REJECTED_INSUFFICIENT_FEE_RATIO"
            failing_constraints.append("EXECUTABLE_FEE_RATIO_FAIL")
        elif RR < min_rr:
            approved = False
            status = "REJECTED_BELOW_MIN_RR"
            failing_constraints.append("EXECUTABLE_RR_BELOW_MIN")
        elif RR < r:
            approved = False
            status = "REJECTED_BELOW_RESEARCH_MIN_RR"
            failing_constraints.append("EXECUTABLE_RR_BELOW_RESEARCH_MIN")

        arithmetic_pass = approved and (len(failing_constraints) == 0)

        return {
            "approved": approved,
            "status": status,
            "exec_breakdown": exec_breakdown,
            "fee_floor_distance": D_fee,
            "target_dist": target_dist,
            "geometry_valid": geometry_valid,
            "arithmetic_pass": arithmetic_pass,
            "R": R,
            "L": L,
            "RR": RR,
            "F_T": F_T,
            "F_S": F_S,
            "D_req": D_req,
            "D_fee": D_fee,
            "D_RR": D_RR,
            "failing_constraints": failing_constraints,
            "model_status": "OFFLINE_RESEARCH_ONLY",
            "trade_authorized": False,
        }
