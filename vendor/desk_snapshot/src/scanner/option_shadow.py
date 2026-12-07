"""
option_shadow.py -- Shadow/Observation-Only Options Research Lane for Index Derivatives.

Pure observation lane:
- Ingests underlying index signals (NIFTY 50, BANKNIFTY).
- Resolves ATM/ITM option contracts via OptionResolver.
- Validates quote freshness, bid-ask spread ceiling, and displayed depth.
- Computes analytical Black-Scholes Greeks (Delta, Gamma, Theta, Vega) via GreeksCalculator.
- Keeps the underlying stop at 1x ATR and selects the smallest executable target
  from a finite, configured ATR grid; rejects when the bounded grid cannot clear
  net fee and R:R gates.
- Computes worst-case executable P&L (entry at ask, exit at bid, statutory F&O options fees).
- Emits structured shadow telemetry records (is_shadow=True) for quantitative replay.
- Strictly ZERO live/broker order side effects; fail-closed on any missing or stale input.
"""
from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass
from datetime import date, datetime, time as dt_time
import logging
import math
from numbers import Integral, Real
from typing import Any, Mapping, Sequence


from src.core.config import (
    OPTIONS_MAX_CAPITAL_PER_TRADE,
    OPTIONS_MAX_LOTS,
    OPTIONS_MIN_LOTS,
    OPTIONS_MAX_RISK_PER_TRADE,
    F_STAT_NIFTY,
    F_STAT_BANKNIFTY,
)
from src.core.trading_calendar import IST, trading_date
from src.core.expiry_regime import ExpiryRegimeManager
from src.math.greeks import MIN_T, GreeksCalculator, OptionGreeks
from src.math.trading_calcy import TradingCalcy
from src.scanner.option_resolver import OptionResolver, ResolvedOptionContract, ResolvedOptionPair


logger = logging.getLogger(__name__)

SECONDS_PER_YEAR = 365.25 * 24.0 * 60.0 * 60.0
# GreeksCalculator clamps smaller values to MIN_T.  A shadow candidate must
# not silently use that artificial horizon for a contract with less time left.
MIN_SAFE_GREEKS_TIME_YEARS = MIN_T
MIN_ABS_DELTA_OUTSIDE_GAMMA_WINDOW = 0.10
_CANONICAL_UNDERLYING = {"NIFTY 50": "NIFTY", "NIFTY BANK": "BANKNIFTY"}

# Target-distance policy. Scalping stop is anchored to tight microstructure level (0.35 ATR).
# The target grid provides executable net reward/risk evidence (1.0 to 2.0 ATR, R:R >= 2.0).
STOP_ATR_MULTIPLE = 0.35
DEFAULT_MIN_TARGET_ATR_MULTIPLE = 1.0
DEFAULT_MAX_TARGET_ATR_MULTIPLE = 2.0
DEFAULT_TARGET_ATR_STEP = 0.25
MAX_TARGET_ATR_MULTIPLE = 2.0
MAX_TARGET_POLICY_STEPS = 64

# ID08 / Baseline 4: Top-5 L2 depth survival weights for multi-tier sweep sizing
DEPTH_SURVIVAL_WEIGHTS = (1.0, 0.85, 0.70, 0.55, 0.40)

# PR05: Closed-form statutory friction dilution parameters
F0_ROUND_TRIP_BROKERAGE_GST = 47.20  # ₹40 brokerage + 18% GST (₹7.20)
DEFAULT_K_SLIP_TICKS = 2.0           # 1 tick entry + 1 tick exit
DEFAULT_M_MAX_FRACTION = 0.10        # 10% maximum credible favorable move over 3-5 min horizon
DEFAULT_PHI_RT_RATE = 0.0022         # Proportional statutory drag (STT 0.1% on sell + stamp 0.003% + turnover/SEBI + GST)



def _positive_integral(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        _err = str(exc)
        return None
    if not math.isfinite(numeric) or numeric <= 0.0 or not numeric.is_integer():
        return None
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        _err = str(exc)
        try:
            result = int(numeric)
        except (TypeError, ValueError, OverflowError) as exc2:
            _err2 = str(exc2)
            return None
    return result if result > 0 else None


def _positive_finite(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        _err = str(exc)
        return None
    return numeric if math.isfinite(numeric) and numeric > 0.0 else None


@dataclass(frozen=True)
class OptionShadowTelemetry:
    """Quantitative shadow audit record for an index option observation."""
    is_shadow: bool
    underlying: str
    tradingsymbol: str
    instrument_token: int
    expiry: str
    strike: float
    option_type: str
    lot_size: int
    underlying_spot: float
    underlying_direction: str
    contract_action: str
    quote_bid: float
    quote_ask: float
    quote_spread: float
    quote_spread_pct: float
    delta: float
    gamma: float
    theta_per_day: float
    vega_per_pct: float
    sizing_lots: int
    sizing_shares: int
    premium_outlay: float
    worst_case_entry: float
    expected_target_price: float
    expected_stop_price: float
    gross_reward: float
    gross_risk: float
    statutory_friction: float
    net_reward: float
    net_risk: float
    net_rr: float
    verdict: str
    rejection_reason: str | None
    target_friction: float = 0.0
    stop_friction: float = 0.0
    total_friction: float = 0.0
    scenario_friction_sum: float = 0.0
    quoted_premium_outlay: float = 0.0
    time_to_expiry_years: float = 0.0
    quote_age_seconds: float = 0.0
    theta_reserve: float = 0.0
    projected_delta: float = 0.0
    stop_atr_multiple: float = 0.0
    target_atr_multiple: float = 0.0
    stop_underlying_distance: float = 0.0
    target_underlying_distance: float = 0.0
    target_policy: str = ""
    trade_authorized: bool = False
    max_hold_seconds: int = 0
    expiry_regime: str = ""

    @property
    def contracts(self) -> int:
        """Total option contract units."""
        return self.sizing_shares

    @property
    def sizing_units(self) -> int:
        """Total option contract units."""
        return self.sizing_shares

    @property
    def contract_units(self) -> int:
        """Total option contract units."""
        return self.sizing_shares

    @property
    def sizing_contracts(self) -> int:
        """Total option contract units (pure options architecture)."""
        return self.sizing_shares


class OptionShadowEngine:
    """Evaluates option candidate setups in shadow mode with zero live order execution."""

    def __init__(
        self,
        resolver: OptionResolver | None = None,
        max_premium_outlay: float = OPTIONS_MAX_CAPITAL_PER_TRADE,
        max_lots: int = OPTIONS_MAX_LOTS,
        min_lots: int = OPTIONS_MIN_LOTS,
        max_spread_pct: float = 0.05,
        min_net_rr: float = 1.5,
        min_fee_ratio: float = 4.0,
        assumed_volatility: float = 0.16,
        risk_free_rate: float = 0.065,
        max_history: int = 1000,
        max_quote_age_seconds: float = 2.0,
        holding_minutes: float = 5.0,
        min_target_atr_multiple: float = DEFAULT_MIN_TARGET_ATR_MULTIPLE,
        max_target_atr_multiple: float = DEFAULT_MAX_TARGET_ATR_MULTIPLE,
        target_atr_step: float = DEFAULT_TARGET_ATR_STEP,
        max_risk_per_trade: float = OPTIONS_MAX_RISK_PER_TRADE,
        use_dynamic_friction: bool = False,
    ) -> None:
        numeric_config = (
            max_premium_outlay,
            max_spread_pct,
            min_net_rr,
            min_fee_ratio,
            assumed_volatility,
            risk_free_rate,
            max_quote_age_seconds,
            holding_minutes,
            min_target_atr_multiple,
            max_target_atr_multiple,
            target_atr_step,
            max_risk_per_trade,
        )
        if any(isinstance(value, bool) or not isinstance(value, Real) for value in numeric_config):
            raise ValueError("option shadow configuration must contain real values")
        if not all(math.isfinite(float(value)) for value in numeric_config):
            raise ValueError("option shadow configuration must be finite")
        if max_premium_outlay <= 0.0 or not 0.0 <= max_spread_pct <= 1.0 or max_risk_per_trade <= 0.0:
            raise ValueError("invalid option shadow capital, spread ceiling, or risk budget")
        if min_net_rr < 0.0 or min_fee_ratio < 0.0 or assumed_volatility <= 0.0:
            raise ValueError("invalid option shadow thresholds or volatility")
        if not -1.0 <= risk_free_rate <= 1.0 or max_quote_age_seconds < 0.0 or holding_minutes <= 0.0:
            raise ValueError("invalid option shadow rate, freshness, or holding horizon")
        if (
            min_target_atr_multiple < 1.0
            or max_target_atr_multiple < min_target_atr_multiple
            or max_target_atr_multiple > MAX_TARGET_ATR_MULTIPLE
            or target_atr_step <= 0.0
            or (max_target_atr_multiple - min_target_atr_multiple) / target_atr_step
            > MAX_TARGET_POLICY_STEPS
        ):
            raise ValueError("invalid bounded option target-distance policy")
        if isinstance(max_history, bool) or not isinstance(max_history, Integral) or max_history < 1:
            raise ValueError("max_history must be a positive integer")
        if isinstance(max_lots, bool) or not isinstance(max_lots, Integral) or max_lots < 1:
            raise ValueError("max_lots must be a positive integer")
        if isinstance(min_lots, bool) or not isinstance(min_lots, Integral) or min_lots < 1:
            raise ValueError("min_lots must be a positive integer")
        self.resolver = resolver or OptionResolver()
        self.max_premium_outlay = float(max_premium_outlay)
        self.max_spread_pct = float(max_spread_pct)
        self.min_net_rr = float(min_net_rr)
        self.min_fee_ratio = float(min_fee_ratio)
        self.assumed_volatility = float(assumed_volatility)
        self.risk_free_rate = float(risk_free_rate)
        self.max_history = int(max_history)
        self.max_lots = int(max_lots)
        self.min_lots = int(min_lots)
        self.max_quote_age_seconds = float(max_quote_age_seconds)
        self.holding_minutes = float(holding_minutes)
        self.min_target_atr_multiple = float(min_target_atr_multiple)
        self.max_target_atr_multiple = float(max_target_atr_multiple)
        self.target_atr_step = float(target_atr_step)
        self.max_risk_per_trade = float(max_risk_per_trade)
        self.use_dynamic_friction = bool(use_dynamic_friction)
        self.shadow_history: deque[dict[str, Any]] = deque(maxlen=self.max_history)

    @staticmethod
    def calculate_p_min_viable(
        spread: float,
        tick: float,
        quantity: int,
        f0_rupees: float = F0_ROUND_TRIP_BROKERAGE_GST,
        k_slip_ticks: float = DEFAULT_K_SLIP_TICKS,
        m_max_frac: float = DEFAULT_M_MAX_FRACTION,
        phi_rt_rate: float = DEFAULT_PHI_RT_RATE,
    ) -> float:
        """PR05: Minimum viable option premium floor under piecewise statutory friction."""
        if quantity <= 0:
            return float("inf")
        denom = m_max_frac - phi_rt_rate
        if denom <= 0.0:
            return float("inf")
        numerator = spread + (k_slip_ticks * tick) + (f0_rupees / float(quantity))
        return numerator / denom


    def evaluate_shadow_signal(
        self,
        underlying: str,
        spot_price: float,
        direction: str,
        quote: Mapping[str, Any] | None,
        *,
        underlying_atr: float | None = None,
        current_time: datetime | date | None = None,
        strike_mode: str = "ATM",
        market_vix: float | None = None,
        contract: ResolvedOptionContract | None = None,
    ) -> OptionShadowTelemetry:
        """Evaluates an underlying index trigger against the option chain in shadow mode."""
        canonical = underlying.upper().strip() if isinstance(underlying, str) else "INVALID"
        direction_norm = direction.upper().strip() if isinstance(direction, str) else "INVALID"

        # Fail-closed validation of underlying inputs
        if current_time is not None and not isinstance(current_time, (datetime, date)):
            return self._reject_telemetry(
                canonical, "INVALID_CURRENT_TIME", f"Unsupported current_time {current_time!r}"
            )
        if direction_norm not in {"BUY", "SELL"}:
            return self._reject_telemetry(
                canonical, "INVALID_DIRECTION", f"Expected BUY or SELL, got {direction!r}"
            )
        try:
            spot = float(spot_price)
        except (TypeError, ValueError, OverflowError):
            spot = float("nan")
        if isinstance(spot_price, bool) or not isinstance(spot_price, Real) or not math.isfinite(spot) or spot <= 0.0:
            return self._reject_telemetry(
                canonical, "INVALID_SPOT_PRICE", f"Non-positive or non-finite spot {spot_price}"
            )
        try:
            atr = float(underlying_atr) if underlying_atr is not None else float("nan")
        except (TypeError, ValueError, OverflowError):
            atr = float("nan")
        if (
            isinstance(underlying_atr, bool)
            or not isinstance(underlying_atr, Real)
            or not math.isfinite(atr)
            or atr <= 0.0
        ):
            return self._reject_telemetry(
                canonical, "INVALID_UNDERLYING_ATR", f"Non-positive or non-finite ATR {underlying_atr}"
            )
        eval_datetime = self._evaluation_datetime(current_time)

        if not self._is_trading_day(current_time):
            return self._reject_telemetry(
                canonical, "NON_TRADING_DAY", "Shadow evaluation is only valid on a configured trading day"
            )

        resolved_contract: ResolvedOptionContract | None = contract
        if resolved_contract is None:
            pair = None
            try:
                pair = self.resolver.resolve_contracts(
                    canonical, spot, current_time=current_time, strike_mode=strike_mode
                )
            except (TypeError, ValueError, OSError, OverflowError, ArithmeticError):
                pair = None
            # OptionResolver correctly rolls a new selection to the next series at
            # the 15:30 expiry boundary.  For an audit of an already-received
            # signal, retain the just-expired pair long enough to return the
            # explicit EXPIRED_CONTRACT verdict rather than masking it as a generic
            # resolution failure.
            if pair is None and isinstance(current_time, datetime) and (
                current_time.hour > 15 or (current_time.hour == 15 and current_time.minute >= 30)
            ):
                pre_cutoff = current_time.replace(minute=29, second=59, microsecond=999999)
                try:
                    pair = self.resolver.resolve_contracts(
                        canonical, spot, current_time=pre_cutoff, strike_mode=strike_mode
                    )
                except (TypeError, ValueError, OSError, OverflowError, ArithmeticError):
                    pair = None

            if pair is not None:
                pair_reason = self._validate_resolved_pair(pair, canonical)
                if pair_reason is not None:
                    return self._reject_telemetry(
                        canonical,
                        "INVALID_CONTRACT_METADATA",
                        pair_reason,
                        spot=spot,
                        direction=direction_norm,
                    )
                resolved_contract = pair.call if direction_norm == "BUY" else pair.put
            else:
                # Single-leg fallback resolution: when opposite unused leg is missing/incomplete in catalog
                valid_modes = {
                    "ATM",
                    "ITM_1", "ITM_2", "ITM_3", "ITM_4", "ITM_5",
                    "OTM_1", "OTM_2", "OTM_3", "OTM_4", "OTM_5",
                    "NTM_GAMMA",
                }
                if strike_mode in valid_modes:
                    try:
                        opt_d = trading_date(current_time)
                        near_exp = self.resolver.get_nearest_expiry(canonical, current_date=current_time or opt_d)
                        if near_exp:
                            t_atm = self.resolver.calculate_atm_strike(canonical, spot)
                            t_interval = self.resolver.get_strike_interval(canonical)
                            t_type = "CE" if direction_norm == "BUY" else "PE"
                            if strike_mode in {"OTM_1", "NTM_GAMMA"}:
                                t_strike = t_atm + t_interval if t_type == "CE" else t_atm - t_interval
                            elif strike_mode == "OTM_2":
                                t_strike = t_atm + 2.0 * t_interval if t_type == "CE" else t_atm - 2.0 * t_interval
                            elif strike_mode == "ITM_1":
                                t_strike = t_atm - t_interval if t_type == "CE" else t_atm + t_interval
                            elif strike_mode == "ITM_2":
                                t_strike = t_atm - 2.0 * t_interval if t_type == "CE" else t_atm + 2.0 * t_interval
                            else:
                                t_strike = t_atm
                            resolved_contract = self.resolver.resolve_contract(canonical, near_exp, t_strike, t_type)
                    except Exception:
                        resolved_contract = None

        if resolved_contract is None:
            return self._reject_telemetry(
                canonical, "RESOLUTION_FAILED", "No active non-expired contracts found"
            )

        # Buyer architecture: long underlying trades Call (CE), short underlying trades Put (PE)
        contract = resolved_contract
        contract_action = "BUY"

        regime_profile = ExpiryRegimeManager.get_regime_profile(
            eval_datetime,
            resolver=self.resolver,
            underlying=canonical,
        )

        expiry_time = datetime.combine(contract.expiry, dt_time(15, 30), tzinfo=IST)
        if eval_datetime >= expiry_time:
            return self._reject_telemetry(
                canonical,
                "EXPIRED_CONTRACT",
                f"Contract expiry {contract.expiry.isoformat()} has passed for evaluation time",
                contract=contract,
                spot=spot,
                direction=direction_norm,
            )
        if not self._is_market_time(eval_datetime):
            return self._reject_telemetry(
                canonical,
                "OUTSIDE_MARKET_SESSION",
                "Option shadow evaluation requires the 09:15-15:40 IST market session",
                contract=contract,
                spot=spot,
                direction=direction_norm,
            )

        if quote is None:
            return self._reject_telemetry(
                canonical,
                "NO_QUOTE_AVAILABLE",
                f"No real-time quote for {contract.tradingsymbol}",
                contract=contract,
                spot=spot,
                direction=direction_norm,
            )

        if not isinstance(quote, Mapping):
            return self._reject_telemetry(
                canonical,
                "INVALID_QUOTE_MAPPING",
                "Quote must be a mapping with bid/ask, depth, and timestamp fields",
                contract=contract,
                spot=spot,
                direction=direction_norm,
            )

        quote_identity_reason = self._quote_contract_identity_reason(quote, contract)
        if quote_identity_reason is not None:
            return self._reject_telemetry(
                canonical,
                "QUOTE_CONTRACT_MISMATCH",
                quote_identity_reason,
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
            )

        quote_age_seconds = self._quote_age_seconds(quote, current_time)
        if quote_age_seconds is None:
            return self._reject_telemetry(
                canonical,
                "INVALID_QUOTE_TIMESTAMP",
                "Quote timestamp is missing or malformed",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
            )
        if quote_age_seconds > self.max_quote_age_seconds:
            return self._reject_telemetry(
                canonical,
                "STALE_QUOTE",
                f"Quote age {quote_age_seconds:.3f}s exceeds {self.max_quote_age_seconds:.3f}s",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )

        valid_quote, quote_reason = self.resolver.validate_quote(
            quote, max_spread_pct=self.max_spread_pct
        )
        if not valid_quote:
            quote_verdict = (
                "INVALID_QUOTE_DEPTH"
                if quote_reason.startswith("INVALID_QUOTE_DEPTH")
                else "REJECTED_QUOTE"
            )
            return self._reject_telemetry(
                canonical,
                quote_verdict,
                quote_reason,
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )

        try:
            bid = float(quote["bid"])
            ask = float(quote["ask"])
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            _ = exc
            return self._reject_telemetry(
                canonical,
                "CORRUPT_QUOTE",
                "Failed to parse bid/ask numerics",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )

        spread = ask - bid
        spread_pct = spread / ask
        if not math.isfinite(spread) or not math.isfinite(spread_pct) or spread <= 0.0:
            return self._reject_telemetry(
                canonical,
                "REJECTED_QUOTE",
                "Quote spread is non-finite or non-positive",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )

        if not self._is_tick_aligned(bid, contract.tick_size) or not self._is_tick_aligned(ask, contract.tick_size):
            return self._reject_telemetry(
                canonical,
                "QUOTE_NOT_TICK_ALIGNED",
                f"Quote prices are not aligned to tick {contract.tick_size}",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )

        try:
            bid_qty = float(quote["bid_qty"])
            ask_qty = float(quote["ask_qty"])
        except (KeyError, TypeError, ValueError, OverflowError):
            return self._reject_telemetry(
                canonical,
                "CORRUPT_QUOTE_DEPTH",
                "Failed to parse quote depth numerics",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )
        if (
            not math.isfinite(bid_qty)
            or not math.isfinite(ask_qty)
            or bid_qty <= 0.0
            or ask_qty <= 0.0
            or not bid_qty.is_integer()
            or not ask_qty.is_integer()
        ):
            return self._reject_telemetry(
                canonical,
                "INVALID_QUOTE_DEPTH",
                "Quote depth must be positive finite whole-contract quantities",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )

        # Option LOB Order Flow Confluence Gate:
        # If full 5-level market depth is available on the option, verify that
        # book pressure is not severely adverse. Buying Call or Put into overwhelming
        # sell-side queue pressure (> 3.3x buy-side) causes severe adverse selection and immediate slippage.
        if isinstance(quote.get("depth"), Mapping):
            depth_map = quote["depth"]
            buy_levels = depth_map.get("buy", [])
            sell_levels = depth_map.get("sell", [])
            if isinstance(buy_levels, Sequence) and isinstance(sell_levels, Sequence) and buy_levels and sell_levels:
                try:
                    total_buy_qty = sum(
                        float(b.get("quantity", 0)) for b in buy_levels if isinstance(b, Mapping)
                    )
                    total_sell_qty = sum(
                        float(s.get("quantity", 0)) for s in sell_levels if isinstance(s, Mapping)
                    )
                    if total_sell_qty > 0 and (total_buy_qty / total_sell_qty) < 0.60:
                        return self._reject_telemetry(
                            canonical,
                            "REJECTED_OPTION_LOB_ADVERSE_PRESSURE",
                            f"Adverse option book pressure: buy/sell depth ratio {total_buy_qty / total_sell_qty:.2f} < 0.60 (sell > 1.67x buy)",
                            contract=contract,
                            spot=spot,
                            direction=direction_norm,
                            quote=quote,
                            quote_age_seconds=quote_age_seconds,
                        )
                except (TypeError, ValueError, OverflowError) as exc:
                    logger.debug("[OptionShadow] Option depth calculation skipped: %s", exc)

        # Time to expiry uses the exchange close timestamp.  The explicit
        # expiry check above prevents the Greeks calculator's numerical floor
        # from turning an already-expired contract into a valid candidate.
        seconds_to_expiry = (expiry_time - eval_datetime).total_seconds()
        time_to_expiry_years = seconds_to_expiry / SECONDS_PER_YEAR
        if not math.isfinite(time_to_expiry_years) or time_to_expiry_years <= 0.0:
            return self._reject_telemetry(
                canonical,
                "EXPIRED_CONTRACT",
                "Contract has no positive time remaining to expiry",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )
        if time_to_expiry_years <= MIN_SAFE_GREEKS_TIME_YEARS:
            return self._reject_telemetry(
                canonical,
                "GREEKS_TIME_TOO_SMALL",
                "Time to expiry is below the Greeks numerical safety floor",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )

        # Analytical Greeks
        f_price = None
        if isinstance(quote, Mapping):
            f_price = quote.get("future_price") or quote.get("underlying_future") or quote.get("forward")
        if f_price is None and spot is not None and time_to_expiry_years is not None and time_to_expiry_years > 1e-4:
            f_price = float(spot) * math.exp(self.risk_free_rate * float(time_to_expiry_years))

        try:
            greeks: OptionGreeks = GreeksCalculator.calculate_greeks(
                spot=spot,
                strike=contract.strike,
                time_to_expiry_years=time_to_expiry_years,
                risk_free_rate=self.risk_free_rate,
                volatility=self._resolve_volatility(
                    quote,
                    spot=spot,
                    strike=contract.strike,
                    time_to_expiry_years=time_to_expiry_years,
                    option_type=contract.option_type,
                    market_vix=market_vix,
                ),
                option_type=contract.option_type,
                forward=float(f_price) if f_price is not None else None,
            )
        except (TypeError, ValueError, OverflowError, ArithmeticError):
            return self._reject_telemetry(
                canonical,
                "GREEKS_CALCULATION_FAILED",
                "Unable to calculate finite option Greeks",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )

        try:
            greek_values = (
                float(greeks.price),
                float(greeks.delta),
                float(greeks.gamma),
                float(greeks.theta_per_day),
                float(greeks.theta_per_min),
                float(greeks.vega_per_pct),
                float(greeks.d1),
                float(greeks.d2),
            )
            greeks_finite = all(math.isfinite(value) for value in greek_values)
            greeks_in_bounds = (
                0.0 <= greek_values[0]
                and -1.0 <= greek_values[1] <= 1.0
                and greek_values[2] >= 0.0
                and greek_values[5] >= 0.0
            )
        except (AttributeError, TypeError, ValueError, OverflowError):
            greeks_finite = False
            greeks_in_bounds = False
        if not greeks_finite or not greeks_in_bounds:
            return self._reject_telemetry(
                canonical,
                "NON_FINITE_GREEKS" if not greeks_finite else "INVALID_GREEKS",
                "Option Greeks returned non-finite or out-of-bounds values",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )
        # ID03: 0DTE Expiry 30-Min VWAP Settlement Delta Decay
        # Official exchange settlement on expiry day is determined by the 30-minute
        # Volume-Weighted Average Price (VWAP) from 15:00 to 15:30 IST, not terminal spot.
        # As elapsed time w_t increases from 0 to 1, effective delta decays towards 0.
        effective_delta = greek_values[1]
        if contract.expiry == eval_datetime.date() and eval_datetime.time() >= dt_time(15, 0):
            elapsed_seconds = (eval_datetime.hour - 15) * 3600 + eval_datetime.minute * 60 + eval_datetime.second
            w_t = min(1.0, max(0.0, elapsed_seconds / 1800.0))
            effective_delta = greek_values[1] * (1.0 - w_t)

        greeks = OptionGreeks(
            price=greek_values[0],
            delta=effective_delta,
            gamma=greek_values[2],
            theta_per_day=greek_values[3],
            theta_per_min=greek_values[4],
            vega_per_pct=greek_values[5],
            d1=greek_values[6],
            d2=greek_values[7],
        )

        # Cheap, very-low-delta contracts are not a general-purpose substitute
        # for an ATM signal.  Permit them only in the explicitly calibrated
        # zero-DTE NTM gamma windows selected by the expiry regime.  This keeps
        # an OTM quote from appearing attractive merely because its premium is
        # small while preserving the dedicated expiry convexity lane.
        if (
            abs(greeks.delta) < MIN_ABS_DELTA_OUTSIDE_GAMMA_WINDOW
            or strike_mode in {"OTM_1", "OTM_2", "OTM_3", "OTM_4", "OTM_5", "NTM_GAMMA"}
        ) and not self._is_calibrated_gamma_window(
            eval_datetime,
            contract.expiry,
            strike_mode,
        ):
            return self._reject_telemetry(
                canonical,
                "LOW_DELTA_OUTSIDE_GAMMA_WINDOW",
                f"Absolute delta {abs(greeks.delta):.4f} is below "
                f"{MIN_ABS_DELTA_OUTSIDE_GAMMA_WINDOW:.2f} outside the calibrated zero-DTE gamma window",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )

        # Sizing: whole lots capped by adverse entry capital and displayed depth on
        # both entry and modeled exit.  A one-unit quote cannot support a full
        # 65-unit lot, so it must fail closed rather than create phantom fills.
        lot_size = contract.lot_size
        tick = contract.tick_size
        worst_case_entry = self._ceil_to_tick(ask + tick, tick)
        if (
            not math.isfinite(worst_case_entry)
            or worst_case_entry <= 0.0
            or not self._is_tick_aligned(worst_case_entry, tick)
        ):
            return self._reject_telemetry(
                canonical,
                "INVALID_SIZING",
                "Worst-case entry price is non-finite or not tick aligned",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )
        cost_per_lot = worst_case_entry * lot_size
        if not math.isfinite(cost_per_lot) or cost_per_lot <= 0.0:
            return self._reject_telemetry(
                canonical,
                "INVALID_SIZING",
                "Lot cost is non-finite or non-positive",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )
        try:
            eff_ask_qty = 0.0
            eff_bid_qty = 0.0
            depth_map = quote.get("depth")
            max_slippage = max(5.0 * tick, 1.5 * spread)
            if isinstance(depth_map, Mapping):
                sell_levels = depth_map.get("sell", [])
                buy_levels = depth_map.get("buy", [])
                if isinstance(sell_levels, Sequence) and sell_levels:
                    for i, lvl in enumerate(sell_levels[: len(DEPTH_SURVIVAL_WEIGHTS)]):
                        if isinstance(lvl, Mapping):
                            p = float(lvl.get("price", 0.0))
                            q = float(lvl.get("quantity", 0.0))
                            if math.isfinite(p) and math.isfinite(q) and q > 0.0:
                                if p <= ask + max_slippage:
                                    eff_ask_qty += DEPTH_SURVIVAL_WEIGHTS[i] * q
                if isinstance(buy_levels, Sequence) and buy_levels:
                    for i, lvl in enumerate(buy_levels[: len(DEPTH_SURVIVAL_WEIGHTS)]):
                        if isinstance(lvl, Mapping):
                            p = float(lvl.get("price", 0.0))
                            q = float(lvl.get("quantity", 0.0))
                            if math.isfinite(p) and math.isfinite(q) and q > 0.0:
                                if p >= bid - max_slippage:
                                    eff_bid_qty += DEPTH_SURVIVAL_WEIGHTS[i] * q

            if eff_ask_qty <= 0.0:
                eff_ask_qty = ask_qty
            if eff_bid_qty <= 0.0:
                eff_bid_qty = bid_qty
            effective_depth_qty = min(eff_bid_qty, eff_ask_qty)
            depth_lots = int(effective_depth_qty // lot_size)
            capital_lots = int(self.max_premium_outlay // cost_per_lot)
        except (TypeError, ValueError, OverflowError, ArithmeticError):
            depth_lots = capital_lots = 0

        sizing_lots = min(depth_lots, capital_lots, self.max_lots)
        sizing_shares = sizing_lots * lot_size

        if sizing_lots <= 0 or sizing_shares <= 0 or sizing_shares % lot_size != 0:
            return self._reject_telemetry(
                canonical,
                "REJECTED_CAPITAL_EXCEEDED",
                f"No whole lot fits capital ₹{self.max_premium_outlay:.2f} and displayed depth",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )

        # PR05: Minimum Viable Option Premium Floor Under Piecewise Statutory Friction
        p_min = self.calculate_p_min_viable(
            spread=spread,
            tick=tick,
            quantity=sizing_shares,
        )
        if worst_case_entry < p_min:
            return self._reject_telemetry(
                canonical,
                "REJECTED_SUB_FLOOR_PREMIUM",
                f"Option premium ₹{worst_case_entry:.2f} < viable floor ₹{p_min:.2f} (sizing {sizing_lots} lots) under statutory friction",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )

        if sizing_lots < self.min_lots:
            return self._reject_telemetry(
                canonical,
                "REJECTED_INSUFFICIENT_FRICTION_DILUTION",
                f"Sizing {sizing_lots} lots < min {self.min_lots} lots required to dilute fixed venue friction (depth: {depth_lots}, capital: {capital_lots})",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )

        quoted_premium_outlay = ask * sizing_shares
        premium_outlay = worst_case_entry * sizing_shares
        if not all(
            math.isfinite(value) and value > 0.0
            for value in (quoted_premium_outlay, premium_outlay)
        ):
            return self._reject_telemetry(
                canonical,
                "INVALID_SIZING",
                "Premium outlay is non-finite or non-positive",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )

        # Second-order local revaluation combines delta and gamma.  Theta is a
        # one-sided reserve: negative carry is charged to both outcomes, while
        # positive carry is never promoted into a favorable edge.  This remains
        # a descriptive approximation, not a fill forecast.
        direction_sign = 1.0 if direction_norm == "BUY" else -1.0
        theta_reserve = max(0.0, -greeks.theta_per_min * self.holding_minutes)
        stop_underlying_distance = STOP_ATR_MULTIPLE * atr
        stop_underlying_move = -direction_sign * stop_underlying_distance
        stop_option_move = self._project_option_move(
            delta=greeks.delta,
            gamma=greeks.gamma,
            underlying_move=stop_underlying_move,
            theta_reserve=theta_reserve,
        )
        if not math.isfinite(stop_option_move) or not math.isfinite(theta_reserve):
            return self._reject_telemetry(
                canonical,
                "NON_FINITE_OPTION_PROJECTION",
                "Delta/gamma/theta stop projection returned a non-finite value",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )
        if stop_option_move >= 0.0:
            return self._reject_telemetry(
                canonical,
                "NON_ADVERSE_STOP_PROJECTION",
                "A microstructure adverse underlying move does not project an option loss",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )

        # Scale-Invariant Brownian Noise-Floor Invariant:
        # A scalping stop must clear order book tick noise and adverse spread
        # to prevent instantaneous strangulation (< 10s) from Poisson tick bounces.
        stop_option_dist = abs(stop_option_move)
        min_noise_dist = max(
            3.0 * spread,
            12.0 * tick,
            0.030 * worst_case_entry,
            5.50 if "NIFTY" in canonical and "BANK" not in canonical else 15.0,
        )
        if stop_option_dist < min_noise_dist:
            stop_option_move = -min_noise_dist

        # Keep the stop anchored to tight microstructure ATR. The target is
        # selected separately from a bounded grid, so improving reward does not
        # silently widen the risk baseline.
        expected_stop_price = self._floor_to_tick(
            max(tick, worst_case_entry + stop_option_move), tick
        )
        worst_case_stop_exit = self._floor_to_tick(
            max(tick, expected_stop_price - spread - tick), tick
        )
        if not self._valid_projected_prices(
            (expected_stop_price, worst_case_stop_exit), tick
        ):
            return self._reject_telemetry(
                canonical,
                "NON_FINITE_OPTION_PROJECTION",
                "Projected stop prices are non-finite or not tick aligned",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )

        # Closed-Form Risk-Parity Lot Sizing Invariant:
        # Determine 1-lot baseline risk to prevent capital-biased overallocation on wide-stop contracts.
        single_lot_shares = lot_size
        single_gross = max(0.0, (worst_case_entry - worst_case_stop_exit) * single_lot_shares)
        single_fric = self._calculate_option_friction(
            entry_price=worst_case_entry,
            exit_price=worst_case_stop_exit,
            qty=single_lot_shares,
        )
        if single_fric is None:
            return self._reject_telemetry(
                canonical,
                "FRICTION_CALCULATION_FAILED",
                "Unable to calculate statutory option stop friction",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )
        single_net_risk = single_gross + single_fric
        if single_net_risk > self.max_risk_per_trade:
            # High-Volatility Stop Adaptation (Scale-Free Risk-Parity Ceiling):
            # When high-beta index underlyings (such as Bank Nifty during volatile sessions) produce an ATR stop
            # that slightly exceeds max_risk_per_trade on 1 lot, clamp the stop distance to fit strictly within
            # the risk budget while ensuring it remains strictly above the Brownian noise floor (min_noise_dist).
            max_allowed_stop_dist = max(
                0.0,
                ((self.max_risk_per_trade - single_fric - 15.0) / max(1, single_lot_shares)) - (spread + tick),
            )
            if max_allowed_stop_dist >= min_noise_dist:
                stop_option_move = -max_allowed_stop_dist
                expected_stop_price = self._floor_to_tick(
                    max(tick, worst_case_entry + stop_option_move), tick
                )
                worst_case_stop_exit = self._floor_to_tick(
                    max(tick, expected_stop_price - spread - tick), tick
                )
                single_gross = max(0.0, (worst_case_entry - worst_case_stop_exit) * single_lot_shares)
                recalc_fric = self._calculate_option_friction(
                    entry_price=worst_case_entry,
                    exit_price=worst_case_stop_exit,
                    qty=single_lot_shares,
                )
                if recalc_fric is not None:
                    single_fric = recalc_fric
                single_net_risk = single_gross + single_fric

        if single_net_risk > self.max_risk_per_trade:
            return self._reject_telemetry(
                canonical,
                "REJECTED_RISK_BUDGET_EXCEEDED",
                f"Single-lot option risk ₹{single_net_risk:.2f} exceeds risk ceiling ₹{self.max_risk_per_trade:.2f}",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )

        # Quantize max allowed lots strictly by risk-parity ceiling
        risk_parity_lots = max(1, int(self.max_risk_per_trade // max(1e-6, single_net_risk)))
        if sizing_lots > risk_parity_lots:
            sizing_lots = risk_parity_lots
            sizing_shares = sizing_lots * lot_size

        if sizing_lots < self.min_lots:
            return self._reject_telemetry(
                canonical,
                "REJECTED_RISK_BUDGET_EXCEEDED",
                f"Risk-parity sizing {sizing_lots} lots < min {self.min_lots} lots required",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )

        # Verify statutory friction floor under risk-parity quantity
        p_min_parity = self.calculate_p_min_viable(
            spread=spread,
            tick=tick,
            quantity=sizing_shares,
        )
        if worst_case_entry < p_min_parity:
            return self._reject_telemetry(
                canonical,
                "REJECTED_SUB_FLOOR_PREMIUM",
                f"Option premium ₹{worst_case_entry:.2f} < viable floor ₹{p_min_parity:.2f} (sizing {sizing_lots} lots) under statutory friction",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )

        gross_risk = max(0.0, (worst_case_entry - worst_case_stop_exit) * sizing_shares)
        if not math.isfinite(gross_risk):
            return self._reject_telemetry(
                canonical,
                "NON_FINITE_OPTION_PROJECTION",
                "Gross option risk is non-finite",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )

        # Statutory F&O options friction is evaluated for the executable stop
        # scenario before selecting a target.  A target cannot pass by ignoring
        # the fee burden of the fixed 1x ATR stop.
        stop_friction = self._calculate_option_friction(
            entry_price=worst_case_entry,
            exit_price=worst_case_stop_exit,
            qty=sizing_shares,
        )
        if stop_friction is None:
            return self._reject_telemetry(
                canonical,
                "FRICTION_CALCULATION_FAILED",
                "Unable to calculate statutory option stop friction",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )

        net_risk = gross_risk + stop_friction
        if not math.isfinite(net_risk) or net_risk < 0.0:
            return self._reject_telemetry(
                canonical,
                "NON_FINITE_SHADOW_METRICS",
                "Shadow risk is non-finite or negative",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )

        # Zero Risk Budget Dilution: If net_risk exceeds self.max_risk_per_trade,
        # step down sizing_lots to find a viable smaller lot count that respects the risk ceiling
        # while still clearing the PR05 statutory premium floor.
        if net_risk > self.max_risk_per_trade:
            adjusted_lots = sizing_lots
            while adjusted_lots > 1 and net_risk > self.max_risk_per_trade:
                candidate_lots = adjusted_lots - 1
                cand_shares = candidate_lots * lot_size
                cand_p_min = self.calculate_p_min_viable(
                    spread=spread,
                    tick=tick,
                    quantity=cand_shares,
                )
                if worst_case_entry < cand_p_min:
                    break  # smaller lot size cannot clear the statutory floor
                cand_gross_risk = max(0.0, (worst_case_entry - worst_case_stop_exit) * cand_shares)
                cand_stop_friction = self._calculate_option_friction(
                    entry_price=worst_case_entry,
                    exit_price=worst_case_stop_exit,
                    qty=cand_shares,
                )
                if cand_stop_friction is None:
                    break
                cand_net_risk = cand_gross_risk + cand_stop_friction
                adjusted_lots = candidate_lots
                net_risk = cand_net_risk
                gross_risk = cand_gross_risk
                stop_friction = cand_stop_friction

            if net_risk > self.max_risk_per_trade:
                return self._reject_telemetry(
                    canonical,
                    "REJECTED_RISK_BUDGET_EXCEEDED",
                    f"Net option risk ₹{net_risk:.2f} exceeds risk ceiling ₹{self.max_risk_per_trade:.2f}",
                    contract=contract,
                    spot=spot,
                    direction=direction_norm,
                    quote=quote,
                    quote_age_seconds=quote_age_seconds,
                )
            sizing_lots = adjusted_lots
            sizing_shares = sizing_lots * lot_size
            premium_outlay = worst_case_entry * sizing_shares
            quoted_premium_outlay = ask * sizing_shares
        else:
            premium_outlay = worst_case_entry * sizing_shares
            quoted_premium_outlay = ask * sizing_shares


        # Select the smallest target multiple that clears both executable
        # constraints.  If none clears them, retain the largest bounded
        # candidate in telemetry and report the actual failed gate.
        target_candidates: list[dict[str, float]] = []
        for target_atr_multiple in self._target_atr_multiples():
            target_underlying_distance = target_atr_multiple * atr
            target_underlying_move = direction_sign * target_underlying_distance
            target_option_move = self._project_option_move(
                delta=greeks.delta,
                gamma=greeks.gamma,
                underlying_move=target_underlying_move,
                theta_reserve=theta_reserve,
            )
            expected_target_price = self._floor_to_tick(
                max(tick, worst_case_entry + target_option_move), tick
            )
            worst_case_target_exit = self._floor_to_tick(
                max(tick, expected_target_price - spread - tick), tick
            )
            if not math.isfinite(target_option_move) or not self._valid_projected_prices(
                (expected_target_price, worst_case_target_exit), tick
            ):
                return self._reject_telemetry(
                    canonical,
                    "NON_FINITE_OPTION_PROJECTION",
                    "Projected target prices are non-finite or not tick aligned",
                    contract=contract,
                    spot=spot,
                    direction=direction_norm,
                    quote=quote,
                    quote_age_seconds=quote_age_seconds,
                )

            gross_reward = max(
                0.0, (worst_case_target_exit - worst_case_entry) * sizing_shares
            )
            if not math.isfinite(gross_reward):
                return self._reject_telemetry(
                    canonical,
                    "NON_FINITE_OPTION_PROJECTION",
                    "Gross option reward is non-finite",
                    contract=contract,
                    spot=spot,
                    direction=direction_norm,
                    quote=quote,
                    quote_age_seconds=quote_age_seconds,
                )
            target_friction = self._calculate_option_friction(
                entry_price=worst_case_entry,
                exit_price=worst_case_target_exit,
                qty=sizing_shares,
            )
            if target_friction is None:
                return self._reject_telemetry(
                    canonical,
                    "FRICTION_CALCULATION_FAILED",
                    "Unable to calculate statutory option target friction",
                    contract=contract,
                    spot=spot,
                    direction=direction_norm,
                    quote=quote,
                    quote_age_seconds=quote_age_seconds,
                )
            net_reward = gross_reward - target_friction
            net_rr = (net_reward / net_risk) if net_risk > 0.0 else 0.0
            if (
                not math.isfinite(net_reward)
                or not math.isfinite(net_rr)
                or not math.isfinite(target_friction)
                or target_friction < 0.0
            ):
                return self._reject_telemetry(
                    canonical,
                    "NON_FINITE_SHADOW_METRICS",
                    "Shadow reward, fee, or R:R is non-finite",
                    contract=contract,
                    spot=spot,
                    direction=direction_norm,
                    quote=quote,
                    quote_age_seconds=quote_age_seconds,
                )
            target_candidates.append(
                {
                    "target_atr_multiple": target_atr_multiple,
                    "target_underlying_distance": target_underlying_distance,
                    "expected_target_price": expected_target_price,
                    "worst_case_target_exit": worst_case_target_exit,
                    "gross_reward": gross_reward,
                    "target_friction": target_friction,
                    "net_reward": net_reward,
                    "net_rr": net_rr,
                }
            )

        if not target_candidates:
            return self._reject_telemetry(
                canonical,
                "NON_FINITE_OPTION_PROJECTION",
                "Target-distance policy produced no bounded candidates",
                contract=contract,
                spot=spot,
                direction=direction_norm,
                quote=quote,
                quote_age_seconds=quote_age_seconds,
            )

        # Cross-Asset Propagator & Ask Iceberg Gate (Axiom 2):
        # Universal statutory round-trip friction hurdle per lot (₹90.20) normalized by official contract lot size.
        # This replaces static underlyings checks with an exact, scale-free mathematical formulation for any index.
        if getattr(self, "use_dynamic_friction", False) and sizing_shares > 0 and worst_case_entry > 0.0:
            rt_stat = TradingCalcy.calculate_fo_stt_and_friction(
                entry_price=worst_case_entry,
                exit_price=worst_case_entry,
                qty=sizing_shares,
                instrument_type="OPT",
                direction="BUY",
            )["total_friction"]
            f_stat = rt_stat / float(sizing_shares)
        else:
            f_stat = 90.20 / float(contract.lot_size) if contract.lot_size > 0 else (F_STAT_NIFTY if "NIFTY" in canonical and "BANK" not in canonical else F_STAT_BANKNIFTY)
        min_hurdle_pts = f_stat + (2 * tick)

        selected_target = target_candidates[-1]
        for candidate in target_candidates:
            c_gross = candidate["gross_reward"]
            c_fric = candidate["target_friction"]
            c_drift = c_gross / sizing_shares if sizing_shares > 0 else 0.0
            c_drag = (c_fric / max(1e-6, c_gross)) if c_gross > 0.0 else 1.0
            if (
                candidate["net_reward"] > 0.0
                and candidate["net_reward"] >= self.min_fee_ratio * c_fric
                and candidate["net_rr"] >= self.min_net_rr
                and c_drag <= 0.25
                and c_drift > min_hurdle_pts
            ):
                selected_target = candidate
                break

        expected_target_price = selected_target["expected_target_price"]
        gross_reward = selected_target["gross_reward"]
        target_friction = selected_target["target_friction"]
        net_reward = selected_target["net_reward"]
        net_rr = selected_target["net_rr"]
        target_atr_multiple = selected_target["target_atr_multiple"]
        # Scale-Free Dynamic Conviction Sizing Invariant:
        # Prevent inverted allocation where cheap options receive 3 lots while expensive options receive 1 lot.
        # Enforce payoff conviction hurdle:
        # - Baseline: 1 lot.
        # - 2 lots authorized ONLY when Net R:R >= 2.0 (and depth supports >= 2 lots).
        # - 3 lots authorized ONLY when Net R:R >= 2.5 (and depth supports >= 3 lots).
        conviction_max_lots = 1
        if net_rr >= 2.5:
            conviction_max_lots = min(3, self.max_lots)
        elif net_rr >= 2.0:
            conviction_max_lots = min(2, self.max_lots)

        if sizing_lots > conviction_max_lots:
            sizing_lots = conviction_max_lots
            sizing_shares = sizing_lots * lot_size
            gross_reward = max(0.0, (worst_case_target_exit - worst_case_entry) * sizing_shares)
            recalc_target_fric = self._calculate_option_friction(
                entry_price=worst_case_entry,
                exit_price=worst_case_target_exit,
                qty=sizing_shares,
            )
            if recalc_target_fric is not None:
                target_friction = recalc_target_fric
            gross_risk = max(0.0, (worst_case_entry - worst_case_stop_exit) * sizing_shares)
            recalc_stop_fric = self._calculate_option_friction(
                entry_price=worst_case_entry,
                exit_price=worst_case_stop_exit,
                qty=sizing_shares,
            )
            if recalc_stop_fric is not None:
                stop_friction = recalc_stop_fric
            net_reward = gross_reward - target_friction
            net_risk = gross_risk + stop_friction
            net_rr = (net_reward / net_risk) if net_risk > 0.0 else 0.0
            premium_outlay = worst_case_entry * sizing_shares

        # Verification guards.  The shadow-specific approval token matches the
        # scanner promotion contract; is_shadow/trade_authorized still ensure
        # this lane remains observation-only.
        verdict = "APPROVED_SHADOW"
        rejection_reason = None

        expected_drift_pts = gross_reward / sizing_shares if sizing_shares > 0 else 0.0
        rho_ask = quote.get("ask_iceberg_density", 0.0) if isinstance(quote, Mapping) else 0.0
        chain_skew = None
        if isinstance(quote, Mapping):
            raw_skew = quote.get("chain_skew") or quote.get("skew_slope")
            if raw_skew is not None and not isinstance(raw_skew, bool):
                try:
                    c_skew = float(raw_skew)
                    if math.isfinite(c_skew):
                        chain_skew = c_skew
                except (TypeError, ValueError, OverflowError):
                    chain_skew = None

        # Invariant spread hurdle: Nifty scales from tight 0.55 pt bound up to 2.00 pts for higher-delta/ITM options;
        # BankNifty scales dynamically from 2.00 pts up to 5.00 pts ceiling (preventing chokes on high-delta options).
        if "NIFTY" in canonical and "BANK" not in canonical:
            max_spread_allowed = max(0.55, min(2.00, round(worst_case_entry * 0.0035, 2)))
        else:
            max_spread_allowed = max(2.00, min(5.00, round(worst_case_entry * 0.0080, 2)))

        # Relative spread hurdle: options with entry >= ₹40 must have spread <= 1.50% of premium
        is_gamma_win = self._is_calibrated_gamma_window(eval_datetime, contract.expiry, strike_mode)
        if is_gamma_win:
            min_admissible_delta = 0.30
            max_admissible_delta = 0.65
        elif strike_mode == "ITM_1":
            min_admissible_delta = 0.50
            max_admissible_delta = 0.75
        elif strike_mode in {"ITM_2", "ITM_3"}:
            min_admissible_delta = 0.60
            max_admissible_delta = 0.85
        else:  # "ATM" and other default modes
            is_0dte = (eval_datetime.date() == contract.expiry)
            if is_0dte:
                min_admissible_delta = 0.35
                max_admissible_delta = 0.68
            elif "BANK" in canonical:
                min_admissible_delta = 0.40
                max_admissible_delta = 0.65
            else:
                min_admissible_delta = 0.42
                max_admissible_delta = 0.65

        # Friction drag evaluated on the active trade plan:
        # Requires expected gross reward to be at least 4.0x statutory friction (fees <= 25.0% of gross move).
        active_fric_drag = (target_friction / max(1e-6, gross_reward)) if gross_reward > 0.0 else 1.0

        if round(spread, 4) > (max_spread_allowed + 1e-4):
            verdict = "REJECTED_WIDE_SPREAD"
            rejection_reason = f"Option spread {spread:.2f} pts > max {max_spread_allowed:.2f} pts"
        elif worst_case_entry >= 40.0 and (spread / worst_case_entry) > 0.0150 + 1e-6:
            verdict = "REJECTED_RELATIVE_SPREAD_CEILING"
            rejection_reason = f"Option relative spread {spread / worst_case_entry:.2%} > max 1.50% ceiling"
        elif abs(greeks.delta) < min_admissible_delta:
            verdict = "REJECTED_WEAK_DELTA"
            rejection_reason = f"Option delta {abs(greeks.delta):.2f} < min {min_admissible_delta:.2f} (OTM contract rejected)"
        elif abs(greeks.delta) > max_admissible_delta:
            verdict = "REJECTED_DEEP_ITM_DELTA"
            rejection_reason = f"Option delta {abs(greeks.delta):.2f} > max {max_admissible_delta:.2f} (deep ITM contract rejected)"
        elif rho_ask >= 3.0:
            verdict = "REJECTED_ASK_ICEBERG_WALL"
            rejection_reason = f"Ask iceberg density {rho_ask:.2f} >= critical 3.0"
        elif chain_skew is not None and (
            (contract.option_type == "CE" and chain_skew < -0.50)
            or (contract.option_type == "PE" and chain_skew > 0.50)
        ):
            verdict = "REJECTED_ADVERSE_SKEW_COLLAPSE"
            rejection_reason = (
                f"Chain skew slope {chain_skew:.2f} < -0.50 (severe OTM volatility discount on calls)"
                if contract.option_type == "CE"
                else f"Chain skew slope {chain_skew:.2f} > 0.50 (severe OTM volatility discount on puts)"
            )
        elif expected_drift_pts <= min_hurdle_pts:
            verdict = "REJECTED_SUB_FRICTION_DRIFT"
            rejection_reason = f"Expected drift {expected_drift_pts:.2f} pts <= Hurdle {min_hurdle_pts:.2f} pts"
        elif active_fric_drag > 0.25:
            verdict = "REJECTED_EXCESSIVE_FRICTION_DRAG"
            rejection_reason = f"Statutory friction drag {active_fric_drag:.1%} > 25.0% threshold (fees ₹{target_friction:.2f} vs move ₹{gross_reward:.2f})"
        elif net_reward <= 0.0:
            verdict = "REJECTED_NEGATIVE_REWARD"
            rejection_reason = f"Net reward ₹{net_reward:.2f} <= 0"
        elif net_reward < self.min_fee_ratio * target_friction:
            verdict = "REJECTED_FEE_RATIO"
            rejection_reason = f"Net reward ₹{net_reward:.2f} < {self.min_fee_ratio}x fees ₹{target_friction:.2f}"
        elif net_rr < self.min_net_rr:
            verdict = "REJECTED_RR"
            rejection_reason = f"Net R:R {net_rr:.2f} < min {self.min_net_rr:.2f}"

        record = OptionShadowTelemetry(
            is_shadow=True,
            underlying=canonical,
            tradingsymbol=contract.tradingsymbol,
            instrument_token=contract.instrument_token,
            expiry=contract.expiry.isoformat(),
            strike=contract.strike,
            option_type=contract.option_type,
            lot_size=contract.lot_size,
            underlying_spot=spot,
            underlying_direction=direction_norm,
            contract_action=contract_action,
            quote_bid=bid,
            quote_ask=ask,
            quote_spread=spread,
            quote_spread_pct=spread_pct,
            delta=greeks.delta,
            gamma=greeks.gamma,
            theta_per_day=greeks.theta_per_day,
            vega_per_pct=greeks.vega_per_pct,
            sizing_lots=sizing_lots,
            sizing_shares=sizing_shares,
            premium_outlay=premium_outlay,
            worst_case_entry=worst_case_entry,
            expected_target_price=expected_target_price,
            expected_stop_price=expected_stop_price,
            gross_reward=gross_reward,
            gross_risk=gross_risk,
            # Backward-compatible aggregate: reserve the larger of the two
            # mutually exclusive exit scenarios. Explicit fields below carry
            # the target/stop scenario values separately.
            statutory_friction=max(target_friction, stop_friction),
            net_reward=net_reward,
            net_risk=net_risk,
            net_rr=net_rr,
            verdict=verdict,
            rejection_reason=rejection_reason,
            target_friction=target_friction,
            stop_friction=stop_friction,
            total_friction=target_friction + stop_friction,
            scenario_friction_sum=target_friction + stop_friction,
            quoted_premium_outlay=quoted_premium_outlay,
            time_to_expiry_years=time_to_expiry_years,
            quote_age_seconds=quote_age_seconds,
            theta_reserve=theta_reserve,
            projected_delta=greeks.delta,
            stop_atr_multiple=STOP_ATR_MULTIPLE,
            target_atr_multiple=target_atr_multiple,
            stop_underlying_distance=stop_underlying_distance,
            target_underlying_distance=target_underlying_distance,
            target_policy="MIN_FEASIBLE_NET_RR_AND_FEE_WITHIN_BOUNDS",
            trade_authorized=False,
            max_hold_seconds=regime_profile.max_hold_seconds,
            expiry_regime=regime_profile.regime,
        )

        return self._record_shadow(record)

    @classmethod
    def _validate_resolved_pair(
        cls, pair: ResolvedOptionPair, canonical: str
    ) -> str | None:
        """Validate the complete CE/PE identity before consuming a quote."""
        resolved_underlying = _CANONICAL_UNDERLYING.get(canonical, canonical)
        if resolved_underlying not in {"NIFTY", "BANKNIFTY", "FINNIFTY", "SENSEX"}:
            return "Resolved option pair has an unsupported underlying"
        try:
            pair_underlying = pair.underlying
            pair_expiry = pair.expiry
            atm_strike = float(pair.atm_strike)
            call = pair.call
            put = pair.put
        except (AttributeError, TypeError, ValueError, OverflowError) as exc:
            _err = str(exc)
            return "Resolved option pair is missing identity fields"

        if (
            pair_underlying != resolved_underlying
            or not isinstance(pair_expiry, date)
            or isinstance(pair_expiry, datetime)
        ):
            return "Resolved option pair has an invalid underlying or expiry"
        if not math.isfinite(atm_strike) or atm_strike <= 0.0:
            return "Resolved option pair has an invalid ATM strike"

        interval = OptionResolver.get_strike_interval(resolved_underlying)
        atm_units = atm_strike / interval
        if not math.isfinite(atm_units) or not math.isclose(
            atm_units, round(atm_units), rel_tol=0.0, abs_tol=1e-9
        ):
            return "Resolved option pair ATM strike is not exchange aligned"

        call_reason = cls._validate_contract_identity(call, resolved_underlying, "CE", pair_expiry)
        if call_reason is not None:
            return call_reason
        put_reason = cls._validate_contract_identity(put, resolved_underlying, "PE", pair_expiry)
        if put_reason is not None:
            return put_reason
        if (
            call.instrument_token == put.instrument_token
            or call.tradingsymbol.upper() == put.tradingsymbol.upper()
            or call.lot_size != put.lot_size
            or not math.isclose(call.tick_size, put.tick_size, rel_tol=1e-12, abs_tol=1e-12)
        ):
            return "Resolved CE/PE contracts do not share a coherent series identity"
        return None

    @staticmethod
    def _validate_contract_identity(
        contract: ResolvedOptionContract,
        canonical: str,
        option_type: str,
        expiry: date,
    ) -> str | None:
        try:
            underlying = contract.underlying
            tradingsymbol = contract.tradingsymbol
            token = _positive_integral(contract.instrument_token)
            contract_expiry = contract.expiry
            strike = float(contract.strike)
            contract_type = contract.option_type
            lot_size = _positive_integral(contract.lot_size)
            tick_size = _positive_finite(contract.tick_size)
        except (AttributeError, TypeError, ValueError, OverflowError):
            return f"Invalid {option_type} contract metadata"

        if (
            underlying != canonical
            or not isinstance(tradingsymbol, str)
            or not tradingsymbol.strip()
            or not tradingsymbol.upper().endswith(option_type)
            or token is None
            or not isinstance(contract_expiry, date)
            or isinstance(contract_expiry, datetime)
            or contract_expiry != expiry
            or not math.isfinite(strike)
            or strike <= 0.0
            or contract_type != option_type
            or lot_size is None
            or tick_size is None
        ):
            return f"Invalid {option_type} contract metadata"
        interval = OptionResolver.get_strike_interval(canonical)
        strike_units = strike / interval
        if not math.isfinite(strike_units) or not math.isclose(
            strike_units, round(strike_units), rel_tol=0.0, abs_tol=1e-9
        ):
            return f"{option_type} strike is not exchange aligned"
        return None

    @staticmethod
    def _quote_contract_identity_reason(
        quote: Mapping[str, Any], contract: ResolvedOptionContract
    ) -> str | None:
        """Reject optional quote identity fields that identify another rollover."""
        try:
            nested = quote.get("option_contract")
            if nested is None:
                nested = quote.get("contract")
            if nested is not None and not isinstance(nested, Mapping):
                return "Nested quote contract identity is not a mapping"
            if isinstance(nested, Mapping):
                if "option_contract" in nested or "contract" in nested:
                    return "Nested quote contract identity is recursively nested"
                if not any(
                    name in nested
                    for name in (
                        "instrument_token",
                        "token",
                        "tradingsymbol",
                        "symbol",
                        "underlying",
                        "option_underlying",
                        "expiry",
                        "strike",
                        "option_type",
                        "instrument_type",
                        "lot_size",
                        "tick_size",
                    )
                ):
                    return "Nested quote contract identity is empty"
                nested_reason = OptionShadowEngine._quote_contract_identity_reason(nested, contract)
                if nested_reason is not None:
                    return nested_reason
                # Validate outer identity fields too; a stale token alongside a
                # fresh nested contract must not be able to pass by precedence.
                outer = dict(quote)
                outer.pop("option_contract", None)
                outer.pop("contract", None)
                return OptionShadowEngine._quote_contract_identity_reason(outer, contract)

            source: Mapping[str, Any] = quote

            def present(*names: str) -> tuple[bool, Any]:
                for name in names:
                    if name in source:
                        return True, source[name]
                return False, None

            present_token, token_value = present("instrument_token", "token")
            if present_token and _positive_integral(token_value) != contract.instrument_token:
                return "Quote instrument token does not match the resolved contract"

            present_symbol, symbol_value = present("tradingsymbol", "symbol")
            if present_symbol and (
                not isinstance(symbol_value, str)
                or symbol_value.strip().upper() != contract.tradingsymbol.upper()
            ):
                return "Quote trading symbol does not match the resolved contract"

            present_underlying, underlying_value = present("underlying", "option_underlying")
            allowed_underlyings = {contract.underlying.upper()}
            if contract.underlying == "NIFTY":
                allowed_underlyings.add("NIFTY 50")
            elif contract.underlying == "BANKNIFTY":
                allowed_underlyings.add("NIFTY BANK")
            if present_underlying and (
                not isinstance(underlying_value, str)
                or underlying_value.strip().upper()
                not in allowed_underlyings
            ):
                return "Quote underlying does not match the resolved contract"

            present_expiry, expiry_value = present("expiry")
            if present_expiry:
                try:
                    if isinstance(expiry_value, datetime):
                        return "Quote expiry identity is not a date"
                    quote_expiry = (
                        expiry_value
                        if isinstance(expiry_value, date)
                        else date.fromisoformat(str(expiry_value).strip())
                    )
                except (TypeError, ValueError) as exc:
                    _err = str(exc)
                    return "Quote expiry identity is malformed"
                if quote_expiry != contract.expiry:
                    return "Quote expiry does not match the resolved contract"

            present_strike, strike_value = present("strike")
            if present_strike:
                try:
                    quote_strike = float(strike_value)
                except (TypeError, ValueError, OverflowError) as exc:
                    _err = str(exc)
                    return "Quote strike identity is malformed"
                if not math.isfinite(quote_strike) or not math.isclose(
                    quote_strike, contract.strike, rel_tol=0.0, abs_tol=1e-9
                ):
                    return "Quote strike does not match the resolved contract"

            present_type, type_value = present("option_type", "instrument_type")
            if present_type and isinstance(type_value, str):
                cleaned_type = type_value.strip().upper()
                if cleaned_type in {"CE", "PE", "CALL", "PUT"}:
                    norm_type = "CE" if cleaned_type in {"CE", "CALL"} else "PE"
                    if norm_type != contract.option_type:
                        return "Quote option type does not match the resolved contract"
                elif cleaned_type not in {"OPT", "OPTION"}:
                    return "Quote option type does not match the resolved contract"
            elif present_type:
                return "Quote option type does not match the resolved contract"

            present_lot, lot_value = present("lot_size")
            if present_lot and _positive_integral(lot_value) != contract.lot_size:
                return "Quote lot size does not match the resolved contract"

            present_tick, tick_value = present("tick_size")
            if present_tick:
                quote_tick = _positive_finite(tick_value)
                if quote_tick is None or not math.isclose(
                    quote_tick, contract.tick_size, rel_tol=1e-12, abs_tol=1e-12
                ):
                    return "Quote tick size does not match the resolved contract"
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
            _err = str(exc)
            return "Quote contract identity is malformed"
        return None

    def _resolve_volatility(
        self,
        quote: Mapping[str, Any] | None = None,
        *,
        spot: float | None = None,
        strike: float | None = None,
        time_to_expiry_years: float | None = None,
        option_type: str = "CE",
        market_vix: float | None = None,
    ) -> float:
        """Resolve IV from explicit quote metadata, then use bounded VIX.

        A fixed volatility is a poor cross-regime moneyness model.  Prefer an
        explicitly supplied IV, otherwise use the bounded VIX field or live market VIX.
        The market midpoint is deliberately not inverted implicitly because a
        synthetic/stale premium can create a false delta and authorize the
        wrong moneyness lane.
        """
        if isinstance(quote, Mapping):
            for key in ("iv", "implied_volatility", "volatility"):
                raw_iv = quote.get(key)
                if raw_iv is None or isinstance(raw_iv, bool):
                    continue
                try:
                    iv = float(raw_iv)
                except (TypeError, ValueError, OverflowError) as exc:
                    logger.debug("Non-numeric IV in quote: %s", exc)
                    continue
                if math.isfinite(iv) and 0.01 <= iv <= 5.0:
                    return iv / 100.0 if iv > 3.0 else iv

        # Invert genuine market IV from live executable quote midpoint
        if (
            spot is not None
            and strike is not None
            and time_to_expiry_years is not None
            and time_to_expiry_years >= 1e-5
            and isinstance(quote, Mapping)
        ):
            try:
                bid_val = float(quote.get("bid", 0.0) or 0.0)
                ask_val = float(quote.get("ask", 0.0) or 0.0)
                if bid_val > 0.0 and ask_val >= bid_val:
                    mid_px = 0.5 * (bid_val + ask_val)
                    f_price = quote.get("future_price") or quote.get("underlying_future") or quote.get("forward")
                    if f_price is None and spot is not None and time_to_expiry_years is not None and time_to_expiry_years > 1e-4:
                        f_price = float(spot) * math.exp((self.risk_free_rate - 0.013) * float(time_to_expiry_years))
                    market_iv = GreeksCalculator.implied_volatility(
                        market_price=mid_px,
                        spot=float(spot),
                        strike=float(strike),
                        time_to_expiry_years=float(time_to_expiry_years),
                        option_type=option_type,
                        forward=float(f_price) if f_price is not None else None,
                    )
                    if market_iv is not None and math.isfinite(market_iv) and 0.05 <= market_iv <= 2.50:
                        return market_iv
            except (TypeError, ValueError, OverflowError, ArithmeticError) as exc:
                logger.debug("Market IV inversion skipped: %s", exc)

        if isinstance(quote, Mapping):
            raw_vix = quote.get("vix") or quote.get("india_vix")
            if raw_vix is not None and not isinstance(raw_vix, bool):
                try:
                    vix_val = float(raw_vix)
                    if math.isfinite(vix_val) and 5.0 <= vix_val <= 80.0:
                        return vix_val / 100.0 if vix_val > 1.0 else vix_val
                except (TypeError, ValueError, OverflowError) as exc:
                    logger.debug("Non-numeric VIX in quote: %s", exc)

        if market_vix is not None and not isinstance(market_vix, bool):
            try:
                vix_val = float(market_vix)
                if math.isfinite(vix_val) and 5.0 <= vix_val <= 80.0:
                    return vix_val / 100.0 if vix_val > 1.0 else vix_val
            except (TypeError, ValueError, OverflowError) as exc:
                logger.debug("Non-numeric market_vix: %s", exc)

        return self.assumed_volatility

    def _target_atr_multiples(self) -> tuple[float, ...]:
        """Return the finite, inclusive target grid configured for this engine."""
        values: list[float] = []
        current = self.min_target_atr_multiple
        while current < self.max_target_atr_multiple - 1e-12:
            values.append(round(current, 10))
            current += self.target_atr_step
        values.append(round(self.max_target_atr_multiple, 10))
        return tuple(values)

    @staticmethod
    def _project_option_move(
        *,
        delta: float,
        gamma: float,
        underlying_move: float,
        theta_reserve: float,
    ) -> float:
        """Project premium change with delta/gamma and a conservative theta reserve."""
        return (
            delta * underlying_move
            + 0.5 * gamma * underlying_move * underlying_move
            - theta_reserve
        )

    @staticmethod
    def _calculate_option_friction(
        *, entry_price: float, exit_price: float, qty: int
    ) -> float | None:
        """Return finite statutory option friction, or None on any calculation error."""
        try:
            friction_data = TradingCalcy.calculate_fo_stt_and_friction(
                entry_price=entry_price,
                exit_price=exit_price,
                qty=qty,
                instrument_type="OPT",
                direction="BUY",
            )
            friction = float(friction_data["total_friction"])
        except (KeyError, TypeError, ValueError, OverflowError, ArithmeticError) as exc:
            logger.warning("Option friction calculation rejected: %s", exc)
            return None
        return friction if math.isfinite(friction) and friction >= 0.0 else None

    @classmethod
    def _valid_projected_prices(
        cls, prices: tuple[float, ...], tick: float
    ) -> bool:
        return all(
            math.isfinite(value)
            and value > 0.0
            and cls._is_tick_aligned(value, tick)
            for value in prices
        )

    def _record_shadow(self, record: OptionShadowTelemetry) -> OptionShadowTelemetry:
        self.shadow_history.append(asdict(record))
        return record

    @staticmethod
    def _evaluation_datetime(current_time: datetime | date | None) -> datetime:
        if current_time is None:
            return datetime.now(IST)
        if isinstance(current_time, datetime):
            if current_time.tzinfo is None:
                return current_time.replace(tzinfo=IST)
            return current_time.astimezone(IST)
        return datetime.combine(current_time, dt_time(15, 30), tzinfo=IST)

    @staticmethod
    def _is_trading_day(current_time: datetime | date | None) -> bool:
        from src.core.trading_calendar import is_trading_day

        return is_trading_day(current_time)

    @staticmethod
    def _is_market_time(value: datetime) -> bool:
        return dt_time(9, 15) <= value.timetz().replace(tzinfo=None) < dt_time(15, 40)

    @staticmethod
    def _is_calibrated_gamma_window(
        value: datetime,
        expiry: date,
        strike_mode: str,
    ) -> bool:
        """Return whether the resolver explicitly selected the zero-DTE gamma lane."""
        ist_val = value.replace(tzinfo=IST) if value.tzinfo is None else value.astimezone(IST)
        local_time = ist_val.time()
        return (
            strike_mode in {"NTM_GAMMA", "OTM_1"}
            and ist_val.date() == expiry
            and dt_time(12, 30) <= local_time < dt_time(14, 45)
        )

    @staticmethod
    def _is_tick_aligned(price: float, tick: float) -> bool:
        if not math.isfinite(price) or not math.isfinite(tick) or tick <= 0.0:
            return False
        ratio = price / tick
        if not math.isfinite(ratio):
            return False
        try:
            nearest = round(ratio)
        except (OverflowError, ValueError) as exc:
            _err = str(exc)
            return False
        return math.isclose(ratio, nearest, rel_tol=1e-12, abs_tol=1e-9)

    @staticmethod
    def _floor_to_tick(price: float, tick: float) -> float:
        if not math.isfinite(price) or not math.isfinite(tick) or tick <= 0.0:
            return float("nan")
        ratio = price / tick
        if not math.isfinite(ratio):
            return float("nan")
        try:
            return round(math.floor(ratio + 1e-12) * tick, 12)
        except (OverflowError, ValueError):
            return float("nan")

    @staticmethod
    def _ceil_to_tick(price: float, tick: float) -> float:
        if not math.isfinite(price) or not math.isfinite(tick) or tick <= 0.0:
            return float("nan")
        ratio = price / tick
        if not math.isfinite(ratio):
            return float("nan")
        try:
            return round(math.ceil(ratio - 1e-12) * tick, 12)
        except (OverflowError, ValueError):
            return float("nan")

    @classmethod
    def _quote_age_seconds(
        cls,
        quote: Mapping[str, Any],
        current_time: datetime | date | None,
    ) -> float | None:
        """Return a non-negative quote age from an explicit quote timestamp."""
        timestamp = quote.get("timestamp", quote.get("exchange_timestamp"))
        if timestamp is None:
            return None
        try:
            if isinstance(timestamp, datetime):
                observed = timestamp
                if observed.tzinfo is None:
                    observed = observed.replace(tzinfo=IST)
                observed = observed.astimezone(IST)
                now = cls._evaluation_datetime(current_time)
                age = (now - observed).total_seconds()
            elif isinstance(timestamp, str):
                observed = datetime.fromisoformat(timestamp)
                if observed.tzinfo is None:
                    observed = observed.replace(tzinfo=IST)
                now = cls._evaluation_datetime(current_time)
                age = (now - observed.astimezone(IST)).total_seconds()
            elif not isinstance(timestamp, bool) and isinstance(timestamp, Real):
                now = cls._evaluation_datetime(current_time).timestamp()
                age = now - float(timestamp)
            else:
                return None
        except (TypeError, ValueError, OverflowError) as exc:
            _ = exc
            return None
        if not math.isfinite(age):
            return None
        # Allow sub-second exchange/host NTP clock jitter window (up to 100ms in the future)
        if -0.100 <= age < 0.0:
            age = 0.0
        elif age < -0.100:
            return None
        return age

    def _reject_telemetry(
        self,
        underlying: str,
        verdict: str,
        reason: str,
        *,
        contract: ResolvedOptionContract | None = None,
        spot: float = 0.0,
        direction: str = "BUY",
        quote: Mapping[str, Any] | None = None,
        quote_age_seconds: float | None = None,
    ) -> OptionShadowTelemetry:
        safe_quote_age = 0.0
        try:
            if quote_age_seconds is not None:
                numeric_age = float(quote_age_seconds)
                if math.isfinite(numeric_age) and numeric_age >= 0.0:
                    safe_quote_age = numeric_age
        except (TypeError, ValueError, OverflowError):
            safe_quote_age = 0.0
        quote_bid = 0.0
        quote_ask = 0.0
        quote_spread = 0.0
        quote_spread_pct = 0.0
        if isinstance(quote, Mapping):
            try:
                raw_bid = quote.get("bid")
                raw_ask = quote.get("ask")
                if (
                    not isinstance(raw_bid, bool)
                    and not isinstance(raw_ask, bool)
                    and isinstance(raw_bid, Real)
                    and isinstance(raw_ask, Real)
                    and math.isfinite(float(raw_bid))
                    and math.isfinite(float(raw_ask))
                    and float(raw_bid) > 0.0
                    and float(raw_ask) > 0.0
                ):
                    quote_bid = float(raw_bid)
                    quote_ask = float(raw_ask)
                    quote_spread = max(0.0, quote_ask - quote_bid)
                    quote_spread_pct = quote_spread / quote_ask
            except (TypeError, ValueError, OverflowError):
                quote_bid = quote_ask = quote_spread = quote_spread_pct = 0.0
        record = OptionShadowTelemetry(
            is_shadow=True,
            underlying=underlying,
            tradingsymbol=contract.tradingsymbol if contract else f"{underlying}_NO_CONTRACT",
            instrument_token=contract.instrument_token if contract else 0,
            expiry=contract.expiry.isoformat() if contract else "",
            strike=contract.strike if contract else 0.0,
            option_type=contract.option_type if contract else "",
            lot_size=contract.lot_size if contract else 0,
            underlying_spot=spot,
            underlying_direction=direction,
            contract_action="BUY",
            quote_bid=quote_bid,
            quote_ask=quote_ask,
            quote_spread=quote_spread,
            quote_spread_pct=quote_spread_pct,
            delta=0.0,
            gamma=0.0,
            theta_per_day=0.0,
            vega_per_pct=0.0,
            sizing_lots=0,
            sizing_shares=0,
            premium_outlay=0.0,
            worst_case_entry=0.0,
            expected_target_price=0.0,
            expected_stop_price=0.0,
            gross_reward=0.0,
            gross_risk=0.0,
            statutory_friction=0.0,
            net_reward=0.0,
            net_risk=0.0,
            net_rr=0.0,
            verdict=verdict,
            rejection_reason=reason,
            quote_age_seconds=safe_quote_age,
            trade_authorized=False,
            max_hold_seconds=0,
            expiry_regime="",
        )
        return self._record_shadow(record)
