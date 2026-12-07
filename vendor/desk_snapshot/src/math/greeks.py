"""
greeks.py -- High-speed analytical Black-Scholes-Merton option pricing and Greeks engine.

Designed for microsecond-latency Indian options scalping (NIFTY, BANKNIFTY, SENSEX, FINNIFTY).
Dependencies: Standard library `math` only (no heavy scipy overhead).
Uses math.erf for machine-precision standard normal cumulative distribution function (CDF).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

SQRT_2 = math.sqrt(2.0)
INV_SQRT_2PI = 1.0 / math.sqrt(2.0 * math.pi)
MIN_T = 1e-6  # ~0.03 seconds minimum time to expiry to avoid division by zero
MIN_SIGMA = 1e-4


def _finite_number(value: float, label: str) -> float:
    """Convert one numerical input without accepting booleans or non-finite data."""
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a finite real number")
    try:
        converted = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{label} must be a finite real number") from exc
    if not math.isfinite(converted):
        raise ValueError(f"{label} must be finite")
    return converted


def _validate_bsm_inputs(
    spot: float,
    strike: float,
    time_to_expiry_years: float,
    risk_free_rate: float,
    volatility: float,
) -> tuple[float, float, float, float, float]:
    """Validate BSM inputs before any numerical floor or transformation.

    The old implementation silently converted invalid spot/strike/time/volatility
    values into plausible-looking numbers.  That is unsafe for a shadow risk
    calculation: a zero-DTE or malformed quote must be rejected by its caller,
    not priced at an artificial horizon.
    """
    s = _finite_number(spot, "spot")
    k = _finite_number(strike, "strike")
    t = _finite_number(time_to_expiry_years, "time_to_expiry_years")
    r = _finite_number(risk_free_rate, "risk_free_rate")
    sigma = _finite_number(volatility, "volatility")

    if s <= 0.0 or k <= 0.0:
        raise ValueError("spot and strike must be positive")
    if t < MIN_T:
        raise ValueError(
            f"time_to_expiry_years must be at least the numerical floor {MIN_T}"
        )
    if sigma <= 0.0:
        raise ValueError("volatility must be positive")
    # Keep exp(-r*t) in a numerically meaningful range for this fast path.
    if abs(r) > 10.0:
        raise ValueError("risk_free_rate is outside the supported numerical range")
    return s, k, t, r, sigma


def _normalise_option_type(option_type: str) -> str:
    if not isinstance(option_type, str):
        raise ValueError("option_type must be 'CE' or 'PE'")
    normalised = option_type.upper().strip()
    if normalised in {"CE", "CALL"}:
        return "CE"
    if normalised in {"PE", "PUT"}:
        return "PE"
    raise ValueError(f"Invalid option_type: {option_type}. Must be 'CE' or 'PE'.")


def norm_cdf(x: float) -> float:
    """Standard normal cumulative distribution function Phi(x)."""
    return 0.5 * (1.0 + math.erf(x / SQRT_2))


def norm_pdf(x: float) -> float:
    """Standard normal probability density function phi(x)."""
    return INV_SQRT_2PI * math.exp(-0.5 * x * x)


@dataclass(frozen=True)
class OptionGreeks:
    """Complete analytical Greek profile for an option contract."""
    price: float
    delta: float
    gamma: float
    theta_per_day: float
    theta_per_min: float
    vega_per_pct: float
    d1: float
    d2: float


class GreeksCalculator:
    """Microsecond-fast Black-Scholes-Merton Greeks calculator."""

    @staticmethod
    def calculate_d1_d2(
        spot: float,
        strike: float,
        time_to_expiry_years: float,
        risk_free_rate: float,
        volatility: float,
    ) -> tuple[float, float]:
        """Calculates Black-Scholes d1 and d2."""
        s, k, t, r, sigma = _validate_bsm_inputs(
            spot,
            strike,
            time_to_expiry_years,
            risk_free_rate,
            volatility,
        )

        sqrt_t = math.sqrt(t)
        d1 = (math.log(s / k) + (r + 0.5 * sigma * sigma) * t) / (sigma * sqrt_t)
        d2 = d1 - sigma * sqrt_t
        return d1, d2

    @classmethod
    def price_black_scholes(
        cls,
        spot: float,
        strike: float,
        time_to_expiry_years: float,
        risk_free_rate: float,
        volatility: float,
        option_type: str = "CE",
    ) -> float:
        """Returns theoretical Black-Scholes price for European Call or Put."""
        opt_type = _normalise_option_type(option_type)
        s, k, t, r, sigma = _validate_bsm_inputs(
            spot,
            strike,
            time_to_expiry_years,
            risk_free_rate,
            volatility,
        )
        d1, d2 = cls.calculate_d1_d2(s, k, t, r, sigma)
        df = math.exp(-r * t)

        if opt_type == "CE":
            return max(0.0, s * norm_cdf(d1) - k * df * norm_cdf(d2))
        return max(0.0, k * df * norm_cdf(-d2) - s * norm_cdf(-d1))

    @classmethod
    def calculate_greeks(
        cls,
        spot: float,
        strike: float,
        time_to_expiry_years: float,
        risk_free_rate: float = 0.07,  # Standard RBI 91-day T-bill benchmark ~6.5-7.0%
        volatility: float = 0.15,      # 15% annualised IV default
        option_type: str = "CE",
        forward: float | None = None,
    ) -> OptionGreeks:
        """
        Calculates complete Greeks profile:
        - delta: Directional exposure dPrice/dSpot
        - gamma: Curvature dDelta/dSpot
        - theta_per_day: Calendar day decay (calendar day = 365 days/year)
        - theta_per_min: Indian trading day decay (375 trading minutes per day: 09:15 to 15:30)
        - vega_per_pct: Price change per 1% absolute shift in implied volatility
        Supports Black-Scholes (spot) and Black-76 (forward) models.
        """
        opt_type = _normalise_option_type(option_type)
        s, k, t, r, sigma = _validate_bsm_inputs(
            spot,
            strike,
            time_to_expiry_years,
            risk_free_rate,
            volatility,
        )

        f_val = float(forward) if forward is not None else None
        if f_val is not None and (not math.isfinite(f_val) or f_val <= 0.0):
            f_val = None

        if f_val is not None:
            f = f_val
            sqrt_t = math.sqrt(t)
            df = math.exp(-r * t)
            d1 = (math.log(f / k) + 0.5 * sigma * sigma * t) / (sigma * sqrt_t)
            d2 = d1 - sigma * sqrt_t
            pdf_d1 = norm_pdf(d1)
            gamma = df * pdf_d1 / (f * sigma * sqrt_t)
            vega_total = df * f * pdf_d1 * sqrt_t
            vega_per_pct = vega_total / 100.0

            if opt_type == "CE":
                price = max(0.0, df * (f * norm_cdf(d1) - k * norm_cdf(d2)))
                delta = df * norm_cdf(d1)
                theta_annual = -(df * f * pdf_d1 * sigma) / (2.0 * sqrt_t) - r * price
            else:
                price = max(0.0, df * (k * norm_cdf(-d2) - f * norm_cdf(-d1)))
                delta = -df * norm_cdf(-d1)
                theta_annual = -(df * f * pdf_d1 * sigma) / (2.0 * sqrt_t) - r * price

            theta_per_day = theta_annual / 365.0
            theta_per_min = theta_per_day / 375.0
            return OptionGreeks(
                price=price,
                delta=delta,
                gamma=gamma,
                theta_per_day=theta_per_day,
                theta_per_min=theta_per_min,
                vega_per_pct=vega_per_pct,
                d1=d1,
                d2=d2,
            )

        d1, d2 = cls.calculate_d1_d2(s, k, t, r, sigma)
        sqrt_t = math.sqrt(t)
        pdf_d1 = norm_pdf(d1)
        df = math.exp(-r * t)

        # Gamma and Vega are identical for Calls and Puts
        gamma = pdf_d1 / (s * sigma * sqrt_t)
        vega_total = s * pdf_d1 * sqrt_t
        vega_per_pct = vega_total / 100.0  # Per 1% IV change

        if opt_type == "CE":
            price = max(0.0, s * norm_cdf(d1) - k * df * norm_cdf(d2))
            delta = norm_cdf(d1)
            # Annual Theta
            theta_annual = -(s * pdf_d1 * sigma) / (2.0 * sqrt_t) - r * k * df * norm_cdf(d2)
        else:
            price = max(0.0, k * df * norm_cdf(-d2) - s * norm_cdf(-d1))
            delta = norm_cdf(d1) - 1.0  # Or -norm_cdf(-d1)
            # Annual Theta
            theta_annual = -(s * pdf_d1 * sigma) / (2.0 * sqrt_t) + r * k * df * norm_cdf(-d2)

        theta_per_day = theta_annual / 365.0
        # 375 trading minutes per day (09:15 to 15:30 IST)
        theta_per_min = theta_per_day / 375.0

        return OptionGreeks(
            price=price,
            delta=delta,
            gamma=gamma,
            theta_per_day=theta_per_day,
            theta_per_min=theta_per_min,
            vega_per_pct=vega_per_pct,
            d1=d1,
            d2=d2,
        )

    @classmethod
    def calculate_delta(
        cls,
        spot: float,
        strike: float,
        time_to_expiry_years: float,
        volatility: float,
        option_type: str = "CE",
        risk_free_rate: float = 0.07,
    ) -> float:
        """Fast path returning only Option Delta."""
        opt_type = _normalise_option_type(option_type)
        d1, _ = cls.calculate_d1_d2(spot, strike, time_to_expiry_years, risk_free_rate, volatility)
        if opt_type == "CE":
            return norm_cdf(d1)
        return norm_cdf(d1) - 1.0

    @classmethod
    def implied_volatility(
        cls,
        market_price: float,
        spot: float,
        strike: float,
        time_to_expiry_years: float,
        option_type: str = "CE",
        risk_free_rate: float = 0.07,
        max_iterations: int = 40,
        tolerance: float = 1e-4,
        forward: float | None = None,
    ) -> Optional[float]:
        """
        Inverts market price to find implied volatility (sigma) using Newton-Raphson
        with Brent/bisection safeguard fallback.
        Supports both Black-Scholes-Merton (spot) and Black-76 (forward/futures) pricing models.
        Returns annualised volatility (e.g. 0.15 = 15%) or None if uninvertible.
        """
        try:
            opt_type = _normalise_option_type(option_type)
            s, k, t, r, _ = _validate_bsm_inputs(
                spot,
                strike,
                time_to_expiry_years,
                risk_free_rate,
                MIN_SIGMA,
            )
            market = _finite_number(market_price, "market_price")
            if market < 0.0:
                return None
            if isinstance(max_iterations, bool) or int(max_iterations) != max_iterations or max_iterations < 1:
                return None
            iterations = int(max_iterations)
            tolerance_value = _finite_number(tolerance, "tolerance")
            if tolerance_value <= 0.0:
                return None
            f_val = float(forward) if forward is not None else None
            if f_val is not None and (not math.isfinite(f_val) or f_val <= 0.0):
                f_val = None
        except (TypeError, ValueError, OverflowError) as exc:
            _err = str(exc)
            return None

        df = math.exp(-r * t)
        sqrt_t = math.sqrt(t)

        # Black-76 forward path when forward is provided
        if f_val is not None:
            f = f_val
            if opt_type == "CE":
                intrinsic = max(0.0, df * (f - k))
                upper_bound = max(float(s), df * f) if (s is not None and s > 0) else (df * f)
            else:
                intrinsic = max(0.0, df * (k - f))
                upper_bound = max(float(k) * df, float(k)) if (k is not None and k > 0) else (df * k)

            if market < intrinsic - tolerance_value or market > upper_bound + tolerance_value:
                # If market price is above the cash spot intrinsic, reconcile with spot
                spot_intrinsic = max(0.0, (s - k) if opt_type == "CE" else (k - s))
                if market >= spot_intrinsic - tolerance_value and s is not None and s > 0:
                    intrinsic = min(intrinsic, spot_intrinsic)
                if market < intrinsic - tolerance_value or market > upper_bound + tolerance_value:
                    return None
            if market <= intrinsic + tolerance_value:
                return 0.05  # Option at intrinsic boundary has zero extrinsic time value (floor IV)

            sigma = math.sqrt(2.0 * math.pi / t) * (market / f)
            sigma = max(0.05, min(sigma, 3.0))

            for _ in range(iterations):
                d1 = (math.log(f / k) + 0.5 * sigma * sigma * t) / (sigma * sqrt_t)
                d2 = d1 - sigma * sqrt_t
                pdf_d1 = norm_pdf(d1)
                vega = df * f * pdf_d1 * sqrt_t

                if opt_type == "CE":
                    theo_price = df * (f * norm_cdf(d1) - k * norm_cdf(d2))
                else:
                    theo_price = df * (k * norm_cdf(-d2) - f * norm_cdf(-d1))

                diff = theo_price - market
                if abs(diff) < tolerance_value:
                    return sigma
                if vega < 1e-8:
                    break
                sigma -= diff / vega
                if sigma <= 0.001 or sigma > 5.0:
                    break

            # Black-76 bisection fallback
            low, high = 0.01, 4.0
            for _ in range(30):
                mid = 0.5 * (low + high)
                d1 = (math.log(f / k) + 0.5 * mid * mid * t) / (mid * sqrt_t)
                d2 = d1 - mid * sqrt_t
                if opt_type == "CE":
                    theo = df * (f * norm_cdf(d1) - k * norm_cdf(d2))
                else:
                    theo = df * (k * norm_cdf(-d2) - f * norm_cdf(-d1))
                diff = theo - market
                if abs(diff) < tolerance_value:
                    return mid
                if diff > 0:
                    high = mid
                else:
                    low = mid
            result = 0.5 * (low + high)
            return result if 0.01 <= result <= 4.0 else None

        # Standard Black-Scholes-Merton spot path
        if opt_type == "CE":
            intrinsic = max(0.0, s - k * df)
            upper_bound = s
        else:
            intrinsic = max(0.0, k * df - s)
            upper_bound = k * df

        if market < intrinsic - tolerance_value or market > upper_bound + tolerance_value:
            # Check if forward cost of carry (with Indian index dividend yield ~1.3%) reconciles pricing
            f_implied = s * math.exp((r - 0.013) * t) if opt_type == "CE" else s * math.exp(r * t)
            if opt_type == "PE":
                put_intrinsic_f = max(0.0, df * (k - f_implied))
                if market >= put_intrinsic_f - tolerance_value:
                    return cls.implied_volatility(
                        market_price=market,
                        spot=s,
                        strike=k,
                        time_to_expiry_years=t,
                        option_type="PE",
                        risk_free_rate=r,
                        max_iterations=iterations,
                        tolerance=tolerance_value,
                        forward=f_implied,
                    )
            elif opt_type == "CE":
                spot_intrinsic = max(0.0, s - k)
                call_intrinsic_f = max(0.0, df * (f_implied - k))
                if market >= min(spot_intrinsic, call_intrinsic_f) - tolerance_value:
                    return cls.implied_volatility(
                        market_price=market,
                        spot=s,
                        strike=k,
                        time_to_expiry_years=t,
                        option_type="CE",
                        risk_free_rate=r,
                        max_iterations=iterations,
                        tolerance=tolerance_value,
                        forward=f_implied,
                    )
            return None  # Price violates arbitrage lower bound
        if market <= intrinsic + tolerance_value:
            return 0.05  # A zero/near-zero time value solution returns floor IV rather than failing closed to None

        # Initial estimate based on Brenner-Subrahmanyam approximation for ATM
        sigma = math.sqrt(2.0 * math.pi / t) * (market / s)
        sigma = max(0.05, min(sigma, 3.0))

        # Newton-Raphson iteration
        for _ in range(iterations):
            d1, d2 = cls.calculate_d1_d2(s, k, t, r, sigma)
            pdf_d1 = norm_pdf(d1)
            vega = s * pdf_d1 * math.sqrt(t)

            if opt_type == "CE":
                theo_price = s * norm_cdf(d1) - k * df * norm_cdf(d2)
            else:
                theo_price = k * df * norm_cdf(-d2) - s * norm_cdf(-d1)

            diff = theo_price - market
            if abs(diff) < tolerance_value:
                return sigma

            if vega < 1e-8:
                break  # Vega too small for Newton-Raphson; switch to bisection

            sigma -= diff / vega
            if sigma <= 0.001 or sigma > 5.0:
                break

        # Fallback: Bisection search in range [0.01, 4.0]
        low, high = 0.01, 4.0
        for _ in range(30):
            mid = 0.5 * (low + high)
            theo = cls.price_black_scholes(s, k, t, r, mid, opt_type)
            diff = theo - market
            if abs(diff) < tolerance_value:
                return mid
            if diff > 0:
                high = mid
            else:
                low = mid

        result = 0.5 * (low + high)
        try:
            residual = abs(cls.price_black_scholes(s, k, t, r, result, opt_type) - market)
        except (TypeError, ValueError, OverflowError, ArithmeticError) as exc:
            _err = str(exc)
            return None
        return result if math.isfinite(residual) and residual < tolerance_value * 2.0 else None
