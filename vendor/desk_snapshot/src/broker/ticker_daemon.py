import sys
import os
import time
import sqlite3
import logging
import json
import math
import zmq
import queue
import threading
import signal
from pathlib import Path
import datetime
from datetime import timedelta

# Add SCALPING to path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from src.core.config import MASTER_DB, get_ltp_db_connection, get_db_connection
from src.broker.kite_adapter import KiteDataAdapter
from src.broker.factory import BrokerFactory
from src.core.universe_loader import (
    IST, MACRO_SYMBOLS, UNIVERSE_PATH, load_universe_with_metadata, universe_file_version,
)
from src.database.schema import setup_database
from src.core.instruments import resolve_near_month
from src.scanner.option_resolver import OptionResolver
from src.market.indian_market_clock import IndianMarketClock
from src.core.logging_setup import configure_logging

configure_logging()
logger = logging.getLogger("Ticker-Daemon")

TICKER_ZMQ_URL = "tcp://127.0.0.1:9898"
# Index-future L2 and the matching option quotes must not wait behind spot index frames.
# This endpoint carries only the bounded derivative observation lane; it never emits an executable order instruction.
DERIVATIVE_PRIORITY_ZMQ_URL = "tcp://127.0.0.1:9897"

# The index labels are the symbols emitted by Kite's index feed.  The option
# instrument master uses the canonical derivative names below.  Keeping this
# mapping local to the feed owner means the option lane can be added without
# changing the canonical trading universe.
OPTION_INDEX_UNDERLYINGS = {
    "NIFTY 50": "NIFTY",
    "NIFTY BANK": "BANKNIFTY",
}

# Index futures provide the only subscribed L2 source for an index-directional
# candidate. The index spot itself remains macro-only because Kite does not
# provide its order book.
INDEX_FUTURE_UNDERLYINGS = {underlying: index for index, underlying in OPTION_INDEX_UNDERLYINGS.items()}

class TickerDaemon:
    REFRESH_INTERVAL_SECONDS = 1.0
    REFRESH_BUDGET_SECONDS = 0.5
    WATCHDOG_STALL_SECONDS = 3.5
    HEARTBEAT_STALL_SECONDS = 5.0
    NIFTY_FUTURES_STALL_SECONDS = 10.0
    RECONNECT_FORCE_COOLDOWN_SECONDS = 5.0
    # ATM contracts should not roll back and forth whenever the index jitters
    # around the midpoint between two strikes.  A current pair remains valid
    # until spot moves three quarters of one strike away from its strike; an
    # expiry change always bypasses this retention rule.
    ATM_ROLL_HYSTERESIS_INTERVALS = 0.75
    # Dynamic Centered Strike Ladder Operator (U_dyn) re-centers when
    # spot drifts >= 1.5 strike intervals (75 pts on NIFTY, 150 pts on BANKNIFTY)
    DYNAMIC_LADDER_HYSTERESIS_INTERVALS = 1.5
    dynamic_ladder_enabled: bool = False
    # Ticks are disposable observations. Keep the PUB queue bounded and do
    # not let a slow scanner stall the broker callback thread.
    PUB_SND_HWM = 1000
    # A WebSocket close is asynchronous. Do not stop Twisted in the same
    # signal turn or the close control frame is discarded and Kite reports an
    # avoidable 1006. The supervisor retains its five-second hard fallback.
    PLANNED_SHUTDOWN_DRAIN_SECONDS = 0.5

    def __init__(self):
        root_dir = Path(__file__).resolve().parent.parent.parent
        runtime_dir = root_dir / "runtime"
        runtime_dir.mkdir(parents=True, exist_ok=True)
        self.pid_file = runtime_dir / "ticker_daemon.pid"
        self._check_singleton()
        
        self.adapter = KiteDataAdapter()
        session = self.adapter.get_session()
        
        if not session or not session.get("api_key") or not session.get("access_token"):
            logger.critical("Kite session missing. Run scripts/kite_login.py first.")
            sys.exit(1)
            
        self.api_key = session["api_key"]
        self.access_token = session["access_token"]
        
        setup_database()
        self.db_conn = get_ltp_db_connection()
        
        # ZeroMQ PUB Socket
        self.context = zmq.Context()
        self.zmq_pub = self.context.socket(zmq.PUB)
        self.zmq_pub.setsockopt(zmq.SNDHWM, self.PUB_SND_HWM)
        self.zmq_pub.bind(TICKER_ZMQ_URL)
        self.zmq_priority_pub = self.context.socket(zmq.PUB)
        self.zmq_priority_pub.setsockopt(zmq.SNDHWM, self.PUB_SND_HWM)
        self.zmq_priority_pub.bind(DERIVATIVE_PRIORITY_ZMQ_URL)
        
        # We need a reverse mapping: token -> symbol
        self.token_to_symbol = {}
        self.seq_num = 0
        self.priority_seq_num = 0
        self._receipt_wall_ns = time.time_ns()
        self._receipt_mono_ns = time.monotonic_ns()
        self._last_receipt_wall_ns = self._receipt_wall_ns - 1
        self.broker = BrokerFactory.get_broker()
        self.subscribe_equities = False  # Pure Options Architecture (0% Equity)
        self.universe_path = UNIVERSE_PATH
        self.option_resolver = OptionResolver(root_dir / "data" / "instruments.json")
        self.dynamic_ladder_enabled = os.environ.get("SMART_TRADING_DYNAMIC_LADDER", "1").lower() in ("1", "true")
        self.heartbeat_watchdog_enabled = os.environ.get("SMART_TRADING_HEARTBEAT_WATCHDOG_ENABLED", "1").strip() == "1"
        self._ensure_subscription_state()
        self._kite_ticker = None
        self._shutdown_requested = False
        self._shutdown_reactor = None
        self._shutdown_stop_call = None
        now_init = time.time()
        self._last_tick_time = now_init
        self._last_heartbeat_time = now_init
        self._last_nifty_fut_tick_time = now_init
        self._last_watchdog_reconnect_time = 0.0
        self._reconnect_attempt_count = 0
        self._reconnect_reason_counts = {}
        
        # Async DB Writer
        self.db_queue = queue.Queue(maxsize=100000)
        self._ingestion_health_path = runtime_dir / "ingestion_health.json"
        self._write_ingestion_health()
        self.db_thread = threading.Thread(target=self._db_writer_loop, daemon=True)
        self.db_thread.start()

        
    def _check_singleton(self):
        if self.pid_file.exists():
            try:
                with open(self.pid_file, "r") as f:
                    old_pid = int(f.read().strip())
                os.kill(old_pid, 0)
                logger.critical(f"🚨 Ticker-Daemon already running (PID {old_pid}). Aborting.")
                sys.exit(1)
            except (ValueError, OSError):
                old_pid = None
        
        with open(self.pid_file, "w") as f:
            f.write(str(os.getpid()))

    def _write_ingestion_health(self) -> None:
        """Publish a small host-local loss budget for health/entry gates."""
        path = getattr(self, "_ingestion_health_path", None)
        if path is None:
            return
        payload = {
            "status": "degraded" if (
                getattr(self, "_pub_dropped_frames", 0)
                or getattr(self, "_pub_invalid_frames", 0)
                or getattr(self, "_db_dropped_ticks", 0)
            ) else "healthy",
            "pub_dropped_frames": getattr(self, "_pub_dropped_frames", 0),
            "pub_invalid_frames": getattr(self, "_pub_invalid_frames", 0),
            "db_dropped_ticks": getattr(self, "_db_dropped_ticks", 0),
            "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
            temporary.replace(path)
        except OSError as error:
            logger.error("Unable to publish ingestion health: %s", error)

    def _receipt_stamp(self) -> tuple[float, int]:
        """Create an epoch timestamp backed by a monotonic micro-sequence with NTP self-healing."""
        # Some offline callback tests construct the daemon with ``__new__``;
        # initialize the clock lazily there without weakening production state.
        now_wall_ns = time.time_ns()
        now_mono_ns = time.monotonic_ns()
        if not hasattr(self, "_receipt_mono_ns"):
            self._receipt_wall_ns = now_wall_ns
            self._receipt_mono_ns = now_mono_ns
            self._last_receipt_wall_ns = self._receipt_wall_ns - 1

        elapsed_ns = max(0, now_mono_ns - self._receipt_mono_ns)
        wall_ns = self._receipt_wall_ns + elapsed_ns

        # Self-healing: if NTP or system clock steps by > 50ms, re-anchor monotonic baseline
        if abs(now_wall_ns - wall_ns) > 50_000_000:
            self._receipt_wall_ns = now_wall_ns
            self._receipt_mono_ns = now_mono_ns
            self._last_receipt_wall_ns = now_wall_ns - 1
            elapsed_ns = 0
            wall_ns = now_wall_ns

        wall_ns = max(wall_ns, self._last_receipt_wall_ns + 1)
        self._last_receipt_wall_ns = wall_ns
        return wall_ns / 1_000_000_000.0, wall_ns // 1_000

    @staticmethod
    def _has_full_depth(depth) -> bool:
        """Only treat a full-mode book as valid when both sides have five levels."""
        if not isinstance(depth, dict):
            return False
        bids = depth.get("buy")
        asks = depth.get("sell")
        return (
            isinstance(bids, list) and len(bids) == 5
            and isinstance(asks, list) and len(asks) == 5
        )

    def _ensure_subscription_state(self):
        """Lazy state also permits a credential-free, injected adapter/broker/ws."""
        defaults = {
            "universe_path": UNIVERSE_PATH, "token_to_symbol": {},
            "_bootstrap_complete": False, "_bootstrap_fallback": False,
            "_universe_metadata": {}, "_universe_version": None, "_universe_day": None,
            "_active_tokens": set(), "_mode_pending_tokens": set(),
            "_symbol_tokens": {}, "_requested_equities": set(), "_missing_symbols": [],
            "_latest_index_prices": {}, "_latest_index_observations": {},
            "_option_token_metadata": {}, "_index_future_token_metadata": {},
            "_option_candidate_metadata": {}, "_option_candidate_underlyings": set(),
            "_index_future_candidate_metadata": {}, "_index_future_candidate_underlyings": set(),
            "_pub_dropped_frames": 0, "_pub_invalid_frames": 0,
            "priority_seq_num": 0,
            "_active_ladder_centers": {}, "_active_ladder_metadata": {},
            "_option_master_version": None,
            "_refresh_call": None, "_refresh_ws": None, "_reactor": None,
            "_kite_ticker": None, "_shutdown_requested": False,
            "_shutdown_reactor": None, "_shutdown_stop_call": None,
        }
        for name, value in defaults.items():
            if not hasattr(self, name):
                setattr(self, name, value)
        if not isinstance(self._option_token_metadata, dict):
            self._option_token_metadata = {}
        if not isinstance(self._index_future_token_metadata, dict):
            self._index_future_token_metadata = {}
        derivative_tokens = set(self._option_token_metadata) | set(self._index_future_token_metadata)
        for token, symbol in self.token_to_symbol.items():
            if token in derivative_tokens:
                continue
            self._symbol_tokens.setdefault(symbol, token)

    def _graceful_kite_shutdown(self) -> None:
        """Send a normal WebSocket close frame before Twisted stops the reactor."""
        if self._shutdown_requested:
            return
        self._shutdown_requested = True
        self._cancel_subscription_refresh()
        ticker = self._kite_ticker
        if ticker is None:
            return
        try:
            ticker.close(code=1000, reason="ticker daemon shutdown")
        except (AttributeError, RuntimeError, TypeError, ValueError) as error:
            logger.warning("Graceful Kite WebSocket shutdown could not send close frame: %s", error)
        else:
            logger.info("Sent Kite WebSocket close frame for planned ticker daemon shutdown.")

    def _stop_reactor_after_shutdown_drain(self) -> None:
        """End the reactor after Kite has had a bounded close-handshake window."""
        self._shutdown_stop_call = None
        reactor = self._shutdown_reactor
        if reactor is None or not bool(getattr(reactor, "running", False)):
            return
        reactor.stop()

    def _request_graceful_shutdown(self, _signum=None, _frame=None) -> None:
        """Handle supervisor signals without terminating the WebSocket mid-frame."""
        self._graceful_kite_shutdown()
        reactor = self._shutdown_reactor
        if reactor is None or not bool(getattr(reactor, "running", False)):
            return
        scheduled = self._shutdown_stop_call
        is_active = getattr(scheduled, "active", None)
        if callable(is_active) and is_active():
            return
        self._shutdown_stop_call = reactor.callLater(
            self.PLANNED_SHUTDOWN_DRAIN_SECONDS,
            self._stop_reactor_after_shutdown_drain,
        )

    def _finish_graceful_shutdown_after_close(self) -> None:
        """Stop promptly once Kite acknowledges the normal close frame."""
        scheduled = self._shutdown_stop_call
        is_active = getattr(scheduled, "active", None)
        if callable(is_active) and is_active():
            scheduled.cancel()
        self._shutdown_stop_call = None
        self._stop_reactor_after_shutdown_drain()

    def _install_shutdown_signal_handlers(self, reactor) -> None:
        """Override Twisted's immediate SIGTERM stop after its startup phase."""
        self._shutdown_reactor = reactor
        try:
            signal.signal(signal.SIGTERM, self._request_graceful_shutdown)
            signal.signal(signal.SIGINT, self._request_graceful_shutdown)
        except (OSError, RuntimeError, ValueError) as error:
            logger.warning("Could not install graceful ticker shutdown handlers: %s", error)

    def _refresh_option_resolver_if_changed(self) -> bool:
        """Reload a path-backed resolver when the daily master is replaced."""
        resolver = getattr(self, "option_resolver", None)
        source = getattr(resolver, "_source_path", None)
        if resolver is None or not isinstance(source, (str, Path)):
            return True
        try:
            stat = Path(source).stat()
            version = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
        except OSError:
            # A resolver which has never loaded a path can safely retry when
            # the master appears.  Once a prior version existed, do not claim
            # that stale contracts are current after the source disappears.
            return getattr(self, "_option_master_version", None) is None

        previous = getattr(self, "_option_master_version", None)
        if previous == version:
            return True
        try:
            resolver.load_instruments(source)
        except (OSError, ValueError, TypeError) as error:
            logger.warning("Option instrument refresh deferred; retaining prior master: %s", error)
            return False
        self._option_master_version = version
        return True

    def _resolve_option_subscription_candidate(self) -> dict[int, str]:
        """Resolve the current ATM CE/PE pair for each supported index.

        This is deliberately a subscription-only seam.  It uses the validated
        instrument master through ``OptionResolver`` and the latest index spot
        observed by this daemon; it never creates an order or touches a broker
        position.  Missing spots, contracts, or malformed master rows simply
        produce no option candidate, so the existing retained feeds continue
        unchanged.
        """
        self._ensure_subscription_state()
        # Resolution is staged until the SDK accepts both subscribe and
        # MODE_FULL. A failed roll must leave the last-good contract identity
        # intact instead of retaining every historical ATM pair.
        self._option_candidate_metadata = {}
        self._option_candidate_underlyings = set()
        resolver = getattr(self, "option_resolver", None)
        if resolver is None:
            root_dir = Path(__file__).resolve().parent.parent.parent
            resolver = OptionResolver(root_dir / "data" / "instruments.json")
            self.option_resolver = resolver
        candidate: dict[int, str] = {}
        if not self._refresh_option_resolver_if_changed():
            return candidate

        latest_prices = getattr(self, "_latest_index_prices", {})
        if not isinstance(latest_prices, dict):
            return candidate

        now = datetime.datetime.now(IST)
        for index_symbol, underlying in OPTION_INDEX_UNDERLYINGS.items():
            spot = latest_prices.get(index_symbol)
            try:
                if isinstance(spot, bool) or spot is None or float(spot) <= 0.0:
                    continue
                spot_value = float(spot)
                if not math.isfinite(spot_value):
                    continue
                pair = resolver.resolve_contracts(
                    underlying,
                    spot_value,
                    current_time=now,
                    strike_mode="ATM",
                )
            except (TypeError, ValueError, OSError, OverflowError, ArithmeticError) as error:
                logger.debug("Option ATM resolution deferred for %s: %s", index_symbol, error)
                continue
            if pair is None:
                continue

            if self._retain_current_option_pair_within_roll_band(
                index_symbol=index_symbol,
                pair=pair,
                spot=spot_value,
            ):
                continue

            try:
                contracts = (pair.call, pair.put)
            except AttributeError:
                logger.debug("Option ATM resolution returned an incomplete pair for %s", index_symbol)
                continue
            pair_metadata = {}
            pair_candidate = {}
            for contract in contracts:
                try:
                    token = int(contract.instrument_token)
                    if token <= 0:
                        continue
                except (AttributeError, TypeError, ValueError, OverflowError) as error:
                    logger.debug(
                        "Skipping malformed option token for %s: %s",
                        index_symbol,
                        error,
                    )
                    continue
                try:
                    option_metadata = {
                        "is_option": True,
                        "instrument_type": "OPT",
                        "option_underlying": index_symbol,
                        "underlying": contract.underlying,
                        "tradingsymbol": contract.tradingsymbol,
                        "instrument_token": token,
                        "expiry": contract.expiry.isoformat(),
                        "strike": contract.strike,
                        "option_type": contract.option_type,
                        "lot_size": contract.lot_size,
                        "tick_size": contract.tick_size,
                    }
                except (AttributeError, TypeError, ValueError) as error:
                    logger.debug(
                        "Skipping incomplete option metadata for %s: %s",
                        index_symbol,
                        error,
                    )
                    continue
                pair_metadata[token] = option_metadata
                pair_candidate[token] = contract.tradingsymbol
            # A partial pair is not a safe subscription target. Retain the
            # prior pair rather than subscribing one side and leaving stale
            # identity state behind.
            if len(pair_metadata) != 2:
                continue
            candidate.update(pair_candidate)
            self._option_candidate_metadata.update(pair_metadata)
            self._option_candidate_underlyings.add(index_symbol)
        return candidate

    def _resolve_dynamic_strike_ladder_candidate(self) -> dict[int, str]:
        """Dynamic Centered Strike Ladder Operator (U_dyn) from pending.md Section 3.3.

        Maintains an active dynamic matrix of ATM +/- 5 strikes (11 strikes per index)
        in real time, dynamically re-centering whenever |Spot_t - Center_active| >= 1.5 * delta_strike
        (75 pts on NIFTY, 150 pts on BANKNIFTY).
        Stages all boundary strikes so they are subscribed in MODE_FULL on WebSocket,
        eliminating STALE_QUOTE blind spots.
        """
        if not getattr(self, "dynamic_ladder_enabled", False):
            return {}

        self._ensure_subscription_state()
        resolver = getattr(self, "option_resolver", None)
        if resolver is None:
            root_dir = Path(__file__).resolve().parent.parent.parent
            resolver = OptionResolver(root_dir / "data" / "instruments.json")
            self.option_resolver = resolver
        if not self._refresh_option_resolver_if_changed():
            return {}

        latest_prices = getattr(self, "_latest_index_prices", {})
        if not isinstance(latest_prices, dict):
            return {}

        now = datetime.datetime.now(IST)
        candidate: dict[int, str] = {}
        staged_metadata = {}

        for index_symbol, underlying in OPTION_INDEX_UNDERLYINGS.items():
            spot = latest_prices.get(index_symbol)
            if isinstance(spot, bool) or spot is None:
                continue
            try:
                spot_val = float(spot)
                if not math.isfinite(spot_val) or spot_val <= 0.0:
                    continue
                interval = OptionResolver.get_strike_interval(underlying)
                atm_strike = resolver.calculate_atm_strike(underlying, spot_val)
                active_center = self._active_ladder_centers.get(index_symbol)
            except Exception as exc:
                logger.debug("Dynamic ladder calculation deferred for %s: %s", index_symbol, exc)
                continue

            hysteresis_band = interval * getattr(self, "DYNAMIC_LADDER_HYSTERESIS_INTERVALS", 1.5)
            recenter = False
            if active_center is None:
                recenter = True
                new_center = atm_strike
            elif abs(spot_val - active_center) >= hysteresis_band:
                recenter = True
                new_center = atm_strike
            else:
                new_center = active_center

            # If not recentering and ladder already built, retain existing contracts
            if not recenter and index_symbol in self._active_ladder_metadata:
                for tok, meta in self._active_ladder_metadata[index_symbol].items():
                    sym = meta.get("tradingsymbol", "")
                    candidate[tok] = sym
                    staged_metadata[tok] = meta
                self._option_candidate_underlyings.add(index_symbol)
                continue

            # Resolve ATM +/- 5 strikes (11 strikes total)
            expiry = resolver.get_nearest_expiry(underlying, current_date=now)
            if expiry is None:
                continue

            ladder_dict = {}
            for step in range(-5, 6):
                strike = new_center + step * interval
                for opt_type in ("CE", "PE"):
                    contract = resolver.resolve_contract(underlying, expiry, strike, opt_type)
                    if contract is None:
                        continue
                    try:
                        token = int(contract.instrument_token)
                        if token <= 0:
                            continue
                        tsym = str(contract.tradingsymbol).strip()
                        meta = {
                            "is_option": True,
                            "instrument_type": "OPT",
                            "option_underlying": index_symbol,
                            "underlying": contract.underlying,
                            "tradingsymbol": tsym,
                            "instrument_token": token,
                            "expiry": contract.expiry.isoformat(),
                            "strike": contract.strike,
                            "option_type": contract.option_type,
                            "lot_size": contract.lot_size,
                            "tick_size": contract.tick_size,
                        }
                        candidate[token] = tsym
                        staged_metadata[token] = meta
                        ladder_dict[token] = meta
                    except Exception as err:
                        logger.debug("Error staging dynamic ladder contract for %s: %s", index_symbol, err)

            self._active_ladder_centers[index_symbol] = new_center
            self._active_ladder_metadata[index_symbol] = ladder_dict
            self._option_candidate_underlyings.add(index_symbol)

        self._option_candidate_metadata.update(staged_metadata)
        return candidate

    def _retain_current_option_pair_within_roll_band(self, *, index_symbol, pair, spot: float) -> bool:
        """Keep a validated current CE/PE pair during an ATM boundary jitter.

        This only suppresses an adjacent-strike roll.  It never preserves an
        expired/different-expiry contract, incomplete pair, malformed metadata,
        or a move beyond the bounded hysteresis distance.
        """
        current_metadata = getattr(self, "_option_token_metadata", {})
        if not isinstance(current_metadata, dict):
            return False
        current_pair = [
            details
            for details in current_metadata.values()
            if isinstance(details, dict) and details.get("option_underlying") == index_symbol
        ]
        if len(current_pair) != 2:
            return False
        option_types = {details.get("option_type") for details in current_pair}
        current_expiries = {details.get("expiry") for details in current_pair}
        try:
            current_strikes = {float(details.get("strike")) for details in current_pair}
            current_strike = current_strikes.pop() if len(current_strikes) == 1 else float("nan")
            candidate_strike = float(pair.atm_strike)
            candidate_expiry = pair.expiry.isoformat()
            interval = OptionResolver.get_strike_interval(pair.underlying)
            spot = float(spot)
        except (AttributeError, TypeError, ValueError, OverflowError) as error:
            logger.debug(
                "Cannot retain current %s option pair during ATM roll check: %s",
                index_symbol,
                error,
            )
            return False
        if (
            option_types != {"CE", "PE"}
            or len(current_expiries) != 1
            or next(iter(current_expiries)) != candidate_expiry
            or not all(math.isfinite(value) and value > 0.0 for value in (current_strike, candidate_strike, interval, spot))
            or math.isclose(current_strike, candidate_strike, rel_tol=0.0, abs_tol=1e-9)
        ):
            return False
        return abs(spot - current_strike) < interval * self.ATM_ROLL_HYSTERESIS_INTERVALS

    def _resolve_index_future_subscription_candidate(self) -> dict[int, str]:
        """Stage one current NIFTY/BANKNIFTY future per supported index.

        These are observation-only L2 signal sources. They are never forwarded
        as tradeable futures alerts; the scanner may only use a validated OFI
        candidate to evaluate the corresponding option contract.
        """
        self._ensure_subscription_state()
        self._index_future_candidate_metadata = {}
        self._index_future_candidate_underlyings = set()
        resolver = getattr(self, "option_resolver", None)
        if resolver is None:
            root_dir = Path(__file__).resolve().parent.parent.parent
            resolver = OptionResolver(root_dir / "data" / "instruments.json")
            self.option_resolver = resolver
        if not self._refresh_option_resolver_if_changed():
            return {}

        candidate: dict[int, str] = {}
        now = datetime.datetime.now(IST)
        for underlying, index_symbol in INDEX_FUTURE_UNDERLYINGS.items():
            try:
                contract = resolver.resolve_near_index_future(
                    underlying,
                    current_time=now,
                )
            except (TypeError, ValueError, OSError, OverflowError, ArithmeticError) as error:
                logger.debug("Index future resolution deferred for %s: %s", index_symbol, error)
                continue
            if contract is None:
                continue
            try:
                token = int(contract.instrument_token)
                if token <= 0:
                    continue
                tradingsymbol = str(contract.tradingsymbol).strip()
                expected_underlying = underlying
                if (
                    str(contract.underlying).strip().upper() != expected_underlying
                    or not tradingsymbol
                    or not tradingsymbol.upper().startswith(expected_underlying)
                    or not tradingsymbol.upper().endswith("FUT")
                ):
                    continue
                metadata = {
                    "is_index_future": True,
                    "instrument_type": "FUT",
                    "index_underlying": index_symbol,
                    "underlying": contract.underlying,
                    "tradingsymbol": tradingsymbol,
                    "instrument_token": token,
                    "expiry": contract.expiry.isoformat(),
                    "lot_size": contract.lot_size,
                    "tick_size": contract.tick_size,
                }
            except (AttributeError, TypeError, ValueError, OverflowError) as exc:
                logger.debug("Failed resolving index future metadata for %s: %s", index_symbol, exc)
                continue
            candidate[token] = tradingsymbol
            self._index_future_candidate_metadata[token] = metadata
            self._index_future_candidate_underlyings.add(index_symbol)

        # A custom/injected resolver must not be able to stage one broker
        # token or symbol for both indices.  The authoritative resolver also
        # enforces this, but keeping the seam fail-closed protects the daemon
        # before subscription state is committed.
        owners: dict[tuple[str, object], set[str]] = {}
        for token, metadata in self._index_future_candidate_metadata.items():
            if not isinstance(metadata, dict):
                continue
            index_symbol = metadata.get("index_underlying")
            for identity in (
                ("token", token),
                ("symbol", str(metadata.get("tradingsymbol", "")).upper()),
            ):
                owners.setdefault(identity, set()).add(index_symbol)
        invalid_underlyings = {
            index_symbol
            for identity_owners in owners.values()
            if len(identity_owners) > 1
            for index_symbol in identity_owners
        }
        if invalid_underlyings:
            for token, metadata in list(self._index_future_candidate_metadata.items()):
                if (
                    isinstance(metadata, dict)
                    and metadata.get("index_underlying") in invalid_underlyings
                ):
                    self._index_future_candidate_metadata.pop(token, None)
                    candidate.pop(token, None)
            self._index_future_candidate_underlyings.difference_update(invalid_underlyings)
        return candidate

    def _resolve_subscription_candidate(self):
        self._ensure_subscription_state()
        bootstrap = not self._bootstrap_complete
        self._bootstrap_complete = True  # Fallback is permitted only on this first attempt.
        try:
            try:
                version = universe_file_version(self.universe_path)
            except OSError:
                version = None  # Let the loader apply bootstrap/strict error semantics.
            day = datetime.datetime.now(IST).date()
            if (version is not None and version == self._universe_version
                    and day == self._universe_day and not self._bootstrap_fallback):
                metadata = self._universe_metadata
            else:
                try:
                    metadata = load_universe_with_metadata(self.universe_path, strict=True)
                    self._bootstrap_fallback = False
                except ValueError:
                    if not bootstrap:
                        raise
                    metadata = load_universe_with_metadata(self.universe_path, strict=False)
                    self._bootstrap_fallback = True
                self._universe_metadata = metadata
                self._universe_day = day
                self._universe_version = (version if not self._bootstrap_fallback
                                          and universe_file_version(self.universe_path) == version else None)
        except (ValueError, OSError) as error:
            logger.warning("Universe refresh deferred; retaining existing feeds: %s", error)
            return None

        try:
            positions = self.broker.get_open_positions()
            if not isinstance(positions, (list, tuple)):
                raise ValueError("open positions response is not a list")
            open_symbols = [position["symbol"] for position in positions]
            if any(not isinstance(symbol, str) or not symbol.strip() for symbol in open_symbols):
                raise ValueError("open positions response contains an invalid symbol")
        except Exception as error:
            logger.warning("Broker positions read failed; subscription update deferred: %s", error)
            return None

        from src.execution.paper_umpire import classify_instrument_ticker

        if getattr(self, "subscribe_equities", True):
            metadata_symbols = list(metadata)
            self._requested_equities = set(metadata_symbols).difference(MACRO_SYMBOLS)
        else:
            # Full-Spectrum Moneyness Option Engine: subscribe all derivatives (OPT/FUT) from universe.json, zero equities
            metadata_symbols = [
                sym for sym in metadata
                if classify_instrument_ticker(sym) in ("OPT", "FUT") or sym in MACRO_SYMBOLS
            ]
            self._requested_equities = set()
        symbols = list(dict.fromkeys([*MACRO_SYMBOLS, *metadata_symbols, *open_symbols]))
        candidate, missing = {}, []
        deadline = time.monotonic() + self.REFRESH_BUDGET_SECONDS
        for symbol in symbols:
            token = self._symbol_tokens.get(symbol)
            if not token:
                if time.monotonic() >= deadline:
                    missing.append(symbol)
                    continue
                try:
                    actual = (resolve_near_month(symbol, "CDS" if symbol == "USDINR" else "MCX")
                              if symbol in ("USDINR", "CRUDEOIL") else symbol)
                    # Production refresh never primes/downloads instruments. Minimal fake
                    # adapters may expose only an in-memory get_instrument_token method.
                    cache = getattr(self.adapter, "symbol_to_token", None)
                    token = ((cache.get(actual.split(":")[-1]) if cache is not None
                              else self.adapter.get_instrument_token(actual)) if actual else None)
                    if token:
                        self._symbol_tokens[symbol] = token
                except Exception as error:
                    logger.warning("Token resolution failed for %s: %s", symbol, error)
            if token:
                candidate.setdefault(token, self.token_to_symbol.get(token, symbol.split(":")[-1]))
            else:
                missing.append(symbol)
        candidate.update(self._resolve_index_future_subscription_candidate())
        candidate.update(self._resolve_option_subscription_candidate())
        candidate.update(self._resolve_dynamic_strike_ladder_candidate())
        for sym, sym_meta in (metadata or {}).items():
            if not isinstance(sym_meta, dict):
                continue
            inst_t = str(sym_meta.get("instrument_type", "")).strip().upper()
            opt_t = str(sym_meta.get("option_type", "")).strip().upper()
            if inst_t in {"CE", "PE", "OPT"} or opt_t in {"CE", "PE"}:
                tok = sym_meta.get("token") or sym_meta.get("instrument_token")
                if tok and not isinstance(tok, bool):
                    try:
                        tok_int = int(tok)
                        und = str(sym_meta.get("underlying", "")).strip().upper()
                        canon_und = "NIFTY 50" if und == "NIFTY" else ("NIFTY BANK" if und == "BANKNIFTY" else und)
                        opt_meta = {
                            "is_option": True,
                            "instrument_type": "OPT",
                            "option_underlying": canon_und,
                            "underlying": und,
                            "tradingsymbol": sym,
                            "instrument_token": tok_int,
                            "expiry": str(sym_meta.get("expiry", "")),
                            "strike": float(sym_meta.get("strike", 0.0)),
                            "option_type": opt_t or inst_t,
                            "lot_size": int(sym_meta.get("lot_size", 25)),
                            "tick_size": float(sym_meta.get("tick_size", 0.05)),
                        }
                        self._option_token_metadata[tok_int] = opt_meta
                        self.token_to_symbol[tok_int] = sym
                        candidate[tok_int] = sym
                    except (ValueError, TypeError, OverflowError) as exc:
                        logger.debug("Failed parsing universe option metadata for %s: %s", sym, exc)
        self._missing_symbols = missing
        if missing:
            logger.warning("Universe feeds requested_derivatives=%d resolved_derivatives=%d "
                           "subscribed_tokens=%d pending/missing=%s",
                           len(self._requested_equities),
                           sum(self._symbol_tokens.get(symbol) in candidate for symbol in self._requested_equities),
                           len(self._active_tokens), missing)
        return candidate

    def _option_tokens_by_underlying(self, metadata=None):
        metadata = (getattr(self, "_option_token_metadata", {})
                    if metadata is None else metadata)
        grouped = {}
        if not isinstance(metadata, dict):
            return grouped
        for token, details in metadata.items():
            if not isinstance(details, dict):
                continue
            underlying = details.get("option_underlying")
            if underlying in OPTION_INDEX_UNDERLYINGS:
                grouped.setdefault(underlying, set()).add(token)
        return grouped

    def _unsubscribe_option_tokens(self, ws, tokens):
        """Best-effort SDK cleanup; local state is retired even if it fails."""
        tokens = sorted(set(tokens))
        if not tokens or ws is None:
            return
        unsubscribe = getattr(ws, "unsubscribe", None)
        if not callable(unsubscribe):
            return
        try:
            if unsubscribe(tokens) is False:
                raise RuntimeError("unsubscribe returned False")
        except Exception as error:
            # A stale frame is harmless once its local identity is gone. Do
            # not let cleanup failure block the newly resolved pair.
            logger.warning("Option unsubscribe deferred for tokens=%s: %s", tokens, error)

    def _retire_option_tokens(self, ws, tokens):
        tokens = set(tokens)
        if not tokens:
            return
        self._unsubscribe_option_tokens(ws, tokens)
        metadata = getattr(self, "_option_token_metadata", {})
        for token in tokens:
            self.token_to_symbol.pop(token, None)
            self._active_tokens.discard(token)
            self._mode_pending_tokens.discard(token)
            for symbol, mapped_token in list(self._symbol_tokens.items()):
                if mapped_token == token:
                    self._symbol_tokens.pop(symbol, None)
            if isinstance(metadata, dict):
                metadata.pop(token, None)

    def _commit_option_candidate(self, metadata, underlyings):
        """Replace only successfully resolved underlyings' option pairs."""
        if not isinstance(metadata, dict):
            metadata = {}
        current = getattr(self, "_option_token_metadata", {})
        if not isinstance(current, dict):
            current = {}
            self._option_token_metadata = current
        underlyings = set(underlyings)
        for underlying in underlyings:
            keep = {
                token for token, details in metadata.items()
                if isinstance(details, dict) and details.get("option_underlying") == underlying
            }
            for token, details in list(current.items()):
                if (isinstance(details, dict)
                        and details.get("option_underlying") == underlying
                        and token not in keep):
                    current.pop(token, None)
        for token, details in metadata.items():
            if isinstance(details, dict) and details.get("option_underlying") in underlyings:
                current[token] = details

    def _index_future_tokens_by_underlying(self, metadata=None):
        metadata = (getattr(self, "_index_future_token_metadata", {})
                    if metadata is None else metadata)
        grouped = {}
        if not isinstance(metadata, dict):
            return grouped
        for token, details in metadata.items():
            if not isinstance(details, dict):
                continue
            underlying = details.get("index_underlying")
            if underlying in OPTION_INDEX_UNDERLYINGS:
                grouped.setdefault(underlying, set()).add(token)
        return grouped

    def _retire_index_future_tokens(self, ws, tokens):
        tokens = set(tokens)
        if not tokens:
            return
        self._unsubscribe_option_tokens(ws, tokens)
        metadata = getattr(self, "_index_future_token_metadata", {})
        for token in tokens:
            self.token_to_symbol.pop(token, None)
            self._active_tokens.discard(token)
            self._mode_pending_tokens.discard(token)
            if isinstance(metadata, dict):
                metadata.pop(token, None)

    def _commit_index_future_candidate(self, metadata, underlyings):
        """Retain only successfully resolved index-future signal sources."""
        if not isinstance(metadata, dict):
            metadata = {}
        current = getattr(self, "_index_future_token_metadata", {})
        if not isinstance(current, dict):
            current = {}
            self._index_future_token_metadata = current
        for underlying in set(underlyings):
            keep = {
                token for token, details in metadata.items()
                if isinstance(details, dict) and details.get("index_underlying") == underlying
            }
            for token, details in list(current.items()):
                if (isinstance(details, dict)
                        and details.get("index_underlying") == underlying
                        and token not in keep):
                    current.pop(token, None)
        for token, details in metadata.items():
            if isinstance(details, dict) and details.get("index_underlying") in underlyings:
                current[token] = details

    def get_universe_tokens(self):
        # Bootstrap only: prime the adapter/global macro instrument caches before
        # the reactor starts. Refreshes use the resulting in-memory map exclusively.
        prime = getattr(self.adapter, "_load_instruments", None)
        if prime is not None:
            prime()
        previous_option_metadata = dict(getattr(self, "_option_token_metadata", {}))
        previous_index_future_metadata = dict(getattr(self, "_index_future_token_metadata", {}))
        self._option_candidate_metadata = {}
        self._option_candidate_underlyings = set()
        self._index_future_candidate_metadata = {}
        self._index_future_candidate_underlyings = set()
        candidate = self._resolve_subscription_candidate()
        if candidate is not None:
            self.token_to_symbol.update(candidate)
            staged = dict(getattr(self, "_option_candidate_metadata", {}))
            underlyings = set(getattr(self, "_option_candidate_underlyings", set()))
            old_by_underlying = self._option_tokens_by_underlying(previous_option_metadata)
            new_by_underlying = self._option_tokens_by_underlying(staged)
            stale = set()
            for underlying in underlyings:
                stale.update(old_by_underlying.get(underlying, set())
                             - new_by_underlying.get(underlying, set()))
            self._commit_option_candidate(staged, underlyings)
            self._retire_option_tokens(None, stale)
            staged_futures = dict(getattr(self, "_index_future_candidate_metadata", {}))
            future_underlyings = set(getattr(self, "_index_future_candidate_underlyings", set()))
            old_futures = self._index_future_tokens_by_underlying(previous_index_future_metadata)
            new_futures = self._index_future_tokens_by_underlying(staged_futures)
            stale_futures = set()
            for underlying in future_underlyings:
                stale_futures.update(old_futures.get(underlying, set())
                                     - new_futures.get(underlying, set()))
            self._commit_index_future_candidate(staged_futures, future_underlyings)
            self._retire_index_future_tokens(None, stale_futures)
        self._option_candidate_metadata = {}
        self._option_candidate_underlyings = set()
        self._index_future_candidate_metadata = {}
        self._index_future_candidate_underlyings = set()
        return list(self.token_to_symbol)

    def _refresh_subscriptions(self, ws, force=False) -> bool:
        """Reactor-thread only; True means SDK sends succeeded, not exchange ACK."""
        self._ensure_subscription_state()
        previous_option_metadata = dict(self._option_token_metadata)
        previous_index_future_metadata = dict(self._index_future_token_metadata)
        self._option_candidate_metadata = {}
        self._option_candidate_underlyings = set()
        self._index_future_candidate_metadata = {}
        self._index_future_candidate_underlyings = set()
        candidate = self._resolve_subscription_candidate()
        staged_option_metadata = dict(getattr(self, "_option_candidate_metadata", {}))
        resolved_option_underlyings = set(getattr(self, "_option_candidate_underlyings", set()))
        staged_index_future_metadata = dict(getattr(self, "_index_future_candidate_metadata", {}))
        resolved_index_future_underlyings = set(
            getattr(self, "_index_future_candidate_underlyings", set())
        )
        old_by_underlying = self._option_tokens_by_underlying(previous_option_metadata)
        new_by_underlying = self._option_tokens_by_underlying(staged_option_metadata)
        stale_option_tokens = set()
        for underlying in resolved_option_underlyings:
            stale_option_tokens.update(
                old_by_underlying.get(underlying, set())
                - new_by_underlying.get(underlying, set())
            )
        old_futures_by_underlying = self._index_future_tokens_by_underlying(previous_index_future_metadata)
        new_futures_by_underlying = self._index_future_tokens_by_underlying(staged_index_future_metadata)
        stale_index_future_tokens = set()
        for underlying in resolved_index_future_underlyings:
            stale_index_future_tokens.update(
                old_futures_by_underlying.get(underlying, set())
                - new_futures_by_underlying.get(underlying, set())
            )
        if candidate is not None:
            # Install labels before subscribe can deliver frames. The old
            # option pair remains locally valid until the new pair is in FULL.
            self.token_to_symbol.update(candidate)
        if force:
            self._active_tokens.clear()
            self._mode_pending_tokens.clear()
        else:
            # Never retain an unacknowledged option roll across repeated
            # failures. Active old options remain until the replacement works.
            stale_pending = stale_option_tokens & self._mode_pending_tokens
            self._retire_option_tokens(ws, stale_pending)
            stale_future_pending = stale_index_future_tokens & self._mode_pending_tokens
            self._retire_index_future_tokens(ws, stale_future_pending)
        # Do not resend a known-stale derivative contract, including on reconnect.
        stale_tokens = stale_option_tokens | stale_index_future_tokens
        tokens = [token for token in self.token_to_symbol if token not in stale_tokens]
        added = [token for token in tokens
                 if token not in self._active_tokens and token not in self._mode_pending_tokens]
        if not added and not self._mode_pending_tokens:
            if stale_tokens:
                self._commit_option_candidate(staged_option_metadata, resolved_option_underlyings)
                self._retire_option_tokens(ws, stale_option_tokens)
                self._commit_index_future_candidate(
                    staged_index_future_metadata, resolved_index_future_underlyings
                )
                self._retire_index_future_tokens(ws, stale_index_future_tokens)
                self._option_candidate_metadata = {}
                self._option_candidate_underlyings = set()
                self._index_future_candidate_metadata = {}
                self._index_future_candidate_underlyings = set()
                return True
            self._option_candidate_metadata = {}
            self._option_candidate_underlyings = set()
            self._index_future_candidate_metadata = {}
            self._index_future_candidate_underlyings = set()
            return False
        try:
            if added:
                if ws.subscribe(added) is False:
                    raise RuntimeError("subscribe returned False")
                self._mode_pending_tokens.update(added)
                for token in added:
                    option_metadata = staged_option_metadata.get(token)
                    if isinstance(option_metadata, dict):
                        self._option_token_metadata[token] = option_metadata
                    future_metadata = staged_index_future_metadata.get(token)
                    if isinstance(future_metadata, dict):
                        self._index_future_token_metadata[token] = future_metadata
            full = [token for token in tokens if token in self._mode_pending_tokens]
            if full:
                if ws.set_mode(ws.MODE_FULL, full) is False:
                    raise RuntimeError("set_mode returned False")
                self._active_tokens.update(full)
                self._mode_pending_tokens.difference_update(full)
            self._commit_option_candidate(staged_option_metadata, resolved_option_underlyings)
            self._retire_option_tokens(ws, stale_option_tokens)
            self._commit_index_future_candidate(
                staged_index_future_metadata, resolved_index_future_underlyings
            )
            self._retire_index_future_tokens(ws, stale_index_future_tokens)
        except Exception as error:
            # A subscribe failure never committed the staged option labels.
            # A MODE_FULL failure deliberately keeps them pending for retry.
            pending_options = set(self._mode_pending_tokens) & set(staged_option_metadata)
            if not pending_options:
                for token in set(staged_option_metadata) - set(previous_option_metadata):
                    self.token_to_symbol.pop(token, None)
                    self._option_token_metadata.pop(token, None)
            pending_futures = set(self._mode_pending_tokens) & set(staged_index_future_metadata)
            if not pending_futures:
                for token in set(staged_index_future_metadata) - set(previous_index_future_metadata):
                    self.token_to_symbol.pop(token, None)
                    self._index_future_token_metadata.pop(token, None)
            self._option_candidate_metadata = {}
            self._option_candidate_underlyings = set()
            self._index_future_candidate_metadata = {}
            self._index_future_candidate_underlyings = set()
            logger.error("Subscription sends failed; retaining feeds and retrying "
                         "requested_derivatives=%d resolved_derivatives=%d subscribed_tokens=%d "
                         "pending_symbols=%s MODE_FULL_pending=%s missing=%s: %s",
                         len(self._requested_equities),
                         sum(self._symbol_tokens.get(symbol) in self.token_to_symbol
                             for symbol in self._requested_equities),
                         len(self._active_tokens),
                          [self.token_to_symbol.get(token, token)
                           for token in tokens if token not in self._active_tokens],
                         sorted(self._mode_pending_tokens), self._missing_symbols, error)
            return False
        status = ("RETAINED FEEDS APPLIED" if candidate is None else
                  "BOOTSTRAP FEEDS APPLIED" if self._bootstrap_fallback else "RELOAD APPLIED")
        logger.info("%s (SDK sends only): requested_derivatives=%d resolved_derivatives=%d "
                    "subscribed_tokens=%d added_tokens=%d pending/missing=%s source=%s",
                    status, len(self._requested_equities),
                    sum(self._symbol_tokens.get(symbol) in self._active_tokens
                        for symbol in self._requested_equities),
                     len(self._active_tokens), len(added), self._missing_symbols,
                     "retained" if candidate is None else "bootstrap-fallback" if self._bootstrap_fallback else "canonical")
        self._option_candidate_metadata = {}
        self._option_candidate_underlyings = set()
        self._index_future_candidate_metadata = {}
        self._index_future_candidate_underlyings = set()
        return True

    def _publish_json(self, payload, *, label="tick", priority: bool = False) -> bool:
        """Publish one disposable frame without blocking the feed callback."""
        try:
            # Python otherwise emits NaN/Infinity, which is not valid JSON and
            # can poison every downstream consumer with a fake numeric value.
            data = json.dumps(payload, default=str, allow_nan=False)
        except (TypeError, ValueError) as error:
            invalid = getattr(self, "_pub_invalid_frames", 0) + 1
            self._pub_invalid_frames = invalid
            self._write_ingestion_health()
            if invalid == 1 or invalid % 1000 == 0:
                logger.error("Dropping invalid %s frame (count=%d): %s", label, invalid, error)
            return False
        try:
            publisher = self.zmq_priority_pub if priority else self.zmq_pub
            publisher.send_string(data, flags=zmq.NOBLOCK)
        except zmq.Again:
            dropped = getattr(self, "_pub_dropped_frames", 0) + 1
            self._pub_dropped_frames = dropped
            self._write_ingestion_health()
            if dropped == 1 or dropped % 1000 == 0:
                logger.warning("ZMQ PUB HWM reached; dropping %s frame (count=%d)", label, dropped)
            return False
        except Exception as error:
            logger.error("ZMQ Broadcast failed for %s: %s", label, error)
            return False
        return True

    def _db_writer_loop(self):
        """Background thread to flush ticks to SQLite in batches, keeping the hot path memory-only."""
        conn = get_ltp_db_connection()
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        cursor = conn.cursor()
        
        while True:
            batch = []
            try:
                # Block up to 0.2s for the first item
                item = self.db_queue.get(timeout=0.2)
                batch.append(item)
                
                # Drain queue up to 1000 items
                while len(batch) < 1000:
                    try:
                        batch.append(self.db_queue.get_nowait())
                    except queue.Empty:
                        break
            except queue.Empty:
                batch = []
                
            if batch:
                try:
                    cache_batch = []
                    ohlc_batch = []
                    for item in batch:
                        if not isinstance(item, (tuple, list)) or len(item) < 4:
                            raise ValueError("tick cache row must contain at least four fields")
                        cache_timestamp = None
                        if len(item) >= 6 and item[5] is not None:
                            try:
                                receipt_epoch = float(item[5])
                                if math.isfinite(receipt_epoch) and receipt_epoch > 0.0:
                                    cache_timestamp = datetime.datetime.fromtimestamp(
                                        receipt_epoch, datetime.timezone.utc
                                    ).isoformat(timespec="milliseconds").replace("+00:00", "Z")
                            except (TypeError, ValueError, OverflowError, OSError):
                                cache_timestamp = None
                        cache_batch.append((*tuple(item[:4]), cache_timestamp))
                        if len(item) >= 5:
                            previous_close = item[4]
                            if previous_close is not None:
                                ohlc_batch.append((item[0], previous_close))

                    cursor.executemany(
                        "INSERT INTO ltp_cache (symbol, last_price, depth_buy, depth_sell, last_update) VALUES (?, ?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP)) ON CONFLICT(symbol) DO UPDATE SET last_price=excluded.last_price, depth_buy=excluded.depth_buy, depth_sell=excluded.depth_sell, last_update=excluded.last_update",
                        cache_batch,
                    )

                    if ohlc_batch:
                        try:
                            cursor.executemany(
                                "INSERT INTO ltp_cache_ohlc (symbol, previous_close, last_update) VALUES (?, ?, CURRENT_TIMESTAMP) ON CONFLICT(symbol) DO UPDATE SET previous_close=excluded.previous_close, last_update=CURRENT_TIMESTAMP",
                                ohlc_batch,
                            )
                        except sqlite3.OperationalError as error:
                            # The sidecar is optional for old cache databases; the
                            # primary LTP row remains useful to legacy consumers.
                            logger.debug("OHLC sidecar unavailable; retaining LTP rows: %s", error)
                    conn.commit()
                except (sqlite3.Error, TypeError, ValueError, IndexError) as error:
                    logger.error("Async DB Writer Error: %s", error)

    def _cancel_subscription_refresh(self):
        handle = getattr(self, "_refresh_call", None)
        self._refresh_call = None
        self._refresh_ws = None
        if handle is not None and handle.active():
            handle.cancel()

    def _start_subscription_refresh(self, ws, reactor):
        self._cancel_subscription_refresh()
        self._reactor = reactor
        self._refresh_ws = ws
        self._refresh_call = reactor.callLater(
            self.REFRESH_INTERVAL_SECONDS, self._subscription_refresh_tick, ws)

    def _record_ws_heartbeat(self, now: float | None = None) -> float:
        ts = float(now) if now is not None else time.time()
        self._last_heartbeat_time = ts
        return ts

    @staticmethod
    def _is_nifty_futures_tick(symbol: str | None, index_future_metadata: dict | None = None) -> bool:
        if isinstance(index_future_metadata, dict):
            if str(index_future_metadata.get("index_underlying") or "") == "NIFTY 50":
                return True
        if not symbol:
            return False
        sym_u = str(symbol).strip().upper()
        return sym_u.startswith("NIFTY") and not sym_u.startswith("BANKNIFTY") and sym_u.endswith("FUT")

    def evaluate_watchdog_reconnect(
        self,
        *,
        now: float | None = None,
        ist_now: datetime.datetime | None = None,
    ) -> tuple[str | None, float, float]:
        """Decide whether the Kite WebSocket requires a forced watchdog reconnect.

        Heartbeat frames from Kite keep the socket alive even when no quote ticks
        arrive. During 09:15-15:30 IST on weekdays, reconnect only if:
          - NO_HEARTBEAT_5S: no WS heartbeat/frame for > 5.0s, OR
          - NO_NIFTY_FUTURES_TICK_10S: no NIFTY futures tick for > 10.0s.
        """
        cur_now = float(now) if now is not None else time.time()
        cur_ist = ist_now if ist_now is not None else datetime.datetime.now(IST)
        mkt_clk = getattr(self, "_market_clock", None)
        if mkt_clk is None:
            mkt_clk = IndianMarketClock()
            self._market_clock = mkt_clk
        is_market_session = bool(mkt_clk.evaluate(cur_ist).watchdog_active)
        last_hb = float(getattr(self, "_last_heartbeat_time", cur_now))
        last_fut = float(getattr(self, "_last_nifty_fut_tick_time", cur_now))
        last_tick = float(getattr(self, "_last_tick_time", cur_now))
        hb_age = max(0.0, cur_now - last_hb)
        fut_age = max(0.0, cur_now - last_fut)
        if not is_market_session:
            return None, hb_age, fut_age

        cooldown = float(getattr(self, "RECONNECT_FORCE_COOLDOWN_SECONDS", 5.0))
        last_forced = float(getattr(self, "_last_watchdog_reconnect_time", 0.0))
        if last_forced > 0.0 and (cur_now - last_forced) < cooldown:
            return None, hb_age, fut_age

        use_hb_watchdog = getattr(
            self,
            "heartbeat_watchdog_enabled",
            os.environ.get("SMART_TRADING_HEARTBEAT_WATCHDOG_ENABLED", "1").strip() == "1",
        )
        if use_hb_watchdog:
            hb_thresh = float(
                os.environ.get(
                    "SMART_TRADING_WS_NO_HEARTBEAT_SECONDS",
                    str(getattr(self, "HEARTBEAT_STALL_SECONDS", 5.0)),
                )
            )
            fut_thresh = float(
                os.environ.get(
                    "SMART_TRADING_NIFTY_FUT_STALL_SECONDS",
                    str(getattr(self, "NIFTY_FUTURES_STALL_SECONDS", 10.0)),
                )
            )
            if hb_age > hb_thresh:
                return "NO_HEARTBEAT_5S", hb_age, fut_age
            if fut_age > fut_thresh:
                return "NO_NIFTY_FUTURES_TICK_10S", hb_age, fut_age
            return None, hb_age, fut_age

        stall_thresh = float(
            os.environ.get(
                "SMART_TRADING_TICKER_STALL_SECONDS",
                str(getattr(self, "WATCHDOG_STALL_SECONDS", 3.5)),
            )
        )
        if (cur_now - last_tick) > stall_thresh:
            return "LEGACY_TICK_STALL_3_5S", hb_age, fut_age
        return None, hb_age, fut_age

    def _subscription_refresh_tick(self, ws):
        if self._refresh_ws is not ws:
            return
        self._refresh_call = None
        try:
            # Liveness Watchdog: Detect stalled WebSocket cleanly without killing heartbeat-alive sockets
            now = time.time()
            reason, hb_age, fut_age = self.evaluate_watchdog_reconnect(now=now)
            if reason is not None:
                counts = getattr(self, "_reconnect_reason_counts", None)
                if not isinstance(counts, dict):
                    counts = {}
                    self._reconnect_reason_counts = counts
                counts[reason] = counts.get(reason, 0) + 1
                self._reconnect_attempt_count = getattr(self, "_reconnect_attempt_count", 0) + 1
                logger.warning(
                    "⚠️ [Ticker-Watchdog] Forcing WebSocket reconnect | reason=%s hb_age=%.2fs fut_age=%.2fs tick_age=%.2fs attempt=%d",
                    reason,
                    hb_age,
                    fut_age,
                    max(0.0, now - getattr(self, "_last_tick_time", now)),
                    self._reconnect_attempt_count,
                )
                self._last_watchdog_reconnect_time = now
                self._last_tick_time = now
                self._last_heartbeat_time = now
                self._last_nifty_fut_tick_time = now
                ws_conn = getattr(ws, "ws", None)
                if ws_conn and hasattr(ws_conn, "transport") and ws_conn.transport:
                    ws_conn.transport.loseConnection()
                elif hasattr(ws, "close"):
                    ws.close()

            self._refresh_subscriptions(ws)
        except Exception:
            logger.exception("Unexpected subscription refresh failure; retaining feeds")
        finally:
            if self._refresh_ws is ws:
                self._refresh_call = self._reactor.callLater(
                    self.REFRESH_INTERVAL_SECONDS, self._subscription_refresh_tick, ws)

    def _fetch_and_cache_adv(self, tokens: list):
        """Fetches True 5-Day ADV from Kite Historical API and caches it locally."""
        if not getattr(self, "subscribe_equities", False):
            return

        adv_cache_path = Path(__file__).resolve().parent.parent.parent / "runtime" / "adv_cache.json"
        
        # Load existing cache if available
        cached_adv = {}
        if adv_cache_path.exists():
            try:
                with open(adv_cache_path, "r") as f:
                    cached_adv = json.load(f)
            except (json.JSONDecodeError, OSError) as err:
                logger.warning("Failed to load ADV cache from %s: %s", adv_cache_path, err)
                cached_adv = {}
                
        now = datetime.datetime.now()
        today_str = now.date().isoformat()
        needs_fetch = False
        
        if "_metadata" not in cached_adv or cached_adv["_metadata"].get("date") != today_str:
            needs_fetch = True
            cached_adv.clear()
            
        if not needs_fetch:
            for token in tokens:
                sym = self.token_to_symbol.get(token)
                if sym and sym not in cached_adv:
                    needs_fetch = True
                    break
                
        if not needs_fetch:
            logger.info("Using cached ADV. Skipping historical API fetch.")
            return

        logger.info(f"Fetching True 5-Day ADV from Kite for {len(tokens)} tokens... (Expected time: ~{int(len(tokens)*0.35)}s)")
        
        to_date = now.date()
        from_date = to_date - timedelta(days=10) # 10 days back to ensure 5 trading days
        
        fetched_count = 0
        for token in tokens:
            sym = self.token_to_symbol.get(token)
            if not sym: continue
            
            # Skip indices for volume (they don't have direct trade volume)
            if "NIFTY" in sym or "VIX" in sym or "SENSEX" in sym:
                continue
                
            try:
                records = self.adapter.kite.historical_data(token, from_date, to_date, "day")
                if records and len(records) > 0:
                    # Filter out today's forming candle if we boot mid-day
                    valid_records = []
                    for r in records:
                        d = r["date"]
                        if isinstance(d, str):
                            try:
                                d = datetime.datetime.fromisoformat(d.replace("Z", "+00:00"))
                            except ValueError:
                                d = datetime.datetime.strptime(d[:10], "%Y-%m-%d")
                        if d.date() < to_date:
                            valid_records.append(r)
                    
                    if len(valid_records) > 0:
                        # Take last 5 complete records
                        recent = valid_records[-5:]
                        avg_vol = int(sum(r.get("volume", 0) for r in recent) / len(recent))
                        if avg_vol > 0:
                            cached_adv[sym] = avg_vol
                            fetched_count += 1
                time.sleep(0.35) # Strict Kite Rate Limit: 3 req/sec
            except Exception as e:
                logger.warning(f"Failed to fetch ADV for {sym}: {e}")
                time.sleep(1.0)
                
        # Save updated cache atomically
        try:
            cached_adv["_metadata"] = {"date": today_str}
            tmp_path = str(adv_cache_path) + ".tmp"
            with open(tmp_path, "w") as f:
                json.dump(cached_adv, f, indent=4)
            import os
            os.replace(tmp_path, str(adv_cache_path))
            logger.info(f"Successfully cached ADV for {fetched_count} symbols.")
        except Exception as e:
            logger.error(f"Failed to save ADV cache: {e}")

    def run(self):
        try:
            from kiteconnect import KiteTicker
            from twisted.internet import reactor
        except ImportError:
            logger.error("kiteconnect not installed. Run: pip install kiteconnect")
            sys.exit(1)
            
        kws = KiteTicker(self.api_key, self.access_token)
        self._kite_ticker = kws
        self._shutdown_requested = False
        tokens = self.get_universe_tokens()
        
        if not tokens:
            logger.warning("No instrument tokens found for universe. Exiting.")
            sys.exit(1)
            
        self._fetch_and_cache_adv(tokens)

        def on_ticks(ws, ticks):
            now_rx = time.time()
            self._last_tick_time = now_rx
            self._record_ws_heartbeat(now_rx)
            for tick in ticks:
                token = tick.get("instrument_token")
                ltp = tick.get("last_price")
                symbol = self.token_to_symbol.get(token)
                
                if symbol:
                    # Enforce MODE_FULL
                    mode = tick.get("mode")
                    is_depth_valid = False
                    raw_depth = tick.get("depth") or {}
                    if not isinstance(raw_depth, dict):
                        raw_depth = {}
                    if mode == "full" and self._has_full_depth(raw_depth):
                        is_depth_valid = True
                    elif mode == "full":
                        # Indices like INDIA VIX do not have depth in Kite.
                        if "VIX" not in symbol and "NIFTY" not in symbol and "SENSEX" not in symbol:
                            logger.error(
                                "Kite full-depth book incomplete for %s. Downgrading to LTP-only.",
                                symbol,
                            )
                            
                    # Publish raw tick over ZMQ for Scanner
                    tick_copy = dict(tick)
                    tick_copy["symbol"] = symbol

                    option_metadata = getattr(self, "_option_token_metadata", {}).get(token)
                    if isinstance(option_metadata, dict):
                        # Publish a copy-owned, explicit contract identity so
                        # the scanner can cache the quote without consulting
                        # the broker or assuming that the option is part of
                        # the raw index spot universe.
                        tick_copy.update(option_metadata)
                        tick_copy["option_contract"] = dict(option_metadata)

                    index_future_metadata = getattr(
                        self, "_index_future_token_metadata", {}
                    ).get(token)
                    if isinstance(index_future_metadata, dict):
                        # Keep the future's identity explicit. The scanner uses
                        # it only as the L2 evidence behind an option candidate.
                        tick_copy.update(index_future_metadata)
                        tick_copy["index_future_contract"] = dict(index_future_metadata)
                    if self._is_nifty_futures_tick(symbol, index_future_metadata):
                        self._last_nifty_fut_tick_time = now_rx
                    
                    exch_ts_obj = tick.get("exchange_timestamp")
                    if isinstance(exch_ts_obj, datetime.datetime):
                        if exch_ts_obj.tzinfo is None:
                            exch_ts_obj = exch_ts_obj.replace(tzinfo=IST)
                        exchange_epoch = exch_ts_obj.timestamp()
                    else:
                        try:
                            exchange_epoch = float(exch_ts_obj) if exch_ts_obj is not None else 0.0
                        except (TypeError, ValueError, OverflowError):
                            exchange_epoch = 0.0
                    tick_copy["exchange_timestamp"] = exchange_epoch
                    local_receipt_ts, local_receipt_seq = self._receipt_stamp()
                    tick_copy["local_receipt_ts"] = local_receipt_ts
                    tick_copy["local_receipt_seq"] = local_receipt_seq

                    if isinstance(option_metadata, dict):
                        # OptionShadowEngine consumes a small quote mapping.  A
                        # full Kite tick remains on the wire as well, while
                        # this normalized view gives the scanner a stable
                        # bid/ask/depth/timestamp contract.
                        depth = raw_depth
                        bids = depth.get("buy") or []
                        asks = depth.get("sell") or []
                        if bids and asks:
                            best_bid = bids[0] if isinstance(bids[0], dict) else {}
                            best_ask = asks[0] if isinstance(asks[0], dict) else {}
                            if "price" in best_bid and "price" in best_ask:
                                tick_copy["option_quote"] = {
                                    "bid": best_bid.get("price"),
                                    "ask": best_ask.get("price"),
                                    "bid_qty": best_bid.get("quantity"),
                                    "ask_qty": best_ask.get("quantity"),
                                    # A local receipt clock is not an exchange
                                    # timestamp.  Preserve the quote but make
                                    # the timestamp explicitly unavailable so
                                    # the shadow engine rejects it closed.
                                    "timestamp": exchange_epoch if exchange_epoch > 0.0 else None,
                                }

                    # Keep the most recent index spot available for the next
                    # reactor-owned subscription refresh.  Resolution itself
                    # is throttled by the existing five-second refresh loop.
                    if symbol in OPTION_INDEX_UNDERLYINGS:
                        try:
                            spot = float(ltp)
                            if spot > 0.0 and math.isfinite(spot):
                                prior_observation = self._latest_index_observations.get(symbol)
                                prior_ts = 0.0
                                if isinstance(prior_observation, dict):
                                    try:
                                        prior_ts = float(prior_observation.get("exchange_timestamp", 0.0))
                                    except (TypeError, ValueError, OverflowError):
                                        prior_ts = 0.0
                                # An out-of-order spot tick must not move the
                                # option strike backwards or attach an older
                                # spot to a newer future L2 observation.
                                accept_observation = not (
                                    exchange_epoch > 0.0
                                    and prior_ts > 0.0
                                    and exchange_epoch < prior_ts
                                )
                                if accept_observation:
                                    self._latest_index_prices[symbol] = spot
                                    self._latest_index_observations[symbol] = {
                                        "spot": spot,
                                        "exchange_timestamp": exchange_epoch,
                                        "local_receipt_ts": local_receipt_ts,
                                        "local_receipt_seq": local_receipt_seq,
                                    }
                                # The first live index frame after connect
                                # makes the ATM pair resolvable.  Apply that
                                # first pair immediately; later strike rolls
                                # remain on the existing five-second refresh
                                # cadence rather than doing broker reads on
                                # every index tick.
                                active_option_metadata = getattr(self, "_option_token_metadata", {})
                                has_current_pair = False
                                if accept_observation:
                                    try:
                                        expected_strike = OptionResolver.calculate_atm_strike(
                                            OPTION_INDEX_UNDERLYINGS[symbol], spot
                                        )
                                        option_types_at_strike = {
                                            item.get("option_type")
                                            for item in active_option_metadata.values()
                                            if isinstance(item, dict)
                                            and item.get("option_underlying") == symbol
                                            and math.isclose(float(item.get("strike")), expected_strike)
                                        } if isinstance(active_option_metadata, dict) else set()
                                        has_current_pair = {"CE", "PE"}.issubset(option_types_at_strike)
                                    except (TypeError, ValueError, OverflowError, ArithmeticError):
                                        has_current_pair = False
                                if accept_observation and getattr(self, "_refresh_ws", None) is ws and not has_current_pair:
                                    self._refresh_subscriptions(ws)
                        except (TypeError, ValueError, OverflowError) as error:
                            logger.debug(
                                "Index spot refresh deferred for %s: %s",
                                symbol,
                                error,
                            )

                    if isinstance(index_future_metadata, dict):
                        index_symbol = index_future_metadata.get("index_underlying")
                        observation = getattr(self, "_latest_index_observations", {}).get(index_symbol)
                        if isinstance(observation, dict):
                            tick_copy["underlying_spot"] = observation.get("spot")
                            tick_copy["underlying_spot_exchange_timestamp"] = observation.get(
                                "exchange_timestamp"
                            )
                    
                    # Derivative observations get an ordered, bounded lane of
                    # their own.  The scanner consumes it before index spot traffic,
                    # preventing a spot burst from making a valid CE/PE signal
                    # fail the unchanged 200 ms freshness veto.  They are not
                    # duplicated on the regular socket: each stream has its
                    # own contiguous sequence contract.
                    is_derivative_observation = isinstance(option_metadata, dict) or isinstance(index_future_metadata, dict)
                    if is_derivative_observation:
                        self.priority_seq_num += 1
                        tick_copy["stream"] = "DERIVATIVE_PRIORITY"
                        tick_copy["priority_seq"] = self.priority_seq_num
                    else:
                        self.seq_num += 1
                        tick_copy["seq"] = self.seq_num

                    self._publish_json(
                        tick_copy,
                        label="derivative tick" if is_derivative_observation else "tick",
                        priority=is_derivative_observation,
                    )

                    if ltp:
                        depth_buy = None
                        depth_sell = None
                        if is_depth_valid:
                            depth_buy = json.dumps(tick["depth"]["buy"])
                            depth_sell = json.dumps(tick["depth"]["sell"])

                        previous_close = None
                        raw_ohlc = tick.get("ohlc")
                        if isinstance(raw_ohlc, dict):
                            try:
                                candidate_close = float(raw_ohlc.get("close"))
                            except (TypeError, ValueError, OverflowError):
                                candidate_close = 0.0
                            if candidate_close > 0.0 and math.isfinite(candidate_close):
                                previous_close = candidate_close

                        try:
                            self.db_queue.put_nowait(
                                (symbol, ltp, depth_buy, depth_sell, previous_close, local_receipt_ts)
                            )
                        except queue.Full:
                            self._db_dropped_ticks = getattr(self, "_db_dropped_ticks", 0) + 1
                            self._write_ingestion_health()
                            logger.error("DB Writer Queue FULL! Dropping tick for DB (count=%d).", self._db_dropped_ticks)

        def on_message(ws, payload, is_binary):
            # Kite sends 1-byte binary heartbeats even when no quote ticks arrive;
            # treating any WS frame as socket liveness prevents needless 3.5s reconnects.
            self._record_ws_heartbeat()

        def on_connect(ws, response):
            now_conn = time.time()
            self._last_tick_time = now_conn
            self._last_heartbeat_time = now_conn
            self._last_nifty_fut_tick_time = now_conn
            logger.info("Connected to Kite Websocket. Refreshing retained universe in MODE_FULL.")
            self._start_subscription_refresh(ws, reactor)
            self._refresh_subscriptions(ws, force=True)
            
            # Broadcast reconnect control message
            ctrl_msg = {"type": "control", "event": "reconnect", "seq": self.seq_num, "ts": now_conn}
            self._publish_json(ctrl_msg, label="reconnect control")

        def on_close(ws, code, reason):
            self._cancel_subscription_refresh()
            if self._shutdown_requested:
                logger.info("Kite WebSocket closed for planned daemon shutdown: %s - %s", code, reason)
                self._finish_graceful_shutdown_after_close()
                return
            logger.warning(f"Websocket closed: {code} - {reason}")

        def on_reconnect(ws, attempts_count):
            self._cancel_subscription_refresh()
            counts = getattr(self, "_reconnect_reason_counts", None)
            if not isinstance(counts, dict):
                counts = {}
                self._reconnect_reason_counts = counts
            counts["KITE_SDK_AUTO_RECONNECT"] = counts.get("KITE_SDK_AUTO_RECONNECT", 0) + 1
            logger.warning(
                "Kite Websocket reconnect attempt %s | reason=KITE_SDK_AUTO_RECONNECT; refresh paused",
                attempts_count,
            )
            import socket
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.settimeout(0.1)
                    if s.connect_ex(("127.0.0.1", 8898)) == 0:
                        logger.critical("📡 Active upstream ticker detected on port 8898! Stepping down primary Kite WebSocket to prevent session collision.")
                        self._shutdown_requested = True
                        if hasattr(ws, "close"):
                            ws.close()
            except OSError as e:
                logger.debug("Upstream ticker probe during reconnect: %s", e)
            
        def on_order_update(ws, data):
            try:
                order_id = data.get("order_id")
                tag = data.get("tag")
                status = data.get("status")
                variety = data.get("variety")
                parent_order_id = data.get("parent_order_id")
                
                if not tag or not order_id:
                    return
                    
                conn = get_db_connection(MASTER_DB)
                cursor = conn.cursor()
                
                # Identify if this is the ENTRY leg or the SL leg of a CO
                # If variety is 'co' and parent_order_id is missing/null, it's the entry leg.
                # If parent_order_id is present, it's the SL leg.
                if variety == "co" and parent_order_id:
                    # This is the SL leg. Capture its order_id.
                    # We promote the trade to OPEN only after we capture the SL order ID.
                    if status in ["TRIGGER PENDING", "OPEN"]:
                        cursor.execute("""
                            UPDATE live_trades 
                            SET sl_order_id=?, status='OPEN' 
                            WHERE trade_tag=? AND status='PENDING_CONFIRMATION'
                        """, (order_id, tag))
                else:
                    # This is the entry leg or a regular order
                    if status == "COMPLETE":
                        if variety != "co":
                            # For regular MIS options/futures, entry completion means the trade is OPEN
                            avg_price = float(data.get("average_price") or data.get("price") or 0.0)
                            cursor.execute("""
                                UPDATE live_trades 
                                SET status='OPEN', entry_price=CASE WHEN ? > 0.0 THEN ? ELSE entry_price END
                                WHERE trade_tag=? AND status IN ('NEW', 'PENDING_CONFIRMATION')
                            """, (avg_price, avg_price, tag))
                            logger.info("⚡ [Ticker-Daemon] MIS Entry Complete -> OPEN | tag=%s price=%.2f", tag, avg_price)
                        else:
                            # For CO, we wait for the SL leg to reach TRIGGER PENDING
                            pass
                    elif status == "REJECTED" or status == "CANCELLED":
                        cursor.execute("""
                            UPDATE live_trades 
                            SET status='REJECTED' 
                            WHERE trade_tag=?
                        """, (tag,))
                        
                conn.commit()
                conn.close()
                logger.info(f"📩 [Ticker-Daemon] Order Update: {tag} | {order_id} | {status}")
            except Exception as e:
                logger.error(f"Error processing order update: {e}")

        def on_error(ws, code, reason):
            if self._shutdown_requested:
                logger.info("Kite WebSocket shutdown callback: %s - %s", code, reason)
                return
            logger.error(f"Websocket error: {code} - {reason}")

        kws.on_ticks = on_ticks
        kws.on_message = on_message
        kws.on_connect = on_connect
        kws.on_close = on_close
        kws.on_error = on_error
        kws.on_order_update = on_order_update
        kws.on_reconnect = on_reconnect

        logger.info("🚀 Ticker-Daemon starting with ZMQ PUB active...")
        self._shutdown_reactor = reactor
        reactor.addSystemEventTrigger("before", "shutdown", self._graceful_kite_shutdown)
        reactor.addSystemEventTrigger("after", "startup", self._install_shutdown_signal_handlers, reactor)
        try:
            kws.connect()
        finally:
            self._cancel_subscription_refresh()

if __name__ == "__main__":
    from src.core.singleton import acquire_singleton_lock
    acquire_singleton_lock("ticker_daemon")

    ticker_mode = os.getenv("TICKER_MODE", "AUTO").upper()
    upstream_url = os.getenv("SOURCE_TICKER_ZMQ_URL", "tcp://127.0.0.1:8898")
    upstream_host = "127.0.0.1"
    upstream_port = 8898
    if "://" in upstream_url:
        parts = upstream_url.split("://")[-1].split(":")
        upstream_host = parts[0]
        upstream_port = int(parts[1]) if len(parts) > 1 else 8898

    use_relay = False
    if ticker_mode == "RELAY":
        use_relay = True
    elif ticker_mode == "STANDALONE":
        use_relay = False
    else:  # AUTO: Probe upstream port 8898 for active Plan A ticker
        import socket
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(0.2)
                if s.connect_ex((upstream_host, upstream_port)) == 0:
                    use_relay = True
        except Exception:
            use_relay = False

    if use_relay:
        logger.info(
            "🛰️ Upstream ticker detected on %s:%d (Plan A). Starting in zero-conflict RELAY mode (Kite WS isolated).",
            upstream_host, upstream_port
        )
        from src.broker.ticker_relay import TickerRelay
        relay = TickerRelay()
        relay.run()
    else:
        logger.info("🚀 No upstream ticker detected on port 8898. Starting as primary TickerDaemon connected to Kite.")
        daemon = TickerDaemon()
        daemon.run()
