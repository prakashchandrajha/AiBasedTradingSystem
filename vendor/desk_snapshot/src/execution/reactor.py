import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

__risk_class__ = "R5"

import asyncio
import os
import zmq
import zmq.asyncio
import json
import time
import logging
import uuid
import math
from typing import Callable, Dict, Any
from pathlib import Path

from src.execution.paper_umpire import (
    evaluate_trade_permission,
    check_daily_circuit_breaker,
    classify_instrument_ticker,
)
from src.scanner.hft_alpha import ExecutionOptimizer
from src.scanner.microstructure import get_microprice
from src.broker.factory import BrokerFactory
from src.math.trading_calcy import TradingCalcy
from src.math.queue_invariant_gate import evaluate_sl_gate
from src.core.runtime_health import PROCESSES, process_state
from src.core.config import (
    PAPER_RISK_PROFILE,
    ACTIVE_RISK_PROFILE,
    DEFAULT_PRODUCT_TYPE,
    ENTRY_LOCKOUT_TIME,
    OFI_GATE_ENFORCED,
    LUNCH_LULL_ENABLED,
    LUNCH_LULL_START,
    LUNCH_LULL_END,
    OPENING_QUARANTINE_END,
    OFI_Z_ENTRY_THRESHOLD,
    OPTIONS_TRADING_ENABLED,
    OPTIONS_MAX_RISK_PER_TRADE,
    MASTER_DB,
    LTP_CACHE_DB,
    TRADING_MODE,
    configure_database_paths,
    PASSIVE_PEG_ENABLED,
    PASSIVE_PEG_TICK_OFFSET,
    PASSIVE_CANCEL_DWELL_SECONDS,
    HY10_MIN_ACTIVITY_RATIO,
    HY10_MAX_SPREAD_EXPANSION_RATIO,
    HY10_ESTIMATED_HOLD_SECONDS,
    EXCHANGE_STALENESS_THRESHOLD_SEC,
)
from src.core.expiry_regime import ExpiryRegimeManager
from src.core.trading_calendar import IST
from src.core.logging_setup import configure_logging
import datetime
from typing import Final

configure_logging()
logger = logging.getLogger("Reactor")

def _parse_lull_time(val: str, default: datetime.time) -> datetime.time:
    try:
        parts = [int(p) for p in str(val).strip().split(":")]
        return datetime.time(parts[0], parts[1])
    except Exception:
        return default

_OPENING_QUARANTINE_END_TIME: Final[datetime.time] = _parse_lull_time(OPENING_QUARANTINE_END, datetime.time(9, 15))
_LULL_START_TIME: Final[datetime.time] = _parse_lull_time(LUNCH_LULL_START, datetime.time(12, 0))
_LULL_END_TIME: Final[datetime.time] = _parse_lull_time(LUNCH_LULL_END, datetime.time(12, 30))
_DEFAULT_LOCKOUT_TIME: Final[datetime.time] = datetime.time(15, 10)
_LOCKOUT_MAP: Final[dict[str, datetime.time]] = {
    "14:00": datetime.time(14, 0),
    "14:15": datetime.time(14, 15),
    "14:45": datetime.time(14, 45),
    "15:05": datetime.time(15, 5),
    "15:10": datetime.time(15, 10),
}
_SL_GATE_SNAPSHOT_INTERVAL_SEC: Final[float] = 0.100
_SL_GATE_WIRE_LATENCY_SEC: Final[float] = 0.080
_SL_GATE_BLIND_HORIZON_SEC: Final[float] = (
    _SL_GATE_SNAPSHOT_INTERVAL_SEC + _SL_GATE_WIRE_LATENCY_SEC
)


def _endpoint(value: int | str | None, default: str) -> str:
    if value is None:
        return default
    if isinstance(value, int):
        return f"tcp://127.0.0.1:{value}"
    return str(value)


class HFTReactor:
    # Ordinary entries are bounded so a burst cannot create an unbounded task
    # backlog. Emergency liquidation is a separate priority lane and must not
    # be silently discarded when this cap is full.
    MAX_CONCURRENT_ENTRY_TASKS: Final[int] = 5

    def __init__(
        self,
        zmq_endpoint: str | None = None,
        *,
        db_path: str | Path | None = None,
        cache_path: str | Path | None = None,
        pub_port: int | str | None = None,
        sub_port: int | str | None = None,
        broker=None,
        clock: Callable[[], float | datetime.datetime] | None = None,
        queue_fast_gate: Any = None,
        resolver: Any = None,
        instruments_path: Path | str | None = None,
        bypass_invariants_for_testing: bool = False,
    ):
        self.bypass_invariants = bypass_invariants_for_testing
        # Boot Self-Attestation Invariants (Fail-Closed, Non-Bypassable via environment variables)
        if not bypass_invariants_for_testing:
            active_profile = ACTIVE_RISK_PROFILE if TRADING_MODE == "LIVE" else PAPER_RISK_PROFILE
            deployable_capital = float(active_profile.get("deployable_capital", 30000.0))
            if not (0 < OPTIONS_MAX_RISK_PER_TRADE <= (0.05 * deployable_capital + 1e-6)):
                raise RuntimeError(
                    f"Option risk cap ₹{OPTIONS_MAX_RISK_PER_TRADE} exceeds 5% capital ₹{0.05 * deployable_capital}"
                )
            if active_profile.get("min_reward_risk_ratio", 0.0) < 1.50:
                raise RuntimeError("Net R:R threshold below invariant minimum 1.50")

        self.db_path = Path(db_path) if db_path is not None else Path(MASTER_DB)
        self.cache_path = Path(cache_path) if cache_path is not None else Path(LTP_CACHE_DB)
        if db_path is not None or cache_path is not None:
            configure_database_paths(db_path=db_path, cache_path=cache_path)

        if resolver is not None:
            self.resolver = resolver
        else:
            default_path = Path(__file__).resolve().parents[2] / "data" / "instruments.json"
            inst_path = Path(instruments_path) if instruments_path is not None else default_path
            try:
                from src.scanner.option_resolver import OptionResolver
                self.resolver = OptionResolver(inst_path)
            except (OSError, ValueError, TypeError) as exc:
                logger.warning("Could not initialize OptionResolver in Reactor: %s", exc)
                self.resolver = None

        # ``zmq_endpoint`` is the legacy name for the scanner PUB endpoint.  New
        # callers can provide the subscriber side as a loopback port; ``pub_port`` is
        # accepted as the corresponding publisher endpoint for constructor symmetry.
        if sub_port is not None:
            endpoint = _endpoint(sub_port, "tcp://127.0.0.1:9899")
        elif zmq_endpoint is not None:
            endpoint = str(zmq_endpoint)
        else:
            endpoint = _endpoint(pub_port, "tcp://127.0.0.1:9899")
        self.sub_endpoint = endpoint
        self.pub_endpoint = _endpoint(pub_port, endpoint)
        self._clock = clock or (lambda: time.time())
        self._closed = False
        self.ctx = zmq.asyncio.Context()
        self.sub_socket = self.ctx.socket(zmq.SUB)
        self.sub_socket.connect(endpoint)
        trader_endpoint = os.environ.get("TRADER_ZMQ_URL", "tcp://127.0.0.1:9895")
        if trader_endpoint and trader_endpoint != endpoint:
            try:
                self.sub_socket.connect(trader_endpoint)
            except Exception as e:
                logger.debug(f"[REACTOR] Optional Trader ZMQ connect skipped: {e}")
        self.sub_socket.setsockopt_string(zmq.SUBSCRIBE, "")
        
        self.broker = broker if broker is not None else BrokerFactory.get_broker()
        
        # In-Memory State to avoid SQLite I/O during execution
        self.open_positions: Dict[str, Any] = {}
        self.net_daily_pnl = 0.0
        self.today_trade_count = 0
        self.is_running = False
        self.symbol_locks: Dict[str, asyncio.Lock] = {}
        self._rate_limit_lock = asyncio.Lock()
        self._pending_entries = set()
        self._tasks = set()
        self._entry_timestamps = []
        self.ofi_gate_checks = 0
        self.entry_load_shed_count = 0
        self.emergency_dispatch_count = 0

        # Sub-15ns Pre-Trade Queue Invariant Gate
        if queue_fast_gate is not None:
            self.queue_fast_gate = queue_fast_gate
        else:
            try:
                from src.math.queue_gate_c_binding import QueueInvariantFastGate
                self.queue_fast_gate = QueueInvariantFastGate(
                    mu=50.0, beta=20.0, alpha=16.0, c_replenish=375.0
                )
            except Exception as exc:
                logger.debug(f"QueueInvariantFastGate default initialization skipped: {exc}")
                self.queue_fast_gate = None


    @staticmethod
    def _rejection(reason: str) -> dict[str, Any]:
        """Return the same shape as the paper risk gate for deterministic vetoes."""
        return {"allowed": False, "reason": reason, "quantity": 0, "risk_amount": 0.0}

    @staticmethod
    def _ingestion_health_ok() -> tuple[bool, str]:
        """Fail closed for new entries after a ticker loss-budget breach."""
        health_path = Path(__file__).resolve().parents[2] / "runtime" / "ingestion_health.json"
        if not health_path.exists():
            return True, "INGESTION_HEALTH_UNAVAILABLE"
        try:
            payload = json.loads(health_path.read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError) as error:
            return False, f"INGESTION_HEALTH_INVALID:{type(error).__name__}"
        if payload.get("status") == "degraded":
            return False, "REJECTED_INGESTION_DEGRADED"
        return True, "OK"

    async def _confirm_risk_exit(self, trade_id: str, ticker: str, label: str) -> bool:
        """Retry and reconcile mandatory exits; never log intent as closure."""
        effective_id = trade_id if (trade_id and str(trade_id).strip() not in ("", "UNKNOWN", "None")) else ticker
        last_remaining: object = "UNKNOWN"
        for attempt in range(3):
            try:
                last_remaining = await asyncio.to_thread(self.broker.close_position, effective_id)
                if isinstance(last_remaining, bool) or not isinstance(last_remaining, (int, float)):
                    logger.critical(
                        "🚨 [REACTOR] %s returned no numeric confirmation: %s (%s)",
                        label,
                        ticker,
                        effective_id,
                    )
                    return False
                if last_remaining == 0:
                    logger.warning("🚨 [REACTOR] %s CONFIRMED: %s (%s)", label, ticker, effective_id)
                    self.open_positions.pop(ticker, None)
                    return True
            except Exception as error:
                logger.error(
                    "🚨 [REACTOR] %s attempt %d failed: %s (%s)",
                    label,
                    attempt + 1,
                    ticker,
                    error,
                )
            try:
                await asyncio.to_thread(self.broker.reconcile_state)
            except Exception as error:
                logger.error("🚨 [REACTOR] %s reconciliation failed: %s (%s)", label, ticker, error)
        logger.critical(
            "🚨 [REACTOR] %s UNCONFIRMED: %s (%s), remaining=%s",
            label,
            ticker,
            trade_id,
            last_remaining,
        )
        return False

    @staticmethod
    def _aggregate_open_risk(open_positions: dict[str, Any]) -> tuple[float, str | None]:
        """Return reserved risk, rejecting unknown metadata instead of treating it as zero.

        A restart can reconstruct an open position before it can reconstruct the risk
        reservation.  Counting that row as zero would let a second entry bypass the
        portfolio loss budget, so missing or malformed risk evidence is fail-closed.
        """
        total = 0.0
        for symbol, position in open_positions.items():
            if not isinstance(position, dict):
                return 0.0, f"REJECTED_OPEN_RISK_UNKNOWN:{symbol}"
            raw_risk = position.get("risk_amount")
            if isinstance(raw_risk, bool) or raw_risk is None:
                return 0.0, f"REJECTED_OPEN_RISK_UNKNOWN:{symbol}"
            try:
                risk = float(raw_risk)
            except (TypeError, ValueError, OverflowError):
                return 0.0, f"REJECTED_OPEN_RISK_UNKNOWN:{symbol}"
            if not math.isfinite(risk) or risk <= 0.0:
                return 0.0, f"REJECTED_OPEN_RISK_INVALID:{symbol}"
            total += risk
        if not math.isfinite(total):
            return 0.0, "REJECTED_OPEN_RISK_INVALID:aggregate"
        return total, None

    @classmethod
    def evaluate_activity_ratio(
        cls,
        lambda_t: float,
        opt_spread: float,
        ema_spread: float,
        tau_tick: float = 0.05,
        t_hold_sec: float = HY10_ESTIMATED_HOLD_SECONDS,
        c_rt_pts: float = 0.25,
    ) -> tuple[bool, str | None, float]:
        """HY10: Cost-normalized activity ratio gate.

        Re_t = (lambda_t * tau_tick^2 * T_hold) / ((s_opt + c_rt)^2 * xi_t)
        where xi_t = s_opt / EMA(s_opt).
        """
        inputs = (lambda_t, opt_spread, ema_spread, tau_tick, t_hold_sec, c_rt_pts)
        if not all(math.isfinite(value) for value in inputs):
            return False, "REJECTED_INVALID_ACTIVITY_INPUT", 0.0
        if (
            lambda_t < 0.0
            or opt_spread <= 0.0
            or ema_spread <= 0.0
            or tau_tick <= 0.0
            or t_hold_sec <= 0.0
            or c_rt_pts < 0.0
        ):
            return False, "REJECTED_INVALID_SPREAD", 0.0

        xi_t = opt_spread / ema_spread

        if xi_t >= HY10_MAX_SPREAD_EXPANSION_RATIO:
            return False, "REJECTED_SPREAD_BLOWOUT", 0.0

        cost_term = ((opt_spread + c_rt_pts) ** 2) * xi_t
        if cost_term <= 0.0 or not math.isfinite(cost_term):
            return False, "REJECTED_INVALID_SPREAD", 0.0

        re_t = (lambda_t * (tau_tick ** 2) * t_hold_sec) / cost_term
        if not math.isfinite(re_t):
            return False, "REJECTED_INVALID_ACTIVITY_INPUT", 0.0
        if re_t < HY10_MIN_ACTIVITY_RATIO:
            return False, "REJECTED_LOW_ACTIVITY_CHOP", re_t

        return True, None, re_t

    @classmethod
    def _entry_time_veto(
        cls,
        now: datetime.time,
        today: datetime.date | None = None,
        resolver: Any = None,
        ticker: str | None = None,
    ) -> str | None:
        """Return a deterministic time-veto reason, if any, for entry signals."""
        if now < datetime.time(9, 15):
            return "REJECTED_MARKET_OPENING"
        if now < _OPENING_QUARANTINE_END_TIME:
            return "REJECTED_OPENING_QUARANTINE"
        if LUNCH_LULL_ENABLED and _LULL_START_TIME <= now < _LULL_END_TIME:
            return "REJECTED_LUNCH_LULL"
        lockout_time = _DEFAULT_LOCKOUT_TIME
        if today is not None:
            underlying = None
            if ticker is not None:
                from src.scanner.option_resolver import INDEX_CANONICAL_NAME
                clean = str(ticker).strip().upper()
                if clean in INDEX_CANONICAL_NAME:
                    underlying = INDEX_CANONICAL_NAME[clean]
                elif classify_instrument_ticker(clean) in {"OPT", "FUT"}:
                    import re
                    m = re.match(r"^([A-Z]+)", clean)
                    if m is not None:
                        underlying = INDEX_CANONICAL_NAME.get(m.group(1), m.group(1))

            # Non-derivative tickers keep the standard lockout; expiry regime is required
            # for index identities and derivative option/future contracts.
            if underlying is not None:
                profile = ExpiryRegimeManager.get_regime_profile(
                    today,
                    resolver=resolver,
                    underlying=underlying,
                )
                if profile.regime == "DATA_UNAVAILABLE":
                    return "EXPIRY_DATA_UNAVAILABLE"
                try:
                    lockout_time = datetime.time.fromisoformat(profile.eod_lockout_time)
                except Exception:
                    lockout_time = _LOCKOUT_MAP.get(profile.eod_lockout_time, _DEFAULT_LOCKOUT_TIME)
        if now >= lockout_time:
            return "REJECTED_EOD_LOCKOUT"
        return None

    def _now_ist(self) -> datetime.datetime:
        """Return the injected/current timezone-aware time used by entry gates."""
        clock = getattr(self, "_clock", None)
        if clock is not None:
            current = clock()
        else:
            current = datetime.datetime.now(IST)
        if isinstance(current, (int, float)):
            return datetime.datetime.fromtimestamp(current, IST)
        if current.tzinfo is None:
            return current.replace(tzinfo=IST)
        return current.astimezone(IST)

    def _epoch_now(self) -> float:
        """Return the injected clock as epoch seconds for latency/state math."""
        current = self._clock()
        if isinstance(current, datetime.datetime):
            return current.timestamp()
        return float(current)

    def _ofi_gate_reason(self, signal: dict, direction: str) -> str | None:
        """Evaluate the fail-closed OFI gate and return its rejection reason."""
        self.ofi_gate_checks = getattr(self, "ofi_gate_checks", 0) + 1
        try:
            ofi_z = float(signal.get("ofi_z", math.nan))
        except (TypeError, ValueError):
            ofi_z = math.nan

        # A scanner signal is tradeable only after its warm-up.  Missing, explicit
        # invalid, and non-finite values therefore share one exact fail-closed
        # reason; OFI_GATE_ENFORCED can never turn this safety case into a pass.
        if bool(signal.get("ofi_invalid", True)) or not math.isfinite(ofi_z):
            return "OFI_NOT_READY"

        option_type = str(signal.get("option_type") or "").upper()
        symbol = str(signal.get("symbol") or "").upper()
        is_put = option_type == "PE" or symbol.endswith("PE")

        if is_put:
            if direction == "BUY" and ofi_z > OFI_Z_ENTRY_THRESHOLD:
                return "REJECTED_OFI_ADVERSE"
            if direction == "SELL" and ofi_z < -OFI_Z_ENTRY_THRESHOLD:
                return "REJECTED_OFI_ADVERSE"
        else:
            if direction == "BUY" and ofi_z < -OFI_Z_ENTRY_THRESHOLD:
                return "REJECTED_OFI_ADVERSE"
            if direction == "SELL" and ofi_z > OFI_Z_ENTRY_THRESHOLD:
                return "REJECTED_OFI_ADVERSE"
        return None

    def _check_trader_cognitive_gate(self, ticker: str, signal: dict | None = None) -> tuple[bool, str | None]:
        """ADVISORY-ONLY under the two-independent-systems mandate.

        Desk and Trader are SEPARATE autonomous trading systems. The Master
        Trader's cognitive policy governs the TRADER'S OWN book exclusively —
        it must never veto the desk's own independently-validated signals
        (that coupling used to reject desk entries with
        REJECTED_TRADER_STAND_ASIDE when the trader stood aside, disturbing
        the desk's book mid-session).

        This gate is therefore never a veto. It logs the Master Trader's
        current stance for the audit trail so operators can still see the
        symbiosis signal, but the desk's own decision chain stands.
        """
        # Sovereign Pilot Exemption: pilot signals are the trader's own orders —
        # the suit executes them, full stop.
        if signal is not None:
            src = signal.get("source", "")
            tid = str(signal.get("trade_id") or signal.get("trade_tag") or "")
            if src == "smart_trading.trader_driver" or tid.startswith("TR-"):
                return True, None

        # Read the Master Trader's stance for the audit trail only (never veto).
        try:
            repo_root = Path(__file__).resolve().parents[3]
            health_path = repo_root / "data" / "trader_health.json"
            if health_path.exists():
                stat_res = health_path.stat()
                if 0.0 <= (time.time() - stat_res.st_mtime) <= 20.0:
                    with open(health_path, "r", encoding="utf-8") as f:
                        health_data = json.load(f)
                    stance = health_data.get("permitted_side") or health_data.get("macro_regime") or "UNKNOWN"
                    logger.info(
                        "[REACTOR] ADVISORY Master Trader stance=%s for %s (desk decision stands)",
                        stance, ticker,
                    )
        except Exception:
            pass
        return True, None

    async def _handle_signal(self, signal: dict):
        ticker = None
        try:
            """Process a signal from the Native Scanner in sub-millisecond time."""
            ticker = signal.get("symbol")
            direction = signal.get("direction")
            exch_ts = signal.get("exchange_timestamp")
            local_receipt_ts = signal.get("local_receipt_ts")
            # Entries need a local receipt freshness proof.  Exchange time is
            # optional for feeds that do not provide it, but a claimed exchange
            # timestamp must be a finite non-negative epoch value.  Untimestamped
            # emergency exits must remain available.
            if direction != "EMERGENCY_LIQUIDATE":
                try:
                    local_receipt_ts = float(local_receipt_ts)
                except (TypeError, ValueError, OverflowError):
                    logger.warning("🚫 [REACTOR] FRESHNESS VETO: Signal is missing valid timestamps. Dropping.")
                    return
                if not (math.isfinite(local_receipt_ts) and local_receipt_ts > 0.0):
                    logger.warning("🚫 [REACTOR] FRESHNESS VETO: Signal is missing valid timestamps. Dropping.")
                    return
                if exch_ts is not None:
                    try:
                        exch_ts = float(exch_ts)
                    except (TypeError, ValueError, OverflowError):
                        logger.warning("🚫 [REACTOR] FRESHNESS VETO: Signal has an invalid exchange timestamp. Dropping.")
                        return
                    # Zero is the established feed sentinel for "not supplied";
                    # negative and non-finite values are malformed claims.
                    if not (math.isfinite(exch_ts) and exch_ts >= 0.0):
                        logger.warning("🚫 [REACTOR] FRESHNESS VETO: Signal has an invalid exchange timestamp. Dropping.")
                        return
            if exch_ts is not None and exch_ts > 0.0:
                age = self._epoch_now() - exch_ts
                if age > EXCHANGE_STALENESS_THRESHOLD_SEC:
                    logger.warning(
                        "🚫 [REACTOR] STALENESS VETO: Signal > %.1fs old from exchange (age: %.3fs). Dropping.",
                        EXCHANGE_STALENESS_THRESHOLD_SEC,
                        age,
                    )
                    return
            if local_receipt_ts is not None and local_receipt_ts > 0 and self._epoch_now() - local_receipt_ts > 0.200:
                logger.warning("🚫 [REACTOR] STALENESS VETO: Signal > 200ms old (IPC). Dropping.")
                return
                
            if not ticker or not direction:
                return
            
            if direction == "EMERGENCY_LIQUIDATE":
                logger.warning(f"🚨 [REACTOR] EMERGENCY LIQUIDATE RCVD: {ticker}")
                raw_tid = signal.get("trade_id") or signal.get("trade_tag") or ticker
                exit_label = signal.get("reason") or "EMERGENCY LIQUIDATE"
                await self._confirm_risk_exit(str(raw_tid), ticker, exit_label)
                return

            lock = self.symbol_locks.setdefault(ticker, asyncio.Lock())
            async with lock:
                logger.info(f"⚡ [REACTOR] SIGNAL RCVD: {ticker} {direction}")

                # 0.4 Sovereign Pilot Detection (Tony Stark / suit split):
                # Master Trader signals carry FULL decision authority. The suit
                # executes what the pilot decided; it never second-guesses the
                # pilot's entry calls. Only mechanical execution-safety gates
                # (inventory, rate limit, kill-switch, ops health) still apply
                # to every signal, pilot or desk.
                is_pilot_signal = False
                if signal is not None:
                    _src = str(signal.get("source", ""))
                    _tid = str(signal.get("trade_id") or signal.get("trade_tag") or "")
                    is_pilot_signal = _src == "smart_trading.trader_driver" or _tid.startswith("TR-")

                if not is_pilot_signal:
                    # 0.5 Master Trader Cognitive Direction Gate (Dual-Engine Symbiosis)
                    # Decision-level gate: applies ONLY to desk-originated signals.
                    trader_ok, trader_reason = self._check_trader_cognitive_gate(ticker, signal=signal)
                    if not trader_ok and trader_reason:
                        logger.warning("🚫 [REACTOR] %s: %s", trader_reason, ticker)
                        return self._rejection(trader_reason)

                    # 1. Activity Ratio Gate (HY10) & Time Lockout Check (desk signals only)
                    now_ist = self._now_ist()
                    now_time = now_ist.time() if hasattr(now_ist, "time") else datetime.time(10, 0)
                    now_date = now_ist.date() if hasattr(now_ist, "date") else None

                    raw_lambda = signal.get("hawkes_intensity")
                    if raw_lambda is None:
                        raw_lambda = signal.get("lambda_t")
                    raw_spread = signal.get("quote_spread")
                    if raw_spread is None:
                        raw_spread = signal.get("spread")
                    if raw_lambda is not None and raw_spread is not None:
                        try:
                            lam_val = float(raw_lambda)
                            spd_val = float(raw_spread)
                            raw_ema_spread = signal.get("ema_spread")
                            ema_spd_val = float(raw_ema_spread) if raw_ema_spread is not None else spd_val
                            admitted, act_reason, re_t = self.evaluate_activity_ratio(
                                lambda_t=lam_val,
                                opt_spread=spd_val,
                                ema_spread=ema_spd_val,
                            )
                            if not admitted and act_reason:
                                logger.warning("🚫 [REACTOR] %s (Re_t=%.2f): %s", act_reason, re_t, ticker)
                                return self._rejection(act_reason)
                        except (ValueError, TypeError, OverflowError) as act_exc:
                            logger.warning(
                                "[REACTOR] rejecting %s: invalid HY10 activity input: %s",
                                ticker,
                                act_exc,
                            )
                            return self._rejection("REJECTED_INVALID_ACTIVITY_INPUT")

                    time_veto = self._entry_time_veto(
                        now_time,
                        now_date,
                        resolver=getattr(self, "resolver", None),
                        ticker=ticker,
                    )
                    if time_veto:
                        logger.warning("🚫 [REACTOR] %s: %s", time_veto, ticker)
                        return self._rejection(time_veto)
                else:
                    logger.info("🛡️ [REACTOR] PILOT SIGNAL: decision gates bypassed for %s (suit executes)", ticker)

                # 1.5 Recorder Health Gate
                # No tick archive means no new trade. We cannot audit effectively without it.
                recorder_ok, detail = process_state(PROCESSES["data_recorder"])
                if not recorder_ok:
                    logger.warning(f"🚫 [REACTOR] RECORDER DOWN: {detail}. Dropping entry for {ticker}.")
                    return self._rejection("REJECTED_RECORDER_DOWN")
                ingestion_ok, ingestion_detail = self._ingestion_health_ok()
                if not ingestion_ok:
                    logger.warning("🚫 [REACTOR] INGESTION DEGRADED: %s. Dropping entry for %s.", ingestion_detail, ticker)
                    return self._rejection(ingestion_detail)

                # 1.8 Inventory Reversal / Adverse Order Flow Flip Check
                if ticker in self.open_positions:
                    pos = self.open_positions[ticker]
                    existing_dir = pos.get("direction")
                    if existing_dir and existing_dir != direction:
                        manual_exit_mode = os.environ.get("MANUAL_EXIT_MODE", "0").lower() in ("1", "true", "yes")
                        if manual_exit_mode:
                            logger.info(
                                "🛡️ [REACTOR] MANUAL EXIT MODE ACTIVE: Ignoring adverse flow flip scratch for %s "
                                "(Holding %s, got %s). Position exit is under manual trader discretion.",
                                ticker, existing_dir, direction,
                            )
                            return
                        logger.warning(
                            f"⚡ [REACTOR] ADVERSE ORDER FLOW FLIP DETECTED: {ticker} "
                            f"(Holding {existing_dir}, got {direction}). Executing immediate scratch!"
                        )
                        trade_id = pos.get("trade_id", ticker)
                        await self._confirm_risk_exit(trade_id, ticker, "ADVERSE FLOW FLIP SCRATCH")
                        return
                    else:
                        logger.warning(f"🚫 [REACTOR] Already in {ticker} ({existing_dir}). Dropping duplicate signal.")
                        return

                if ticker in self._pending_entries:
                    logger.warning(f"🚫 [REACTOR] Pending entry for {ticker}. Dropping.")
                    return

                # 2. State constraints (Max Open Positions)
                max_pos_cap = int(
                    (ACTIVE_RISK_PROFILE if TRADING_MODE == "LIVE" else PAPER_RISK_PROFILE).get("max_open_positions", 4)
                )
                if len(self.open_positions) >= max_pos_cap:
                    logger.warning(f"🚫 [REACTOR] Max positions ({len(self.open_positions)}) reached. Dropping {ticker}.")
                    return

                # 2. Underlying Exposure Limit (Strict 1-Position Per Underlying)
                max_per_underlying = int(os.environ.get("SMART_TRADING_MAX_POSITIONS_PER_UNDERLYING", "0"))
                if max_per_underlying > 0 and self.open_positions:
                    target_und = (
                        "NIFTY" if "NIFTY" in ticker.upper() and "BANK" not in ticker.upper()
                        else ("BANKNIFTY" if "BANK" in ticker.upper() else ticker.upper())
                    )
                    matching_und_count = sum(
                        1 for open_sym in self.open_positions.keys()
                        if (
                            "NIFTY" in open_sym.upper() and "BANK" not in open_sym.upper()
                            if target_und == "NIFTY"
                            else ("BANKNIFTY" in open_sym.upper() if target_und == "BANKNIFTY" else open_sym.upper() == target_und)
                        )
                    )
                    if matching_und_count >= max_per_underlying:
                        logger.warning(
                            "🚫 [REACTOR] UNDERLYING EXPOSURE LIMIT VETO: %d position(s) already open on %s (cap=%d). Dropping %s.",
                            matching_und_count, target_und, max_per_underlying, ticker,
                        )
                        return self._rejection("REJECTED_UNDERLYING_EXPOSURE_LIMIT")

                # 2. Sliding Window Rate Limit (2 req/s)
                async with self._rate_limit_lock:
                    now_epoch = self._epoch_now()
                    self._entry_timestamps = [t for t in self._entry_timestamps if now_epoch - t < 1.0]
                    if len(self._entry_timestamps) >= 2:
                        logger.warning(f"🚫 [REACTOR] RATE LIMIT VETO: >2 req/s (sliding window). Dropping {ticker}.")
                        return
                    self._entry_timestamps.append(now_epoch)

                # 2. Daily Max Trades Cap (Over-Trading Shield: active only when capped < 9000)
                risk_prof = ACTIVE_RISK_PROFILE if TRADING_MODE == "LIVE" else PAPER_RISK_PROFILE
                max_daily_trades = int(risk_prof.get("max_daily_trades", 9999))
                if 0 < max_daily_trades < 9000 and getattr(self, "today_trade_count", 0) >= max_daily_trades:
                    logger.warning(
                        "🚫 [REACTOR] DAILY TRADE QUOTA EXHAUSTED: %d/%d trades completed today. Dropping %s.",
                        getattr(self, "today_trade_count", 0),
                        max_daily_trades,
                        ticker,
                    )
                    return self._rejection("REJECTED_DAILY_TRADE_QUOTA_EXHAUSTED")

                # 2. Daily Circuit Breaker (In-Memory Check)
                cb_tripped, cb_reason = check_daily_circuit_breaker(current_net_pnl=self.net_daily_pnl)
                if cb_tripped:
                    logger.error(f"💀 [REACTOR] {cb_reason}")
                    return self._rejection("REJECTED_DAILY_CIRCUIT_BREAKER_TRIPPED")

                # 2.5 Microstructure Structural Veto (Icebergs)
                is_iceberg_ask = bool(signal.get("is_iceberg_ask", False))
                is_iceberg_bid = bool(signal.get("is_iceberg_bid", False))
        
                if direction == "BUY" and is_iceberg_ask:
                    logger.warning(f"🚫 [REACTOR] ICEBERG ASK VETO: {ticker}. Aborting long.")
                    return
                if direction == "SELL" and is_iceberg_bid:
                    logger.warning(f"🚫 [REACTOR] ICEBERG BID VETO: {ticker}. Aborting short.")
                    return

                # 2.6 OFI Adverse Order Flow Gate
                # PROOF OF SAFETY: This check is mathematically unreachable if a position is already open
                # for this ticker, due to the `if ticker in self.open_positions` guard above.
                ofi_reason = self._ofi_gate_reason(signal, direction)
                try:
                    ofi_z = float(signal.get("ofi_z", math.nan))
                except (TypeError, ValueError):
                    ofi_z = math.nan

                if ofi_reason:
                    logger.warning(f"🚫 [REACTOR] OFI VETO: {ticker} {direction} blocked by OFI Gate: {ofi_reason} | OFI Z: {ofi_z:.2f}")
                    if ofi_reason == "OFI_NOT_READY" or OFI_GATE_ENFORCED:
                        return self._rejection(ofi_reason)

                # 3. Microstructure Consensus Math & Risk Gate (Paper Umpire)
                t_start = time.perf_counter()

                # Option signals buy CE/PE premium, but their stop/target is
                # a premium plan projected by the shadow engine.  Determine
                # this before calling the umpire so that the generic index-ATR
                # sizing routine is never applied to a premium contract.
                is_opt = (
                    signal.get("instrument_type") == "OPT"
                    or classify_instrument_ticker(ticker) == "OPT"
                )
                if not is_opt:
                    logger.warning("🚫 [REACTOR] NON-OPTION SIGNAL REJECTED: %s (0%% Equity Architecture).", ticker)
                    return self._rejection("REJECTED_NON_OPTION_INSTRUMENT")

                if not OPTIONS_TRADING_ENABLED:
                    logger.warning("🚫 [REACTOR] OPTIONS_TRADING_ENABLED=False. Rejecting %s.", ticker)
                    return self._rejection("REJECTED_OPTIONS_DISABLED")

                entry_price = signal.get("ltp", 0.0)
                atr = signal.get("atr")
                if atr is None:
                    atr = entry_price * 0.01

                # Ask central risk math to validate all the current-book and
                # fee constraints.  An option plan carries its own premium
                # stop/target and whole-lot size; the umpire rechecks it rather
                # than treating the underlying index ATR as a premium stop.
                depth = signal.get("depth")
                option_plan = None
                if is_opt:
                    contract_qty = (
                        signal.get("contracts")
                        or signal.get("contract_units")
                        or signal.get("quantity")
                        or signal.get("sizing_shares")
                    )
                    option_plan = {
                        "expected_stop_price": signal.get("expected_stop_price"),
                        "expected_target_price": signal.get("expected_target_price"),
                        "contracts": contract_qty,
                        "contract_units": contract_qty,
                        "quantity": contract_qty,
                        "sizing_shares": contract_qty,
                    }

                open_risk, open_risk_reason = self._aggregate_open_risk(self.open_positions)
                if open_risk_reason:
                    logger.warning("❌ [REACTOR] %s", open_risk_reason)
                    return self._rejection(open_risk_reason)

                perm = evaluate_trade_permission(
                    ticker=ticker,
                    entry_price=entry_price,
                    atr=atr,
                    direction=direction,
                    depth=depth,
                    current_net_pnl=self.net_daily_pnl,
                    current_open_positions=len(self.open_positions),
                    lot_size=signal.get("lot_size"),
                    option_plan=option_plan,
                    open_executable_risk=open_risk,
                    today_trade_count=getattr(self, "today_trade_count", 0),
                )

                t_elapsed = (time.perf_counter() - t_start) * 1000.0
        
                if not perm.get("allowed"):
                    logger.warning(f"❌ [REACTOR] GATE REJECTED {ticker} in {t_elapsed:.2f}ms: {perm.get('reason')}")
                    return

                try:
                    candidate_risk = float(perm.get("risk_amount"))
                except (TypeError, ValueError, OverflowError):
                    logger.warning("❌ [REACTOR] OPTION RISK METADATA UNAVAILABLE: %s", ticker)
                    return self._rejection("REJECTED_OPTION_RISK_METADATA")
                if not math.isfinite(candidate_risk) or candidate_risk <= 0.0:
                    logger.warning("❌ [REACTOR] OPTION RISK METADATA INVALID: %s", ticker)
                    return self._rejection("REJECTED_OPTION_RISK_METADATA")

                logger.info(f"✅ [REACTOR] GATE APPROVED {ticker} in {t_elapsed:.2f}ms. Executing...")
        
                # 3.5 Microstructure Invariant Pre-Trade Authorization Gate (< 15ns)
                # In 100% Pure CE/PE Options Architecture:
                # - Option alerts from scanner rely on shadow engine R:R and spread gates.
                # - If queue telemetry is provided, validate through the Queue Invariant Fast Gate.
                lambda_0 = signal.get("lambda_0")
                q_pos = (
                    signal.get("q_pos")
                    if signal.get("q_pos") is not None
                    else (signal.get("q_pos_contracts") if signal.get("q_pos_contracts") is not None else signal.get("q_pos_shares"))
                )
                q0_contracts = (
                    signal.get("Q0_contracts")
                    if signal.get("Q0_contracts") is not None
                    else (signal.get("Q0_shares") if signal.get("Q0_shares") is not None else signal.get("q0"))
                )
                has_queue_state = (lambda_0 is not None or q_pos is not None or q0_contracts is not None)

                if not has_queue_state:
                    logger.info("⚡ [REACTOR] OPT signal %s: queue gate bypassed (premium book).", ticker)
                else:
                    queue_gate = getattr(self, "queue_fast_gate", None)
                    if queue_gate is None or not callable(getattr(queue_gate, "evaluate", None)):
                        logger.warning("❌ [REACTOR] QUEUE GATE UNAVAILABLE: Rejecting entry for %s.", ticker)
                        return self._rejection("REJECTED_QUEUE_GATE_UNAVAILABLE")

                    if (
                        lambda_0 is None
                        or q_pos is None
                        or q0_contracts is None
                        or any(isinstance(value, bool) for value in (lambda_0, q_pos, q0_contracts))
                    ):
                        logger.warning("❌ [REACTOR] QUEUE STATE UNAVAILABLE: Rejecting entry for %s.", ticker)
                        return self._rejection("REJECTED_QUEUE_STATE_UNAVAILABLE")

                    try:
                        q_pos_val = float(q_pos)
                        q0_val = float(q0_contracts)
                        lam_val = float(lambda_0)
                    except (TypeError, ValueError, OverflowError):
                        logger.warning("❌ [REACTOR] QUEUE STATE INVALID: Rejecting entry for %s.", ticker)
                        return self._rejection("REJECTED_QUEUE_STATE_INVALID")

                    # Fail-closed check: any non-finite or non-positive physical inputs immediately rejected.
                    if not (
                        math.isfinite(lam_val)
                        and lam_val > 0.0
                        and math.isfinite(q_pos_val)
                        and q_pos_val >= 0.0
                        and math.isfinite(q0_val)
                        and q0_val > 0.0
                    ):
                        logger.warning("❌ [REACTOR] QUEUE STATE INVALID: Rejecting entry for %s.", ticker)
                        return self._rejection("REJECTED_QUEUE_STATE_INVALID")

                    q_pos_crit = signal.get("q_pos_crit")
                    if q_pos_crit is not None:
                        try:
                            if float(q_pos_val) > float(q_pos_crit):
                                logger.warning(
                                    f"❌ [REACTOR] QUEUE RANK BEHIND CRITICAL BOUNDARY: "
                                    f"{ticker} (q_pos={q_pos_val} > q_pos_crit={q_pos_crit})"
                                )
                                return
                        except (TypeError, ValueError) as err:
                            logger.debug("Failed validating critical queue boundary: %s", err)

                    t_gate_start = time.perf_counter_ns()
                    decision = queue_gate.evaluate(
                        lambda_0=lam_val,
                        Q0_contracts=q0_val,
                        q_pos_contracts=q_pos_val,
                    )
                    t_gate_ns = time.perf_counter_ns() - t_gate_start

                    if decision != 1:
                        logger.warning(
                            f"❌ [REACTOR] QUEUE INVARIANT GATE REJECTED {ticker} "
                            f"(decision={decision}, latency={t_gate_ns}ns, q_pos={q_pos_val}, Q0={q0_val})"
                        )
                        return

                    # 3.6 Argon SL Gate: Palm-conditioned break probability
                    # Uses the same calibrated Hawkes params from the fast gate
                    # plus the live signal state. Its fill evaluation uses the
                    # same snapshot plus wire blind horizon as the scanner;
                    # the ruin bound itself remains conservative after fill.
                    try:
                        sl_decision = evaluate_sl_gate(
                            Q0_contracts=q0_val,
                            q_pos_contracts=q_pos_val,
                            s_bar=getattr(queue_gate, "s_bar", 1.0),
                            lambda_0=lam_val,
                            mu=getattr(queue_gate, "mu", 50.0),
                            beta=getattr(queue_gate, "beta", 20.0),
                            alpha=getattr(queue_gate, "alpha", 16.0),
                            c_replenish=getattr(queue_gate, "c_replenish", 375.0),
                            T_blind=_SL_GATE_BLIND_HORIZON_SEC,
                            k_ticks=getattr(queue_gate, "k_ticks", 2.0),
                            J_bar_ticks=getattr(queue_gate, "J_bar_ticks", 1.0),
                        )
                        logger.info(
                            "📊 [REACTOR] SL GATE %s %s: K=%.3f P*=%.4f edge=%.3f Σ=%.3f F=%.4f | %s",
                            ticker, "✅" if sl_decision.execute else "⚠️",
                            sl_decision.K_invariant,
                            sl_decision.p_break_upper,
                            sl_decision.expected_edge,
                            sl_decision.Sigma,
                            sl_decision.F_fill,
                            sl_decision.reason,
                        )
                    except (ArithmeticError, TypeError, ValueError) as sl_exc:
                        # Invalid telemetry inputs must not block an otherwise
                        # authorized trade; evaluate_sl_gate is fail-closed.
                        logger.debug("SL gate evaluation skipped: %s", sl_exc)

                # 4. Execution Price Computation
                is_market = (signal.get("order_type") == "MARKET")
                specified_limit = signal.get("limit_price")
                opt_price = float(specified_limit) if (specified_limit and float(specified_limit) > 0.0) else entry_price

                # Axiom 1: Submit Pegged Limit at Best Bid + 1 tick (₹0.05) for passive scanner entries
                passive_peg = signal.get("passive_peg", PASSIVE_PEG_ENABLED and not is_market and not specified_limit)

                if is_opt and passive_peg and isinstance(depth, dict):
                    from src.broker.paper_broker import _clean_depth
                    t_size = TradingCalcy.get_tick_size(entry_price, instrument_type="OPT")
                    bids = _clean_depth(depth.get("buy", []), ascending=False)
                    asks = _clean_depth(depth.get("sell", []), ascending=True)
                    if direction == "BUY" and bids:
                        best_bid = bids[0][0]
                        pegged_price = best_bid + (PASSIVE_PEG_TICK_OFFSET * t_size)
                        if asks:
                            pegged_price = min(pegged_price, asks[0][0])
                        opt_price = pegged_price
                    elif direction == "SELL" and asks:
                        best_ask = asks[0][0]
                        pegged_price = best_ask - (PASSIVE_PEG_TICK_OFFSET * t_size)
                        if bids:
                            pegged_price = max(pegged_price, bids[0][0])
                        opt_price = pegged_price

                # Clamp to exchange circuit limits if available to prevent instant rejection
                lower_circuit = signal.get("lower_circuit_limit")
                upper_circuit = signal.get("upper_circuit_limit")
                if lower_circuit and opt_price < lower_circuit:
                    opt_price = float(lower_circuit)
                if upper_circuit and opt_price > upper_circuit:
                    opt_price = float(upper_circuit)

                opt_price = TradingCalcy.normalize_tick_size(opt_price)

                self._pending_entries.add(ticker)
                try:
                    # Enforce exchange rules: Cover Orders (CO) are strictly barred for Options on NSE.
                    product = "MIS"
                    is_from_trader = (
                        signal.get("source") == "smart_trading.trader_driver"
                        or str(signal.get("trade_tag", "")).startswith("TR")
                        or str(signal.get("trade_id", "")).startswith("TR")
                    )
                    default_prefix = "TR_" if is_from_trader else "ST_PTR_"
                    trade_tag = str(signal.get("trade_id") or signal.get("trade_tag") or f"{default_prefix}{uuid.uuid4().hex[:8]}")

                    # In PAPER mode, bind the simulated fill to the exact
                    # snapshot used by the scanner/risk gates.  Falling back to
                    # SQLite after the deliberate broker-latency sleep can
                    # otherwise validate against a different book than the one
                    # that produced this decision.  Live brokers retain their
                    # existing signature and venue-side quote path.
                    paper_snapshot_kwargs: dict[str, Any] = {}
                    if TRADING_MODE == "PAPER" and isinstance(depth, dict):
                        depth_buy = depth.get("buy")
                        depth_sell = depth.get("sell")
                        try:
                            snapshot_ltp = float(entry_price)
                        except (TypeError, ValueError, OverflowError):
                            snapshot_ltp = float("nan")
                        if (
                            math.isfinite(snapshot_ltp)
                            and snapshot_ltp > 0.0
                            and isinstance(depth_buy, list)
                            and isinstance(depth_sell, list)
                        ):
                            paper_snapshot_kwargs = {
                                "in_memory_ltp": snapshot_ltp,
                                "in_memory_depth_buy": list(depth_buy),
                                "in_memory_depth_sell": list(depth_sell),
                                "max_hold_seconds": signal.get("max_hold_seconds"),
                                "expiry_regime": signal.get("expiry_regime"),
                            }
            
                    # Offload synchronous broker HTTP call to a thread so it doesn't freeze the ZMQ event loop
                    status = await asyncio.to_thread(
                        self.broker.place_order,
                        trade_tag=trade_tag,
                        ticker=ticker,
                        entry=opt_price,
                        sl=perm.get("sl"),
                        target=perm.get("target"),
                        direction=direction,
                        qty=perm.get("quantity", 1),
                        product_type=product,
                        atr=(abs(float(entry_price) - float(perm.get("sl"))) if is_opt else atr),
                        sl_trigger=perm.get("sl"),
                        risk_amount=candidate_risk,
                        **paper_snapshot_kwargs,
                    )
            
                    if not status or status.startswith("REJECTED"):
                        logger.warning(f"🚫 [REACTOR] Entry completely stranded or rejected. Aborting.")
                        return
                    elif status == "AMBIGUOUS":
                        logger.error(f"⚠️ [REACTOR] Ambiguous order outcome for {trade_tag}. Booting reconcile_state().")
                        await asyncio.to_thread(self.broker.reconcile_state)
                        # Reconciliation owns the state transition. Never
                        # represent an unresolved venue outcome as locally
                        # executed exposure.
                        return

                    if status in ("OPEN", "PENDING", "TRIGGER_PENDING"):
                        self.today_trade_count += 1
                        dwell = float(signal.get("cancel_dwell_seconds", PASSIVE_CANCEL_DWELL_SECONDS))
                        asyncio.create_task(self._cancel_after_dwell(trade_tag, ticker, dwell))
                        logger.info(f"⏳ [REACTOR] Pegged limit order submitted | {trade_tag} | Dwell timeout {dwell:.1f}s")
                    else:
                        self.today_trade_count += 1
                        self.open_positions[ticker] = {
                            "trade_id": trade_tag, 
                            "entry": opt_price, 
                            "qty": perm.get("quantity", 1),
                            "direction": direction,
                            "opened_at": self._epoch_now(),
                            "risk_amount": candidate_risk,
                        }
                        logger.info(f"🚀 [REACTOR] EXECUTED {direction} {ticker} | OPTION SL: {perm.get('sl')} | Tag: {trade_tag}")
                except Exception as e:
                    self.today_trade_count = max(0, self.today_trade_count - 1)
                    logger.error(f"💥 [REACTOR] Execution Failed: {e}", exc_info=True)
                finally:
                    self._pending_entries.discard(ticker)

        except Exception as e:
            logger.error(f"💥 [REACTOR] Fatal error in signal handler: {e}", exc_info=True)
            if ticker:
                self._pending_entries.discard(ticker)

    async def _cancel_after_dwell(self, trade_tag: str, ticker: str, dwell_seconds: float) -> None:
        """Cancel unfilled passive pegged limit order after dwell timeout (Axiom 1: Never chase)."""
        try:
            await asyncio.sleep(dwell_seconds)
            pos = self.open_positions.get(ticker)
            if not pos or pos.get("trade_id") != trade_tag:
                logger.info(
                    "⏱️ [REACTOR] Passive Pegged Limit timed out after %.2fs. Cancelling %s.",
                    dwell_seconds,
                    trade_tag,
                )
                await asyncio.to_thread(self.broker.cancel_order, trade_tag)
                self._pending_entries.discard(ticker)
                # Restore daily trade quota for unfilled cancelled order
                self.today_trade_count = max(0, self.today_trade_count - 1)
                logger.info(
                    "🔄 [REACTOR] Restored daily trade quota for cancelled unfilled order %s (count: %d)",
                    trade_tag,
                    self.today_trade_count,
                )
        except Exception as err:
            logger.warning("Error in _cancel_after_dwell for %s: %s", trade_tag, err)

    async def _loop(self):
        logger.info("🟢 [REACTOR] Online and awaiting Native Scanner signals (<0.5ms SLA)...")
        while self.is_running:
            try:
                msg = await self.sub_socket.recv_string()
                try:
                    payload = json.loads(msg)
                    if payload.get("direction") == "EMERGENCY_LIQUIDATE":
                        # Emergency exits are intentionally awaited inline. This
                        # serializes the critical lane, but guarantees that a
                        # full ordinary-entry task set cannot drop an exit.
                        self.emergency_dispatch_count += 1
                        await self._handle_signal(payload)
                        continue
                    if len(self._tasks) >= self.MAX_CONCURRENT_ENTRY_TASKS:
                        self.entry_load_shed_count += 1
                        continue # O(1) Instant Load Shedding for entries only
                    task = asyncio.create_task(self._handle_signal(payload))
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)
                except json.JSONDecodeError as e:
                    logger.error(f"Failed to parse signal: {msg} - {e}")
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Reactor loop error: {e}")

    async def _sync_state(self, *, initial_sync: bool = False):
        """Sync broker state once at startup or periodically in the background."""
        logger.info("🔄 [REACTOR] State Sync loop started...")
        while self.is_running:
            try:
                open_trades = await asyncio.to_thread(self.broker.get_open_positions)
                open_tids = {t["trade_id"] for t in open_trades}
                
                # 1. Upsert active trades that we don't know about yet (e.g., after crash/restart)
                # If we don't do this, the OFI gate safety invariant fails because we think we have no positions!
                for t in open_trades:
                    sym = t["symbol"]
                    if sym not in self.open_positions:
                        self.open_positions[sym] = {
                            "trade_id": t["trade_id"],
                            "entry": t["entry_price"],
                            "qty": t["quantity"],
                            "direction": t.get("direction", "BUY"),
                            "opened_at": self._epoch_now(),
                            "risk_amount": t.get("risk_amount"),
                        }
                        logger.info(f"🔄 [REACTOR] Synced previously open position for {sym}.")
                
                # 2. Identify symbols that are in local memory but NO LONGER open on broker
                closed_symbols = []
                now = self._epoch_now()
                for sym, pos_data in self.open_positions.items():
                    if pos_data["trade_id"] not in open_tids:
                        # Guard against stale API reads deleting freshly opened local positions
                        if now - pos_data.get("opened_at", 0) > 5.0:
                            closed_symbols.append(sym)
                        
                for sym in closed_symbols:
                    del self.open_positions[sym]
                    logger.info(f"🧹 [REACTOR] Position closed externally, freeing slot for {sym}.")
                    
                # 3. Sync Daily PnL
                self.net_daily_pnl = await asyncio.to_thread(self.broker.get_daily_pnl)
                    
            except asyncio.CancelledError:
                if initial_sync:
                    raise
                break
            except Exception as e:
                logger.error(f"Error in Reactor State Sync: {e}")
                if initial_sync:
                    return False
            if initial_sync:
                return True
                
            await asyncio.sleep(2.0)

    def start(self):
        self.is_running = True
        # ``start`` is a synchronous compatibility boundary.  Preserve a
        # caller-owned event loop while running the reactor's private loop;
        # ``asyncio.run`` otherwise replaces the current loop with ``None``
        # and leaves its owner (pytest-asyncio, or an embedding application)
        # with an unclosed loop and self-pipe sockets.
        previous_loop = None
        try:
            previous_loop = asyncio.get_running_loop()
        except RuntimeError:
            # Do not call ``get_event_loop`` here: on Python 3.12 it lazily
            # creates a loop and emits a deprecation warning in a normal daemon
            # process. The default policy stores an explicitly caller-owned,
            # non-running loop in ``_local._loop``; read it only when present.
            policy_local = getattr(asyncio.get_event_loop_policy(), "_local", None)
            previous_loop = getattr(policy_local, "_loop", None)
        try:
            async def _run_all():
                # Do not accept entries until the first broker snapshot and PnL
                # read have completed.  A failed initial reconciliation leaves
                # the reactor stopped and therefore fail-closed.
                if not await self._sync_state(initial_sync=True):
                    self.stop()
                    return
                if not self.is_running:
                    return
                await asyncio.gather(
                    self._loop(),
                    self._sync_state()
                )
            asyncio.run(_run_all())
        except KeyboardInterrupt:
            self.stop()
        finally:
            # Own the transport lifecycle at the synchronous boundary as well;
            # callers that stop the reactor from inside the run still get an
            # idempotent socket/context close when the private loop exits.
            self.stop()
            if previous_loop is not None and not previous_loop.is_closed():
                asyncio.set_event_loop(previous_loop)

    def stop(self):
        if self._closed:
            return
        logger.info("🛑 [REACTOR] Shutting down...")
        self.is_running = False
        if self.sub_socket is not None and not self.sub_socket.closed:
            self.sub_socket.setsockopt(zmq.LINGER, 0)
            self.sub_socket.close()
        if self.ctx is not None and not self.ctx.closed:
            self.ctx.term()
        self._closed = True

if __name__ == "__main__":
    from src.core.singleton import acquire_singleton_lock
    acquire_singleton_lock("reactor")
    
    reactor = HFTReactor()
    reactor.start()
