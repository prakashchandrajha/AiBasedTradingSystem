"""Active Option Chain Lattice.

Maintains a dynamic, real-time grid of index options (CE and PE) across
moneyness lanes (ITM, ATM, NTM, OTM) centered on the underlying index spot price.
Automatically detects spot drift, re-centers strikes, and computes token
subscription diffs for high-frequency execution.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from numbers import Real
from pathlib import Path
from typing import Any, Mapping, Sequence

from src.scanner.option_resolver import (
    INDEX_CANONICAL_NAME,
    INDEX_STRIKE_INTERVALS,
    OptionResolver,
    ResolvedOptionContract,
)

logger = logging.getLogger(__name__)


@dataclass
class LatticeContract:
    """Represents an active option contract within the lattice grid."""

    contract: ResolvedOptionContract
    moneyness: str  # 'ITM', 'ATM', 'NTM', 'OTM'
    strike_offset: int  # -5 to +5 (0 = ATM)
    last_price: float = 0.0
    bid: float = 0.0
    ask: float = 0.0
    spread: float = 0.0
    volume: int = 0
    oi: int = 0
    iv: float = 0.0
    delta: float = 0.0
    gamma: float = 0.0
    theta: float = 0.0
    vega: float = 0.0
    ofi_z: float = 0.0
    last_tick_time: float = 0.0

    @property
    def token(self) -> int:
        return self.contract.instrument_token

    @property
    def symbol(self) -> str:
        return self.contract.tradingsymbol

    @property
    def strike(self) -> float:
        return self.contract.strike

    @property
    def opt_type(self) -> str:
        return self.contract.instrument_type


@dataclass
class OptionLatticeSnapshot:
    """Immutable state snapshot of the active lattice at a given timestamp."""

    underlying: str
    spot_price: float
    atm_strike: float
    expiry: date | None
    strikes: list[float]
    contracts: dict[int, LatticeContract] = field(default_factory=dict)
    ce_by_offset: dict[int, LatticeContract] = field(default_factory=dict)
    pe_by_offset: dict[int, LatticeContract] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)

    @property
    def active_tokens(self) -> set[int]:
        return set(self.contracts.keys())


class ActiveOptionLattice:
    """Dynamic Option Chain Lattice manager.

    Maintains a symmetric lattice of `half_strikes` above and below the ATM strike.
    When index spot drifts beyond half the strike interval, the lattice triggers
    an automatic rebalance, emitting subscription deltas for the ticker feed.
    """

    def __init__(
        self,
        underlying: str = "NIFTY",
        resolver: OptionResolver | None = None,
        half_strikes: int = 5,
        instruments_path: str | Path | None = None,
    ) -> None:
        raw_norm = underlying.upper().strip() if isinstance(underlying, str) else "NIFTY"
        self.underlying = INDEX_CANONICAL_NAME.get(raw_norm, raw_norm)
        self.half_strikes = max(1, int(half_strikes))
        self.strike_interval = INDEX_STRIKE_INTERVALS.get(self.underlying, 50.0)

        if resolver is not None:
            self.resolver = resolver
        else:
            default_path = instruments_path or (Path("data") / "instruments.json")
            self.resolver = OptionResolver(default_path)

        self._current_spot: float = 0.0
        self._current_atm: float = 0.0
        self._active_expiry: date | None = None
        self._contracts_by_token: dict[int, LatticeContract] = {}
        self._ce_by_offset: dict[int, LatticeContract] = {}
        self._pe_by_offset: dict[int, LatticeContract] = {}
        self._strikes: list[float] = []
        self._last_rebalance_time: float = 0.0

    @property
    def current_spot(self) -> float:
        return self._current_spot

    @property
    def current_atm(self) -> float:
        return self._current_atm

    @property
    def active_expiry(self) -> date | None:
        return self._active_expiry

    @property
    def strikes(self) -> list[float]:
        return list(self._strikes)

    def get_active_tokens(self) -> set[int]:
        """Returns the set of all active instrument tokens in the lattice."""
        return set(self._contracts_by_token.keys())

    def update_spot(
        self,
        spot_price: float,
        current_date: datetime | date | None = None,
    ) -> tuple[bool, set[int], set[int]]:
        """Updates spot price and rebalances lattice if ATM strike shifts.

        Returns:
            Tuple of:
            - bool: True if lattice rebalanced (strikes shifted), False otherwise
            - set[int]: Added tokens to subscribe to
            - set[int]: Dropped tokens to unsubscribe from
        """
        if isinstance(spot_price, bool) or not isinstance(spot_price, Real):
            logger.warning("Invalid non-real spot price: %r", spot_price)
            return False, set(), set()

        try:
            spot = float(spot_price)
        except (TypeError, ValueError, OverflowError) as exc:
            logger.warning("Cannot convert spot price %r to float: %s", spot_price, exc)
            return False, set(), set()

        if not math.isfinite(spot) or spot <= 0.0:
            logger.warning("Non-finite or non-positive spot price: %f", spot)
            return False, set(), set()

        self._current_spot = spot

        try:
            atm_strike = self.resolver.calculate_atm_strike(self.underlying, spot)
        except (ValueError, TypeError) as exc:
            logger.warning("Failed calculating ATM strike for %s at spot %f: %s", self.underlying, spot, exc)
            return False, set(), set()

        # Check if rebalance is needed: either uninitialized or ATM strike changed
        if self._current_atm > 0.0 and math.isclose(atm_strike, self._current_atm, abs_tol=1e-5):
            return False, set(), set()

        # Re-center lattice around new ATM strike
        return self._rebalance_lattice(atm_strike, current_date=current_date)

    def _rebalance_lattice(
        self,
        new_atm_strike: float,
        current_date: datetime | date | None = None,
    ) -> tuple[bool, set[int], set[int]]:
        """Re-centers the lattice around a new ATM strike."""
        target_expiry = self.resolver.get_nearest_expiry(self.underlying, current_date=current_date)
        if target_expiry is None:
            logger.warning("No active expiry found for %s on %s", self.underlying, current_date)
            return False, set(), set()

        interval = self.strike_interval
        new_strikes = [
            round(new_atm_strike + (offset * interval), 2)
            for offset in range(-self.half_strikes, self.half_strikes + 1)
        ]

        old_tokens = set(self._contracts_by_token.keys())
        new_contracts_by_token: dict[int, LatticeContract] = {}
        new_ce_by_offset: dict[int, LatticeContract] = {}
        new_pe_by_offset: dict[int, LatticeContract] = {}

        for offset in range(-self.half_strikes, self.half_strikes + 1):
            strike = round(new_atm_strike + (offset * interval), 2)

            # Resolve CE
            ce_contract = self.resolver.resolve_contract(
                underlying=self.underlying,
                expiry=target_expiry,
                strike=strike,
                option_type="CE",
            )
            if ce_contract is not None:
                ce_moneyness = self._classify_moneyness("CE", offset)
                existing_ce = self._contracts_by_token.get(ce_contract.instrument_token)
                lat_ce = LatticeContract(
                    contract=ce_contract,
                    moneyness=ce_moneyness,
                    strike_offset=offset,
                    last_price=existing_ce.last_price if existing_ce else 0.0,
                    bid=existing_ce.bid if existing_ce else 0.0,
                    ask=existing_ce.ask if existing_ce else 0.0,
                    spread=existing_ce.spread if existing_ce else 0.0,
                    volume=existing_ce.volume if existing_ce else 0,
                    oi=existing_ce.oi if existing_ce else 0,
                )
                new_contracts_by_token[ce_contract.instrument_token] = lat_ce
                new_ce_by_offset[offset] = lat_ce

            # Resolve PE
            pe_contract = self.resolver.resolve_contract(
                underlying=self.underlying,
                expiry=target_expiry,
                strike=strike,
                option_type="PE",
            )
            if pe_contract is not None:
                pe_moneyness = self._classify_moneyness("PE", offset)
                existing_pe = self._contracts_by_token.get(pe_contract.instrument_token)
                lat_pe = LatticeContract(
                    contract=pe_contract,
                    moneyness=pe_moneyness,
                    strike_offset=offset,
                    last_price=existing_pe.last_price if existing_pe else 0.0,
                    bid=existing_pe.bid if existing_pe else 0.0,
                    ask=existing_pe.ask if existing_pe else 0.0,
                    spread=existing_pe.spread if existing_pe else 0.0,
                    volume=existing_pe.volume if existing_pe else 0,
                    oi=existing_pe.oi if existing_pe else 0,
                )
                new_contracts_by_token[pe_contract.instrument_token] = lat_pe
                new_pe_by_offset[offset] = lat_pe

        new_tokens = set(new_contracts_by_token.keys())
        added_tokens = new_tokens - old_tokens
        dropped_tokens = old_tokens - new_tokens

        # Commit rebalanced lattice state
        self._current_atm = new_atm_strike
        self._active_expiry = target_expiry
        self._strikes = new_strikes
        self._contracts_by_token = new_contracts_by_token
        self._ce_by_offset = new_ce_by_offset
        self._pe_by_offset = new_pe_by_offset
        self._last_rebalance_time = time.time()

        logger.info(
            "Lattice rebalanced: %s ATM shifted to %.1f (Expiry: %s, Total Contracts: %d, +%d added, -%d dropped)",
            self.underlying,
            new_atm_strike,
            target_expiry,
            len(new_contracts_by_token),
            len(added_tokens),
            len(dropped_tokens),
        )

        return True, added_tokens, dropped_tokens

    @staticmethod
    def _classify_moneyness(opt_type: str, offset: int) -> str:
        """Classifies option moneyness by relative strike offset from ATM.

        For CE: offset < 0 is ITM, offset == 0 is ATM, offset > 0 is OTM.
        For PE: offset > 0 is ITM, offset == 0 is ATM, offset < 0 is OTM.
        Offsets of magnitude 1 are classified as NTM (Near The Money).
        """
        if offset == 0:
            return "ATM"
        if opt_type == "CE":
            if offset == 1:
                return "NTM"
            return "OTM" if offset > 0 else "ITM"
        else:  # PE
            if offset == -1:
                return "NTM"
            return "ITM" if offset > 0 else "OTM"

    def update_quote(self, token: int, quote: Mapping[str, Any]) -> bool:
        """Updates live market quote for a contract in the lattice."""
        contract = self._contracts_by_token.get(token)
        if contract is None or not isinstance(quote, Mapping):
            return False

        try:
            last_price = float(quote.get("last_price", quote.get("close", contract.last_price)))
            if math.isfinite(last_price) and last_price > 0:
                contract.last_price = last_price
        except (TypeError, ValueError, OverflowError) as exc:
            logger.debug("Failed parsing last_price for token %d: %s", token, exc)

        depth = quote.get("depth", {})
        if isinstance(depth, Mapping):
            buy_depth = depth.get("buy", [])
            sell_depth = depth.get("sell", [])
            if isinstance(buy_depth, Sequence) and buy_depth:
                best_bid = buy_depth[0].get("price", 0.0)
                if isinstance(best_bid, (int, float)) and math.isfinite(best_bid):
                    contract.bid = float(best_bid)
            if isinstance(sell_depth, Sequence) and sell_depth:
                best_ask = sell_depth[0].get("price", 0.0)
                if isinstance(best_ask, (int, float)) and math.isfinite(best_ask):
                    contract.ask = float(best_ask)

        if contract.bid > 0 and contract.ask > 0:
            contract.spread = max(0.0, contract.ask - contract.bid)

        volume = quote.get("volume")
        if isinstance(volume, (int, float)) and math.isfinite(volume):
            contract.volume = int(volume)

        oi = quote.get("oi")
        if isinstance(oi, (int, float)) and math.isfinite(oi):
            contract.oi = int(oi)

        contract.last_tick_time = time.time()
        return True

    def get_contract_by_offset(self, opt_type: str, offset: int) -> LatticeContract | None:
        """Retrieves contract by option type ('CE'/'PE') and strike offset (0 = ATM)."""
        opt_upper = str(opt_type).upper().strip()
        if opt_upper == "CE":
            return self._ce_by_offset.get(offset)
        elif opt_upper == "PE":
            return self._pe_by_offset.get(offset)
        return None

    def get_contract_by_token(self, token: int) -> LatticeContract | None:
        """Retrieves contract by instrument token."""
        return self._contracts_by_token.get(token)

    def snapshot(self) -> OptionLatticeSnapshot:
        """Returns an immutable snapshot of current lattice state."""
        return OptionLatticeSnapshot(
            underlying=self.underlying,
            spot_price=self._current_spot,
            atm_strike=self._current_atm,
            expiry=self._active_expiry,
            strikes=list(self._strikes),
            contracts=dict(self._contracts_by_token),
            ce_by_offset=dict(self._ce_by_offset),
            pe_by_offset=dict(self._pe_by_offset),
            timestamp=time.time(),
        )
