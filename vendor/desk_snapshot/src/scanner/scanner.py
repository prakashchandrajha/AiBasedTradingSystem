"""
Native ZeroMQ Scanner for SCALPING Engine.
Consumes MODE_FULL tick feed locally from ticker_daemon.
"""
import time
import math
import re
import threading
import json
import uuid
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Sequence
import os
import sys
from datetime import date, datetime, time as dt_time
from zoneinfo import ZoneInfo
import zmq

# Traded universe is NSE F&O only, continuous session 09:15-15:40 IST (extended Aug 2026), no segment open past 18:30 IST.
# IST midnight is used as the rollover point because it falls inside the 15:40->09:00 dead window.
# If any instrument with a session extending past 18:30 IST (e.g. MCX bullion/energy) is ever added,
# this boundary must be re-derived from that segment's actual close, not left as-is.
IST = ZoneInfo("Asia/Kolkata")

# Ensure src is in python path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import logging
from src.core.logging_setup import configure_logging
configure_logging()
logger = logging.getLogger(__name__)

from src.core.universe_loader import (
    load_universe_with_metadata, MACRO_SYMBOLS, UNIVERSE_PATH, universe_file_version,
)
from src.core.config import (
    OFI_SIGMA_FLOOR_MULTIPLIER,
    OFI_MIN_SIGMA_FLOOR,
    OFI_WARMUP_TICKS,
    OFI_WINSOR_K,
    OFI_Z_ENTRY_THRESHOLD,
    OPTIONS_TRADING_ENABLED,
    LEAD_LAG_ENABLED,
    SIGNAL_COOLDOWN_SECONDS,
    SCANNER_MIN_OFI_CONSECUTIVE_TICKS,
    configure_database_paths,
    get_risk_profile,
    TRADING_MODE,
    KOBP_ENTRY_THRESHOLD_NORMAL,
    KOBP_ENTRY_THRESHOLD_0DTE,
    OPTION_BOOK_ABSORPTION_WALL_KOBP,
    OPTIONS_MAX_CAPITAL_PER_TRADE,
)
from src.scanner import ipc as scanner_ipc
from src.scanner.ipc import ScannerAlertSender
from src.scanner.microstructure import DepthOFI, get_microprice, calculate_execution_impact
from src.scanner.asym_ofi import get_asymmetric_thresholds
from src.scanner.hft_alpha import (
    LOBShapeImbalance, HoltLinearTracker,
    RegimeConfidenceLayer, QueuePositionEstimator, MacroRegimeTracker, MicroATRTracker
)
from src.math.ster import STEREngine
from src.math.diamond_microstructure import DiamondMicrostructureEngine
from src.math.composite_shadow_score import compute_composite_shadow_score
from src.math.shadow_observables import (
    AccOFITracker,
    CrossBookTransmissionTracker,
    SpoofIntegrityTracker,
    validate_l2_depth,
)
from src.math.kobp_tracker import KineticOrderBookPressure
from src.scanner.option_resolver import INDEX_CANONICAL_NAME, OptionResolver
from src.scanner.option_shadow import OptionShadowEngine
from src.core.expiry_regime import ExpiryRegimeManager
from src.microstructure.dual_book_lead_lag import DualBookLeadLagGuardQ4
from src.microstructure.vwap_stretch import DynamicVWAPStretchGuardQ8
from src.microstructure.synthetic_forward import synthetic_forward
from src.microstructure.timing_classifier import CausalTimingClassifier
from src.microstructure.v2_data_health import FeedHealthScorer, StreamHealthMonitor
from src.microstructure.v2_params import RISK_FREE_RATE
from src.entry import (
    EntryEngineConfig,
    EntryEngineV2,
    EntryMode,
    get_entry_engine_mode,
)

TICKER_ZMQ_URL = "tcp://127.0.0.1:9898"
# Dedicated, ordered option/future observations.  These are consumed ahead of
# the index spot stream so a valid index-future candidate cannot age in a spot burst.
DERIVATIVE_PRIORITY_ZMQ_URL = "tcp://127.0.0.1:9897"
SCANNER_ALERT_ZMQ_URL = os.environ.get("SCANNER_ZMQ_URL", "tcp://127.0.0.1:9899")

# Shadow timing is deliberately stricter than the authoritative DepthOFI path.
# The queue extractor has the same five-second stale interval contract; keep
# the scanner boundary explicit so a bad shadow clock cannot influence signal
# generation.
SHADOW_MAX_INTERVAL_SECONDS = 5.0
SHADOW_INACTIVITY_SECONDS = 30.0

# Option quotes are observation inputs for these two index underlyings only.
# They are deliberately kept outside ``self.symbols`` so the raw index
# OFI/STER path cannot treat an option quote as a raw scanner trigger.
OPTION_INDEX_SYMBOLS = {
    "NIFTY 50": "NIFTY",
    "NIFTY BANK": "BANKNIFTY",
}
# A futures L2 candidate and the index spot used to resolve its option strike
# must belong to the same contemporaneous exchange observation window.
INDEX_FUTURE_SPOT_MAX_AGE_SECONDS = 2.0
INDEX_FUTURE_OPTION_MAX_SKEW_SECONDS = float(
    os.environ.get("SMART_TRADING_MAX_QUOTE_AGE_SECONDS", "10.0")
)
OPTION_SHADOW_APPROVAL_VERDICT = "APPROVED_SHADOW"
OPTION_SPREAD_EMA_PERIOD = 20
OPTION_SPREAD_EMA_ALPHA = 2.0 / (OPTION_SPREAD_EMA_PERIOD + 1.0)

# An explicit sub-second resolution is meaningful only when the timestamp came
# from a source whose clock contract is trusted.  ``exchange`` is the current
# feed provenance; the other names are deliberately narrow allowlisted sources
# for future certified clock adapters.  Arbitrary caller-provided provenance is
# never accepted as evidence.
TRUSTED_TIMESTAMP_PROVENANCES = frozenset({
    "exchange",
    "trusted_exchange",
    "exchange_hardware",
    "ptp",
    "gps",
})


def _endpoint(value: int | str | None, default: str) -> str:
    """Turn an injected loopback port or endpoint into a ZeroMQ endpoint."""
    if value is None:
        return default
    if isinstance(value, int):
        return f"tcp://127.0.0.1:{value}"
    return str(value)

class VWAPTracker:
    """Tracks intraday volume-weighted average price (VWAP) monotonically."""

    def __init__(self) -> None:
        self.cumulative_pv = 0.0
        self.cumulative_vol = 0.0
        self.vwap = 0.0

    def reset(self) -> None:
        """Resets cumulative price-volume and volume state on session rollover."""
        self.cumulative_pv = 0.0
        self.cumulative_vol = 0.0
        self.vwap = 0.0

    def update(self, price: float, vol_delta: float) -> float:
        """Updates VWAP with latest price and incremental volume delta."""
        if price > 0.0 and vol_delta > 0.0 and math.isfinite(price) and math.isfinite(vol_delta):
            self.cumulative_pv += price * vol_delta
            self.cumulative_vol += vol_delta
            self.vwap = self.cumulative_pv / self.cumulative_vol
        return self.vwap

    def sync_official(self, official_vwap: float, total_volume: float = 0.0) -> None:
        """Synchronizes tracker with official exchange VWAP to survive restarts."""
        if official_vwap > 0.0 and math.isfinite(official_vwap):
            self.vwap = official_vwap
            if total_volume > 0.0 and math.isfinite(total_volume):
                self.cumulative_vol = total_volume
                self.cumulative_pv = official_vwap * total_volume


class SovereignScanner:
    def __init__(
        self,
        db_path: str | Path | None = None,
        cache_path: str | Path | None = None,
        pub_port: int | str | None = None,
        sub_port: int | str | None = None,
        priority_sub_port: int | str | None = None,
        *,
        log_path: str | Path | None = None,
        adv_cache_path: str | Path | None = None,
        universe_path: str | Path | None = None,
        clock: Callable[[], float] | None = None,
    ):
        # ``clock`` is monotonic by default and injectable for deterministic probes.
        self._clock = clock or time.perf_counter
        self.db_path = Path(db_path) if db_path is not None else None
        self.cache_path = Path(cache_path) if cache_path is not None else None
        self.universe_path = Path(universe_path) if universe_path is not None else UNIVERSE_PATH
        self.pub_endpoint = _endpoint(pub_port, SCANNER_ALERT_ZMQ_URL)
        self.sub_endpoint = _endpoint(sub_port, TICKER_ZMQ_URL)
        self.priority_sub_endpoint = _endpoint(priority_sub_port, DERIVATIVE_PRIORITY_ZMQ_URL)
        self.log_path = Path(log_path) if log_path is not None else Path("logs") / "ofi_histogram.csv"
        self.adv_cache_path = (
            Path(adv_cache_path)
            if adv_cache_path is not None
            else Path(__file__).resolve().parent.parent.parent / "runtime" / "adv_cache.json"
        )
        if db_path is not None or cache_path is not None:
            configure_database_paths(db_path=db_path, cache_path=cache_path)
        if TRADING_MODE == "LIVE":
            from src.core.preflight import check_pre_market_readiness

            preflight = check_pre_market_readiness()
            if not preflight.live_eligible:
                reason = "; ".join(preflight.reasons[:3]) or "pre-market readiness is not live-eligible"
                raise RuntimeError(
                    "LIVE scanner startup blocked by pre-market readiness gate: "
                    f"{reason}"
                )
        self._stop_event = threading.Event()
        self._threads: list[threading.Thread] = []
        self._closed = False
        
        self.risk_profile = get_risk_profile(TRADING_MODE)

        # ScannerAlertSender predates endpoint injection and reads its module-level
        # default during construction.  Temporarily supplying the injected endpoint
        # keeps its wire format and public API backward compatible without touching the
        # live ticker path.
        previous_alert_endpoint = scanner_ipc.SCANNER_ZMQ_URL
        scanner_ipc.SCANNER_ZMQ_URL = self.pub_endpoint
        try:
            self.sender = ScannerAlertSender()
        finally:
            scanner_ipc.SCANNER_ZMQ_URL = previous_alert_endpoint
        
        # State tracking
        self.universe_metadata = load_universe_with_metadata(self.universe_path)
        if any(
            isinstance(meta, dict) and meta.get("universe_fallback")
            for symbol, meta in self.universe_metadata.items()
            if symbol not in MACRO_SYMBOLS
        ):
            raise RuntimeError(
                "Scanner startup blocked: universe fallback is active; "
                "current contract metadata is required"
            )
        self.symbols = list(self.universe_metadata.keys())
        self.ofi_trackers: Dict[str, DepthOFI] = {}
        self.ster_engines: Dict[str, STEREngine] = {}
        self.latest_ltp: Dict[str, float] = {}
        self.latest_volume: Dict[str, int] = {}
        self.latest_mid: Dict[str, float] = {}
        self.latest_microprice: Dict[str, float] = {}
        self.last_signal_time: Dict[str, float] = {}
        self.last_loss_time: Dict[str, float] = {}
        self.signal_rejection_reasons: Dict[str, str] = {}
        self.micro_atr: Dict[str, MicroATRTracker] = {}
        self.kobp_trackers: Dict[str, "KineticOrderBookPressure"] = {}
        self.consecutive_ofi_hits: Dict[str, int] = {}
        self._ofi_hit_last_qual_time: Dict[str, float] = {}
        self.breakout_anchor_price: Dict[str, float] = {}
        self.breakout_anchor_microprice: Dict[str, float] = {}
        # The Diamond engine is an auditable observation lane.  It does not
        # authorize entries until a frozen replay calibration promotes a gate.
        self.diamond_engines: Dict[str, DiamondMicrostructureEngine] = {}
        self.diamond_telemetry: Dict[str, dict] = {}
        self.diamond_diagnostics: Dict[str, dict] = {}
        self.futures_lob_refill_trackers: Dict[str, dict] = {}

        # Per-symbol shadow epoch state.  These maps are intentionally separate
        # from the authoritative OFI trackers: a malformed/stale shadow clock
        # must be reset without changing the active decision path.
        self.last_tick_time: Dict[str, float] = {}
        self.shadow_timestamp_status: Dict[str, str] = {}
        self.shadow_last_activity: Dict[str, float] = {}
        
        # OFI Histogram for Task 2c tuning
        self._histogram_lock = threading.Lock()
        self.ofi_histogram: Dict[str, Dict[float, int]] = {}
        # Keep the unbucketed candidate stream as well as the compatibility count
        # map above.  The count map is enough to calculate exact quantiles, while
        # records retain raw z and an audit timestamp for each candidate.
        self.ofi_histogram_records: Dict[str, list[dict[str, float | str | None]]] = {}
        self.tick_count = 0
        
        self.open_positions: Dict[str, list[dict]] = {}
        
        self.global_last_tick_time = self._now()
        self.is_offline_alerted = False
        
        self.vwap_trackers: Dict[str, VWAPTracker] = {}
        self.regime_layer = RegimeConfidenceLayer()
        self.regime_layer.load_oi_walls_from_morning_intel()
        self.macro_tracker = MacroRegimeTracker()
        self.holt_trackers: Dict[str, HoltLinearTracker] = {}
        self.lob_shape = LOBShapeImbalance(alpha=0.5)
        self.kernel_trackers: Dict[str, Any] = {}
        self.manifold_engines: Dict[str, Any] = {}
        self.manifold_out_buffers: Dict[str, Any] = {}
        # Copy-owned shadow records are retained independently of alert
        # emission so non-signal ticks remain auditable without entering the
        # authoritative decision path.  Keep a bounded in-memory history.
        self.shadow_telemetry_records: list[dict] = []
        self.shadow_observables_enabled: bool = (
            os.environ.get("SMART_TRADING_SHADOW_OBSERVABLES", "0").strip() == "1"
        )
        self.shadow_acc_ofi: Dict[str, AccOFITracker] = {}
        self.shadow_spoof_trackers: Dict[str, SpoofIntegrityTracker] = {}
        self.shadow_t_cross_tracker = CrossBookTransmissionTracker()
        self.shadow_latest_futures: Dict[str, dict[str, Any]] = {}
        self.shadow_latest_options: Dict[str, dict[str, Any]] = {}
        self.shadow_alert_records: list[dict[str, Any]] = []
        self.shadow_t_cross_samples: list[dict[str, Any]] = []
        self.shadow_latest_t_cross: Dict[tuple[str, str], dict[str, Any]] = {}
        self.step1_bugfix_enabled: bool = (
            os.environ.get("SMART_TRADING_STEP1_BUGFIX", "0").strip() == "1"
        )
        self.step2_climax_fix_enabled: bool = (
            os.environ.get("SMART_TRADING_STEP2_CLIMAX_FIX", "0").strip() == "1"
        )
        self.step3_cost_hurdle_enabled: bool = (
            os.environ.get("SMART_TRADING_STEP3_COST_HURDLE", "0").strip() == "1"
        )
        self.step4_shadow_gates_enabled: bool = (
            os.environ.get("SMART_TRADING_STEP4_SHADOW_GATES", "0").strip() == "1"
        )
        allow_lull_override = os.environ.get("SMART_TRADING_ALLOW_LUNCH_LULL_OVERRIDE", "0").strip() == "1"
        raw_lull_enabled = (
            os.environ.get("LUNCH_LULL_ENABLED", "1").strip().lower() in ("1", "true", "yes")
        )
        if not raw_lull_enabled and not allow_lull_override and not os.environ.get("PYTEST_CURRENT_TEST"):
            logger.warning(
                "[Scanner] Overriding LUNCH_LULL_ENABLED=0 back to 1 (safe default; "
                "set SMART_TRADING_ALLOW_LUNCH_LULL_OVERRIDE=1 only for offline research replay)"
            )
            raw_lull_enabled = True
        self.lunch_lull_enabled: bool = raw_lull_enabled
        self.lunch_lull_start = self._parse_hhmm_time(
            os.environ.get("LUNCH_LULL_START", "11:15"),
            dt_time(11, 15),
        )
        self.lunch_lull_end = self._parse_hhmm_time(
            os.environ.get("LUNCH_LULL_END", "12:00"),
            dt_time(12, 0),
        )
        self.ablate_skip: frozenset[str] = frozenset(
            g.strip() for g in os.environ.get("SMART_TRADING_ABLATE_SKIP", "").split(",") if g.strip()
        )
        self.weekly_fwd_fix_enabled: bool = (
            os.environ.get("SMART_TRADING_WEEKLY_FWD_FIX", "0").strip() == "1"
        )
        self.data_health_gate_enabled: bool = (
            os.environ.get("SMART_TRADING_DATA_HEALTH_GATE", "0").strip() == "1"
        )
        self.graduated_gap_recovery_enabled: bool = (
            os.environ.get("SMART_TRADING_GRADUATED_GAP_RECOVERY", "1").strip() == "1"
        )
        self.data_health_score_gate_enabled: bool = (
            os.environ.get("SMART_TRADING_DATA_HEALTH_SCORE_GATE", "1").strip() == "1"
        )
        self.weekly_fwd_cache: Dict[tuple[str, str], dict[str, Any]] = {}
        self.weekly_fwd_health: Dict[str, StreamHealthMonitor] = {}
        self.weekly_fwd_source_counts: Dict[str, int] = {
            "f_syn": 0,
            "f_syn_cached": 0,
            "spot_fallback": 0,
        }
        self.last_weekly_fwd_source: str | None = None
        self.last_weekly_fwd_value: float | None = None
        self.data_health_monitors: Dict[str, StreamHealthMonitor] = {}
        self.data_health_quarantined: Dict[str, bool] = {}
        self.feed_health_scorers: Dict[str, FeedHealthScorer] = {}
        self.option_health_scorers: Dict[Any, FeedHealthScorer] = {}
        self.ofi_gap_degraded_until_snap: Dict[str, int] = {}
        self.ofi_gap_degraded_until_ts: Dict[str, float] = {}
        self.ofi_gap_degraded_reason: Dict[str, str] = {}
        self._last_symbol_tick_ts: Dict[str, float] = {}

        # Option quotes are a separate, copy-owned observation cache.  Option
        # frames never receive OFI/STER trackers and never enter the alert or
        # execution path; the cache is read only when an index candidate is
        # explicitly evaluated below.
        self.option_quotes: Dict[Any, dict] = {}
        self.option_contracts: Dict[Any, dict] = {}
        self.option_quote_cache = self.option_quotes
        
        # Option Resolver & Shadow Research Lane for Index Derivatives
        instruments_path = Path(__file__).resolve().parents[2] / "data" / "instruments.json"
        # Keep the path even when the master is still downloading; the resolver
        self.option_resolver = OptionResolver(instruments_path)
        max_quote_age = float(
            os.environ.get("SMART_TRADING_MAX_QUOTE_AGE_SECONDS", "10.0")
        )
        capital = float(self.risk_profile.get("deployable_capital", 50000.0))
        max_single_notional = capital * float(self.risk_profile.get("max_single_position_exposure_pct", 0.50))
        max_premium = min(max_single_notional, OPTIONS_MAX_CAPITAL_PER_TRADE)
        max_lots = int(os.environ.get("SMART_TRADING_OPTIONS_MAX_LOTS", self.risk_profile.get("max_lots", 1)))
        min_lots = int(os.environ.get("SMART_TRADING_OPTIONS_MIN_LOTS", self.risk_profile.get("min_lots", 1)))
        min_net_rr_val = float(os.environ.get("SMART_TRADING_MIN_NET_RR", "1.5"))
        self.option_shadow_engine = OptionShadowEngine(
            resolver=self.option_resolver,
            max_quote_age_seconds=max_quote_age,
            max_premium_outlay=max_premium,
            max_lots=max_lots,
            min_lots=min_lots,
            min_net_rr=min_net_rr_val,
            use_dynamic_friction=self.step3_cost_hurdle_enabled,
        )
        self._option_master_version = None
        self.dual_book_guards: Dict[str, DualBookLeadLagGuardQ4] = {
            "NIFTY": DualBookLeadLagGuardQ4(is_banknifty=False),
            "NIFTY 50": DualBookLeadLagGuardQ4(is_banknifty=False),
            "BANKNIFTY": DualBookLeadLagGuardQ4(is_banknifty=True),
            "NIFTY BANK": DualBookLeadLagGuardQ4(is_banknifty=True),
        }
        self.vwap_stretch_guards: Dict[str, DynamicVWAPStretchGuardQ8] = {
            "NIFTY": DynamicVWAPStretchGuardQ8(is_banknifty=False),
            "NIFTY 50": DynamicVWAPStretchGuardQ8(is_banknifty=False),
            "BANKNIFTY": DynamicVWAPStretchGuardQ8(is_banknifty=True),
            "NIFTY BANK": DynamicVWAPStretchGuardQ8(is_banknifty=True),
            "FINNIFTY": DynamicVWAPStretchGuardQ8(is_banknifty=False),
            "SENSEX": DynamicVWAPStretchGuardQ8(is_banknifty=False),
        }
        from src.microstructure.regime_wasserstein import WassersteinRegimeGateO1
        self.regime_wasserstein_gates: Dict[str, WassersteinRegimeGateO1] = {
            "NIFTY": WassersteinRegimeGateO1(),
            "NIFTY 50": WassersteinRegimeGateO1(),
            "BANKNIFTY": WassersteinRegimeGateO1(),
            "NIFTY BANK": WassersteinRegimeGateO1(),
            "FINNIFTY": WassersteinRegimeGateO1(),
            "SENSEX": WassersteinRegimeGateO1(),
        }
        
        # ZeroMQ setup
        self.context = zmq.Context()
        self.zmq_sub = self.context.socket(zmq.SUB)
        self.zmq_sub.setsockopt(zmq.RCVHWM, 50000)
        self.zmq_sub.connect(self.sub_endpoint)
        self.zmq_sub.setsockopt_string(zmq.SUBSCRIBE, "")
        self.zmq_priority_sub = self.context.socket(zmq.SUB)
        self.zmq_priority_sub.setsockopt(zmq.RCVHWM, 1000)
        self.zmq_priority_sub.connect(self.priority_sub_endpoint)
        self.zmq_priority_sub.setsockopt_string(zmq.SUBSCRIBE, "")
        
        self.current_trading_day = self._trading_day()
        self.market_open_ts = self._compute_market_open_ts(self.current_trading_day)
        self.expected_seq = 0
        self.expected_priority_seq = 0
        
        # Only strict reads acknowledge a version: bootstrap may have used fallback.
        self._last_universe_signature = None
        self._last_universe_refresh: float | None = None
        self._ensure_plumbing_diagnostics_state()
        self._log_startup_configuration(max_premium=max_premium)

    def _ensure_plumbing_diagnostics_state(self) -> None:
        """Lazily initialize diagnostic counters and observational trackers."""
        if not hasattr(self, "diagnostics_counters") or not isinstance(self.diagnostics_counters, dict):
            self.diagnostics_counters = {
                "websocket_ticks_received": 0,
                "eligible_futures_ticks": 0,
                "vwap_state_updates": 0,
                "wasserstein_state_updates": 0,
                "duplicate_tick_updates_rejected": 0,
            }
        if not hasattr(self, "_accepted_tick_uid"):
            self._accepted_tick_uid = 0
        if not hasattr(self, "_last_stream_seq") or not isinstance(self._last_stream_seq, dict):
            self._last_stream_seq = {}
        if not hasattr(self, "_last_tick_dedup_key") or not isinstance(self._last_tick_dedup_key, dict):
            self._last_tick_dedup_key = {}
        if not hasattr(self, "_last_vwap_state_tick_key") or not isinstance(self._last_vwap_state_tick_key, dict):
            self._last_vwap_state_tick_key = {}
        if not hasattr(self, "_last_wasserstein_state_tick_key") or not isinstance(self._last_wasserstein_state_tick_key, dict):
            self._last_wasserstein_state_tick_key = {}
        if not hasattr(self, "timing_classifiers") or not isinstance(self.timing_classifiers, dict):
            self.timing_classifiers = {}
        if not hasattr(self, "shadow_veto_records") or not isinstance(self.shadow_veto_records, list):
            self.shadow_veto_records = []

    def _is_banknifty_paused_50k(self) -> bool:
        """Reversible safety pause for BANKNIFTY under ₹50k capital / ₹2.5k loss-cap."""
        if getattr(self, "banknifty_enabled_override", False):
            return False
        if os.environ.get("SMART_TRADING_ALLOW_BANKNIFTY", "0").strip() == "1":
            return False
        if getattr(self, "banknifty_50k_disabled", False):
            return True
        if os.environ.get("SMART_TRADING_DISABLE_BANKNIFTY", "").strip() == "1":
            return True
        rp = getattr(self, "risk_profile", None) or {}
        capital = float(rp.get("deployable_capital", 100_000.0))
        max_single = capital * float(rp.get("max_single_position_exposure_pct", 0.50))
        max_cap_env = os.environ.get("SMART_TRADING_OPTIONS_MAX_CAPITAL_PER_TRADE")
        max_cap = float(max_cap_env) if max_cap_env is not None else float(
            rp.get("max_capital_per_trade", max_single)
        )
        max_prem = min(max_single, max_cap, float(OPTIONS_MAX_CAPITAL_PER_TRADE))
        manual_cap_env = os.environ.get("MANUAL_EXIT_MAX_LOSS")
        manual_cap = float(manual_cap_env) if manual_cap_env is not None else float(
            rp.get("max_risk_per_trade", 1500.0)
        )
        return capital <= 50_000.0 or max_prem <= 50_000.0 or manual_cap <= 2_500.0

    def _log_startup_configuration(self, *, max_premium: float) -> None:
        """Emit one resolved configuration summary line at scanner startup."""
        rp = getattr(self, "risk_profile", None) or {}
        capital = float(rp.get("deployable_capital", 100_000.0))
        manual_exit = os.environ.get("MANUAL_EXIT_MODE", "0").strip()
        manual_cap = os.environ.get("MANUAL_EXIT_MAX_LOSS", str(rp.get("max_risk_per_trade", 1500.0)))
        start_s = self.lunch_lull_start.strftime("%H:%M") if hasattr(self, "lunch_lull_start") else "11:15"
        end_s = self.lunch_lull_end.strftime("%H:%M") if hasattr(self, "lunch_lull_end") else "12:00"
        logger.info(
            "[Scanner] STARTUP_CONFIG mode=%s lunch_lull_enabled=%s lunch_window=%s-%s "
            "banknifty_paused_50k=%s capital=%.0f max_premium=%.0f manual_exit=%s manual_cap=%s "
            "step1=%s step2=%s step3=%s step4=%s lead_lag=%s data_health=%s weekly_fwd=%s "
            "graduated_gap=%s health_score_gate=%s",
            TRADING_MODE,
            getattr(self, "lunch_lull_enabled", True),
            start_s,
            end_s,
            self._is_banknifty_paused_50k(),
            capital,
            max_premium,
            manual_exit,
            manual_cap,
            getattr(self, "step1_bugfix_enabled", False),
            getattr(self, "step2_climax_fix_enabled", False),
            getattr(self, "step3_cost_hurdle_enabled", False),
            getattr(self, "step4_shadow_gates_enabled", False),
            LEAD_LAG_ENABLED,
            getattr(self, "data_health_gate_enabled", False),
            getattr(self, "weekly_fwd_fix_enabled", False),
            getattr(self, "graduated_gap_recovery_enabled", False),
            getattr(self, "data_health_score_gate_enabled", False),
        )

    def _is_duplicate_symbol_tick(self, *, symbol: str, tick: dict, ltp: float) -> bool:
        """Detect exact duplicate re-delivered frames for the same exchange snapshot."""
        self._ensure_plumbing_diagnostics_state()
        exch_ts = self._epoch(tick.get("exchange_timestamp"))
        if exch_ts <= 0.0:
            self._accepted_tick_uid += 1
            self._current_tick_uid = self._accepted_tick_uid
            return False
        vol = float(tick.get("volume_traded", tick.get("volume", 0.0)) or 0.0)
        depth = tick.get("depth") if isinstance(tick.get("depth"), Mapping) else {}
        buys = depth.get("buy") or depth.get("bids") or []
        sells = depth.get("sell") or depth.get("asks") or []
        b0p = float(buys[0].get("price", 0.0) or 0.0) if buys else 0.0
        b0q = float(buys[0].get("quantity", 0.0) or 0.0) if buys else 0.0
        a0p = float(sells[0].get("price", 0.0) or 0.0) if sells else 0.0
        a0q = float(sells[0].get("quantity", 0.0) or 0.0) if sells else 0.0
        snap_key = (round(exch_ts, 6), round(ltp, 6), round(vol, 4), round(b0p, 4), round(b0q, 4), round(a0p, 4), round(a0q, 4))
        if self._last_tick_dedup_key.get(symbol) == snap_key:
            return True
        self._last_tick_dedup_key[symbol] = snap_key
        self._accepted_tick_uid += 1
        self._current_tick_uid = self._accepted_tick_uid
        return False

    def _apply_futures_state_updates_once(
        self,
        *,
        index_underlying: str,
        future_symbol: str,
        tick: dict,
        depth: Any,
        ltp: float,
        vwap_fut: float,
        cumulative_vol: float,
        atr_fut: float,
        t_state: float,
        tick_size: float,
    ) -> None:
        """Update Wasserstein, Q8 VWAP dispersion, and causal timing buffer strictly once per unique futures tick."""
        self._ensure_plumbing_diagnostics_state()
        tick_uid = getattr(self, "_current_tick_uid", None)
        if tick_uid is None:
            self._accepted_tick_uid += 1
            tick_uid = self._accepted_tick_uid

        self.diagnostics_counters["eligible_futures_ticks"] += 1

        wg = getattr(self, "regime_wasserstein_gates", {}).get(index_underlying)
        if wg is not None and isinstance(depth, (dict, Mapping)):
            if self._last_wasserstein_state_tick_key.get(index_underlying) != tick_uid:
                _, bq_fut, _, aq_fut = self._extract_depth_levels(depth)
                if sum(bq_fut) > 0 and sum(aq_fut) > 0:
                    wg.update(bq_fut, aq_fut)
                    self._last_wasserstein_state_tick_key[index_underlying] = tick_uid
                    self.diagnostics_counters["wasserstein_state_updates"] += 1

        vg = getattr(self, "vwap_stretch_guards", {}).get(index_underlying)
        if vg is not None:
            if self._last_vwap_state_tick_key.get(index_underlying) != tick_uid:
                vg.on_futures_tick(
                    t=t_state,
                    p_fut=ltp,
                    vwap_fut=vwap_fut if vwap_fut > 0.0 else ltp,
                    v_cum_fut=cumulative_vol,
                    atr_fut=atr_fut,
                    delta_opt=0.50,
                    psi_entry=0.50,
                )
                self._last_vwap_state_tick_key[index_underlying] = tick_uid
                self.diagnostics_counters["vwap_state_updates"] += 1

        obs_ts = (
            self._epoch(tick.get("exchange_timestamp"))
            or self._epoch(tick.get("local_receipt_ts"))
            or float(t_state)
        )
        tc = self.timing_classifiers.get(future_symbol)
        if tc is None:
            tc = CausalTimingClassifier(tick_size=tick_size)
            self.timing_classifiers[future_symbol] = tc
        tc.on_futures_tick(ts=obs_ts, price=ltp, tick_size=tick_size)

    def _attach_candidate_timing_features(
        self,
        *,
        decision_event: dict,
        option_audit: dict | None,
        future_symbol: str,
        future_ts: float,
        fltp: float,
        direction: str,
        vwap_fut: float | None,
        z_dir: float | None,
        tick: dict,
    ) -> None:
        """Attach causal observational timing features to candidate telemetry without gating."""
        self._ensure_plumbing_diagnostics_state()
        tc = self.timing_classifiers.get(future_symbol)
        if tc is None:
            return
        raw_ts = tick.get("tick_size")
        try:
            ts_val = float(raw_ts) if raw_ts is not None else None
        except (TypeError, ValueError):
            ts_val = None
        cls_res = tc.classify_candidate(
            ts=future_ts,
            price=fltp,
            direction=direction,
            vwap_fut=vwap_fut,
            z_dir=z_dir,
            tick_size=ts_val,
        )
        cls_dict = cls_res.to_dict()
        decision_event["timing_state"] = cls_res.timing_state
        decision_event["timing_features"] = cls_dict
        if isinstance(option_audit, dict):
            option_audit["timing_state"] = cls_res.timing_state
            option_audit["timing_features"] = cls_dict

    def _record_shadow_veto(self, *, stage: str, decision_event: dict) -> None:
        """Persist full shadow context when zero-fit safety rules veto live promotion."""
        self._ensure_plumbing_diagnostics_state()
        record = dict(decision_event)
        record["shadow_veto_stage"] = stage
        self.shadow_veto_records.append(record)
        if len(self.shadow_veto_records) > 2000:
            self.shadow_veto_records = self.shadow_veto_records[-2000:]

    def _now(self) -> float:
        """Return the injected monotonic time, with a safe bare-object fallback."""
        clock = getattr(self, "_clock", None)
        return clock() if callable(clock) else time.perf_counter()

    def _epoch_now(self, tick: dict | None = None) -> float:
        """Return injected clock epoch if present, else feed/wall epoch for live."""
        clock = getattr(self, "_clock", None)
        if callable(clock):
            return float(clock())
        if isinstance(tick, dict):
            ex_or_rx = self._epoch(tick.get("local_receipt_ts")) or self._epoch(tick.get("exchange_timestamp"))
            if ex_or_rx > 0.0:
                return ex_or_rx
        return time.time()

    def _macro_now(self) -> float | None:
        clock = getattr(self, "_clock", None)
        return float(clock()) if callable(clock) else None

    @staticmethod
    def _clone_depth(depth: Any) -> Any:
        if not isinstance(depth, dict):
            return deepcopy(depth)
        cloned = dict(depth)
        buys = depth.get("buy")
        if isinstance(buys, list):
            cloned["buy"] = [dict(lvl) if isinstance(lvl, dict) else deepcopy(lvl) for lvl in buys]
        sells = depth.get("sell")
        if isinstance(sells, list):
            cloned["sell"] = [dict(lvl) if isinstance(lvl, dict) else deepcopy(lvl) for lvl in sells]
        bids = depth.get("bids")
        if isinstance(bids, list):
            cloned["bids"] = [dict(lvl) if isinstance(lvl, dict) else deepcopy(lvl) for lvl in bids]
        asks = depth.get("asks")
        if isinstance(asks, list):
            cloned["asks"] = [dict(lvl) if isinstance(lvl, dict) else deepcopy(lvl) for lvl in asks]
        return cloned

    @classmethod
    def _clone_option_quote(cls, quote: dict) -> dict:
        cloned = dict(quote)
        depth = quote.get("depth")
        if isinstance(depth, dict):
            cloned["depth"] = cls._clone_depth(depth)
        elif depth is not None:
            cloned["depth"] = deepcopy(depth)
        return cloned

    @staticmethod
    def _parse_hhmm_time(raw: str, default: dt_time) -> dt_time:
        """Parse HH:MM string into a datetime.time with safe fallback."""
        try:
            parts = str(raw).strip().split(":")
            if len(parts) == 2:
                return dt_time(int(parts[0]), int(parts[1]))
        except (TypeError, ValueError):
            pass
        return default

    def _gate_on(self, gate_name: str) -> bool:
        return gate_name not in getattr(self, "ablate_skip", ())

    def _blocked_entry_time_reason(self, ts_epoch: float | None) -> str | None:
        """Return rejection code when replay/live IST timestamp lies in blocked hours."""
        if ts_epoch is None or not math.isfinite(float(ts_epoch)) or float(ts_epoch) <= 0.0:
            return None
        ist_t = datetime.fromtimestamp(float(ts_epoch), IST).time()
        if getattr(self, "lunch_lull_enabled", True) and self._gate_on("lunch_lull"):
            start_t = getattr(self, "lunch_lull_start", dt_time(11, 15))
            end_t = getattr(self, "lunch_lull_end", dt_time(12, 0))
            if start_t <= ist_t < end_t:
                return "LUNCH_LULL_WINDOW"
        if getattr(self, "step2_climax_fix_enabled", False) and self._gate_on("open_whip") and ist_t < dt_time(9, 30):
            return "OPENING_WHIPSAW_WINDOW"
        return None

    @staticmethod
    def _signal_spread_limit(
        *,
        spread: float,
        atr: float,
        tick_size: float,
        is_index_future: bool,
    ) -> float:
        """Return a regime-independent spread budget for a signal source.

        The scanner does not execute the future; it uses its book as a lead
        signal for an option order.  A cash-equity two-tick rule is therefore
        the wrong contract for index futures.  The universal constraint is that
        the lead-book spread must be a bounded fraction of the contemporaneous
        adverse move budget, with a venue-tick floor for a valid market.

        The option quote remains subject to its own executable spread/depth and
        fee gates downstream.  This gate only prevents a lead signal whose
        price uncertainty consumes the local move budget.
        """
        if not all(math.isfinite(float(value)) for value in (spread, atr, tick_size)):
            return 0.0
        if spread < 0.0 or atr <= 0.0 or tick_size <= 0.0:
            return 0.0
        if not is_index_future:
            return 2.0 * tick_size
        return max(2.0 * tick_size, 0.5 * atr)

    def _ensure_option_quote_state(self) -> None:
        """Create option cache state for credential-free/bare-object tests."""
        if not isinstance(getattr(self, "option_quotes", None), dict):
            self.option_quotes = {}
        if not isinstance(getattr(self, "option_contracts", None), dict):
            self.option_contracts = {}
        # Keep the public compatibility alias pointed at the live cache.
        self.option_quote_cache = self.option_quotes

    def _ensure_v2_physics_state(self) -> None:
        """Ensure weekly forward and data-health state exists on bare-object tests."""
        if not isinstance(getattr(self, "weekly_fwd_cache", None), dict):
            self.weekly_fwd_cache = {}
        if not isinstance(getattr(self, "weekly_fwd_health", None), dict):
            self.weekly_fwd_health = {}
        if not isinstance(getattr(self, "weekly_fwd_source_counts", None), dict):
            self.weekly_fwd_source_counts = {"f_syn": 0, "f_syn_cached": 0, "spot_fallback": 0}
        if not isinstance(getattr(self, "data_health_monitors", None), dict):
            self.data_health_monitors = {}
        if not isinstance(getattr(self, "data_health_quarantined", None), dict):
            self.data_health_quarantined = {}
        if not isinstance(getattr(self, "feed_health_scorers", None), dict):
            self.feed_health_scorers = {}
        if not isinstance(getattr(self, "option_health_scorers", None), dict):
            self.option_health_scorers = {}
        if not isinstance(getattr(self, "ofi_gap_degraded_until_snap", None), dict):
            self.ofi_gap_degraded_until_snap = {}
        if not isinstance(getattr(self, "ofi_gap_degraded_until_ts", None), dict):
            self.ofi_gap_degraded_until_ts = {}
        if not isinstance(getattr(self, "ofi_gap_degraded_reason", None), dict):
            self.ofi_gap_degraded_reason = {}
        if not isinstance(getattr(self, "_last_symbol_tick_ts", None), dict):
            self._last_symbol_tick_ts = {}
        if not hasattr(self, "graduated_gap_recovery_enabled"):
            self.graduated_gap_recovery_enabled = (
                os.environ.get("SMART_TRADING_GRADUATED_GAP_RECOVERY", "0").strip() == "1"
            )
        if not hasattr(self, "data_health_score_gate_enabled"):
            self.data_health_score_gate_enabled = (
                os.environ.get("SMART_TRADING_DATA_HEALTH_SCORE_GATE", "0").strip() == "1"
            )
        if not hasattr(self, "entry_engine_mode") or not isinstance(getattr(self, "entry_engine_mode", None), EntryMode):
            self.entry_engine_mode = get_entry_engine_mode()
        if not hasattr(self, "entry_engine_v2") or self.entry_engine_v2 is None:
            self.entry_engine_v2 = EntryEngineV2(EntryEngineConfig.from_env(mode=self.entry_engine_mode))
        if not hasattr(self, "_last_entry_v2_record"):
            self._last_entry_v2_record = None

    @staticmethod
    def _parse_expiry_date(value: Any) -> date | None:
        """Parse an expiry value into a calendar date when valid."""
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        if not value:
            return None
        try:
            return datetime.fromisoformat(str(value).strip()).date()
        except (TypeError, ValueError, OverflowError):
            return None

    def _is_weekly_option_contract(
        self,
        *,
        canonical_underlying: str,
        contract: Any,
        quote: dict | None,
        tick: dict,
    ) -> tuple[bool, date | None]:
        """Return (is_weekly_option, option_expiry_date) for shadow forward routing."""
        opt_exp = self._parse_expiry_date(
            getattr(contract, "expiry", None)
            or (quote.get("expiry") if isinstance(quote, dict) else None)
        )
        if opt_exp is None:
            return False, None
        fut_exp = (
            self._parse_expiry_date(tick.get("expiry"))
            if str(tick.get("instrument_type", "")).strip().upper() == "FUT"
            else None
        )
        resolver = getattr(self, "option_resolver", None)
        expiry_cycle = None
        if resolver is not None and hasattr(resolver, "get_expiry_cycle"):
            try:
                expiry_cycle = resolver.get_expiry_cycle(canonical_underlying, opt_exp)
            except Exception:
                expiry_cycle = None
        is_weekly = (
            expiry_cycle == "WEEKLY"
            or (fut_exp is not None and opt_exp != fut_exp)
        )
        return is_weekly, opt_exp

    def _resolve_cash_spot(
        self,
        canonical_underlying: str,
        tick: dict,
        fallback_ltp: float,
    ) -> float | None:
        """Resolve underlying cash spot without falling back to monthly futures LTP."""
        cash_symbol = (
            "NIFTY 50" if canonical_underlying == "NIFTY"
            else ("NIFTY BANK" if canonical_underlying == "BANKNIFTY" else canonical_underlying)
        )
        candidates: list[Any] = []
        if isinstance(tick, dict):
            candidates.append(tick.get("underlying_spot"))
        latest_ltp = getattr(self, "latest_ltp", None)
        if isinstance(latest_ltp, dict):
            candidates.append(latest_ltp.get(cash_symbol))
            candidates.append(latest_ltp.get(canonical_underlying))
        macro_tracker = getattr(self, "macro_tracker", None)
        if macro_tracker is not None and hasattr(macro_tracker, "get_state"):
            try:
                macro_state = macro_tracker.get_state(now=self._macro_now())
                if isinstance(macro_state, dict):
                    candidates.append((macro_state.get(cash_symbol) or {}).get("level"))
            except Exception:
                pass
        candidates.append(fallback_ltp)
        for val in candidates:
            if isinstance(val, bool) or val is None:
                continue
            try:
                num = float(val)
            except (TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(num) and num > 0.0:
                return num
        return None

    def _build_weekly_parity_pairs(
        self,
        *,
        canonical_underlying: str,
        expiry_iso: str,
        tick_rx: float,
        tick_ex: float,
        spot_ref: float,
        max_quote_age: float,
        pair_limit: int = 3,
    ) -> dict[float, dict[str, dict[str, Any]]]:
        """Build tightest near-ATM matched-clock CE/PE pairs for synthetic_forward."""
        quotes = getattr(self, "option_quotes", None)
        if not isinstance(quotes, dict) or not quotes:
            return {}
        by_strike: dict[float, dict[str, tuple[str, dict[str, Any], float]]] = {}
        for key, raw_q in quotes.items():
            if not isinstance(key, str) or not isinstance(raw_q, dict):
                continue
            q_und_raw = str(
                raw_q.get("underlying") or raw_q.get("option_underlying") or ""
            ).strip().upper()
            q_und = OPTION_INDEX_SYMBOLS.get(q_und_raw, q_und_raw)
            if q_und != canonical_underlying:
                continue
            q_exp = self._parse_expiry_date(raw_q.get("expiry"))
            if q_exp is None or q_exp.isoformat() != expiry_iso:
                continue
            opt_type = str(raw_q.get("option_type", "")).strip().upper()
            if opt_type not in {"CE", "PE"}:
                continue
            try:
                strike = float(raw_q.get("strike"))
            except (TypeError, ValueError, OverflowError):
                continue
            if not math.isfinite(strike) or strike <= 0.0:
                continue

            bid_raw = raw_q.get("bid")
            ask_raw = raw_q.get("ask")
            if (bid_raw is None or ask_raw is None) and isinstance(raw_q.get("depth"), dict):
                buys = raw_q["depth"].get("buy") or []
                sells = raw_q["depth"].get("sell") or []
                if buys and sells and isinstance(buys[0], dict) and isinstance(sells[0], dict):
                    bid_raw = buys[0].get("price")
                    ask_raw = sells[0].get("price")
            try:
                bid = float(bid_raw)
                ask = float(ask_raw)
            except (TypeError, ValueError, OverflowError):
                continue
            if not (math.isfinite(bid) and math.isfinite(ask)) or bid <= 0.0 or ask < bid:
                continue

            q_ts = None
            ref_ts = None
            dom = None
            if tick_rx > 0.0:
                cand_rx = self._epoch(
                    raw_q.get("local_receipt_ts") or raw_q.get("receipt_ts") or raw_q.get("ts")
                )
                if cand_rx > 0.0:
                    q_ts, ref_ts, dom = cand_rx, tick_rx, "rx"
            if q_ts is None and tick_ex > 0.0:
                cand_ex = self._epoch(
                    raw_q.get("exchange_timestamp") or raw_q.get("timestamp") or raw_q.get("ts")
                )
                if cand_ex > 0.0:
                    q_ts, ref_ts, dom = cand_ex, tick_ex, "ex"
            if q_ts is None or ref_ts is None or dom is None:
                continue
            if abs(ref_ts - q_ts) > max_quote_age:
                continue

            q_payload = {"bid": bid, "ask": ask, "ts": q_ts}
            by_strike.setdefault(strike, {})[opt_type] = (dom, q_payload, ask - bid)

        complete: list[tuple[float, float, float, dict[str, dict[str, Any]]]] = []
        for strike, legs in by_strike.items():
            if "CE" not in legs or "PE" not in legs:
                continue
            ce_dom, ce_q, ce_sp = legs["CE"]
            pe_dom, pe_q, pe_sp = legs["PE"]
            if ce_dom != pe_dom:
                continue
            atm_dist = abs(strike - spot_ref) if (math.isfinite(spot_ref) and spot_ref > 0.0) else strike
            complete.append((ce_sp + pe_sp, atm_dist, strike, {"CE": ce_q, "PE": pe_q}))

        complete.sort(key=lambda item: (item[0], item[1]))
        return {strike: pair for _, _, strike, pair in complete[:pair_limit]}

    def _resolve_weekly_forward(
        self,
        *,
        canonical_underlying: str,
        expiry_iso: str,
        tick: dict,
        exchange_epoch: float,
        spot_ltp: float,
        engine: Any,
    ) -> tuple[float | None, str]:
        """Resolve weekly option forward in strict order: F_syn -> F_syn_cached -> cash spot."""
        self._ensure_v2_physics_state()
        health_mon = self.weekly_fwd_health.get(canonical_underlying)
        if health_mon is None:
            health_mon = StreamHealthMonitor()
            self.weekly_fwd_health[canonical_underlying] = health_mon

        tick_rx = self._epoch(tick.get("local_receipt_ts"))
        health_ts = tick_rx if tick_rx > 0.0 else exchange_epoch
        if health_ts > 0.0 and (health_mon._prev_ts is None or health_ts > health_mon._prev_ts):
            health_mon.update(health_ts)

        bound_sec = health_mon.staleness_bound_sec
        engine_max_age = float(getattr(engine, "max_quote_age_seconds", 2.0) or 2.0)
        max_pair_age = min(engine_max_age, bound_sec) if (bound_sec is not None and bound_sec > 0.0) else engine_max_age

        cash_spot = self._resolve_cash_spot(canonical_underlying, tick, spot_ltp)
        spot_ref = cash_spot if cash_spot is not None else spot_ltp
        strike_quotes = self._build_weekly_parity_pairs(
            canonical_underlying=canonical_underlying,
            expiry_iso=expiry_iso,
            tick_rx=tick_rx,
            tick_ex=exchange_epoch,
            spot_ref=spot_ref,
            max_quote_age=max_pair_age,
        )

        ref_tau_ts = exchange_epoch if exchange_epoch > 0.0 else health_ts
        tau_years = (
            self._compute_time_to_expiry_years(expiry_iso, ref_tau_ts)
            if ref_tau_ts > 0.0
            else None
        ) or 0.0
        r_val = float(getattr(engine, "risk_free_rate", RISK_FREE_RATE))
        syn_res = (
            synthetic_forward(strike_quotes, r=r_val, tau_years=tau_years)
            if strike_quotes
            else {"valid": False, "f_syn": None}
        )
        if syn_res.get("valid") and syn_res.get("f_syn") is not None:
            f_val = float(syn_res["f_syn"])
            if math.isfinite(f_val) and f_val > 0.0:
                if health_ts > 0.0:
                    self.weekly_fwd_cache[(canonical_underlying, expiry_iso)] = {
                        "f_syn": f_val,
                        "ts": health_ts,
                    }
                self.weekly_fwd_source_counts["f_syn"] = self.weekly_fwd_source_counts.get("f_syn", 0) + 1
                return f_val, "f_syn"

        cached = self.weekly_fwd_cache.get((canonical_underlying, expiry_iso))
        if cached is not None and bound_sec is not None and health_ts > 0.0:
            age = health_ts - float(cached.get("ts", 0.0))
            if 0.0 <= age <= bound_sec:
                f_cached = float(cached["f_syn"])
                if math.isfinite(f_cached) and f_cached > 0.0:
                    self.weekly_fwd_source_counts["f_syn_cached"] = (
                        self.weekly_fwd_source_counts.get("f_syn_cached", 0) + 1
                    )
                    return f_cached, "f_syn_cached"

        self.weekly_fwd_source_counts["spot_fallback"] = self.weekly_fwd_source_counts.get("spot_fallback", 0) + 1
        logging.info(
            "[Scanner] fwd_source=spot_fallback underlying=%s expiry=%s spot=%s",
            canonical_underlying,
            expiry_iso,
            cash_spot,
        )
        return cash_spot, "spot_fallback"

    def _apply_data_health_gate(self, symbol: str, tick: dict, local_receipt_ts: float) -> bool:
        """Quarantine stream blackouts, freeze rolling estimators, and clear transient diff state."""
        self._ensure_v2_physics_state()
        health_ts = (
            local_receipt_ts
            if local_receipt_ts > 0.0
            else (self._epoch(tick.get("exchange_timestamp")) or self._now())
        )
        mon = self.data_health_monitors.get(symbol)
        if mon is None:
            mon = StreamHealthMonitor()
            self.data_health_monitors[symbol] = mon

        res = mon.update(health_ts)
        reason = res.get("reason")
        if reason == "STREAM_GAP_BLACKOUT":
            self.data_health_quarantined[symbol] = True
            for attr in (
                "prev_depths",
                "latest_mid",
                "latest_volume",
                "latest_microprice",
                "futures_lob_refill_trackers",
            ):
                store = getattr(self, attr, None)
                if isinstance(store, dict):
                    store.pop(symbol, None)
            consec = getattr(self, "consecutive_ofi_hits", None)
            if isinstance(consec, dict):
                consec.pop(symbol, None)
                consec.pop(f"{symbol}_SHORT", None)
            ofi_tracker = getattr(self, "ofi_trackers", {}).get(symbol)
            if ofi_tracker is not None:
                ofi_tracker.prev_buy = {}
                ofi_tracker.prev_sell = {}
            logging.warning(
                "[Scanner] STREAM_GAP_BLACKOUT symbol=%s dt=%.2fs median_dt=%s; estimators frozen",
                symbol,
                float(res.get("dt") or 0.0),
                res.get("median_dt"),
            )
            return False

        if not res.get("valid"):
            return False

        self.data_health_quarantined[symbol] = False
        return True

    def _refresh_option_resolver_if_changed(self) -> bool:
        """Reload a path-backed option master after an atomic daily replacement."""
        resolver = getattr(self, "option_resolver", None)
        source = getattr(resolver, "_source_path", None)
        if resolver is None or not isinstance(source, (str, Path)):
            return True
        try:
            stat = Path(source).stat()
            version = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
        except OSError:
            return getattr(self, "_option_master_version", None) is None
        # ``OptionResolver`` already loaded a present path during scanner
        # startup. Acknowledge that version on the first candidate instead of
        # parsing the 29 MB master again on the latency-critical alert path.
        # A missing-at-boot master has no payload digest and therefore still
        # follows the existing self-healing reload path once it appears.
        if (
            getattr(self, "_option_master_version", None) is None
            and getattr(resolver, "payload_sha256", None) is not None
        ):
            self._option_master_version = version
            return True
        if getattr(self, "_option_master_version", None) == version:
            return True
        try:
            resolver.load_instruments(source)
        except (OSError, ValueError, TypeError) as error:
            logging.warning("[Scanner] Option instrument refresh deferred: %s", error)
            return False
        self._option_master_version = version
        return True

    @classmethod
    def _option_metadata_from_tick(cls, tick: dict) -> dict | None:
        """Extract and normalize ticker-owned option identity metadata."""
        if not isinstance(tick, dict):
            return None
        raw_contract = tick.get("option_contract")
        if isinstance(raw_contract, dict):
            # The nested contract and top-level labels are two copies of the
            # daemon-owned identity.  A disagreement is a rollover/corruption
            # signal; never let the later top-level update mask it.
            for key in (
                "instrument_token", "tradingsymbol", "option_underlying",
                "underlying", "option_type", "instrument_type",
            ):
                if key not in raw_contract or key not in tick:
                    continue
                left = raw_contract[key]
                right = tick[key]
                if key == "instrument_token":
                    try:
                        if isinstance(left, bool) or isinstance(right, bool) or int(left) != int(right):
                            return None
                    except (TypeError, ValueError, OverflowError) as exc:
                        logging.warning("[Scanner] rejected option tick with invalid contract token: %s", exc)
                        return None
                else:
                    if str(left).strip().upper() != str(right).strip().upper():
                        return None
        metadata = dict(raw_contract) if isinstance(raw_contract, dict) else {}
        metadata.update({
            key: tick[key]
            for key in (
                "instrument_token", "tradingsymbol", "option_underlying",
                "underlying", "expiry", "strike", "option_type",
                "lot_size", "tick_size", "instrument_type", "is_option",
            )
            if key in tick
        })

        instrument_type = str(metadata.get("instrument_type", "")).strip().upper()
        option_type = str(metadata.get("option_type", "")).strip().upper()
        if instrument_type in {"CE", "PE"} and not option_type:
            option_type = instrument_type
            instrument_type = "OPT"
            metadata["instrument_type"] = "OPT"
            metadata["option_type"] = option_type
            metadata["is_option"] = True
        if not metadata.get("tradingsymbol") and tick.get("symbol"):
            metadata["tradingsymbol"] = tick.get("symbol")
        if not metadata.get("option_underlying") and metadata.get("underlying"):
            und = str(metadata["underlying"]).strip().upper()
            metadata["option_underlying"] = "NIFTY 50" if und == "NIFTY" else ("NIFTY BANK" if und == "BANKNIFTY" else und)
        if "instrument_token" not in metadata:
            tok_candidate = tick.get("instrument_token") or tick.get("token")
            if tok_candidate is not None:
                metadata["instrument_token"] = tok_candidate

        is_option = (
            bool(metadata.get("is_option"))
            or instrument_type == "OPT"
            or (
                option_type in {"CE", "PE"}
                and ("option_contract" in tick or "option_underlying" in metadata)
            )
        )
        if not is_option:
            return None

        if instrument_type != "OPT" or option_type not in {"CE", "PE"}:
            return None
        symbol = metadata.get("tradingsymbol")
        tick_symbol = tick.get("symbol")
        if (
            not isinstance(symbol, str)
            or not symbol.strip()
            or not isinstance(tick_symbol, str)
            or tick_symbol.strip().upper() != symbol.strip().upper()
        ):
            return None
        symbol = symbol.strip()

        try:
            token_value = metadata.get("instrument_token")
            if isinstance(token_value, bool):
                return None
            token_float = float(token_value)
            if not math.isfinite(token_float) or token_float <= 0.0 or not token_float.is_integer():
                return None
            metadata["instrument_token"] = int(token_float)
        except (TypeError, ValueError, OverflowError) as exc:
            logging.warning("[Scanner] rejected option metadata with invalid token: %s", exc)
            return None

        underlying = metadata.get("option_underlying") or metadata.get("underlying")
        if not isinstance(underlying, str):
            return None
        underlying_norm = underlying.strip().upper()
        if underlying_norm in {"NIFTY", "NIFTY 50"}:
            index_symbol = "NIFTY 50"
            canonical = "NIFTY"
        elif underlying_norm in {"BANKNIFTY", "NIFTY BANK"}:
            index_symbol = "NIFTY BANK"
            canonical = "BANKNIFTY"
        else:
            return None

        raw_underlying = metadata.get("underlying")
        if raw_underlying is not None:
            expected_canonical = canonical
            if (
                not isinstance(raw_underlying, str)
                or raw_underlying.strip().upper() != expected_canonical
            ):
                return None
        expected_prefix = canonical
        if (
            not symbol.upper().startswith(expected_prefix)
            or not symbol.upper().endswith(option_type)
        ):
            return None

        try:
            expiry = datetime.fromisoformat(str(metadata.get("expiry", "")).strip()).date()
            strike = float(metadata.get("strike"))
            lot_size = float(metadata.get("lot_size"))
            tick_size = float(metadata.get("tick_size"))
        except (TypeError, ValueError, OverflowError) as exc:
            logging.warning("[Scanner] rejected option metadata with invalid expiry or pricing fields: %s", exc)
            return None
        if (
            not math.isfinite(strike)
            or strike <= 0.0
            or not math.isfinite(lot_size)
            or lot_size <= 0.0
            or not lot_size.is_integer()
            or not math.isfinite(tick_size)
            or tick_size <= 0.0
        ):
            return None

        metadata.update({
            "is_option": True,
            "instrument_type": "OPT",
            "tradingsymbol": symbol,
            "option_underlying": index_symbol,
            "underlying": canonical,
            "option_type": option_type,
            "expiry": expiry.isoformat(),
            "strike": strike,
            "lot_size": int(lot_size),
            "tick_size": tick_size,
        })
        return metadata

    @staticmethod
    def _is_option_tick(tick: dict) -> bool:
        """Identify an option frame early enough to keep it off execution paths."""
        if not isinstance(tick, dict):
            return False
        if bool(tick.get("is_option")):
            return True
        if str(tick.get("instrument_type", "")).strip().upper() == "OPT":
            return True
        symbol = str(tick.get("symbol", "")).strip().upper()
        return (
            (symbol.startswith("NIFTY") or symbol.startswith("BANKNIFTY"))
            and symbol.endswith(("CE", "PE"))
        )

    @classmethod
    def _option_quote_from_tick(cls, tick: dict) -> dict | None:
        """Build a stable bid/ask/depth/timestamp quote from a live frame."""
        raw_quote = tick.get("option_quote")
        if isinstance(raw_quote, dict):
            quote = cls._clone_option_quote(raw_quote)
            # The ticker's compact option_quote contains the inside market;
            # retain the full contract book from the same raw frame for the
            # Reactor's whole-lot liquidity calculation.
            if "depth" not in quote and isinstance(tick.get("depth"), dict):
                quote["depth"] = cls._clone_depth(tick["depth"])
        elif all(key in tick for key in ("bid", "ask", "bid_qty", "ask_qty")):
            quote = {
                key: tick.get(key)
                for key in ("bid", "ask", "bid_qty", "ask_qty")
            }
        else:
            depth = tick.get("depth")
            bids = depth.get("buy") if isinstance(depth, dict) else None
            asks = depth.get("sell") if isinstance(depth, dict) else None
            if not isinstance(bids, list) or not isinstance(asks, list) or not bids or not asks:
                return None
            bid_level = bids[0] if isinstance(bids[0], dict) else {}
            ask_level = asks[0] if isinstance(asks[0], dict) else {}
            if "price" not in bid_level or "price" not in ask_level:
                return None
            quote = {
                "bid": bid_level.get("price"),
                "ask": ask_level.get("price"),
                "bid_qty": bid_level.get("quantity"),
                "ask_qty": ask_level.get("quantity"),
            }

        if "depth" not in quote and isinstance(tick.get("depth"), dict):
            quote["depth"] = cls._clone_depth(tick["depth"])

        if "timestamp" not in quote and "exchange_timestamp" not in quote:
            exchange_epoch = cls._epoch(tick.get("exchange_timestamp"))
            if exchange_epoch > 0.0:
                quote["timestamp"] = exchange_epoch
        return quote

    def _cache_option_tick(self, tick: dict) -> bool:
        """Retain one option quote without entering the tradeable symbol path."""
        metadata = self._option_metadata_from_tick(tick)
        if metadata is None:
            return False
        quote = self._option_quote_from_tick(tick)
        if quote is None:
            return False

        self._ensure_option_quote_state()
        quote_copy = quote  # Already copy-owned by _option_quote_from_tick
        quote_copy.pop("ema_spread", None)
        metadata_copy = dict(metadata)
        # Keep the quote self-identifying so the shadow engine can reject a
        # cached quote from a prior expiry/strike even if a token or symbol is
        # accidentally reused by an upstream feed.
        for key in (
            "instrument_token", "tradingsymbol", "option_underlying",
            "underlying", "expiry", "strike", "option_type",
            "lot_size", "tick_size",
        ):
            quote_copy[key] = metadata_copy[key]
        if getattr(self, "weekly_fwd_fix_enabled", False):
            rx_epoch = self._epoch(tick.get("local_receipt_ts") or tick.get("receipt_ts"))
            if rx_epoch > 0.0:
                quote_copy.setdefault("local_receipt_ts", rx_epoch)
            ex_epoch = self._epoch(tick.get("exchange_timestamp"))
            if ex_epoch > 0.0:
                quote_copy.setdefault("exchange_timestamp", ex_epoch)
        symbol = metadata_copy["tradingsymbol"]
        try:
            bid = float(quote_copy.get("bid"))
            ask = float(quote_copy.get("ask"))
            spread = ask - bid
        except (TypeError, ValueError, OverflowError):
            spread = float("nan")
        if math.isfinite(spread) and spread > 0.0:
            previous_quote = self.option_quotes.get(symbol)
            try:
                previous_ema = float(previous_quote.get("ema_spread")) if isinstance(previous_quote, dict) else spread
            except (TypeError, ValueError, OverflowError):
                previous_ema = spread
            if not math.isfinite(previous_ema) or previous_ema <= 0.0:
                previous_ema = spread
            quote_copy["ema_spread"] = (
                OPTION_SPREAD_EMA_ALPHA * spread
                + (1.0 - OPTION_SPREAD_EMA_ALPHA) * previous_ema
            )
        token = metadata_copy.get("instrument_token")
        keys: list[Any] = [symbol]
        if token is not None and not isinstance(token, bool):
            keys.append(token)
        for idx, key in enumerate(keys):
            if idx == 0:
                self.option_quotes[key] = quote_copy
                self.option_contracts[key] = metadata_copy
            else:
                self.option_quotes[key] = self._clone_option_quote(quote_copy)
                self.option_contracts[key] = dict(metadata_copy)

        self._ensure_v2_physics_state()
        opt_rx_ts = self._epoch(tick.get("local_receipt_ts") or tick.get("receipt_ts")) or self._now()
        opt_ex_ts = self._epoch(tick.get("exchange_timestamp")) or self._epoch(quote_copy.get("timestamp"))
        try:
            opt_ltp_val = float(tick.get("last_price", 0.0) or 0.0)
        except (TypeError, ValueError, OverflowError):
            opt_ltp_val = None
        try:
            opt_vol_val = float(tick.get("volume_traded", tick.get("volume", 0.0)) or 0.0)
        except (TypeError, ValueError, OverflowError):
            opt_vol_val = None
        opt_scorer = self.option_health_scorers.get(symbol)
        if opt_scorer is None and token is not None and not isinstance(token, bool):
            opt_scorer = self.option_health_scorers.get(token)
        if opt_scorer is None:
            opt_scorer = FeedHealthScorer(is_option=True)
        opt_scorer.update(
            receipt_ts=opt_rx_ts,
            exchange_ts=opt_ex_ts if opt_ex_ts > 0.0 else None,
            depth=quote_copy.get("depth") or tick.get("depth"),
            ltp=opt_ltp_val,
            cumulative_volume=opt_vol_val,
        )
        for key in keys:
            self.option_health_scorers[key] = opt_scorer
        if getattr(self, "entry_engine_mode", EntryMode.OLD) != EntryMode.OLD and getattr(self, "entry_engine_v2", None) is not None:
            try:
                opt_oi_val = float(tick.get("oi", 0.0) or 0.0)
            except (TypeError, ValueError, OverflowError):
                opt_oi_val = 0.0
            self.entry_engine_v2.on_option_tick(
                symbol=symbol,
                ts=opt_rx_ts,
                depth=quote_copy.get("depth") or tick.get("depth"),
                volume_traded=opt_vol_val if opt_vol_val is not None else 0.0,
                oi=opt_oi_val,
            )
        if getattr(self, "shadow_observables_enabled", False) or getattr(self, "step4_shadow_gates_enabled", False):
            opt_ex_ts = self._epoch(tick.get("exchange_timestamp"))
            opt_rx_ts = self._epoch(tick.get("local_receipt_ts")) or self._now()
            opt_ts = opt_ex_ts if opt_ex_ts > 0.0 else opt_rx_ts
            try:
                opt_ltp = float(tick.get("last_price", 0.0))
            except (TypeError, ValueError, OverflowError):
                opt_ltp = None
            spoof_tr = self.shadow_spoof_trackers.setdefault(symbol, SpoofIntegrityTracker())
            spoof_res = spoof_tr.update(tick.get("depth"), ltp=opt_ltp, token=token, ts=opt_ts)
            self.shadow_latest_options[symbol] = {
                "depth": tick.get("depth"),
                "exchange_ts": opt_ex_ts if opt_ex_ts > 0.0 else None,
                "receipt_ts": opt_rx_ts,
                "token": token,
                "ltp": opt_ltp,
                "s_spoof": spoof_res,
                "strike": metadata_copy.get("strike"),
                "expiry": metadata_copy.get("expiry"),
                "option_type": metadata_copy.get("option_type"),
                "underlying": metadata_copy.get("option_underlying") or metadata_copy.get("underlying"),
            }
        return True

    def _cached_option_quote(self, contract) -> dict | None:
        self._ensure_option_quote_state()
        for key in (getattr(contract, "instrument_token", None), getattr(contract, "tradingsymbol", None)):
            if key is None:
                continue
            quote = self.option_quotes.get(key)
            if isinstance(quote, dict):
                return self._clone_option_quote(quote)
        return None

    def _cached_option_execution_depth(self, telemetry) -> dict | None:
        """Return the full contract book bound to a shadow-approved quote."""
        self._ensure_option_quote_state()
        for key in (
            getattr(telemetry, "instrument_token", None),
            getattr(telemetry, "tradingsymbol", None),
        ):
            if key is None:
                continue
            quote = self.option_quotes.get(key)
            if not isinstance(quote, dict):
                continue
            depth = quote.get("depth")
            if isinstance(depth, dict):
                return self._clone_depth(depth)
        return None

    def _maybe_evaluate_option_shadow(
        self,
        symbol: str,
        tick: dict,
        ltp: float,
        *,
        direction: str | None = None,
        underlying_atr: float | None = None,
        candidate: bool = False,
    ):
        """Evaluate one index candidate in the observation-only options lane.

        A legacy enriched replay tick may still provide ``option_quote``
        directly.  Live ticks instead use the scanner cache populated by
        ``_cache_option_tick``.  The engine receives ``None`` for missing
        quote/ATR/contract inputs on a real candidate and therefore emits its
        existing fail-closed telemetry; no option alert or broker call is made.
        """
        if symbol not in OPTION_INDEX_SYMBOLS:
            return None
        engine = getattr(self, "option_shadow_engine", None)
        if engine is None:
            return None

        explicit_direction = direction is not None
        direction = direction or tick.get("option_shadow_direction") or tick.get("direction")
        if isinstance(direction, str):
            direction = direction.strip().upper()
        quote = tick.get("option_quote")
        atr = underlying_atr if underlying_atr is not None else tick.get("underlying_atr")

        exchange_epoch = self._epoch(tick.get("exchange_timestamp"))
        if candidate and exchange_epoch <= 0.0:
            # A candidate must have a trusted exchange clock to compare its
            # cached quote age.  Do not let OptionShadowEngine fall back to the
            # scanner wall clock for an unqualified live candidate.
            return None
        try:
            current_time = datetime.fromtimestamp(exchange_epoch, IST) if exchange_epoch > 0.0 else None
        except (OverflowError, OSError, ValueError) as exc:
            logging.warning("[Scanner] rejected option candidate with invalid exchange timestamp: %s", exc)
            return None
        strike_mode = str(tick.get("option_shadow_strike_mode", "")).strip()
        if not strike_mode:
            try:
                resolver = getattr(self, "option_resolver", None)
                canonical_underlying = OPTION_INDEX_SYMBOLS.get(symbol, symbol)
                eval_time = current_time or datetime.fromtimestamp(self._epoch_now(tick), IST)
                regime_profile = ExpiryRegimeManager.get_regime_profile(
                    eval_time,
                    resolver=resolver,
                    underlying=canonical_underlying,
                )
                strike_mode = getattr(regime_profile, "strike_mode", "ATM")
            except Exception:
                strike_mode = "ATM"

        # Moneyness Search Ladder:
        # A smart institutional options desk evaluates the near-the-money chain spectrum.
        # If the preferred strike mode is unquoted in cache or fails execution gates (e.g. wide spread or shallow depth),
        # evaluate the adjacent liquid strike (e.g. ATM or ITM_1) rather than blinding the desk to a major market move.
        candidate_modes = [strike_mode]
        if candidate and direction in {"BUY", "SELL"}:
            if strike_mode in {"ITM_1", "NTM_GAMMA", "OTM_1"}:
                candidate_modes.append("ATM")

        unique_modes = []
        for m in candidate_modes:
            if m not in unique_modes:
                unique_modes.append(m)

        self.last_weekly_fwd_source = None
        self.last_weekly_fwd_value = None
        weekly_fwd_by_expiry: dict[tuple[str, str], tuple[float | None, str]] = {}

        best_telemetry = None
        first_telemetry = None

        for eval_mode in unique_modes:
            contract = None
            mode_quote = quote
            if direction in {"BUY", "SELL"} and (candidate or not isinstance(quote, dict)):
                resolver = getattr(self, "option_resolver", None)
                pair = None
                if resolver is not None:
                    if self._refresh_option_resolver_if_changed():
                        try:
                            pair = resolver.resolve_contracts(
                                OPTION_INDEX_SYMBOLS[symbol],
                                ltp,
                                current_time=current_time,
                                strike_mode=eval_mode,
                            )
                        except (TypeError, ValueError, OSError, OverflowError, ArithmeticError):
                            pair = None
                if pair is not None:
                    try:
                        contract = pair.call if direction == "BUY" else pair.put
                    except AttributeError:
                        contract = None
                elif resolver is not None:
                    try:
                        opt_underlying = OPTION_INDEX_SYMBOLS.get(symbol, symbol)
                        opt_d = trading_date(current_time)
                        near_exp = resolver.get_nearest_expiry(opt_underlying, current_date=current_time or opt_d)
                        if near_exp:
                            t_atm = resolver.calculate_atm_strike(opt_underlying, ltp)
                            t_interval = resolver.get_strike_interval(opt_underlying)
                            t_type = "CE" if direction == "BUY" else "PE"
                            if eval_mode in {"OTM_1", "NTM_GAMMA"}:
                                t_strike = t_atm + t_interval if t_type == "CE" else t_atm - t_interval
                            elif eval_mode == "ITM_1":
                                t_strike = t_atm - t_interval if t_type == "CE" else t_atm + t_interval
                            else:
                                t_strike = t_atm
                            contract = resolver.resolve_contract(opt_underlying, near_exp, t_strike, t_type)
                    except Exception:
                        contract = None
                if contract is not None and (candidate or not isinstance(quote, dict)):
                    mode_quote = self._cached_option_quote(contract)

            if candidate and direction in {"BUY", "SELL"} and contract is None:
                mode_quote = None

            if not candidate and (
                not explicit_direction
                and not isinstance(tick.get("option_shadow_direction"), str)
            ):
                return None
            if not candidate and (not isinstance(mode_quote, dict) or atr is None):
                return None
            if not isinstance(direction, str):
                return None

            enriched_quote = dict(mode_quote) if isinstance(mode_quote, dict) else None
            if isinstance(enriched_quote, dict) and "timestamp" not in enriched_quote and "exchange_timestamp" not in enriched_quote:
                if exchange_epoch <= 0.0:
                    return None
                enriched_quote["exchange_timestamp"] = exchange_epoch

            vix_val = None
            if hasattr(self, "macro_tracker"):
                try:
                    vix_state = self.macro_tracker.get_state(now=self._macro_now()).get("INDIA VIX", {})
                    vix_val = vix_state.get("level")
                except Exception:
                    vix_val = None
            if vix_val is not None and isinstance(enriched_quote, dict) and "vix" not in enriched_quote:
                enriched_quote["vix"] = vix_val
            weekly_handled = False
            if getattr(self, "weekly_fwd_fix_enabled", False) and isinstance(enriched_quote, dict):
                opt_und_raw = (
                    getattr(contract, "underlying", None)
                    or enriched_quote.get("underlying")
                    or OPTION_INDEX_SYMBOLS.get(symbol, symbol)
                )
                canonical_und = OPTION_INDEX_SYMBOLS.get(
                    str(opt_und_raw).strip().upper(),
                    str(opt_und_raw).strip().upper(),
                )
                is_weekly, opt_exp = self._is_weekly_option_contract(
                    canonical_underlying=canonical_und,
                    contract=contract,
                    quote=enriched_quote,
                    tick=tick,
                )
                if is_weekly and opt_exp is not None:
                    weekly_handled = True
                    exp_iso = opt_exp.isoformat()
                    cache_key = (canonical_und, exp_iso)
                    if cache_key not in weekly_fwd_by_expiry:
                        weekly_fwd_by_expiry[cache_key] = self._resolve_weekly_forward(
                            canonical_underlying=canonical_und,
                            expiry_iso=exp_iso,
                            tick=tick,
                            exchange_epoch=exchange_epoch,
                            spot_ltp=ltp,
                            engine=engine,
                        )
                    resolved_fwd, fwd_source = weekly_fwd_by_expiry[cache_key]
                    self.last_weekly_fwd_source = fwd_source
                    self.last_weekly_fwd_value = resolved_fwd
                    enriched_quote["fwd_source"] = fwd_source
                    if resolved_fwd is not None and math.isfinite(resolved_fwd) and resolved_fwd > 0.0:
                        enriched_quote["future_price"] = resolved_fwd
            if (
                not weekly_handled
                and getattr(self, "step1_bugfix_enabled", False)
                and isinstance(enriched_quote, dict)
                and "future_price" not in enriched_quote
                and str(tick.get("instrument_type", "")).strip().upper() == "FUT"
            ):
                try:
                    fut_px = float(tick.get("last_price", 0.0))
                    if math.isfinite(fut_px) and fut_px > 0.0:
                        enriched_quote["future_price"] = fut_px
                except (TypeError, ValueError, OverflowError):
                    pass

            try:
                telemetry = engine.evaluate_shadow_signal(
                    underlying=symbol,
                    spot_price=ltp,
                    direction=direction,
                    quote=enriched_quote,
                    underlying_atr=atr,
                    current_time=current_time,
                    strike_mode=eval_mode,
                    market_vix=vix_val,
                    contract=contract,
                )
            except (TypeError, ValueError, OverflowError, ArithmeticError) as exc:
                logging.warning("[Scanner] Option shadow evaluation rejected: %s", exc)
                telemetry = None

            if telemetry is not None:
                if first_telemetry is None:
                    first_telemetry = telemetry
                if getattr(telemetry, "verdict", None) == OPTION_SHADOW_APPROVAL_VERDICT:
                    best_telemetry = telemetry
                    break

        telemetry = best_telemetry or first_telemetry
        if telemetry is not None:
            logging.debug(
                "[Scanner] option shadow %s %s verdict=%s rr=%.3f",
                symbol,
                direction,
                getattr(telemetry, "verdict", "UNKNOWN"),
                getattr(telemetry, "net_rr", 0.0),
            )
        return telemetry

    def _emit_option_alert(
        self,
        telemetry,
        *,
        spot_ltp: float,
        spot_depth: dict | None,
        spot_atr: float,
        reason: str,
        audit_fields: dict,
        ofi_z: float = 0.0,
        ofi_invalid: bool = False,
    ) -> bool:
        """Promote a paper-only, shadow-approved telemetry into a ZMQ alert.

        Returns True if an option alert was emitted, False otherwise.
        This helper owns the option gate as a second line of defense.  The
        shadow lane's exact verdict/identity contract is checked here rather
        than trusting a generic ``APPROVED`` label from an arbitrary caller.

        The emitted alert carries ``instrument_type="OPT"`` so the reactor
        routes it through MIS (not CO) and the paper broker resolves F&O
        friction.  The ``symbol`` field is the resolved tradingsymbol
        (e.g. ``NIFTY26OCT24500CE``), not the spot index name.
        """
        if not OPTIONS_TRADING_ENABLED:
            logging.info(
                "[Scanner] option alert blocked: OPTIONS_TRADING_ENABLED=%s",
                OPTIONS_TRADING_ENABLED,
            )
            return False
        if telemetry is None:
            return False
        verdict = getattr(telemetry, "verdict", None)
        if (
            verdict != OPTION_SHADOW_APPROVAL_VERDICT
            or getattr(telemetry, "is_shadow", None) is not True
            or getattr(telemetry, "trade_authorized", None) is not False
        ):
            logging.info(
                "[Scanner] option shadow NOT promoted: %s verdict=%s reason=%s",
                getattr(telemetry, "tradingsymbol", "?"),
                verdict,
                getattr(telemetry, "rejection_reason", None),
            )
            return False

        tradingsymbol = getattr(telemetry, "tradingsymbol", None)
        option_type = str(getattr(telemetry, "option_type", "")).strip().upper()
        underlying = str(getattr(telemetry, "underlying", "")).strip().upper()
        if underlying == "NIFTY 50":
            expected_prefix = "NIFTY"
        elif underlying == "NIFTY BANK":
            expected_prefix = "BANKNIFTY"
        else:
            expected_prefix = underlying
        if (
            not isinstance(tradingsymbol, str)
            or not tradingsymbol.strip()
            or option_type not in {"CE", "PE"}
            or not tradingsymbol.strip().upper().startswith(expected_prefix)
            or not tradingsymbol.strip().upper().endswith(option_type)
            or getattr(telemetry, "contract_action", None) != "BUY"
        ):
            return False

        # Stage 1: Active Diamond Gate (Absorption Risk Wall & Wald SPRT Halt)
        diamond = None
        if hasattr(self, "diamond_engines") and isinstance(self.diamond_engines, dict):
            for k, eng in self.diamond_engines.items():
                if expected_prefix in k or (underlying and underlying in k):
                    diamond = eng
                    break
        if diamond is not None:
            now_ts = self._epoch_now()
            if now_ts < getattr(diamond, "wald_halted_until", 0.0):
                logging.info(
                    "[Scanner] option alert blocked: Diamond WALD_HALT active on %s until %.1f",
                    expected_prefix, diamond.wald_halted_until,
                )
                return False
            last_m = getattr(diamond, "last_metrics", None)
            if last_m is not None and getattr(last_m, "valid", False) and getattr(last_m, "reason", "") == "ABSORPTION_RISK":
                logging.info(
                    "[Scanner] option alert blocked: Diamond ABSORPTION_RISK on %s (score=%.2f, capacity=%.2f)",
                    expected_prefix, getattr(last_m, "absorption_score", 0.0), getattr(last_m, "depth_capacity", 0.0),
                )
                return False

        try:
            token = getattr(telemetry, "instrument_token")
            lot_size = getattr(telemetry, "lot_size")
            strike = float(getattr(telemetry, "strike"))
            worst_case_entry = float(getattr(telemetry, "worst_case_entry"))
            if (
                isinstance(token, bool)
                or int(token) <= 0
                or float(token) != int(token)
                or isinstance(lot_size, bool)
                or int(lot_size) <= 0
                or float(lot_size) != int(lot_size)
                or not math.isfinite(strike)
                or strike <= 0.0
                or not math.isfinite(worst_case_entry)
                or worst_case_entry <= 0.0
            ):
                return False
            datetime.fromisoformat(str(getattr(telemetry, "expiry")).strip())
        except (AttributeError, TypeError, ValueError, OverflowError) as exc:
            logging.warning("[Scanner] rejected option shadow telemetry with invalid execution fields: %s", exc)
            return False

        # Map underlying BUY/SELL to the option contract_action (BUY CE / BUY PE).
        # The reactor always receives direction=BUY for options because we are
        # buying premium (CE for long, PE for short).
        option_direction = "BUY"
        execution_depth = self._cached_option_execution_depth(telemetry)
        if execution_depth is None:
            logging.warning(
                "[Scanner] option alert blocked: no full execution book for %s",
                tradingsymbol,
            )
            return False

        cached_quote = self._cached_option_quote(telemetry)
        ema_spread = cached_quote.get("ema_spread") if isinstance(cached_quote, dict) else None

        # Mod 5: Direction-Aligned OFI Climax Filter (Stop Chasing Tops & Bottoms)
        # Resting ask walls are often phantom spoofing during explosive breakouts; do not veto on KOBP < -0.60.
        # Instead, reject entry at true institutional exhaustion points:
        # - CE (Call) entries: Reject if price is already stretched far ABOVE VWAP (vwap_z_dir > +1.5) with extreme OFI surge (ofi_z >= 3.0z).
        # - PE (Put) entries: Reject if price is already stretched far BELOW VWAP (vwap_z_dir < -1.5) with extreme OFI dump (ofi_z <= -3.0z).
        # Crucial: Never veto mean-reversion bounces (e.g. CE alert when vwap_z_dir < -1.5 with positive OFI surge).
        audit_payload = dict(audit_fields) if isinstance(audit_fields, dict) else {}
        vwap_z_dir = float(audit_payload.get("vwap_z_dir", 0.0) or 0.0)
        is_ce = "CE" in tradingsymbol.upper()
        is_pe = "PE" in tradingsymbol.upper()

        climax_ofi_min = (
            2.0
            if getattr(self, "step2_climax_fix_enabled", False) and self._gate_on("mod5_climax")
            else 3.0
        )
        is_climax_top = is_ce and ofi_z >= climax_ofi_min and vwap_z_dir > 1.5
        is_climax_bottom = is_pe and ofi_z <= -climax_ofi_min and vwap_z_dir > 1.5
        if is_climax_top or is_climax_bottom:
            logging.info(
                "[Scanner] option alert blocked: OFI Climax Exhaustion on %s (OFI=%.2fz, VWAP z_dir=%.2fsigma, CE=%s, PE=%s)",
                tradingsymbol,
                ofi_z,
                vwap_z_dir,
                is_ce,
                is_pe,
            )
            return False

        if getattr(self, "shadow_observables_enabled", False):
            self._record_shadow_alert_observables(
                tradingsymbol=tradingsymbol.strip(),
                expected_prefix=expected_prefix,
                telemetry=telemetry,
                reason=reason,
                ofi_z=ofi_z,
                audit_payload=audit_payload,
            )

        self.sender.send_alert(
            symbol=tradingsymbol.strip(),
            reason=f"OPT:{reason}",
            ltp=getattr(telemetry, "worst_case_entry", spot_ltp),
            direction=option_direction,
            atr=spot_atr,
            # Option-specific fields the reactor/broker need
            instrument_type="OPT",
            instrument_token=getattr(telemetry, "instrument_token", None),
            lot_size=getattr(telemetry, "lot_size", 1),
            option_type=getattr(telemetry, "option_type", None),
            strike=getattr(telemetry, "strike", None),
            expiry=getattr(telemetry, "expiry", None),
            # Quote snapshot for paper broker fill simulation
            quote_bid=getattr(telemetry, "quote_bid", None),
            quote_ask=getattr(telemetry, "quote_ask", None),
            quote_spread=getattr(telemetry, "quote_spread", None),
            ema_spread=ema_spread,
            hawkes_intensity=audit_payload.get("hawkes_intensity"),
            lambda_t=audit_payload.get("hawkes_intensity"),
            # Greeks for downstream risk gates
            delta=getattr(telemetry, "delta", None),
            gamma=getattr(telemetry, "gamma", None),
            theta_per_day=getattr(telemetry, "theta_per_day", None),
            vega_per_pct=getattr(telemetry, "vega_per_pct", None),
            # Sizing already computed by shadow engine
            sizing_lots=getattr(telemetry, "sizing_lots", None),
            contracts=getattr(telemetry, "contracts", None) or getattr(telemetry, "sizing_shares", None),
            contract_units=getattr(telemetry, "contract_units", None) or getattr(telemetry, "contracts", None) or getattr(telemetry, "sizing_shares", None),
            sizing_shares=getattr(telemetry, "sizing_shares", None) or getattr(telemetry, "contracts", None),
            premium_outlay=getattr(telemetry, "premium_outlay", None),
            # Risk/reward provenance
            net_rr=getattr(telemetry, "net_rr", None),
            expected_target_price=getattr(telemetry, "expected_target_price", None),
            expected_stop_price=getattr(telemetry, "expected_stop_price", None),
            max_hold_seconds=getattr(telemetry, "max_hold_seconds", None),
            expiry_regime=getattr(telemetry, "expiry_regime", None),
            statutory_friction=getattr(telemetry, "statutory_friction", None),
            # Risk sizing must use the option book, not the underlying/future
            # book that supplied the OFI evidence. Mixing them can round an
            # otherwise valid option lot down to zero.
            depth=execution_depth,
            # Underlying context stays visible for audit only.
            underlying_spot=spot_ltp,
            underlying_ltp=spot_ltp,
            underlying_vwap=float(audit_payload.get("underlying_vwap") or spot_ltp),
            underlying_depth=spot_depth,
            # Spot OFI provenance — the option alert fires only after the
            # spot OFI trigger has already validated these values.
            ofi_z=ofi_z,
            ofi_invalid=ofi_invalid,
            **{k: v for k, v in audit_payload.items()
               if k not in (
                   "symbol", "reason", "ltp", "direction", "atr",
                   "instrument_type", "instrument_token", "lot_size", "option_type", "strike", "expiry",
                   "quote_bid", "quote_ask", "quote_spread", "ema_spread", "hawkes_intensity", "lambda_t",
                   "delta", "gamma", "theta_per_day", "vega_per_pct",
                   "sizing_lots", "contracts", "contract_units", "sizing_shares", "premium_outlay",
                   "net_rr", "expected_target_price", "expected_stop_price", "max_hold_seconds",
                   "expiry_regime", "statutory_friction", "depth",
                   "underlying_spot", "underlying_ltp", "underlying_vwap", "underlying_depth",
                   "ofi_z", "ofi_invalid", "diamond_microstructure",
               )},
        )
        logging.info(
            "[Scanner] ✅ OPTION ALERT PROMOTED: %s %s rr=%.3f lots=%d",
            tradingsymbol,
            option_direction,
            getattr(telemetry, "net_rr", 0.0),
            getattr(telemetry, "sizing_lots", 0),
        )
        return True

    @staticmethod
    def _index_future_underlying(tick: dict) -> str | None:
        """Return the index only for a self-consistent daemon-labelled future."""
        if not isinstance(tick, dict) or tick.get("is_index_future") is not True:
            return None
        underlying = tick.get("index_underlying")
        if underlying not in OPTION_INDEX_SYMBOLS:
            return None
        expected_underlying = OPTION_INDEX_SYMBOLS[underlying]
        if str(tick.get("instrument_type", "")).strip().upper() != "FUT":
            return None
        symbol = tick.get("symbol")
        tradingsymbol = tick.get("tradingsymbol")
        if (
            not isinstance(symbol, str)
            or not isinstance(tradingsymbol, str)
            or not symbol.strip()
            or symbol.strip().upper() != tradingsymbol.strip().upper()
            or not symbol.strip().upper().startswith(expected_underlying)
            or not symbol.strip().upper().endswith("FUT")
        ):
            return None
        if str(tick.get("underlying", "")).strip().upper() != expected_underlying:
            return None
        try:
            token = tick.get("instrument_token")
            if isinstance(token, bool) or int(token) <= 0 or float(token) != int(token):
                return None
            expiry = datetime.fromisoformat(str(tick.get("expiry", "")).strip())
            if expiry.tzinfo is not None:
                return None
        except (TypeError, ValueError, OverflowError) as exc:
            logging.warning("[Scanner] rejected index-future frame with invalid identity fields: %s", exc)
            return None

        nested = tick.get("index_future_contract")
        if not isinstance(nested, dict):
            return None
        for key in (
            "is_index_future", "instrument_type", "index_underlying",
            "underlying", "tradingsymbol", "instrument_token", "expiry",
        ):
            if key not in nested or key not in tick:
                return None
            left = nested[key]
            right = tick[key]
            if key == "instrument_token":
                try:
                    if isinstance(left, bool) or isinstance(right, bool) or int(left) != int(right):
                        return None
                except (TypeError, ValueError, OverflowError) as exc:
                    logger.debug("Suppressed %s in fallback: %s", type(exc).__name__, exc)
                    return None
            elif str(left).strip().upper() != str(right).strip().upper():
                return None
        return underlying

    @classmethod
    def _is_index_future_symbol_and_metadata(cls, symbol: str, metadata: dict) -> bool:
        """Return True only for verified index futures, excluding cash indices and equities."""
        if not isinstance(symbol, str) or not isinstance(metadata, dict):
            return False
        clean_sym = symbol.strip().upper()
        if clean_sym in OPTION_INDEX_SYMBOLS or clean_sym in ("NIFTY 50", "NIFTY BANK"):
            return False
        inst_type = str(metadata.get("instrument_type", "")).strip().upper()
        if inst_type != "FUT":
            return False
        # The bootstrap metadata has no daemon-labelled ``is_index_future``
        # field. Accept only the two supported monthly index-future symbols;
        # any other verified contract can still lazily initialize after
        # ``_index_future_underlying`` validates its full tick identity.
        return re.fullmatch(r"(?:NIFTY|BANKNIFTY)\d{2}[A-Z]{3}FUT", clean_sym) is not None

    def _evaluate_entry_engine_v2_on_futures_tick(
        self,
        *,
        future_symbol: str,
        index_underlying: str,
        tick: dict,
        depth: dict,
        ltp: float,
        vwap_fut: float,
        cumulative_vol: float,
        atr_fut: float,
        tick_health_ts: float,
        ofi_z: float,
        kobp_fut: float,
    ):
        """Run Phase 2 causal EntryEngineV2 step for NIFTY futures without blocking old path."""
        self._ensure_v2_physics_state()
        if index_underlying not in ("NIFTY", "NIFTY 50"):
            return None
        if getattr(self, "entry_engine_mode", EntryMode.OLD) == EntryMode.OLD:
            return None
        engine = getattr(self, "entry_engine_v2", None)
        if engine is None:
            return None

        exch_ts = self._epoch(tick.get("exchange_timestamp")) or tick_health_ts
        spot_val = float(tick.get("underlying_spot") or 0.0)
        if spot_val <= 0.0:
            spot_val = float(self.latest_ltp.get(index_underlying, ltp) or ltp)

        resolver = getattr(self, "option_resolver", None)
        near_exp = None
        dte_val = None
        if resolver is not None and exch_ts > 0.0:
            try:
                self._refresh_option_resolver_if_changed()
                cur_dt = datetime.fromtimestamp(exch_ts, IST)
                near_exp = resolver.get_nearest_expiry("NIFTY", current_date=cur_dt)
                if near_exp is not None:
                    dte_val = (near_exp - cur_dt.date()).days
            except Exception:
                near_exp = None
                dte_val = None

        def _sym_lookup(side: str, strike: float) -> str | None:
            if resolver is None or near_exp is None:
                return None
            try:
                c = resolver.resolve_contract("NIFTY", near_exp, float(strike), str(side))
                return getattr(c, "tradingsymbol", None) if c is not None else None
            except Exception:
                return None

        def _opt_health(osym: str) -> tuple[float, str]:
            sc = getattr(self, "option_health_scorers", {}).get(osym)
            if sc is None:
                return 0.0, "NO_OPTION_SCORER"
            res = sc.score_at(now_ts=tick_health_ts)
            return float(res.get("score", 0.0) or 0.0), str(res.get("reason") or "UNKNOWN")

        fut_sc = getattr(self, "feed_health_scorers", {}).get(future_symbol)
        fut_h = float(fut_sc.score_at(now_ts=tick_health_ts).get("score", 1.0)) if fut_sc is not None else 1.0
        gap_deg = bool(getattr(self, "ofi_gap_degraded_reason", {}).get(future_symbol))

        rec = engine.on_futures_tick(
            ts=tick_health_ts,
            fut_ltp=ltp,
            depth=depth,
            volume_traded=cumulative_vol,
            vwap_official=vwap_fut,
            spot_ltp=spot_val,
            atr_fut=atr_fut,
            ofi_z=ofi_z,
            kobp_fut=kobp_fut,
            dte=dte_val,
            expiry_date=near_exp,
            fut_health_score=fut_h,
            gap_degraded=gap_deg,
            option_symbol_lookup=_sym_lookup,
            option_health_lookup=_opt_health,
            enforce_cooldown=(self.entry_engine_mode == EntryMode.NEW),
        )
        self._last_entry_v2_record = rec
        return rec

    def _promote_entry_v2_candidate(
        self,
        *,
        rec,
        future_symbol: str,
        index_underlying: str,
        tick: dict,
        future_atr: float,
        future_depth: dict,
        audit_fields: dict,
        ofi_z: float,
        ofi_invalid: bool,
    ) -> bool:
        """Promote an authorized EntryEngineV2 decision through _emit_option_alert cleanly."""
        if rec is None or rec.decision != "ENTER" or not rec.action_direction:
            return False
        if not OPTIONS_TRADING_ENABLED:
            return False
        blocked_time = self._blocked_entry_time_reason(self._epoch(tick.get("exchange_timestamp")) or rec.ts)
        if blocked_time is not None:
            return False
        spot = float(tick.get("underlying_spot") or 0.0)
        fut_ts = self._epoch(tick.get("exchange_timestamp"))
        spot_ts = self._epoch(tick.get("underlying_spot_exchange_timestamp"))
        if spot <= 0.0 or fut_ts <= 0.0 or spot_ts <= 0.0 or abs(fut_ts - spot_ts) > INDEX_FUTURE_SPOT_MAX_AGE_SECONDS:
            return False

        v2_tick = dict(tick)
        if rec.selected_strike_mode:
            v2_tick["option_shadow_strike_mode"] = rec.selected_strike_mode
        telemetry = self._maybe_evaluate_option_shadow(
            index_underlying,
            v2_tick,
            spot,
            direction=rec.action_direction,
            underlying_atr=float(future_atr),
            candidate=True,
        )
        v2_audit = dict(audit_fields or {})
        v2_audit["entry_v2_candidate_type"] = rec.candidate_type
        v2_audit["entry_v2_flow_state"] = rec.current_flow_state
        v2_audit["entry_v2_permission"] = rec.directional_permission
        v2_audit["entry_v2_strike_mode"] = rec.selected_strike_mode
        v2_audit["entry_v2_opp_score"] = (
            rec.opportunity_score.opportunity_remaining_score if rec.opportunity_score else 0.0
        )
        emitted = self._emit_option_alert(
            telemetry,
            spot_ltp=spot,
            spot_depth=future_depth,
            spot_atr=float(future_atr),
            reason=f"ENTRY_V2_{rec.candidate_type}",
            audit_fields=v2_audit,
            ofi_z=ofi_z,
            ofi_invalid=ofi_invalid,
        )
        return emitted

    def _promote_index_future_option_candidate(
        self,
        *,
        future_symbol: str,
        index_underlying: str,
        tick: dict,
        direction: str,
        future_atr: float,
        future_depth: dict,
        reason: str,
        audit_fields: dict,
        ofi_z: float,
        ofi_invalid: bool,
    ) -> bool:
        """Record one machine-readable outcome around future-option evaluation."""
        tick_fields = tick if isinstance(tick, dict) else {}
        event_time_ns = time.time_ns()
        try:
            candidate_ofi_z = float(ofi_z)
        except (TypeError, ValueError, OverflowError):
            candidate_ofi_z = float("nan")
        event = {
            "schema": "option_candidate_decision/v1",
            "event_id": str(uuid.uuid4()),
            "evaluation_start_time_ns": event_time_ns,
            "future_symbol": future_symbol,
            "underlying": index_underlying,
            "direction": direction,
            "signal_reason": reason,
            "ofi_z": candidate_ofi_z if math.isfinite(candidate_ofi_z) else None,
            "ofi_invalid": bool(ofi_invalid),
            "future_exchange_timestamp": self._epoch(
                tick_fields.get("exchange_timestamp")
            ) or None,
            "spot_exchange_timestamp": self._epoch(
                tick_fields.get("underlying_spot_exchange_timestamp")
            ) or None,
            "local_receipt_timestamp": self._epoch(
                tick_fields.get("local_receipt_ts")
            ) or None,
        }
        evaluation_audit = dict(audit_fields) if isinstance(audit_fields, dict) else {}
        evaluation_audit["candidate_event_id"] = event["event_id"]
        promoted = self._evaluate_index_future_option_candidate(
            future_symbol=future_symbol,
            index_underlying=index_underlying,
            tick=tick,
            direction=direction,
            future_atr=future_atr,
            future_depth=future_depth,
            reason=reason,
            audit_fields=evaluation_audit,
            ofi_z=ofi_z,
            ofi_invalid=ofi_invalid,
            decision_event=event,
        )
        event["disposition"] = "ALERT_EMITTED" if promoted else "REJECTED"

        v2_rec = getattr(self, "_last_entry_v2_record", None)
        if getattr(self, "entry_engine_mode", EntryMode.OLD) != EntryMode.OLD and v2_rec is not None:
            v2_agreed = bool(
                (v2_rec.decision == "ENTER") == bool(promoted)
                and (not promoted or v2_rec.action_direction == direction)
            )
            event["entry_v2"] = {
                "decision": v2_rec.decision,
                "action_direction": v2_rec.action_direction,
                "selected_symbol": v2_rec.selected_symbol,
                "selected_strike_mode": v2_rec.selected_strike_mode,
                "candidate_type": v2_rec.candidate_type,
                "current_flow_state": v2_rec.current_flow_state,
                "directional_permission": v2_rec.directional_permission,
                "ce_evidence": v2_rec.ce_evidence,
                "pe_evidence": v2_rec.pe_evidence,
                "opp_score": (
                    v2_rec.opportunity_score.opportunity_remaining_score if v2_rec.opportunity_score else None
                ),
                "rejection_reasons": list(v2_rec.rejection_reasons),
                "old_agreed": v2_agreed,
            }
            if not promoted and event.get("rejection_stage") in (
                "CLIMAX_EXHAUSTION_STALL_VETO",
                "Q8_VWAP_STRETCH_VETO",
                "KOBP_CLIMAX_QUEUE_TRAP_VETO",
                "OPTION_L1_ASK_WALL_VETO",
                "REJECTED_WASSERSTEIN_CHOP_REGIME",
                "KOBP_ABSORPTION_WALL_VETO",
            ):
                if getattr(self, "entry_engine_v2", None) is not None:
                    self.entry_engine_v2.note_old_signal_extension_veto(direction)

        event = {
            key: value if not isinstance(value, float) or math.isfinite(value) else None
            for key, value in event.items()
        }
        logger.info(
            "OPTION_CANDIDATE_DECISION %s",
            json.dumps(event, sort_keys=True, separators=(",", ":"), allow_nan=False),
        )
        return promoted

    def _evaluate_index_future_option_candidate(
        self,
        *,
        future_symbol: str,
        index_underlying: str,
        tick: dict,
        direction: str,
        future_atr: float,
        future_depth: dict,
        reason: str,
        audit_fields: dict,
        ofi_z: float,
        ofi_invalid: bool,
        decision_event: dict,
    ) -> bool:
        """Evaluate an L2 future OFI candidate as an option, never as a future order."""
        def reject(stage: str, detail: str | None = None) -> bool:
            decision_event["rejection_stage"] = stage
            if detail:
                decision_event["rejection_detail"] = detail
            return False

        if (
            not isinstance(tick, dict)
            or self._index_future_underlying(tick) != index_underlying
            or tick.get("symbol") != future_symbol
        ):
            return reject("INVALID_FUTURE_IDENTITY")
        try:
            spot = float(tick.get("underlying_spot"))
            future_ts = self._epoch(tick.get("exchange_timestamp"))
            spot_ts = self._epoch(tick.get("underlying_spot_exchange_timestamp"))
            atr = float(future_atr)
        except (TypeError, ValueError, OverflowError) as exc:
            logging.debug("Failed parsing future spot/timestamp/atr: %s", exc)
            return reject("INVALID_FUTURE_INPUTS")
        if (
            not all(math.isfinite(value) and value > 0.0 for value in (
                spot, future_ts, spot_ts, atr,
            ))
            or abs(future_ts - spot_ts) > INDEX_FUTURE_SPOT_MAX_AGE_SECONDS
        ):
            logging.info(
                "[Scanner] index-future option candidate rejected: stale/malformed spot %s -> %s",
                future_symbol,
                index_underlying,
            )
            return reject("INVALID_OR_STALE_SPOT")

        # ``local_receipt_ts`` is a host clock, whereas the two timestamps
        # above are exchange observations.  The clocks are not synchronized,
        # so comparing them would reject valid live frames when the host clock
        # is fractionally behind the exchange clock.  Freshness is determined
        # solely by the two comparable exchange timestamps.

        try:
            expiry = datetime.fromisoformat(str(tick.get("expiry", "")).strip()).date()
            future_date = datetime.fromtimestamp(future_ts, IST).date()
        except (TypeError, ValueError, OverflowError, OSError) as exc:
            logging.warning("[Scanner] rejected index-future candidate with invalid expiry: %s", exc)
            return reject("INVALID_FUTURE_EXPIRY")
        if expiry < future_date:
            logging.info(
                "[Scanner] index-future option candidate rejected: expired source %s",
                future_symbol,
            )
            return reject("EXPIRED_FUTURE")

        telemetry = self._maybe_evaluate_option_shadow(
            index_underlying,
            tick,
            spot,
            direction=direction,
            underlying_atr=atr,
            candidate=True,
        )
        if telemetry is not None:
            decision_event.update({
                "option_symbol": getattr(telemetry, "tradingsymbol", None),
                "option_type": getattr(telemetry, "option_type", None),
                "option_expiry": getattr(telemetry, "expiry", None),
                "option_strike": getattr(telemetry, "strike", None),
                "option_shadow_verdict": getattr(telemetry, "verdict", None),
                "option_shadow_rejection": getattr(telemetry, "rejection_reason", None),
                "option_quote_bid": getattr(telemetry, "quote_bid", None),
                "option_quote_ask": getattr(telemetry, "quote_ask", None),
                "option_net_rr": getattr(telemetry, "net_rr", None),
                "option_delta": getattr(telemetry, "delta", None),
            })
        if getattr(self, "last_weekly_fwd_source", None) is not None:
            decision_event["fwd_source"] = self.last_weekly_fwd_source

        fltp_obs = float(tick.get("last_price", tick.get("ltp", spot)))
        official_vwap_obs = float(tick.get("average_price") or tick.get("average_traded_price") or tick.get("vwap") or 0.0)
        tracker_vwap_obs = getattr(getattr(self, "vwap_trackers", {}).get(future_symbol), "vwap", 0.0)
        vwap_obs = official_vwap_obs if official_vwap_obs > 0.0 else (tracker_vwap_obs if tracker_vwap_obs > 0.0 else fltp_obs)
        delta_obs = float(getattr(telemetry, "delta", 0.50) or 0.50) if telemetry is not None else (0.50 if direction == "BUY" else -0.50)
        vg_obs = getattr(self, "vwap_stretch_guards", {}).get(index_underlying) if isinstance(getattr(self, "vwap_stretch_guards", None), dict) else None
        z_dir_obs = None
        if vg_obs is not None and getattr(vg_obs, "initialized", False):
            _, _, z_dir_obs, _, _ = vg_obs.evaluate_current(
                p_fut=fltp_obs,
                vwap_fut=vwap_obs,
                atr_fut=atr,
                delta_opt=delta_obs,
                psi_entry=0.50,
            )
            decision_event.setdefault("vwap_z_dir", z_dir_obs)
        self._attach_candidate_timing_features(
            decision_event=decision_event,
            option_audit=None,
            future_symbol=future_symbol,
            future_ts=future_ts,
            fltp=fltp_obs,
            direction=direction,
            vwap_fut=vwap_obs,
            z_dir=z_dir_obs,
            tick=tick,
        )

        self._ensure_v2_physics_state()
        health_eval_ts = self._epoch(tick.get("local_receipt_ts")) or future_ts
        degraded_reason = self.ofi_gap_degraded_reason.get(future_symbol, "")
        if degraded_reason:
            decision_event["ofi_gap_degraded_reason"] = degraded_reason
            if getattr(self, "graduated_gap_recovery_enabled", False):
                logging.info(
                    "[Scanner] REJECTED_OFI_GAP_DEGRADED sym=%s reason=%s",
                    future_symbol,
                    degraded_reason,
                )
                return reject("REJECTED_OFI_GAP_DEGRADED", degraded_reason)

        fut_scorer = self.feed_health_scorers.get(future_symbol)
        if fut_scorer is not None:
            fut_health = fut_scorer.score_at(now_ts=health_eval_ts)
        else:
            tmp_fut_scorer = FeedHealthScorer(is_option=False)
            fut_health = tmp_fut_scorer.update(
                receipt_ts=health_eval_ts,
                exchange_ts=future_ts,
                depth=future_depth,
                ltp=fltp_obs,
                cumulative_volume=tick.get("volume_traded", tick.get("volume")),
            )
        decision_event["futures_data_health_score"] = fut_health["score"]
        decision_event["futures_data_health_reason"] = fut_health["reason"]

        if getattr(self, "data_health_score_gate_enabled", False) and float(fut_health["score"]) < 0.7:
            logging.info(
                "[Scanner] REJECTED_DATA_HEALTH_FUTURES sym=%s score=%.3f (<0.7) reason=%s",
                future_symbol,
                fut_health["score"],
                fut_health["reason"],
            )
            return reject(
                "REJECTED_DATA_HEALTH_FUTURES",
                f"score={fut_health['score']:.3f} reason={fut_health['reason']}",
            )

        opt_sym_h = getattr(telemetry, "tradingsymbol", None) if telemetry is not None else None
        opt_tok_h = getattr(telemetry, "instrument_token", None) if telemetry is not None else None
        opt_scorer = None
        if opt_sym_h:
            opt_scorer = self.option_health_scorers.get(opt_sym_h)
        if opt_scorer is None and opt_tok_h is not None and not isinstance(opt_tok_h, bool):
            opt_scorer = self.option_health_scorers.get(opt_tok_h)
        if opt_scorer is not None:
            opt_health = opt_scorer.score_at(now_ts=health_eval_ts)
        elif telemetry is not None and opt_sym_h:
            cached_q = (getattr(self, "option_quotes", None) or {}).get(opt_sym_h) or (
                (getattr(self, "option_quotes", None) or {}).get(opt_tok_h) if opt_tok_h is not None else None
            )
            if isinstance(cached_q, dict) and isinstance(cached_q.get("depth"), dict):
                tmp_opt_scorer = FeedHealthScorer(is_option=True)
                q_rx = self._epoch(cached_q.get("local_receipt_ts") or cached_q.get("timestamp")) or health_eval_ts
                q_ex = self._epoch(cached_q.get("exchange_timestamp") or cached_q.get("timestamp")) or None
                opt_health = tmp_opt_scorer.update(
                    receipt_ts=q_rx,
                    exchange_ts=q_ex,
                    depth=cached_q.get("depth"),
                    ltp=getattr(telemetry, "quote_ask", None),
                )
                opt_health = tmp_opt_scorer.score_at(now_ts=health_eval_ts)
            else:
                opt_health = {"score": 0.0, "reason": "NO_OPTION_SNAPSHOTS"}
        else:
            opt_health = {"score": 0.0, "reason": "NO_OPTION_SNAPSHOTS"}
        decision_event["option_data_health_score"] = opt_health["score"]
        decision_event["option_data_health_reason"] = opt_health["reason"]

        if (
            telemetry is None
            or getattr(telemetry, "verdict", None) != OPTION_SHADOW_APPROVAL_VERDICT
            or getattr(telemetry, "is_shadow", None) is not True
            or getattr(telemetry, "trade_authorized", None) is not False
        ):
            logging.info(
                "[Scanner] index-future option candidate rejected before Q4: "
                "shadow quote/contract not approved (verdict=%s)",
                getattr(telemetry, "verdict", None),
            )
            return reject(
                "OPTION_SHADOW_NOT_APPROVED",
                str(
                    getattr(telemetry, "rejection_reason", None)
                    or getattr(telemetry, "verdict", None)
                    or "NO_TELEMETRY"
                ),
            )

        if getattr(self, "data_health_score_gate_enabled", False) and float(opt_health["score"]) < 0.6:
            logging.info(
                "[Scanner] REJECTED_DATA_HEALTH_OPTION sym=%s score=%.3f (<0.6) reason=%s",
                opt_sym_h,
                opt_health["score"],
                opt_health["reason"],
            )
            return reject(
                "REJECTED_DATA_HEALTH_OPTION",
                f"sym={opt_sym_h} score={opt_health['score']:.3f} reason={opt_health['reason']}",
            )
        try:
            option_future_skew = float(getattr(telemetry, "quote_age_seconds"))
        except (TypeError, ValueError, OverflowError):
            option_future_skew = float("nan")
        decision_event["option_future_skew"] = option_future_skew
        max_option_skew = getattr(
            getattr(self, "option_shadow_engine", None),
            "max_quote_age_seconds",
            INDEX_FUTURE_OPTION_MAX_SKEW_SECONDS,
        )
        if getattr(self, "step4_shadow_gates_enabled", False) and self._gate_on("s4_quote_age"):
            max_option_skew = min(float(max_option_skew), 0.5)
        if (
            not math.isfinite(option_future_skew)
            or option_future_skew < 0.0
            or option_future_skew > max_option_skew
        ):
            logging.info(
                "[Scanner] index-future option candidate rejected before Q4: "
                "option/future exchange-time skew %.3fs exceeds %.3fs",
                option_future_skew,
                max_option_skew,
            )
            return reject("OPTION_FUTURE_TIME_SKEW")
        if not OPTIONS_TRADING_ENABLED:
            return reject("OPTIONS_TRADING_DISABLED")
        blocked_time_reason = self._blocked_entry_time_reason(future_ts)
        if blocked_time_reason is not None:
            logging.info(
                "[Scanner] index-future option candidate shadow-vetoed: %s (ts=%.0f)",
                blocked_time_reason,
                future_ts,
            )
            self._record_shadow_veto(stage=blocked_time_reason, decision_event=decision_event)
            return reject(blocked_time_reason)
        if index_underlying in ("NIFTY BANK", "BANKNIFTY") and self._is_banknifty_paused_50k():
            logging.info(
                "[Scanner] index-future option candidate shadow-recorded & paused: BANKNIFTY_DISABLED_50K_RISK_PROFILE (%s %s)",
                index_underlying,
                direction,
            )
            self._record_shadow_veto(
                stage="BANKNIFTY_DISABLED_50K_RISK_PROFILE",
                decision_event=decision_event,
            )
            return reject(
                "BANKNIFTY_DISABLED_50K_RISK_PROFILE",
                "BANKNIFTY paused under 50k capital / 2.5k loss-cap profile (shadow recorded)",
            )
        option_audit = dict(audit_fields)
        option_audit.update(
            {
                "candidate_event_id": decision_event.get("event_id", ""),
                "signal_source": "INDEX_FUTURE_L2",
                "signal_source_symbol": future_symbol,
                "signal_source_underlying": index_underlying,
                "underlying_spot_exchange_timestamp": spot_ts,
            }
        )
        if decision_event.get("fwd_source") is not None:
            option_audit["fwd_source"] = decision_event["fwd_source"]
        fltp = float(tick.get("last_price", tick.get("ltp", spot)))
        fv_cum = float(tick.get("volume", tick.get("volume_traded", 0.0)))
        official_vwap = float(tick.get("average_price") or tick.get("average_traded_price") or tick.get("vwap") or 0.0)
        tracker_vwap = getattr(getattr(self, "vwap_trackers", {}).get(future_symbol), "vwap", 0.0)
        vwap_fut = official_vwap if official_vwap > 0.0 else (tracker_vwap if tracker_vwap > 0.0 else fltp)

        # Pre-Trade Kinetic Order Book Pressure (KOBP) Absorption Wall Veto
        fb_p, fb_q, fa_p, fa_q = self._extract_depth_levels(future_depth)
        if fb_q and fa_q:
            sum_bid = sum(fb_q)
            sum_ask = sum(fa_q)
            total_q = sum_bid + sum_ask
            if total_q > 0.0:
                kobp = (sum_bid - sum_ask) / total_q
                option_audit["kobp_future"] = round(kobp, 3)
                decision_event["kobp_future"] = kobp
                from src.core.config import FUTURES_HOSTILE_WALL_KOBP, FUTURES_ICEBERG_RELOAD_THRESHOLD
                if direction == "BUY" and kobp < -FUTURES_HOSTILE_WALL_KOBP:
                    logging.info(
                        "[Scanner] KOBP pre-trade absorption veto: BUY into ask wall (KOBP=%.3f < -%.2f, bid=%d, ask=%d)",
                        kobp, FUTURES_HOSTILE_WALL_KOBP, sum_bid, sum_ask
                    )
                    return reject("KOBP_ABSORPTION_WALL_VETO", f"Adverse ask wall KOBP={kobp:.2f}")
                elif direction == "SELL" and kobp > FUTURES_HOSTILE_WALL_KOBP:
                    logging.info(
                        "[Scanner] KOBP pre-trade absorption veto: SELL into bid wall (KOBP=%.3f > +%.2f, bid=%d, ask=%d)",
                        kobp, FUTURES_HOSTILE_WALL_KOBP, sum_bid, sum_ask
                    )
                    return reject("KOBP_ABSORPTION_WALL_VETO", f"Adverse bid wall KOBP={kobp:.2f}")
                if getattr(self, "step2_climax_fix_enabled", False) and self._gate_on("fut_crowded_kobp"):
                    kobp_dir = kobp if direction == "BUY" else -kobp
                    if kobp_dir > 0.60:
                        logging.info(
                            "[Scanner] Futures crowded-book veto: KOBP_dir=%.3f > 0.60 (%s %s)",
                            kobp_dir, index_underlying, direction,
                        )
                        return reject("FUTURES_CROWDED_BOOK_VETO", f"Crowded futures stack KOBP_dir={kobp_dir:.2f}")

                # Futures LOB Passive Replenishment & Iceberg Reload Gate
                refill_state = getattr(self, "futures_lob_refill_trackers", {}).get(future_symbol, {})
                rho_ask_val = refill_state.get("ema_refill_ask", 0.0)
                rho_bid_val = refill_state.get("ema_refill_bid", 0.0)
                option_audit["futures_rho_ask"] = round(rho_ask_val, 3)
                option_audit["futures_rho_bid"] = round(rho_bid_val, 3)
                decision_event["futures_rho_ask"] = rho_ask_val
                decision_event["futures_rho_bid"] = rho_bid_val

                if direction == "BUY" and rho_ask_val >= FUTURES_ICEBERG_RELOAD_THRESHOLD:
                    logging.info(
                        "[Scanner] Futures ask iceberg absorption veto: BUY into reload (rho_ask=%.3f >= %.2f)",
                        rho_ask_val, FUTURES_ICEBERG_RELOAD_THRESHOLD
                    )
                    return reject("FUTURES_ICEBERG_ABSORPTION_VETO", f"Ask iceberg reload rho={rho_ask_val:.2f}")
                elif direction == "SELL" and rho_bid_val >= FUTURES_ICEBERG_RELOAD_THRESHOLD:
                    logging.info(
                        "[Scanner] Futures bid iceberg absorption veto: SELL into reload (rho_bid=%.3f >= %.2f)",
                        rho_bid_val, FUTURES_ICEBERG_RELOAD_THRESHOLD
                    )
                    return reject("FUTURES_ICEBERG_ABSORPTION_VETO", f"Bid iceberg reload rho={rho_bid_val:.2f}")

                # Underlying Index Macro Momentum Alignment Guard (bypassed when live book pressure confirms turn)
                if hasattr(self, "macro_tracker"):
                    m_state = self.macro_tracker.get_state(now=self._macro_now())
                    u_info = m_state.get(index_underlying, {})
                    u_delta = u_info.get("delta_5m")
                    if u_delta is not None:
                        _kt = getattr(self, "kobp_trackers", {}).get(future_symbol)
                        _ema_k = getattr(_kt, "ema_net_kobp", kobp) if _kt is not None and getattr(_kt, "is_initialized", False) else kobp
                        if direction == "BUY" and u_delta < -0.20 and max(kobp, float(_ema_k)) < 0.05:
                            logging.info(
                                "[Scanner] Underlying %s adverse 5m momentum veto: BUY into drop (delta_5m=%.2f%% < -0.20%%, KOBP=%.2f)",
                                index_underlying, u_delta, kobp
                            )
                            return reject("ADVERSE_UNDERLYING_MOMENTUM_VETO", f"{index_underlying} delta_5m={u_delta:.2f}%")
                        elif direction == "SELL" and u_delta > 0.20 and min(kobp, float(_ema_k)) > -0.05:
                            logging.info(
                                "[Scanner] Underlying %s adverse 5m momentum veto: SELL into rally (delta_5m=%.2f%% > +0.20%%, KOBP=%.2f)",
                                index_underlying, u_delta, kobp
                            )
                            return reject("ADVERSE_UNDERLYING_MOMENTUM_VETO", f"{index_underlying} delta_5m={u_delta:.2f}%")

                # Overcrowded retail queue climax trap veto: At high-tick extension (> 2.0 ATR / 22 pts from VWAP),
                # KOBP > +0.70 represents retail FOMO queue stacking where institutional smart money absorbs via icebergs.
                min_climax_stretch = max(2.0 * atr, 22.0 if index_underlying == "NIFTY 50" else 55.0)
                if direction == "BUY" and kobp > 0.70 and (fltp - vwap_fut) > min_climax_stretch and fltp > vwap_fut:
                    logging.info(
                        "[Scanner] KOBP climax queue trap veto: BUY into overcrowded queue (KOBP=%.3f > 0.70 at stretch %.1f > %.1f pts)",
                        kobp, fltp - vwap_fut, min_climax_stretch
                    )
                    return reject("KOBP_CLIMAX_QUEUE_TRAP_VETO", f"Overcrowded retail queue KOBP={kobp:.2f} at climax extension {fltp - vwap_fut:.1f}")
                elif direction == "SELL" and kobp < -0.70 and (vwap_fut - fltp) > min_climax_stretch and fltp < vwap_fut:
                    logging.info(
                        "[Scanner] KOBP climax queue trap veto: SELL into overcrowded queue (KOBP=%.3f < -0.70 at stretch %.1f > %.1f pts)",
                        kobp, vwap_fut - fltp, min_climax_stretch
                    )
                    return reject("KOBP_CLIMAX_QUEUE_TRAP_VETO", f"Overcrowded retail queue KOBP={kobp:.2f} at climax extension {vwap_fut - fltp:.1f}")

                # Climax exhaustion stall veto: When price is extended > 2.0 ATR from VWAP,
                # book pressure must actively support continuation (kobp >= 0.05 for BUY, kobp <= -0.05 for SELL).
                # If book pressure stalls (kobp < 0.05 for BUY or kobp > -0.05 for SELL) at climax extension,
                # it signals momentum depletion and imminent mean reversion.
                if direction == "BUY" and (fltp - vwap_fut) > min_climax_stretch and fltp > vwap_fut and kobp < 0.05:
                    logging.info(
                        "[Scanner] Climax exhaustion stall veto: BUY at climax extension %.1f > %.1f pts with depleted book pressure (KOBP=%.3f < 0.05)",
                        fltp - vwap_fut, min_climax_stretch, kobp
                    )
                    return reject("CLIMAX_EXHAUSTION_STALL_VETO", f"Depleted book pressure KOBP={kobp:.3f} at climax extension {fltp - vwap_fut:.1f}")
                elif direction == "SELL" and (vwap_fut - fltp) > min_climax_stretch and fltp < vwap_fut and kobp > -0.05:
                    logging.info(
                        "[Scanner] Climax exhaustion stall veto: SELL at climax extension %.1f > %.1f pts with depleted book pressure (KOBP=%.3f > -0.05)",
                        vwap_fut - fltp, min_climax_stretch, kobp
                    )
                    return reject("CLIMAX_EXHAUSTION_STALL_VETO", f"Depleted book pressure KOBP={kobp:.3f} at climax extension {vwap_fut - fltp:.1f}")

        # Active Diamond Gate Upstream (Absorption Risk Wall & Wald SPRT Halt)
        diamond = None
        if hasattr(self, "diamond_engines") and isinstance(self.diamond_engines, dict):
            for k, eng in self.diamond_engines.items():
                if future_symbol in k or index_underlying in k:
                    diamond = eng
                    break
        if diamond is not None:
            now_ts = self._epoch_now(tick)
            if now_ts < getattr(diamond, "wald_halted_until", 0.0):
                logging.info(
                    "[Scanner] index-future option candidate rejected: Diamond WALD_HALT active until %.1f",
                    diamond.wald_halted_until,
                )
                return reject("DIAMOND_WALD_HALT", f"halted until {diamond.wald_halted_until:.1f}")
            last_m = getattr(diamond, "last_metrics", None)
            if last_m is not None and getattr(last_m, "valid", False) and getattr(last_m, "reason", "") == "ABSORPTION_RISK":
                logging.info(
                    "[Scanner] index-future option candidate rejected: Diamond ABSORPTION_RISK (score=%.2f, capacity=%.2f)",
                    getattr(last_m, "absorption_score", 0.0), getattr(last_m, "depth_capacity", 0.0),
                )
                return reject("DIAMOND_ABSORPTION_RISK", f"score={getattr(last_m, 'absorption_score', 0.0):.2f}")

        opt_depth = self._cached_option_execution_depth(telemetry)
        ob_p, ob_q, oa_p, oa_q = self._extract_depth_levels(opt_depth)
        if ob_q and oa_q:
            b0_q = float(ob_q[0])
            a0_q = float(oa_q[0])
            if (b0_q + a0_q) > 0.0:
                opt_l1_imb = (b0_q - a0_q) / (b0_q + a0_q)
                option_audit["opt_l1_imb"] = round(opt_l1_imb, 4)
                decision_event["opt_l1_imb"] = opt_l1_imb
                if getattr(self, "step2_climax_fix_enabled", False) and self._gate_on("opt_l1_ask") and opt_l1_imb < 0.0:
                    logging.info(
                        "[Scanner] Option L1 ask-wall veto: opt_l1_imb=%.3f < 0.0 (bid0=%.0f, ask0=%.0f)",
                        opt_l1_imb, b0_q, a0_q,
                    )
                    return reject("OPTION_L1_ASK_WALL_VETO", f"Adverse option L1 ask dominance {opt_l1_imb:.3f}")
                if getattr(self, "step4_shadow_gates_enabled", False) and self._gate_on("s4_opt_l1_bid_spoof") and opt_l1_imb > 0.60:
                    logging.info(
                        "[Scanner] Option L1 bid-spoof veto: opt_l1_imb=%.3f > 0.60 (bid0=%.0f, ask0=%.0f)",
                        opt_l1_imb, b0_q, a0_q,
                    )
                    return reject("OPTION_L1_BID_SPOOF_VETO", f"Skewed option L1 bid wall {opt_l1_imb:.3f}")
            sum_ob = sum(ob_q)
            sum_oa = sum(oa_q)
            total_oq = sum_ob + sum_oa
            if total_oq > 0.0:
                kobp_opt = (sum_ob - sum_oa) / total_oq
                option_audit["kobp_option"] = round(kobp_opt, 3)
                decision_event["kobp_option"] = kobp_opt
                if kobp_opt < OPTION_BOOK_ABSORPTION_WALL_KOBP:
                    logging.info(
                        "[Scanner] Option LOB adverse absorption veto: KOBP_opt=%.3f < %.2f (sum_bid=%.0f, sum_ask=%.0f)",
                        kobp_opt, OPTION_BOOK_ABSORPTION_WALL_KOBP, sum_ob, sum_oa
                    )
                    return reject("KOBP_OPTION_ABSORPTION_VETO", f"Adverse option ask wall KOBP={kobp_opt:.2f}")

        if getattr(self, "step4_shadow_gates_enabled", False) and self._gate_on("s4_spoof_integrity"):
            opt_sym_s4 = str(getattr(telemetry, "tradingsymbol", "") or "").strip()
            opt_sh_info = getattr(self, "shadow_latest_options", {}).get(opt_sym_s4) or {}
            s_spoof_opt_val = (opt_sh_info.get("s_spoof") or {}).get("s_spoof")
            if isinstance(s_spoof_opt_val, (int, float)) and math.isfinite(float(s_spoof_opt_val)):
                s_spoof_opt_val = float(s_spoof_opt_val)
                option_audit["s_spoof_opt"] = round(s_spoof_opt_val, 4)
                decision_event["s_spoof_opt"] = s_spoof_opt_val
                if s_spoof_opt_val < 0.20:
                    logging.info(
                        "[Scanner] Option L2-L5 spoof integrity veto on %s: s_spoof_opt=%.3f < 0.20",
                        opt_sym_s4, s_spoof_opt_val,
                    )
                    return reject("OPTION_SPOOF_INTEGRITY_VETO", f"s_spoof_opt={s_spoof_opt_val:.3f} < 0.20")

        if getattr(self, "step3_cost_hurdle_enabled", False):
            entry_px = float(getattr(telemetry, "worst_case_entry", 0.0) or 0.0)
            opt_spread = float(getattr(telemetry, "quote_spread", 0.0) or 0.0)
            qty_opt = int(getattr(telemetry, "sizing_shares", 0) or getattr(telemetry, "lot_size", 0) or 0)
            delta_abs = abs(float(getattr(telemetry, "delta", 0.5) or 0.5))
            theta_day = abs(float(getattr(telemetry, "theta_per_day", 0.0) or 0.0))
            micro_tracker = getattr(self, "micro_atr", {}).get(future_symbol)
            realized_atr = float(getattr(micro_tracker, "atr", 0.0) or 0.0)
            eff_atr = realized_atr if (math.isfinite(realized_atr) and realized_atr > 0.0) else atr
            if entry_px > 0.0 and qty_opt > 0 and eff_atr > 0.0:
                from src.math.trading_calcy import TradingCalcy
                rt_fees = TradingCalcy.calculate_fo_stt_and_friction(
                    entry_price=entry_px,
                    exit_price=entry_px,
                    qty=qty_opt,
                    instrument_type="OPT",
                    direction="BUY",
                )["total_friction"]
                be_opt_pts = opt_spread + (rt_fees / float(qty_opt)) + (theta_day / 375.0)
                be_idx_pts = be_opt_pts / max(delta_abs, 0.05)
                be_idx_over_atr = be_idx_pts / eff_atr
                option_audit["be_idx_pts"] = round(be_idx_pts, 3)
                option_audit["be_idx_over_atr"] = round(be_idx_over_atr, 4)
                decision_event["be_idx_pts"] = be_idx_pts
                decision_event["be_idx_over_atr"] = be_idx_over_atr
                if be_idx_over_atr > 0.65:
                    logging.info(
                        "[Scanner] Break-even hurdle/ATR veto: be_idx_over_atr=%.3f > 0.65 (be=%.2f, atr=%.2f)",
                        be_idx_over_atr, be_idx_pts, eff_atr,
                    )
                    return reject("BE_COST_ATR_HURDLE_VETO", f"be_idx_over_atr={be_idx_over_atr:.3f} > 0.65")

        # Q4 Dual-Book Decoupling & Lead-Lag Transmission Invariant
        lead_lag_guards = getattr(self, "dual_book_guards", None)
        guard = lead_lag_guards.get(index_underlying) if isinstance(lead_lag_guards, dict) else None
        if guard is not None:
            fltp = float(tick.get("last_price", tick.get("ltp", spot)))
            fv_cum = float(tick.get("volume", tick.get("volume_traded", 0.0)))
            oltp = float(getattr(telemetry, "worst_case_entry", 0.0) or 0.0)
            ov_cum = float(tick.get("option_volume", 0.0) or 0.0)
            delta_opt = float(getattr(telemetry, "delta", 0.50) or 0.50)


            can_fire, psi_entry, z_ofi_calc, tau_ms, c_opt = guard.on_dual_tick(
                t=future_ts,
                fb_p=fb_p, fb_q=fb_q, fa_p=fa_p, fa_q=fa_q, fv_cum=fv_cum, fltp=fltp,
                ob_p=ob_p, ob_q=ob_q, oa_p=oa_p, oa_q=oa_q, ov_cum=ov_cum, oltp=oltp,
                delta_opt=delta_opt,
            )
            option_audit.update({
                "lead_lag_psi_entry": round(psi_entry, 4),
                "lead_lag_z_ofi": round(z_ofi_calc, 2),
                "lead_lag_tau_persist_ms": round(tau_ms, 1),
                "lead_lag_c_opt": round(c_opt, 4),
            })
            decision_event.update({
                "q4_psi_entry": psi_entry,
                "q4_z_ofi": z_ofi_calc,
                "q4_tau_persist_ms": tau_ms,
                "q4_c_opt": c_opt,
            })
            if LEAD_LAG_ENABLED and not can_fire:
                logging.info(
                    "[Scanner] dual-book lead-lag veto for %s %s: psi=%.3f < thresh (tau=%.1fms, c_opt=%.3f)",
                    index_underlying, direction, psi_entry, tau_ms, c_opt
                )
                return reject("Q4_DUAL_BOOK_VETO")

        # Q8 Dynamic VWAP Dispersion & Stretch Invariant (strictly read-only once initialized)
        vwap_guards = getattr(self, "vwap_stretch_guards", None)
        vwap_guard = vwap_guards.get(index_underlying) if isinstance(vwap_guards, dict) else None
        if vwap_guard is not None:
            fltp = float(tick.get("last_price", tick.get("ltp", spot)))
            fv_cum = float(tick.get("volume", tick.get("volume_traded", 0.0)))
            official_vwap = float(tick.get("average_price") or tick.get("average_traded_price") or tick.get("vwap") or 0.0)
            tracker_vwap = getattr(getattr(self, "vwap_trackers", {}).get(future_symbol), "vwap", 0.0)
            vwap_fut = official_vwap if official_vwap > 0.0 else (tracker_vwap if tracker_vwap > 0.0 else fltp)
            delta_opt = float(getattr(telemetry, "delta", 0.50) or 0.50)
            psi_val = float(option_audit.get("lead_lag_psi_entry", 0.50) or 0.50)
            if not getattr(vwap_guard, "initialized", False):
                is_veto, veto_reason, z_dir, sigma_vwap, z_max = vwap_guard.on_futures_tick(
                    t=future_ts,
                    p_fut=fltp,
                    vwap_fut=vwap_fut,
                    v_cum_fut=fv_cum,
                    atr_fut=atr,
                    delta_opt=delta_opt,
                    psi_entry=psi_val,
                )
            else:
                is_veto, veto_reason, z_dir, sigma_vwap, z_max = vwap_guard.evaluate_current(
                    p_fut=fltp,
                    vwap_fut=vwap_fut,
                    atr_fut=atr,
                    delta_opt=delta_opt,
                    psi_entry=psi_val,
                )
            option_audit.update({
                "vwap_z_dir": z_dir,
                "vwap_sigma": sigma_vwap,
                "vwap_z_max": z_max,
                "underlying_vwap": round(vwap_fut, 2),
                "underlying_ltp": round(fltp, 2),
            })
            decision_event.update({
                "vwap_z_dir": z_dir,
                "vwap_sigma": sigma_vwap,
                "vwap_z_max": z_max,
            })
            self._attach_candidate_timing_features(
                decision_event=decision_event,
                option_audit=option_audit,
                future_symbol=future_symbol,
                future_ts=future_ts,
                fltp=fltp,
                direction=direction,
                vwap_fut=vwap_fut,
                z_dir=z_dir,
                tick=tick,
            )
            if getattr(self, "step2_climax_fix_enabled", False) and self._gate_on("counter_vwap") and z_dir < 0.0:
                logging.info(
                    "[Scanner] Counter-VWAP knife veto for %s %s: z_dir=%.3f < 0.0",
                    index_underlying, direction, z_dir,
                )
                return reject("COUNTER_VWAP_KNIFE_VETO", f"Counter-VWAP entry z_dir={z_dir:.3f} < 0")
            if is_veto:
                logging.info(
                    "[Scanner] VWAP climax stretch veto for %s %s: %s",
                    index_underlying, direction, veto_reason
                )
                return reject("Q8_VWAP_STRETCH_VETO", veto_reason)

        # Kinetic Order Flow & Option Chain Invariant Functional
        from src.math.kinetic_order_invariant import KineticOrderInvariantEngine
        opt_delta = float(getattr(telemetry, "delta", 0.50) or 0.50)
        opt_dte_years = float(getattr(telemetry, "time_to_expiry_years", 0.0) or 0.0)
        kobp_val = float(decision_event.get("kobp_future", 0.0) or 0.0)
        refill_state = getattr(self, "futures_lob_refill_trackers", {}).get(future_symbol, {})
        rho_ask_val = float(refill_state.get("ema_refill_ask", 0.0) or 0.0)
        rho_bid_val = float(refill_state.get("ema_refill_bid", 0.0) or 0.0)

        kinetic_sig = KineticOrderInvariantEngine.evaluate(
            ofi_z=ofi_z,
            kobp=kobp_val,
            rho_ask=rho_ask_val,
            rho_bid=rho_bid_val,
            direction=direction,
            delta=opt_delta,
            time_to_expiry_years=opt_dte_years,
            min_activation_score=1.5,
        )
        decision_event["kinetic_flow_score"] = kinetic_sig.score
        decision_event["kinetic_flow_regime"] = kinetic_sig.regime
        option_audit["kinetic_flow_score"] = kinetic_sig.score
        option_audit["kinetic_flow_regime"] = kinetic_sig.regime
        if not kinetic_sig.authorized:
            logging.info(
                "[Scanner] Kinetic Order Flow Invariant veto for %s %s (score=%.2f, regime=%s): %s",
                future_symbol, direction, kinetic_sig.score, kinetic_sig.regime, kinetic_sig.rejection_reason,
            )
            if getattr(self, "step1_bugfix_enabled", False):
                return reject("KINETIC_ORDER_INVARIANT_VETO", kinetic_sig.rejection_reason or "Unauthorized kinetic flow")
        # Non-parametric Online 1-Wasserstein e-CUSUM Regime Gate (strictly read-only once initialized)
        wg = getattr(self, "regime_wasserstein_gates", {}).get(index_underlying)
        if wg is not None and isinstance(future_depth, (dict, Mapping)):
            if getattr(wg, "initialized", False):
                in_chop = bool(wg.in_chop)
                g_active = float(wg.g_rec if in_chop else wg.g_chop)
                w1 = float(getattr(wg, "last_w1", 0.0))
            else:
                _, bq_fut, _, aq_fut = self._extract_depth_levels(future_depth)
                if sum(bq_fut) > 0 and sum(aq_fut) > 0:
                    in_chop, g_active, w1 = wg.update(bq_fut, aq_fut)
                else:
                    in_chop, g_active, w1 = False, 0.0, 0.0
            decision_event["wasserstein_w1"] = w1
            decision_event["wasserstein_g"] = g_active
            decision_event["wasserstein_in_chop"] = in_chop
            option_audit["wasserstein_w1"] = w1
            option_audit["wasserstein_g"] = g_active
            if in_chop:
                logging.info(
                    "[Scanner] 🛑 Wasserstein regime chop veto for %s: in_chop=True, w1=%.4f, g=%.3f",
                    index_underlying, w1, g_active
                )
                return reject("REJECTED_WASSERSTEIN_CHOP_REGIME", f"Order book transport indicates chop regime (W1={w1:.3f}, g={g_active:.2f})")

        emitted = self._emit_option_alert(
            telemetry,
            spot_ltp=spot,
            spot_depth=future_depth,
            spot_atr=atr,
            reason=f"INDEX_FUTURE_{reason}",
            audit_fields=option_audit,
            ofi_z=ofi_z,
            ofi_invalid=ofi_invalid,
        )
        if not emitted:
            return reject("OPTION_ALERT_PROMOTION_BLOCKED")
        return True

    @staticmethod
    def _extract_depth_levels(depth: Any) -> tuple[list[float], list[float], list[float], list[float]]:
        bp = [0.0] * 5
        bq = [0.0] * 5
        ap = [0.0] * 5
        aq = [0.0] * 5
        if not isinstance(depth, Mapping):
            return bp, bq, ap, aq
        bids = depth.get("buy") or depth.get("bids")
        if isinstance(bids, Sequence):
            for i in range(min(5, len(bids))):
                item = bids[i]
                if isinstance(item, Mapping):
                    bp[i] = float(item.get("price", 0.0) or 0.0)
                    bq[i] = float(item.get("quantity", 0.0) or 0.0)
        asks = depth.get("sell") or depth.get("asks")
        if isinstance(asks, Sequence):
            for i in range(min(5, len(asks))):
                item = asks[i]
                if isinstance(item, Mapping):
                    ap[i] = float(item.get("price", 0.0) or 0.0)
                    aq[i] = float(item.get("quantity", 0.0) or 0.0)
        return bp, bq, ap, aq

    @staticmethod
    def _epoch(value, default: float = 0.0) -> float:
        """Coerce a feed timestamp to finite epoch seconds for IPC/audit fields."""
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=IST)
            return value.timestamp()
        try:
            converted = float(value)
        except (TypeError, ValueError, OverflowError):
            return default
        return converted if math.isfinite(converted) else default

    @staticmethod
    def _shadow_timestamp_resolution(tick: dict, timestamp_provenance: str) -> float | None:
        """Return only a resolution justified by the tick's timestamp provenance.

        Receipt time is a local clock and cannot identify a sub-second lead on its
        own.  An explicit ``timestamp_resolution`` is therefore accepted only
        for a narrow, allowlisted trusted clock provenance.  The current exchange
        feed is known to be integer-second resolution, so retain that conservative
        exchange fallback when no explicit resolution is supplied.
        """
        provenance = str(timestamp_provenance).strip().lower()
        if provenance not in TRUSTED_TIMESTAMP_PROVENANCES:
            return None

        explicit_resolution = tick.get("timestamp_resolution")
        if explicit_resolution is not None:
            if isinstance(explicit_resolution, bool):
                return None
            try:
                resolution = float(explicit_resolution)
            except (TypeError, ValueError, OverflowError) as exc:
                logger.debug("Suppressed %s in fallback: %s", type(exc).__name__, exc)
                return None
            if not math.isfinite(resolution) or resolution <= 0.0 or resolution > 10.0:
                return None
            return resolution
        if provenance == "exchange":
            return 1.0
        return None

    @classmethod
    def _audit_timestamp(cls, tick: dict) -> str | None:
        """Return a truthful ISO timestamp for a candidate audit record.

        Missing or malformed feed timestamps remain unavailable.  In particular,
        this helper must never replace missing audit evidence with wall-clock
        receipt time from the scanner process.
        """
        for field in ("local_receipt_ts", "exchange_timestamp"):
            value = tick.get(field)
            if isinstance(value, str) and value:
                try:
                    datetime.fromisoformat(value)
                except ValueError as exc:
                    logger.debug("Suppressed %s in fallback: %s", type(exc).__name__, exc)
                    continue
                return value
            epoch = cls._epoch(value)
            if epoch > 0:
                return datetime.fromtimestamp(epoch, IST).isoformat()
        return None

    @staticmethod
    def _trading_day():
        return datetime.now(IST).date()

    def _initialize_symbol_trackers(self, symbol: str, metadata: dict) -> None:
        """Start a newly active symbol with a full, unseeded warm-up window."""
        self.ofi_trackers[symbol] = DepthOFI(
            warmup_ticks=OFI_WARMUP_TICKS,
            winsor_k=OFI_WINSOR_K,
            sigma_floor_multiplier=OFI_SIGMA_FLOOR_MULTIPLIER,
            minimum_sigma_floor=OFI_MIN_SIGMA_FLOOR,
        )
        self.ster_engines[symbol] = STEREngine(window_size=150)
        self.holt_trackers[symbol] = HoltLinearTracker(alpha=0.2, beta=0.1)
        self.micro_atr[symbol] = MicroATRTracker(alpha=0.01)
        self.vwap_trackers[symbol] = VWAPTracker()
        
        from src.math.kobp_tracker import KineticOrderBookPressure
        self.kobp_trackers[symbol] = KineticOrderBookPressure(ema_alpha=0.2)
        # A reinitialization defines a new observation epoch. In particular,
        # do not retain prior-call diagnostics if a universe update or daily
        # rollover creates a fresh Diamond engine for the same symbol.
        for name in ("diamond_engines", "diamond_telemetry", "diamond_diagnostics"):
            state = getattr(self, name, None)
            if isinstance(state, dict):
                state.pop(symbol, None)
        if (
            getattr(self, "trading_mode", TRADING_MODE) == "PAPER"
            and self._is_index_future_symbol_and_metadata(symbol, metadata)
        ):
            lot_size = metadata.get("lot_size", 65.0)
            try:
                lot_size = float(lot_size)
            except (TypeError, ValueError, OverflowError):
                lot_size = 65.0
            self.diamond_engines[symbol] = DiamondMicrostructureEngine(lot_size=max(1.0, lot_size))
        
        self.latest_ltp.pop(symbol, None)
        self.latest_volume.pop(symbol, None)
        self.latest_mid.pop(symbol, None)
        if hasattr(self, "latest_microprice"):
            self.latest_microprice.pop(symbol, None)
        self.last_signal_time.pop(symbol, None)
        self.signal_rejection_reasons.pop(symbol, None)
        if hasattr(self, "prev_depths"):
            self.prev_depths.pop(symbol, None)
        if hasattr(self, "hawkes_trackers"):
            self.hawkes_trackers.pop(symbol, None)
        if hasattr(self, "last_tick_time"):
            self.last_tick_time.pop(symbol, None)
        if hasattr(self, "shadow_timestamp_status"):
            self.shadow_timestamp_status.pop(symbol, None)
        if hasattr(self, "shadow_last_activity"):
            self.shadow_last_activity.pop(symbol, None)
        if hasattr(self, "manifold_engines"):
            self.manifold_engines.pop(symbol, None)
        if hasattr(self, "manifold_out_buffers"):
            self.manifold_out_buffers.pop(symbol, None)

    def _reset_shadow_kernels(self, reason: str = "feed_reset") -> None:
        """Reset all shadow conflation-resilient kernel OFI, frontier, and manifold trackers."""
        kernel_trackers = getattr(self, "kernel_trackers", {})
        if not isinstance(kernel_trackers, dict):
            kernel_trackers = {}
        for tracker in kernel_trackers.values():
            if hasattr(tracker, "_reset_state"):
                tracker._reset_state(reason)
        if hasattr(self, "prev_depths"):
            self.prev_depths.clear()
        if hasattr(self, "hawkes_trackers"):
            for h in self.hawkes_trackers.values():
                h.R = 0.0
                h.last_t = None
                h.n_events = 0
        if hasattr(self, "manifold_engines"):
            self.manifold_engines.clear()
        if hasattr(self, "manifold_out_buffers"):
            self.manifold_out_buffers.clear()
        if hasattr(self, "diamond_engines"):
            self.diamond_engines.clear()
        if hasattr(self, "diamond_telemetry"):
            self.diamond_telemetry.clear()
        if hasattr(self, "diamond_diagnostics"):
            self.diamond_diagnostics.clear()
        if hasattr(self, "last_tick_time"):
            self.last_tick_time.clear()
        if hasattr(self, "shadow_timestamp_status"):
            self.shadow_timestamp_status.clear()
        if hasattr(self, "shadow_last_activity"):
            self.shadow_last_activity.clear()

    def _reset_shadow_symbol_state(
        self,
        symbol: str,
        reason: str,
        *,
        preserve_diamond_observation: bool = False,
    ) -> None:
        """Reset one symbol's shadow epoch without touching authoritative OFI state.

        A reset at the start of a later packet must discard all prior Diamond
        state.  A generic-shadow clock rejection happens *after* Diamond has
        assessed the current packet, however.  In that case the current
        sidecar failure record is useful audit evidence and is retained only
        until a later packet creates its fresh engine epoch.
        """
        kernel_trackers = getattr(self, "kernel_trackers", None)
        if isinstance(kernel_trackers, dict):
            tracker = kernel_trackers.pop(symbol, None)
            if tracker is not None and hasattr(tracker, "_reset_state"):
                tracker._reset_state(reason)

        names = [
            "prev_depths",
            "hawkes_trackers",
            "manifold_engines",
            "manifold_out_buffers",
            "diamond_engines",
            "last_tick_time",
            "shadow_timestamp_status",
            "shadow_last_activity",
        ]
        if not preserve_diamond_observation:
            names.extend(("diamond_telemetry", "diamond_diagnostics"))
        for name in names:
            state = getattr(self, name, None)
            if isinstance(state, dict):
                state.pop(symbol, None)

    def _expire_inactive_shadow_state(self, now: float | None = None) -> None:
        """Drop shadow epochs that have gone quiet for longer than the contract."""
        now_value = self._now() if now is None else now
        activity = getattr(self, "shadow_last_activity", None)
        if not isinstance(activity, dict):
            return
        for symbol, last_seen in list(activity.items()):
            try:
                inactive_for = float(now_value) - float(last_seen)
            except (TypeError, ValueError, OverflowError):
                inactive_for = float("inf")
            if math.isfinite(inactive_for) and inactive_for <= SHADOW_INACTIVITY_SECONDS:
                continue
            self._reset_shadow_symbol_state(symbol, "inactivity")

    @staticmethod
    def _shadow_timestamp_value(tick: dict) -> tuple[float | None, str]:
        """Choose a feed timestamp and report its provenance without synthesis."""
        exchange_epoch = SovereignScanner._epoch(tick.get("exchange_timestamp"))
        if exchange_epoch > 0.0:
            return exchange_epoch, "exchange"
        local_epoch = SovereignScanner._epoch(tick.get("local_receipt_ts"))
        if local_epoch > 0.0:
            return local_epoch, "local"
        return None, "unqualified"

    def _accept_shadow_timestamp(
        self,
        symbol: str,
        timestamp_value: float | None,
    ) -> tuple[float | None, str]:
        """Accept a timestamp only when it can identify a usable shadow interval.

        A first finite timestamp establishes a new epoch but has no prior
        interval.  Inversion, duplicate/stale time, a gap, or an unavailable
        timestamp clears the complete symbol shadow state.  The authoritative
        DepthOFI state is deliberately not consulted or modified here.
        """
        if timestamp_value is None:
            self._reset_shadow_symbol_state(
                symbol, "TIMESTAMP_UNAVAILABLE", preserve_diamond_observation=True
            )
            return None, "TIMESTAMP_UNAVAILABLE"

        try:
            current = float(timestamp_value)
        except (TypeError, ValueError, OverflowError):
            self._reset_shadow_symbol_state(
                symbol, "MALFORMED_TIMESTAMP", preserve_diamond_observation=True
            )
            return None, "TIMESTAMP_UNAVAILABLE"
        if not math.isfinite(current) or current <= 0.0:
            self._reset_shadow_symbol_state(
                symbol, "MALFORMED_TIMESTAMP", preserve_diamond_observation=True
            )
            return None, "TIMESTAMP_UNAVAILABLE"

        last_times = getattr(self, "last_tick_time", None)
        if not isinstance(last_times, dict):
            last_times = {}
            self.last_tick_time = last_times
        last = last_times.get(symbol)
        if last is None:
            last_times[symbol] = current
            status_map = getattr(self, "shadow_timestamp_status", None)
            if not isinstance(status_map, dict):
                status_map = {}
                self.shadow_timestamp_status = status_map
            status_map[symbol] = "REFERENCE_NOT_READY"
            activity = getattr(self, "shadow_last_activity", None)
            if not isinstance(activity, dict):
                activity = {}
                self.shadow_last_activity = activity
            activity[symbol] = self._now()
            return None, "REFERENCE_NOT_READY"

        try:
            interval = current - float(last)
        except (TypeError, ValueError, OverflowError):
            interval = float("nan")

        if not math.isfinite(interval) or interval < 0.0:
            self._reset_shadow_symbol_state(
                symbol, "TIMESTAMP_INVERSION", preserve_diamond_observation=True
            )
            return None, "TIMESTAMP_INVERSION"
        if interval == 0.0:
            self._reset_shadow_symbol_state(
                symbol, "STALE_TIMESTAMP", preserve_diamond_observation=True
            )
            return None, "STALE_TIMESTAMP"
        if interval > SHADOW_MAX_INTERVAL_SECONDS:
            self._reset_shadow_symbol_state(
                symbol, "TIME_GAP", preserve_diamond_observation=True
            )
            return None, "STALE_INTERVAL"

        last_times[symbol] = current
        status_map = getattr(self, "shadow_timestamp_status", None)
        if not isinstance(status_map, dict):
            status_map = {}
            self.shadow_timestamp_status = status_map
        status_map[symbol] = "OK"
        activity = getattr(self, "shadow_last_activity", None)
        if not isinstance(activity, dict):
            activity = {}
            self.shadow_last_activity = activity
        activity[symbol] = self._now()
        return interval, "OK"

    def _shadow_calibration_status(self) -> str:
        """Read the shadow manifest status without opening any capability flag."""
        manifest_path = Path(__file__).resolve().parents[2] / "data" / "calibration" / "directive_008" / "manifest.json"
        try:
            from src.core.manifest_gate import verify_manifest

            is_valid, _reason, data = verify_manifest(manifest_path)
        except Exception as exc:
            logger.debug("Suppressed %s in fallback: %s", type(exc).__name__, exc)
            return "CALIBRATION_BLOCKED_MANIFEST_UNAVAILABLE"

        status = data.get("calibration_status") if isinstance(data, dict) else None
        # A blocked manifest is a truthful calibration state even though it is
        # not a valid activation artifact.  Preserve that exact status in
        # telemetry while still refusing all Hawkes readiness.
        if isinstance(status, str) and status.startswith("CALIBRATION_BLOCKED"):
            return status
        if not is_valid or not isinstance(status, str):
            return "CALIBRATION_BLOCKED_MANIFEST_INVALID"
        return status

    def _build_shadow_audit_fields(
        self,
        symbol: str,
        tick: dict,
        tracker,
        ster_res: dict,
        *,
        timestamp_value: float | None,
        timestamp_provenance: str,
        visibility_mask: list[bool],
        shadow_values: dict | None = None,
    ) -> dict:
        """Build one copy-owned audit payload, including a fail-closed shadow record."""
        from src.scanner.microstructure import build_shadow_telemetry_record

        values = {
            "reference_status": "REFERENCE_NOT_READY",
            "geometry_status": "UNAVAILABLE",
            "wall_status": "UNAVAILABLE",
            "vacuum_status": "UNAVAILABLE",
            "queue_status": "UNAVAILABLE",
            "lead_lag_status": "UNAVAILABLE",
            "hawkes_status": "CALIBRATION_BLOCKED_MANIFEST_INVALID",
            "chi_descriptive_score": None,
            "xi_descriptive_score": None,
            "kappa_descriptive_score": None,
            "p_poisson_baseline": None,
            "model_version": "shadow-v1",
            "calibration_status": "CALIBRATION_BLOCKED_INSUFFICIENT_HISTORY",
            "failing_constraints": [],
            "kernel_ofi": None,
            "kernel_z": None,
            "kernel_status": "UNAVAILABLE",
            "kernel_coverage": None,
            "kernel_confidence": None,
            "kernel_sigma_micro": None,
            "kernel_model_version": None,
            "kernel_reset_reason": None,
            "kernel_calibration_epoch": 0,
            "vacuum_levels": None,
            "vacuum_boundary": None,
            "vacuum_density_hash": "none",
            "wall_price": None,
            "wall_survival_features": None,
            "depletion_rate": None,
            "replenish_rate": None,
            "absorption_proxy": None,
            "evaporation_proxy": None,
            "lead_lag_tau": None,
            "hawkes_intensity": None,
            "hawkes_branching_ratio": None,
            "frontier_model_version": "shadow-directive-008-v1",
            "frontier_calibration_epoch": 0,
        }
        if shadow_values:
            values.update(shadow_values)

        # Composite math is deliberately a copy-owned shadow diagnostic.  Emit
        # both directional views so the survival baseline can remain neutral;
        # no caller can mistake a BUY-oriented score for an authorization signal
        # and the strict 24-field telemetry schema remains unchanged.
        composite_inputs = {
            "ofi_z": getattr(tracker, "latest_innovation_z", None),
            "chi_score": values["chi_descriptive_score"],
            "xi_score": values["xi_descriptive_score"],
            "kappa": values["kappa_descriptive_score"],
            "p_surv": values["p_poisson_baseline"],
        }
        composite_shadow = {
            direction: compute_composite_shadow_score(direction, **composite_inputs)
            for direction in ("BUY", "SELL")
        }

        shadow_record = build_shadow_telemetry_record(
            symbol,
            source="manifold_invariants_engine",
            provenance="shadow_offline_contract",
            # The schema requires a non-empty epoch/session identity.  When the
            # feed supplies none, use an explicit unavailable marker rather
            # than inventing the scanner's current time.
            epoch=self._audit_timestamp(tick) or "UNAVAILABLE",
            timestamp_value=timestamp_value,
            timestamp_provenance=timestamp_provenance,
            visibility_mask=list(visibility_mask),
            reference_status=values["reference_status"],
            geometry_status=values["geometry_status"],
            wall_status=values["wall_status"],
            vacuum_status=values["vacuum_status"],
            queue_status=values["queue_status"],
            lead_lag_status=values["lead_lag_status"],
            hawkes_status=values["hawkes_status"],
            chi_descriptive_score=values["chi_descriptive_score"],
            xi_descriptive_score=values["xi_descriptive_score"],
            kappa_descriptive_score=values["kappa_descriptive_score"],
            p_poisson_baseline=values["p_poisson_baseline"],
            model_version=values["model_version"],
            calibration_status=values["calibration_status"],
            failing_constraints=list(values["failing_constraints"]),
        )
        shadow_history = getattr(self, "shadow_telemetry_records", None)
        if not isinstance(shadow_history, list):
            shadow_history = []
            self.shadow_telemetry_records = shadow_history
        shadow_history.append(deepcopy(shadow_record))
        del shadow_history[:-10_000]

        return {
            "timestamp": self._audit_timestamp(tick),
            "local_receipt_ts": self._epoch(tick.get("local_receipt_ts")),
            "exchange_timestamp": self._epoch(tick.get("exchange_timestamp")),
            "ofi_raw": getattr(tracker, "latest_raw_ofi", 0.0),
            "ofi_moment": getattr(tracker, "latest_moment_ofi", 0.0),
            "ofi_sigma": getattr(tracker, "latest_sigma_used", 0.0),
            "ofi_n_obs": getattr(tracker, "n_observations", 0),
            "ster_state": ster_res.get("state") if isinstance(ster_res, dict) else None,
            "ster_smoothed_imbalance": ster_res.get("smoothed_imbalance") if isinstance(ster_res, dict) else None,
            "lower_circuit_limit": tick.get("lower_circuit_limit"),
            "upper_circuit_limit": tick.get("upper_circuit_limit"),
            "kernel_ofi": values["kernel_ofi"],
            "kernel_z": values["kernel_z"],
            "kernel_status": values["kernel_status"],
            "kernel_coverage": values["kernel_coverage"],
            "kernel_confidence": values["kernel_confidence"],
            "kernel_sigma_micro": values["kernel_sigma_micro"],
            "kernel_model_version": values["kernel_model_version"],
            "kernel_reset_reason": values["kernel_reset_reason"],
            "kernel_calibration_epoch": values["kernel_calibration_epoch"],
            "kernel_ts_provenance": timestamp_provenance,
            "vacuum_status": values["vacuum_status"],
            "vacuum_levels": values["vacuum_levels"],
            "vacuum_boundary": values["vacuum_boundary"],
            "vacuum_density_hash": values["vacuum_density_hash"],
            "wall_status": values["wall_status"],
            "wall_price": values["wall_price"],
            "wall_survival_features": values["wall_survival_features"],
            "queue_status": values["queue_status"],
            "depletion_rate": values["depletion_rate"],
            "replenish_rate": values["replenish_rate"],
            "absorption_proxy": values["absorption_proxy"],
            "evaporation_proxy": values["evaporation_proxy"],
            "lead_lag_status": values["lead_lag_status"],
            "lead_lag_tau": values["lead_lag_tau"],
            "hawkes_status": values["hawkes_status"],
            "hawkes_intensity": values["hawkes_intensity"],
            "hawkes_branching_ratio": values["hawkes_branching_ratio"],
            "frontier_model_version": values["frontier_model_version"],
            "frontier_calibration_epoch": values["frontier_calibration_epoch"],
            "composite_shadow_score": composite_shadow,
            "shadow_telemetry": shadow_record,
        }

    def _evaluate_shadow(
        self,
        symbol: str,
        tick: dict,
        depth: dict,
        tracker,
        ster_res: dict,
        *,
        tick_size: float,
        spread: float,
    ) -> dict:
        """Evaluate shadow extractors behind a failure-isolated audit boundary."""
        timestamp_value, timestamp_provenance = self._shadow_timestamp_value(tick)
        calibration_status = self._shadow_calibration_status()

        # Every exception in this method is converted into a valid, non-trading
        # shadow record.  The caller can therefore continue with the previously
        # computed authoritative DepthOFI signal.
        try:
            from src.scanner.microstructure import (
                HawkesFrontierState,
                build_shadow_telemetry_record,
                lead_lag_candidate,
                queue_depletion_observation,
                vacuum_candidate,
                validate_raw_depth_levels,
                wall_candidate,
            )

            is_d_valid, clean_bids, clean_asks, d_err = validate_raw_depth_levels(depth)
            if not is_d_valid:
                self._reset_shadow_symbol_state(
                    symbol, "INVALID_DEPTH", preserve_diamond_observation=True
                )
                return self._build_shadow_audit_fields(
                    symbol,
                    tick,
                    tracker,
                    ster_res,
                    timestamp_value=timestamp_value,
                    timestamp_provenance=timestamp_provenance,
                    visibility_mask=[False] * 5,
                    shadow_values={
                        "reference_status": "REFERENCE_NOT_READY",
                        "geometry_status": "INVALID_DEPTH",
                        "wall_status": "REFERENCE_NOT_READY",
                        "vacuum_status": "REFERENCE_NOT_READY",
                        "queue_status": "REFERENCE_NOT_READY",
                        "lead_lag_status": "REFERENCE_NOT_READY",
                        "hawkes_status": "REFERENCE_NOT_READY",
                        "calibration_status": calibration_status,
                        "failing_constraints": [d_err or "INVALID_DEPTH"],
                    },
                )

            visibility_count = min(len(clean_bids), len(clean_asks), 5)
            visibility_mask = [index < visibility_count for index in range(5)]
            dt_obs, timestamp_status = self._accept_shadow_timestamp(symbol, timestamp_value)

            # A valid current book without a usable timestamp is visible data,
            # but not an identified shadow interval.  Do not feed it into any
            # stateful extractor or manufacture a wall-clock timestamp.
            if timestamp_status not in ("OK", "REFERENCE_NOT_READY"):
                self._reset_shadow_symbol_state(
                    symbol, timestamp_status, preserve_diamond_observation=True
                )
                geometry_status = "INCOMPLETE_DEPTH" if visibility_count < 5 else "REFERENCE_NOT_READY"
                return self._build_shadow_audit_fields(
                    symbol,
                    tick,
                    tracker,
                    ster_res,
                    timestamp_value=timestamp_value,
                    timestamp_provenance=timestamp_provenance,
                    visibility_mask=[False] * 5,
                    shadow_values={
                        "reference_status": timestamp_status,
                        "geometry_status": geometry_status,
                        "wall_status": "REFERENCE_NOT_READY",
                        "vacuum_status": "REFERENCE_NOT_READY",
                        "queue_status": timestamp_status,
                        "lead_lag_status": timestamp_status,
                        "hawkes_status": timestamp_status,
                        "calibration_status": calibration_status,
                        "failing_constraints": [timestamp_status],
                    },
                )

            prev_depths = getattr(self, "prev_depths", None)
            if not isinstance(prev_depths, dict):
                prev_depths = {}
                self.prev_depths = prev_depths
            prev_d = prev_depths.get(symbol)

            kernel_trackers = getattr(self, "kernel_trackers", None)
            if not isinstance(kernel_trackers, dict):
                kernel_trackers = {}
                self.kernel_trackers = kernel_trackers
            shadow_kernel = kernel_trackers.get(symbol)
            if shadow_kernel is None:
                from src.scanner.microstructure import ConflationResilientKernelOFI

                shadow_kernel = ConflationResilientKernelOFI()
                kernel_trackers[symbol] = shadow_kernel
            _kernel_z, kernel_status = shadow_kernel.update(
                depth,
                ts=timestamp_value,
                tick_size=tick_size,
            )

            vac_cand = vacuum_candidate(depth, direction="BUY", tick_size=tick_size)
            wall_cand = wall_candidate(depth, direction="BUY", tick_size=tick_size)
            trade_px = tick.get("last_traded_quantity") or 0.0
            queue_obs = queue_depletion_observation(
                prev_d,
                depth,
                dt_obs,
                trade_proxy=trade_px,
                tick_size=tick_size,
            )

            ts_res = self._shadow_timestamp_resolution(tick, timestamp_provenance)
            nifty_info = self.macro_tracker.get_state(now=self._macro_now()).get("NIFTY 50", {}) if hasattr(self, "macro_tracker") else {}
            nifty_impulse = nifty_info.get("delta_5m") or 0.0
            lead_lag_obs = lead_lag_candidate(
                nifty_impulse,
                0.0,
                ts_res,
                proposed_lag_seconds=0.15,
                timestamp_provenance=timestamp_provenance,
            )

            # Always use the hardened API for the diagnostic seam, but pass the
            # manifest status through its readiness gate.  No capability flag is
            # read or enabled here; a blocked manifest yields the API's explicit
            # not-ready status and no intensity/branching output is exposed.
            hawkes_trackers = getattr(self, "hawkes_trackers", None)
            if not isinstance(hawkes_trackers, dict):
                hawkes_trackers = {}
                self.hawkes_trackers = hawkes_trackers
            if symbol not in hawkes_trackers:
                hawkes_trackers[symbol] = HawkesFrontierState(
                    calibration_status=calibration_status,
                )
            hwk = hawkes_trackers[symbol]
            _hwk_intensity, hawkes_status = hwk.on_event(
                timestamp_value,
                mark=abs(float(getattr(tracker, "latest_innovation_z", 0.0))),
            )
            hawkes_intensity = _hwk_intensity if hawkes_status == "OK" else None
            hawkes_branching_ratio = hwk.branching_ratio if hawkes_status == "OK" else None
            hawkes_epoch = hwk.n_events if hawkes_status == "OK" else 0

            manifold_engines = getattr(self, "manifold_engines", None)
            manifold_out_buffers = getattr(self, "manifold_out_buffers", None)
            if not isinstance(manifold_engines, dict):
                manifold_engines = {}
                self.manifold_engines = manifold_engines
            if not isinstance(manifold_out_buffers, dict):
                manifold_out_buffers = {}
                self.manifold_out_buffers = manifold_out_buffers

            chi_score = None
            xi_score = None
            kappa_score = None
            p_poisson = None
            failing_constraints: list[str] = []

            if timestamp_status != "OK":
                geometry_status = "REFERENCE_NOT_READY"
                failing_constraints.append("TIMESTAMP_INTERVAL_NOT_READY")
            elif queue_obs.get("queue_status") != "VALID":
                geometry_status = "REFERENCE_NOT_READY"
                failing_constraints.append(str(queue_obs.get("queue_status", "QUEUE_REFERENCE_NOT_READY")))
            elif visibility_count < 5:
                geometry_status = "INCOMPLETE_DEPTH"
                failing_constraints.append("INCOMPLETE_DEPTH")
            else:
                if symbol not in manifold_engines:
                    from src.math.manifold_invariants import ManifoldEngine
                    import numpy as np

                    manifold_engines[symbol] = ManifoldEngine(symbol)
                    manifold_out_buffers[symbol] = np.zeros(
                        ManifoldEngine.NUMERIC_OUTPUT_LEN,
                        dtype=np.float64,
                    )
                manifold_engine = manifold_engines[symbol]
                manifold_buf = manifold_out_buffers[symbol]
                q_bids_eval = [lvl["quantity"] for lvl in clean_bids[:5]]
                q_asks_eval = [lvl["quantity"] for lvl in clean_asks[:5]]
                phi_bids_eval = [0.0] * 5
                phi_asks_eval = [0.0] * 5
                dep_bids_eval = [0.0] * 5
                dep_asks_eval = [0.0] * 5
                if queue_obs.get("depletion_rate"):
                    dep_asks_eval[0] = float(queue_obs["depletion_rate"])
                if queue_obs.get("replenish_rate"):
                    phi_asks_eval[0] = float(queue_obs["replenish_rate"])

                causal_scale = max(100.0, float(q_bids_eval[0]))
                safe_spread = spread if (math.isfinite(spread) and spread >= tick_size) else tick_size
                safe_spread_aligned = round(safe_spread / tick_size) * tick_size
                if safe_spread_aligned < tick_size:
                    safe_spread_aligned = tick_size

                delta_t = dt_obs
                geometry_status = manifold_engine.evaluate(
                    q_bids=q_bids_eval,
                    q_asks=q_asks_eval,
                    phi_bids=phi_bids_eval,
                    phi_asks=phi_asks_eval,
                    depletion_bids=dep_bids_eval,
                    depletion_asks=dep_asks_eval,
                    causal_scale=causal_scale,
                    d_req=0.50,
                    trade_volume=float(trade_px),
                    net_passive_flux=0.0,
                    spread=safe_spread_aligned,
                    quantity_scale=causal_scale,
                    out=manifold_buf,
                    floor_multiplier=0.5,
                    tick_size=tick_size,
                    alpha=2.0,
                    dt_latency=0.080,
                    dt_interval=0.100,
                    delta_t=delta_t,
                    flux_units="contracts_per_second",
                    q_norm=1.0,
                    d_norm=1.0,
                )
                if geometry_status == "VALID":
                    chi_score = float(manifold_buf[manifold_engine.OUTPUT_CHI_IDX])
                    xi_score = float(manifold_buf[manifold_engine.OUTPUT_XI_IDX])
                    kappa_score = float(manifold_buf[manifold_engine.OUTPUT_KAPPA_IDX])
                    p_poisson = float(manifold_buf[manifold_engine.OUTPUT_P_SURV_IDX])
                else:
                    failing_constraints.append(geometry_status)

            # Keep the prior observation independent from the feed-owned tick
            # object so a caller cannot mutate the causal reference after it has
            # been accepted.
            prev_depths[symbol] = deepcopy(depth)
            reference_status = (
                "OK"
                if timestamp_status == "OK"
                and vac_cand.get("status") != "REFERENCE_NOT_READY"
                and wall_cand.get("status") != "REFERENCE_NOT_READY"
                else "REFERENCE_NOT_READY"
            )
            return self._build_shadow_audit_fields(
                symbol,
                tick,
                tracker,
                ster_res,
                timestamp_value=timestamp_value,
                timestamp_provenance=timestamp_provenance,
                visibility_mask=visibility_mask,
                shadow_values={
                    "reference_status": reference_status,
                    "geometry_status": geometry_status,
                    "wall_status": str(wall_cand.get("status", "UNKNOWN")),
                    "vacuum_status": str(vac_cand.get("status", "UNKNOWN")),
                    "queue_status": str(queue_obs.get("queue_status", "UNKNOWN")),
                    "lead_lag_status": str(lead_lag_obs.get("lead_lag_status", "UNKNOWN")),
                    "hawkes_status": str(hawkes_status),
                    "chi_descriptive_score": chi_score,
                    "xi_descriptive_score": xi_score,
                    "kappa_descriptive_score": kappa_score,
                    "p_poisson_baseline": p_poisson,
                    "calibration_status": calibration_status,
                    "failing_constraints": failing_constraints,
                    "kernel_ofi": getattr(shadow_kernel, "latest_k", None),
                    "kernel_z": getattr(shadow_kernel, "latest_z", None),
                    "kernel_status": kernel_status,
                    "kernel_coverage": getattr(shadow_kernel, "latest_coverage", None),
                    "kernel_confidence": getattr(shadow_kernel, "latest_confidence", None),
                    "kernel_sigma_micro": getattr(shadow_kernel, "latest_sigma_micro", None),
                    "kernel_model_version": getattr(shadow_kernel, "model_version", None),
                    "kernel_reset_reason": getattr(shadow_kernel, "reset_reason", None),
                    "kernel_calibration_epoch": getattr(shadow_kernel, "calibration_epoch", 0),
                    "vacuum_levels": vac_cand.get("vacuum_levels"),
                    "vacuum_boundary": vac_cand.get("boundary_price"),
                    "vacuum_density_hash": (
                        f"{vac_cand.get('boundary_density', 0.0):.4f}"
                        if vac_cand.get("boundary_density") is not None
                        else "none"
                    ),
                    "wall_price": wall_cand.get("wall_price"),
                    "wall_survival_features": {
                        "wall_level": wall_cand.get("wall_level"),
                        "wall_density": wall_cand.get("wall_density"),
                    },
                    "depletion_rate": queue_obs.get("depletion_rate"),
                    "replenish_rate": queue_obs.get("replenish_rate"),
                    "absorption_proxy": queue_obs.get("absorption_proxy"),
                    "evaporation_proxy": queue_obs.get("evaporation_proxy"),
                    "lead_lag_tau": lead_lag_obs.get("tau"),
                    "hawkes_intensity": hawkes_intensity,
                    "hawkes_branching_ratio": hawkes_branching_ratio,
                    "frontier_calibration_epoch": hawkes_epoch,
                },
            )
        except Exception:
            logging.exception("[Scanner] Shadow evaluation failed for %s; signal path remains active", symbol)
            self._reset_shadow_symbol_state(
                symbol, "SHADOW_EVALUATION_ERROR", preserve_diamond_observation=True
            )
            return self._build_shadow_audit_fields(
                symbol,
                tick,
                tracker,
                ster_res,
                timestamp_value=timestamp_value,
                timestamp_provenance=timestamp_provenance,
                visibility_mask=[False] * 5,
                shadow_values={
                    "reference_status": "SHADOW_EVALUATION_FAILED",
                    "geometry_status": "SHADOW_EVALUATION_FAILED",
                    "wall_status": "SHADOW_EVALUATION_FAILED",
                    "vacuum_status": "SHADOW_EVALUATION_FAILED",
                    "queue_status": "SHADOW_EVALUATION_FAILED",
                    "lead_lag_status": "SHADOW_EVALUATION_FAILED",
                    "hawkes_status": "SHADOW_EVALUATION_FAILED",
                    "calibration_status": calibration_status,
                    "failing_constraints": ["SHADOW_EVALUATION_FAILED"],
                },
            )


    def _reset_flow_trackers(self) -> None:
        """Drop book/STER history after a feed gap without losing VWAP/ATR state."""
        for symbol in self.symbols:
            metadata = self.universe_metadata.get(symbol, {})
            self.ofi_trackers[symbol] = DepthOFI(
                warmup_ticks=OFI_WARMUP_TICKS,
                winsor_k=OFI_WINSOR_K,
                sigma_floor_multiplier=OFI_SIGMA_FLOOR_MULTIPLIER,
                minimum_sigma_floor=OFI_MIN_SIGMA_FLOOR,
            )
            self.ster_engines[symbol] = STEREngine(window_size=150)
        self.latest_volume.clear()
        self.latest_mid.clear()
        if hasattr(self, "weekly_fwd_cache") and isinstance(self.weekly_fwd_cache, dict):
            self.weekly_fwd_cache.clear()
        if hasattr(self, "data_health_monitors") and isinstance(self.data_health_monitors, dict):
            for mon in self.data_health_monitors.values():
                mon.reset()
        if hasattr(self, "data_health_quarantined") and isinstance(self.data_health_quarantined, dict):
            self.data_health_quarantined.clear()
        self._reset_shadow_kernels("feed_gap_or_reconnect")
        if getattr(self, "shadow_observables_enabled", False):
            for acc in self.shadow_acc_ofi.values():
                acc.reset("RECONNECT")
            for sp in self.shadow_spoof_trackers.values():
                sp.reset()
            self.shadow_t_cross_tracker.reset()
            self.shadow_latest_futures.clear()
            self.shadow_latest_options.clear()
            self.shadow_latest_t_cross.clear()
        for symbol in self.symbols:
            metadata = self.universe_metadata.get(symbol, {})
            if (
                getattr(self, "trading_mode", TRADING_MODE) == "PAPER"
                and self._is_index_future_symbol_and_metadata(symbol, metadata)
            ):
                lot_size = metadata.get("lot_size", 65.0)
                try:
                    lot_size = float(lot_size)
                except (TypeError, ValueError, OverflowError):
                    lot_size = 65.0
                self.diamond_engines[symbol] = DiamondMicrostructureEngine(lot_size=max(1.0, lot_size))

    def _drop_cross_gap_diff_state(self, symbol: str) -> None:
        """Drop ONLY first-difference delta history across a gap while preserving DepthOFI EWMA/ring state."""
        ofi_tracker = getattr(self, "ofi_trackers", {}).get(symbol)
        if ofi_tracker is not None:
            ofi_tracker.prev_buy = {}
            ofi_tracker.prev_sell = {}
            ofi_tracker._invalidate_latest()
        for attr in (
            "prev_depths",
            "latest_volume",
            "latest_mid",
            "latest_microprice",
            "consecutive_ofi_hits",
            "breakout_anchor_price",
            "breakout_anchor_microprice",
            "futures_lob_refill_trackers",
        ):
            store = getattr(self, attr, None)
            if isinstance(store, dict):
                store.pop(symbol, None)
                if attr in ("consecutive_ofi_hits", "breakout_anchor_price", "breakout_anchor_microprice"):
                    store.pop(f"{symbol}_SHORT", None)

    def _handle_reconnect_or_gap_recovery(
        self,
        *,
        event_ts: float | None = None,
        reason: str = "reconnect",
        is_session_change: bool = False,
    ) -> None:
        """Graduated reconnect recovery on DepthOFI:
          - gap < 30s: keep EWMA/ring, drop cross-gap delta, DEGRADED 10 snapshots
          - 30s <= gap <= 120s: keep EWMA/ring, drop cross-gap delta, DEGRADED 60s
          - gap > 120s or session change: full DepthOFI warmup reset (200 ticks)
        """
        self._ensure_v2_physics_state()
        v2_eng = getattr(self, "entry_engine_v2", None)
        if not getattr(self, "graduated_gap_recovery_enabled", False):
            self._reset_flow_trackers()
            if v2_eng is not None:
                v2_eng.handle_gap(gap_seconds=999.0, full_reset=True)
            return
        if is_session_change:
            self._reset_flow_trackers()
            if v2_eng is not None:
                v2_eng.handle_gap(gap_seconds=999.0, full_reset=True)
            logging.info("OFI_GAP_RECOVERY mode=FULL_WARMUP_RESET reason=%s_SESSION_CHANGE", reason)
            return

        now_ts = float(event_ts) if (event_ts is not None and math.isfinite(float(event_ts)) and float(event_ts) > 0.0) else self._now()
        max_nifty_gap = 0.0
        for symbol in self.symbols:
            metadata = self.universe_metadata.get(symbol, {})
            last_ts = self._last_symbol_tick_ts.get(symbol)
            ofi_tracker = getattr(self, "ofi_trackers", {}).get(symbol)
            if last_ts is None or ofi_tracker is None:
                continue
            gap_s = max(0.0, now_ts - float(last_ts))
            if symbol.startswith("NIFTY") and not symbol.startswith("BANKNIFTY"):
                max_nifty_gap = max(max_nifty_gap, gap_s)
            if gap_s > 120.0:
                self.ofi_trackers[symbol] = DepthOFI(
                    warmup_ticks=OFI_WARMUP_TICKS,
                    winsor_k=OFI_WINSOR_K,
                    sigma_floor_multiplier=OFI_SIGMA_FLOOR_MULTIPLIER,
                    minimum_sigma_floor=OFI_MIN_SIGMA_FLOOR,
                )
                self.ster_engines[symbol] = STEREngine(window_size=150)
                self._drop_cross_gap_diff_state(symbol)
                self.ofi_gap_degraded_until_snap.pop(symbol, None)
                self.ofi_gap_degraded_until_ts.pop(symbol, None)
                self.ofi_gap_degraded_reason.pop(symbol, None)
                self._reset_shadow_symbol_state(symbol, f"GAP_GT_120S_{reason}", preserve_diamond_observation=True)
                logging.warning(
                    "OFI_GAP_RECOVERY symbol=%s mode=FULL_WARMUP_RESET gap_s=%.2f reason=%s",
                    symbol, gap_s, reason,
                )
            elif gap_s >= 30.0:
                self._drop_cross_gap_diff_state(symbol)
                self.ofi_gap_degraded_until_snap.pop(symbol, None)
                self.ofi_gap_degraded_until_ts[symbol] = now_ts + 60.0
                self.ofi_gap_degraded_reason[symbol] = "DEGRADED_60S"
                logging.warning(
                    "OFI_GAP_RECOVERY symbol=%s mode=DEGRADED_60S gap_s=%.2f kept_n_obs=%d reason=%s",
                    symbol, gap_s, int(getattr(ofi_tracker, "n_ticks", 0)), reason,
                )
            else:
                self._drop_cross_gap_diff_state(symbol)
                # Keep DEGRADED_60S if already escalated; otherwise enforce 10 snapshots
                if self.ofi_gap_degraded_reason.get(symbol) != "DEGRADED_60S":
                    self.ofi_gap_degraded_until_snap[symbol] = max(
                        int(self.ofi_gap_degraded_until_snap.get(symbol, 0)),
                        10,
                    )
                    self.ofi_gap_degraded_reason[symbol] = "DEGRADED_10_SNAPS"
                logging.info(
                    "OFI_GAP_RECOVERY symbol=%s mode=%s gap_s=%.2f kept_n_obs=%d reason=%s",
                    symbol, self.ofi_gap_degraded_reason[symbol], gap_s, int(getattr(ofi_tracker, "n_ticks", 0)), reason,
                )
        if v2_eng is not None:
            v2_eng.handle_gap(gap_seconds=max_nifty_gap, full_reset=max_nifty_gap > 120.0)

    def _classify_inter_tick_gap(self, symbol: str, tick_ts: float) -> None:
        """Apply graduated recovery when an unobserved time gap shows up between successive symbol ticks."""
        self._ensure_v2_physics_state()
        if not math.isfinite(tick_ts) or tick_ts <= 0.0:
            return
        prev_ts = self._last_symbol_tick_ts.get(symbol)
        self._last_symbol_tick_ts[symbol] = tick_ts
        if prev_ts is None or not getattr(self, "graduated_gap_recovery_enabled", False):
            return
        gap_s = tick_ts - float(prev_ts)
        if gap_s <= 30.0:
            return
        ofi_tracker = getattr(self, "ofi_trackers", {}).get(symbol)
        v2_eng = getattr(self, "entry_engine_v2", None)
        if gap_s > 120.0:
            self.ofi_trackers[symbol] = DepthOFI(
                warmup_ticks=OFI_WARMUP_TICKS,
                winsor_k=OFI_WINSOR_K,
                sigma_floor_multiplier=OFI_SIGMA_FLOOR_MULTIPLIER,
                minimum_sigma_floor=OFI_MIN_SIGMA_FLOOR,
            )
            self.ster_engines[symbol] = STEREngine(window_size=150)
            self._drop_cross_gap_diff_state(symbol)
            self.ofi_gap_degraded_until_snap.pop(symbol, None)
            self.ofi_gap_degraded_until_ts.pop(symbol, None)
            self.ofi_gap_degraded_reason.pop(symbol, None)
            logging.warning(
                "OFI_GAP_RECOVERY symbol=%s mode=FULL_WARMUP_RESET gap_s=%.2f reason=INTER_TICK_GAP",
                symbol, gap_s,
            )
            if v2_eng is not None and symbol.startswith("NIFTY") and not symbol.startswith("BANKNIFTY"):
                v2_eng.handle_gap(gap_seconds=gap_s, full_reset=True)
        else:
            self._drop_cross_gap_diff_state(symbol)
            self.ofi_gap_degraded_until_snap.pop(symbol, None)
            self.ofi_gap_degraded_until_ts[symbol] = tick_ts + 60.0
            self.ofi_gap_degraded_reason[symbol] = "DEGRADED_60S"
            logging.warning(
                "OFI_GAP_RECOVERY symbol=%s mode=DEGRADED_60S gap_s=%.2f kept_n_obs=%d reason=INTER_TICK_GAP",
                symbol, gap_s, int(getattr(ofi_tracker, "n_ticks", 0)) if ofi_tracker is not None else 0,
            )
            if v2_eng is not None and symbol.startswith("NIFTY") and not symbol.startswith("BANKNIFTY"):
                v2_eng.handle_gap(gap_seconds=gap_s, full_reset=False)

    def _advance_degraded_recovery_after_ofi(self, symbol: str, tick_ts: float) -> None:
        """Advance snapshot / wall-clock countdown for graduated post-gap DEGRADED window."""
        self._ensure_v2_physics_state()
        reason = self.ofi_gap_degraded_reason.get(symbol)
        if not reason:
            return
        if reason == "DEGRADED_10_SNAPS":
            rem = int(self.ofi_gap_degraded_until_snap.get(symbol, 0)) - 1
            if rem <= 0:
                self.ofi_gap_degraded_until_snap.pop(symbol, None)
                self.ofi_gap_degraded_reason.pop(symbol, None)
                logging.info("OFI_GAP_RECOVERY_CLEARED symbol=%s prior=DEGRADED_10_SNAPS", symbol)
            else:
                self.ofi_gap_degraded_until_snap[symbol] = rem
        elif reason == "DEGRADED_60S":
            deadline = float(self.ofi_gap_degraded_until_ts.get(symbol, 0.0))
            if tick_ts >= deadline:
                self.ofi_gap_degraded_until_ts.pop(symbol, None)
                self.ofi_gap_degraded_reason.pop(symbol, None)
                logging.info("OFI_GAP_RECOVERY_CLEARED symbol=%s prior=DEGRADED_60S", symbol)

    def _compute_time_to_expiry_years(self, expiry_raw: Any, ref_ts: float) -> float | None:
        if not expiry_raw:
            return None
        try:
            exp_dt = datetime.fromisoformat(str(expiry_raw).strip())
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(hour=15, minute=30, second=0, microsecond=0, tzinfo=IST)
            ref_dt = datetime.fromtimestamp(ref_ts, IST)
            rem_sec = (exp_dt - ref_dt).total_seconds()
            if rem_sec <= 0.0:
                return 1.0 / (365.0 * 375.0)
            return max(1.0 / (365.0 * 375.0), rem_sec / (365.0 * 86400.0))
        except (TypeError, ValueError, OverflowError):
            return None

    def _update_shadow_futures_observables(
        self,
        *,
        symbol: str,
        tick: dict,
        depth: dict,
        ltp: float,
        raw_ofi: float,
        is_index_fut: bool,
    ) -> None:
        token = tick.get("instrument_token")
        ex_ts = self._epoch(tick.get("exchange_timestamp"))
        rx_ts = self._epoch(tick.get("local_receipt_ts")) or self._now()
        ts = ex_ts if ex_ts > 0.0 else rx_ts
        book_ok, _micro, _, _, _ = validate_l2_depth(depth, levels=5)

        acc_tr = self.shadow_acc_ofi.setdefault(symbol, AccOFITracker())
        acc_res = acc_tr.update(raw_ofi, token=token, ts=ts, book_valid=book_ok)

        spoof_tr = self.shadow_spoof_trackers.setdefault(symbol, SpoofIntegrityTracker())
        spoof_res = spoof_tr.update(depth, ltp=ltp, token=token, ts=ts)

        meta = self.universe_metadata.get(symbol, {})
        try:
            tick_size = float(tick.get("tick_size") or meta.get("tick_size") or 0.05)
        except (TypeError, ValueError, OverflowError):
            tick_size = 0.05
        if not math.isfinite(tick_size) or tick_size <= 0.0:
            tick_size = 0.05

        self.shadow_latest_futures[symbol] = {
            "symbol": symbol,
            "depth": self._clone_depth(depth),
            "exchange_ts": ex_ts if ex_ts > 0.0 else None,
            "receipt_ts": rx_ts,
            "token": token,
            "tick_size": tick_size,
            "ltp": ltp,
            "acc_ofi": acc_res,
            "s_spoof": spoof_res,
        }

        if not is_index_fut or not book_ok:
            return

        prefix = "BANKNIFTY" if symbol.upper().startswith("BANKNIFTY") else "NIFTY"
        raw_spot = tick.get("underlying_spot")
        ref_spot = float(raw_spot) if isinstance(raw_spot, (int, float)) and math.isfinite(raw_spot) and raw_spot > 0 else ltp
        # Evaluate nearest 2 spot-ATM strikes per CE/PE side (covering ATM & ITM_1)
        for opt_side in ("CE", "PE"):
            cands: list[tuple[float, str, str]] = []
            for opt_sym, opt_info in self.shadow_latest_options.items():
                if not opt_sym.upper().startswith(prefix) or not opt_sym.upper().endswith(opt_side):
                    continue
                strike = opt_info.get("strike")
                if not isinstance(strike, (int, float)) or not math.isfinite(strike):
                    continue
                dist = abs(float(strike) - ref_spot)
                cands.append((dist, str(opt_info.get("expiry") or "9999-99-99"), opt_sym))
            if not cands:
                continue
            cands.sort(key=lambda x: (x[0], x[1], x[2]))
            for _idx, (_, _, best_opt_sym) in enumerate(cands[:2]):
                opt_info = self.shadow_latest_options[best_opt_sym]
                t_years = self._compute_time_to_expiry_years(opt_info.get("expiry"), ts)
                if t_years is None:
                    continue
                tc_res = self.shadow_t_cross_tracker.evaluate(
                    future_symbol=symbol,
                    option_symbol=best_opt_sym,
                    future_depth=depth,
                    option_depth=opt_info.get("depth"),
                    future_exchange_ts=ex_ts if ex_ts > 0.0 else None,
                    future_receipt_ts=rx_ts,
                    option_exchange_ts=opt_info.get("exchange_ts"),
                    option_receipt_ts=opt_info.get("receipt_ts") or rx_ts,
                    strike=float(opt_info["strike"]),
                    time_to_expiry_years=t_years,
                    option_type=opt_side,
                    fut_tick_size=tick_size,
                    future_token=token,
                    option_token=opt_info.get("token"),
                )
                if tc_res.get("valid"):
                    self.shadow_latest_t_cross[(symbol, best_opt_sym)] = {"ts": ts, **tc_res}
                if _idx == 0 and (tc_res.get("valid") or "STALE_CROSS_BOOK" in tc_res.get("flags", []) or "INVALID_DENOM" in tc_res.get("flags", [])):
                    if len(self.shadow_t_cross_samples) < 50000:
                        self.shadow_t_cross_samples.append({
                            "ts": ts,
                            "future_symbol": symbol,
                            "option_symbol": best_opt_sym,
                            "option_type": opt_side,
                            **tc_res,
                        })

    def _record_shadow_alert_observables(
        self,
        *,
        tradingsymbol: str,
        expected_prefix: str,
        telemetry: Any,
        reason: str,
        ofi_z: float,
        audit_payload: dict,
    ) -> None:
        fut_info = None
        for fut_sym, info in self.shadow_latest_futures.items():
            if fut_sym.upper().startswith(expected_prefix):
                fut_info = info
                break
        opt_info = self.shadow_latest_options.get(tradingsymbol)
        tc_res = None
        if fut_info is not None and opt_info is not None:
            ref_ts = fut_info.get("exchange_ts") or fut_info.get("receipt_ts") or self._now()
            pair_key = (fut_info["symbol"], tradingsymbol)
            cached_tc = self.shadow_latest_t_cross.get(pair_key) if hasattr(self, "shadow_latest_t_cross") else None
            if cached_tc is not None and abs(float(cached_tc.get("ts", -1.0)) - float(ref_ts)) <= 1e-6:
                tc_res = cached_tc
            else:
                t_years = self._compute_time_to_expiry_years(getattr(telemetry, "expiry", None), ref_ts)
                if t_years is not None:
                    eval_tc = self.shadow_t_cross_tracker.evaluate(
                        future_symbol=fut_info["symbol"],
                        option_symbol=tradingsymbol,
                        future_depth=fut_info.get("depth"),
                        option_depth=opt_info.get("depth"),
                        future_exchange_ts=fut_info.get("exchange_ts"),
                        future_receipt_ts=fut_info.get("receipt_ts") or ref_ts,
                        option_exchange_ts=opt_info.get("exchange_ts"),
                        option_receipt_ts=opt_info.get("receipt_ts") or ref_ts,
                        strike=float(getattr(telemetry, "strike")),
                        time_to_expiry_years=t_years,
                        option_type=str(getattr(telemetry, "option_type", "")).strip().upper(),
                        fut_tick_size=float(fut_info.get("tick_size") or 0.05),
                        future_token=fut_info.get("token"),
                        option_token=opt_info.get("token"),
                    )
                    if eval_tc.get("valid"):
                        tc_res = eval_tc
                        self.shadow_latest_t_cross[pair_key] = {"ts": ref_ts, **eval_tc}
                    elif cached_tc is not None and (float(ref_ts) - float(cached_tc.get("ts", 0.0))) <= 10.0:
                        tc_res = cached_tc
                    else:
                        tc_res = eval_tc
        self.shadow_alert_records.append({
            "ts": self._now(),
            "symbol": tradingsymbol,
            "future_symbol": fut_info["symbol"] if fut_info else None,
            "option_type": getattr(telemetry, "option_type", None),
            "reason": reason,
            "ofi_z": ofi_z,
            "vwap_z_dir": audit_payload.get("vwap_z_dir"),
            "acc_ofi": fut_info.get("acc_ofi") if fut_info else None,
            "s_spoof_fut": fut_info.get("s_spoof") if fut_info else None,
            "s_spoof_opt": opt_info.get("s_spoof") if opt_info else None,
            "t_cross_eval": tc_res,
        })

    def _discard_symbol_state(self, symbol: str) -> None:
        """Do not retain a book or cumulative-volume baseline across inactivity."""
        for name in (
            "ofi_trackers", "ster_engines",
            "holt_trackers", "micro_atr", "vwap_trackers", "latest_ltp", "latest_volume",
            "latest_mid", "last_signal_time", "signal_rejection_reasons", "kobp_trackers",
            "kernel_trackers", "prev_depths", "hawkes_trackers", "manifold_engines",
            "manifold_out_buffers", "diamond_engines", "diamond_telemetry",
            "diamond_diagnostics", "last_tick_time", "shadow_timestamp_status",
            "shadow_last_activity", "futures_lob_refill_trackers"
        ):
            if hasattr(self, name):
                getattr(self, name).pop(symbol, None)
        with self._histogram_lock:
            self.ofi_histogram.pop(symbol, None)
            self.ofi_histogram_records.pop(symbol, None)

    def load_local_universe(self, strict: bool = False) -> bool:
        """Bootstrap before threads start, or strictly reload on the tick owner."""
        try:
            today = self._trading_day()
            version = universe_file_version(self.universe_path) if strict else None
            new_metadata = load_universe_with_metadata(
                self.universe_path,
                strict=strict,
                now=datetime.combine(today, datetime.now(IST).time(), tzinfo=IST),
            )
            if strict and (
                universe_file_version(self.universe_path) != version
                or self._trading_day() != today
            ):
                raise ValueError("universe file/session changed during reload")
        except (OSError, ValueError, TypeError) as error:
            logging.warning("[Scanner] Keeping prior universe: %s", error)
            return False

        new_symbols = list(new_metadata.keys())
        active_symbols = set(self.symbols)
        print(f"Loading local states for {len(new_symbols)} liquid symbols...")
        for sym in active_symbols.difference(new_symbols):
            self._discard_symbol_state(sym)
        for sym in new_symbols:
            if (
                sym not in active_symbols
                or sym not in self.ofi_trackers
                or sym not in self.ster_engines
            ):
                self._initialize_symbol_trackers(sym, new_metadata[sym])

        # Bootstrap and tick processing share this path; publish only fully initialized symbols.
        self.universe_metadata = new_metadata
        self.symbols = new_symbols
        if strict:
            self._last_universe_signature = (version, today)
        print(f"Mapped {len(self.symbols)} symbols successfully for HFT scanning.")
        return True

    def _refresh_universe_if_due(self, now: float | None = None) -> bool:
        """Poll every five monotonic seconds, retrying unacknowledged invalid writes."""
        now = self._now() if now is None else now
        last_refresh = self._last_universe_refresh
        if last_refresh is not None and now - last_refresh < 5.0:
            return False
        self._last_universe_refresh = now
        try:
            signature = (universe_file_version(self.universe_path), self._trading_day())
            if signature == self._last_universe_signature:
                return False
            return self.load_local_universe(strict=True)
        except (OSError, ValueError, TypeError) as error:
            logging.warning("[Scanner] Unable to check universe update: %s", error)
            return False

    def _compute_market_open_ts(self, d):
        # Anchor the timestamp calculation to IST
        dt_ist = datetime.combine(d, dt_time(9, 15, 0), tzinfo=IST)
        return dt_ist.timestamp()

    def _record_ofi_observation(
        self,
        symbol: str,
        ofi_z: float,
        *,
        timestamp: str | None = None,
    ) -> None:
        """Record every finite candidate before any entry cooldown decision.

        ``ofi_histogram`` intentionally stores the raw floating-point z as its key;
        rounding here would make the reported percentiles selection- and bucket-
        dependent.  ``ofi_histogram_records`` supplies a timestamped audit trail,
        while the count map keeps the old lightweight inspection API.
        """
        if not math.isfinite(ofi_z):
            return
        lock = getattr(self, "_histogram_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._histogram_lock = lock
        with lock:
            histogram = self.ofi_histogram.setdefault(symbol, {})
            raw_z = float(ofi_z)
            histogram[raw_z] = histogram.get(raw_z, 0) + 1
            records = getattr(self, "ofi_histogram_records", None)
            if records is None:
                records = {}
                self.ofi_histogram_records = records
            records.setdefault(symbol, []).append({"timestamp": timestamp, "z": raw_z})
            self.tick_count += 1
            if self.tick_count % 10_000 == 0:
                hist_str = ", ".join(f"{key:.6g}:{value}" for key, value in sorted(histogram.items()))
                logging.info(
                    "📊 [OFI DISTRIBUTION] symbol=%s observations=%d raw_values={%s}",
                    symbol,
                    sum(histogram.values()),
                    hist_str,
                )

    @staticmethod
    def _histogram_value_at(histogram: Dict[float, int], index: int) -> float:
        """Return the sorted sample at zero-based ``index`` without expanding it."""
        if index < 0:
            raise IndexError(index)
        remaining = index
        for value, count in sorted(histogram.items()):
            if remaining < count:
                return value
            remaining -= count
        raise IndexError(index)

    @classmethod
    def _histogram_percentile(cls, histogram: Dict[float, int], percentile: float) -> float:
        count = sum(histogram.values())
        if count == 0:
            return math.nan
        if count == 1:
            return next(iter(histogram))
        position = (count - 1) * percentile
        lower = math.floor(position)
        upper = math.ceil(position)
        lower_value = cls._histogram_value_at(histogram, lower)
        upper_value = cls._histogram_value_at(histogram, upper)
        return lower_value + (upper_value - lower_value) * (position - lower)

    def _ofi_histogram_rows(self, timestamp: str | None = None) -> list[dict[str, float | int | str]]:
        """Snapshot per-symbol raw-z statistics for the timestamped CSV writer."""
        lock = getattr(self, "_histogram_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._histogram_lock = lock
        with lock:
            histograms = {
                symbol: dict(histogram)
                for symbol, histogram in self.ofi_histogram.items()
            }
        report_timestamp = timestamp or datetime.now(IST).isoformat()
        rows = []
        for symbol, histogram in sorted(histograms.items()):
            n = sum(histogram.values())
            if n == 0:
                continue
            rows.append({
                "timestamp": report_timestamp,
                "symbol": symbol,
                "n": n,
                "p50": self._histogram_percentile(histogram, 0.50),
                "p90": self._histogram_percentile(histogram, 0.90),
                "p99": self._histogram_percentile(histogram, 0.99),
            })
        return rows

    def _write_ofi_histogram_csv(
        self,
        csv_path: str | Path | None = None,
        *,
        timestamp: str | None = None,
    ) -> None:
        """Append timestamped per-symbol n/P50/P90/P99 rows to the histogram CSV."""
        import csv

        path = Path(csv_path) if csv_path is not None else Path("logs") / "ofi_histogram.csv"
        path.parent.mkdir(parents=True, exist_ok=True)
        write_header = not path.exists()
        with path.open("a", newline="") as handle:
            writer = csv.DictWriter(
                handle,
                fieldnames=["timestamp", "symbol", "n", "p50", "p90", "p99"],
            )
            if write_header:
                writer.writeheader()
            for row in self._ofi_histogram_rows(timestamp=timestamp):
                writer.writerow({
                    **row,
                    "p50": f"{row['p50']:.6f}",
                    "p90": f"{row['p90']:.6f}",
                    "p99": f"{row['p99']:.6f}",
                })

    def _in_signal_cooldown(self, symbol: str, now: float | None = None) -> bool:
        now = self._now() if now is None else now
        last_signal = self.last_signal_time.get(symbol)
        if last_signal is None:
            return False
        elapsed = now - last_signal
        cooldown_sec = float(os.environ.get("SMART_TRADING_SIGNAL_COOLDOWN_SECONDS", str(SIGNAL_COOLDOWN_SECONDS)))
        return 0.0 <= elapsed < cooldown_sec

    def _in_post_loss_cooldown(self, symbol: str, now: float | None = None) -> bool:
        post_loss_cooldown = float(os.environ.get("SMART_TRADING_POST_LOSS_COOLDOWN_SECONDS", "0.0"))
        if post_loss_cooldown <= 0.0:
            return False
        now = self._now() if now is None else now
        last_loss_map = getattr(self, "last_loss_time", None)
        if not isinstance(last_loss_map, dict):
            return False
        last_loss = last_loss_map.get(symbol)
        if last_loss is None:
            return False
        elapsed = now - last_loss
        return 0.0 <= elapsed < post_loss_cooldown

    def record_loss(self, symbol: str, now: float | None = None) -> None:
        """Record a closed loss on an underlying or symbol to enforce post-loss quarantine."""
        now = self._now() if now is None else now
        if not hasattr(self, "last_loss_time") or not isinstance(self.last_loss_time, dict):
            self.last_loss_time = {}
        self.last_loss_time[symbol] = now

    def _signal_quality_reason(self, symbol: str, now: float | None = None) -> str | None:
        """Return the configured signal-quality veto reason for ``symbol``."""
        if self._in_post_loss_cooldown(symbol, now=now):
            return "REJECTED_POST_LOSS_COOLDOWN"
        if self._in_signal_cooldown(symbol, now=now):
            return "REJECTED_COOLDOWN"
        return None

    def _execute_daily_rollover(self, new_date):
        """
        Executes an atomic daily rollover across the entire instrument registry.
        Uses a full blind reset (no seeded/decayed carry-over from yesterday). 
        This means every trading day opens with a mandatory blackout on discretionary 
        entries until each instrument re-accumulates its warm-up window. A faster 
        seeded warm-up (priming variance from the pre-open auction snapshot) was 
        considered and deferred as a separate, separately-tested enhancement.
        """
        import logging
        logging.info(f"🔄 [ROLLOVER] IST Midnight Crossed. Executing atomic state flush for {new_date}.")
        
        # 1. Update rollover date to prevent re-firing today
        self.current_trading_day = new_date
        
        # 2. Recompute 09:15 open timestamp for the new day
        self.market_open_ts = self._compute_market_open_ts(new_date)
        
        # Reset every STER/OFI and per-symbol baseline.  In particular, do not
        # carry yesterday's VWAP, midpoint, volume, or entropy history into the
        # next session.
        self._reset_shadow_kernels("daily_rollover")
        for sym in self.symbols:
            self._initialize_symbol_trackers(sym, self.universe_metadata.get(sym, {}))
        self.macro_tracker = MacroRegimeTracker()
        if hasattr(self, "regime_layer") and hasattr(self.regime_layer, "load_oi_walls_from_morning_intel"):
            self.regime_layer.load_oi_walls_from_morning_intel(
                trading_date=new_date.isoformat() if hasattr(new_date, "isoformat") else str(new_date)
            )

        # Clear ephemeral state trackers to prevent massive negative delta
        # calculations and stale audit rows on Day 2.
        self.latest_ltp.clear()
        self.latest_volume.clear()
        self.latest_mid.clear()
        self.last_signal_time.clear()
        if hasattr(self, "weekly_fwd_cache") and isinstance(self.weekly_fwd_cache, dict):
            self.weekly_fwd_cache.clear()
        if hasattr(self, "weekly_fwd_health") and isinstance(self.weekly_fwd_health, dict):
            self.weekly_fwd_health.clear()
        if hasattr(self, "data_health_monitors") and isinstance(self.data_health_monitors, dict):
            self.data_health_monitors.clear()
        if hasattr(self, "data_health_quarantined") and isinstance(self.data_health_quarantined, dict):
            self.data_health_quarantined.clear()
        for _attr in (
            "feed_health_scorers",
            "option_health_scorers",
            "ofi_gap_degraded_until_snap",
            "ofi_gap_degraded_until_ts",
            "ofi_gap_degraded_reason",
            "_last_symbol_tick_ts",
        ):
            _store = getattr(self, _attr, None)
            if isinstance(_store, dict):
                _store.clear()
        if hasattr(self, "last_loss_time") and isinstance(self.last_loss_time, dict):
            self.last_loss_time.clear()
        if getattr(self, "entry_engine_v2", None) is not None:
            self.entry_engine_v2.reset_session()
        self._last_entry_v2_record = None
        self.signal_rejection_reasons.clear()
        self.expected_seq = 0
        with self._histogram_lock:
            self.ofi_histogram.clear()
            self.ofi_histogram_records.clear()
            self.tick_count = 0
            
        logging.info(f"✅ [ROLLOVER] Atomic flush complete for {len(self.symbols)} instruments.")

    def _process_tick(self, tick: dict):
        self._ensure_plumbing_diagnostics_state()
        self.global_last_tick_time = self._now()
        self._expire_inactive_shadow_state()

        if self.is_offline_alerted:
            logging.info("[CONNECTION RESTORED] Ticks resumed.")
            self.is_offline_alerted = False

        if tick.get("type") == "control":
            if tick.get("event") == "reconnect":
                ctrl_ts = self._epoch(tick.get("ts") or tick.get("local_receipt_ts"))
                self._ensure_v2_physics_state()
                if getattr(self, "graduated_gap_recovery_enabled", False):
                    logging.info("♻️ [Scanner] Reconnect control message; applying graduated OFI gap recovery.")
                    self._handle_reconnect_or_gap_recovery(event_ts=ctrl_ts or None, reason="ws_reconnect")
                else:
                    logging.info("♻️ [Scanner] Reconnect control message; resetting feed baselines.")
                    self._reset_flow_trackers()
                self._last_stream_seq.clear()
                self._last_tick_dedup_key.clear()
                try:
                    self.expected_seq = int(tick["seq"]) + 1
                except (KeyError, TypeError, ValueError):
                    self.expected_seq = 0
                self.expected_priority_seq = 0
            return

        self.diagnostics_counters["websocket_ticks_received"] += 1

        is_priority_stream = tick.get("stream") == "DERIVATIVE_PRIORITY"
        stream_key = "DERIVATIVE_PRIORITY" if is_priority_stream else "REGULAR"
        tick_seq = tick.get("priority_seq" if is_priority_stream else "seq")
        if tick_seq is not None:
            try:
                sequence = int(tick_seq)
            except (TypeError, ValueError):
                sequence = None
            if sequence is not None:
                prev_seq = self._last_stream_seq.get(stream_key)
                expected_attr = "expected_priority_seq" if is_priority_stream else "expected_seq"
                expected_sequence = getattr(self, expected_attr, 0)
                if prev_seq is not None and sequence == prev_seq:
                    self.diagnostics_counters["duplicate_tick_updates_rejected"] += 1
                    return
                self._last_stream_seq[stream_key] = sequence
                if expected_sequence > 0 and sequence != expected_sequence:
                    self._ensure_v2_physics_state()
                    if getattr(self, "graduated_gap_recovery_enabled", False):
                        logging.warning(
                            "🚨 [Scanner] %s SEQUENCE GAP. Expected %s, got %s; graduated gap recovery.",
                            "DERIVATIVE" if is_priority_stream else "REGULAR",
                            expected_sequence,
                            sequence,
                        )
                        gap_ts = self._epoch(tick.get("local_receipt_ts") or tick.get("exchange_timestamp"))
                        self._handle_reconnect_or_gap_recovery(event_ts=gap_ts or None, reason="zmq_seq_gap")
                    else:
                        logging.critical(
                            "🚨 [Scanner] %s SEQUENCE GAP. Expected %s, got %s. Resetting flow state.",
                            "DERIVATIVE" if is_priority_stream else "REGULAR",
                            expected_sequence,
                            sequence,
                        )
                        self._reset_flow_trackers()
                setattr(self, expected_attr, sequence + 1)

        symbol = tick.get("symbol")
        # Option frames are a separate observation lane.  Cache them before
        # applying the scanner-universe filter, then stop: no option tick may
        # initialize OFI/STER state, emit an alert, or reach the Reactor.
        if self._is_option_tick(tick):
            self._cache_option_tick(tick)
            return
        index_future_underlying = self._index_future_underlying(tick)
        # Cool down the economic signal source, not the expiring broker symbol.
        # This keeps a future rollover from reopening the same index lane
        # immediately under a new tradingsymbol.
        signal_key = index_future_underlying or tick.get("symbol")
        if not symbol or (symbol not in self.symbols and index_future_underlying is None):
            return

        try:
            ltp = float(tick.get("last_price", 0.0))
        except (TypeError, ValueError):
            return
        if not math.isfinite(ltp) or ltp <= 0:
            return
        if self._is_duplicate_symbol_tick(symbol=symbol, tick=tick, ltp=ltp):
            self.diagnostics_counters["duplicate_tick_updates_rejected"] += 1
            return

        # Update macro state if it's a macro symbol
        if symbol in MACRO_SYMBOLS:
            macro_ts = (
                self._epoch(tick.get("exchange_timestamp"))
                or self._epoch(tick.get("local_receipt_ts"))
            )
            if macro_ts <= 0.0:
                return
            self.macro_tracker.on_tick(symbol, ltp, macro_ts)
            # Index feeds are normally macro-only.  A replay/adaptor that has
            # already emitted an explicit directional candidate may opt into
            # the shadow evaluation seam without making the index or its
            # option contract a tradeable scanner symbol.  Ordinary live Kite
            # index ticks do not carry either field and remain inert here.
            if symbol in OPTION_INDEX_SYMBOLS:
                candidate_marker = tick.get(
                    "index_directional_candidate",
                    tick.get("directional_candidate"),
                )
                candidate_direction = (
                    candidate_marker
                    if isinstance(candidate_marker, str)
                    else tick.get("direction")
                    if candidate_marker
                    else None
                )
                if isinstance(candidate_direction, str):
                    atr = tick.get("underlying_atr")
                    if atr is None:
                        tracker = getattr(self, "micro_atr", {}).get(symbol)
                        atr = getattr(tracker, "atr", None)
                    self._maybe_evaluate_option_shadow(
                        symbol,
                        tick,
                        ltp,
                        direction=candidate_direction,
                        underlying_atr=atr,
                        candidate=True,
                    )
            return

        # Receipt freshness is feed evidence, not a value the scanner may invent.
        # A synthetic wall-clock fallback lets replay/adaptor packets bypass the
        # reactor freshness gate and corrupts latency measurements.
        local_receipt_ts = self._epoch(tick.get("local_receipt_ts"))
        if local_receipt_ts > 0.0 and local_receipt_ts < self.market_open_ts:
            return

        if symbol not in self.ofi_trackers or symbol not in self.ster_engines:
            self._initialize_symbol_trackers(symbol, self.universe_metadata.get(symbol, {}))

        tick_health_ts = (
            local_receipt_ts
            if local_receipt_ts > 0.0
            else (self._epoch(tick.get("exchange_timestamp")) or self._now())
        )
        self._classify_inter_tick_gap(symbol, tick_health_ts)

        try:
            cumulative_vol = float(tick.get("volume_traded", tick.get("volume", 0)) or 0)
        except (TypeError, ValueError):
            cumulative_vol = 0.0

        fut_scorer = self.feed_health_scorers.get(symbol)
        if fut_scorer is None:
            fut_scorer = FeedHealthScorer(is_option=False)
            self.feed_health_scorers[symbol] = fut_scorer
        fut_scorer.update(
            receipt_ts=tick_health_ts,
            exchange_ts=self._epoch(tick.get("exchange_timestamp")) or None,
            depth=tick.get("depth"),
            ltp=ltp,
            cumulative_volume=cumulative_vol,
        )

        if getattr(self, "data_health_gate_enabled", False):
            if not self._apply_data_health_gate(symbol, tick, local_receipt_ts):
                return

        self.latest_ltp[symbol] = ltp

        prev_vol = self.latest_volume.get(symbol, cumulative_vol)
        delta_vol = cumulative_vol - prev_vol
        self.latest_volume[symbol] = cumulative_vol

        official_vwap = float(tick.get("average_price") or tick.get("average_traded_price") or tick.get("vwap") or 0.0)
        if official_vwap > 0.0:
            self.vwap_trackers[symbol].sync_official(official_vwap, cumulative_vol)
        elif delta_vol > 0:
            self.vwap_trackers[symbol].update(ltp, delta_vol)

        if symbol not in self.micro_atr:
            self.micro_atr[symbol] = MicroATRTracker(alpha=0.01)
        self.micro_atr[symbol].update(ltp)
        current_atr = max(self.micro_atr[symbol].atr, ltp * 0.001)

        if not hasattr(self, "holt_trackers") or not isinstance(self.holt_trackers, dict):
            self.holt_trackers = {}
        if symbol not in self.holt_trackers:
            self.holt_trackers[symbol] = HoltLinearTracker(alpha=0.1, beta=0.05)
        holt_level, holt_trend = self.holt_trackers[symbol].update(ltp)

        t_now = self._now()
        depth = tick.get("depth")

        if not depth or not depth.get("buy") or not depth.get("sell"):
            return

        best_bid = depth["buy"][0]["price"]
        best_ask = depth["sell"][0]["price"]
        mid_price = (best_bid + best_ask) / 2.0

        prev_mid = self.latest_mid.get(symbol, mid_price)
        delta_mid = mid_price - prev_mid
        self.latest_mid[symbol] = mid_price

        if not hasattr(self, "latest_microprice"):
            self.latest_microprice = {}
        curr_micro = get_microprice(depth)
        if curr_micro is None:
            curr_micro = mid_price
        prev_micro = self.latest_microprice.get(symbol, curr_micro)
        delta_micro = curr_micro - prev_micro
        self.latest_microprice[symbol] = curr_micro

        # Approximate signed volume by price change direction (and touch/microprice when mid is flat)
        if delta_mid > 0:
            signed_volume = delta_vol
        elif delta_mid < 0:
            signed_volume = -delta_vol
        elif delta_vol > 0 and getattr(self, "step1_bugfix_enabled", False):
            if ltp >= best_ask or delta_micro > 0.0:
                signed_volume = delta_vol
            elif ltp <= best_bid or delta_micro < 0.0:
                signed_volume = -delta_vol
            else:
                signed_volume = 0.0
        else:
            signed_volume = 0

        # Calculate raw depth imbalance
        total_bid_qty = sum(level["quantity"] for level in depth["buy"])
        total_ask_qty = sum(level["quantity"] for level in depth["sell"])
        total_qty = total_bid_qty + total_ask_qty
        raw_depth_imb = (total_bid_qty - total_ask_qty) / total_qty if total_qty > 0 else 0.0

        # KOBP Update
        kobp_data = self.kobp_trackers[symbol].update(depth["buy"], depth["sell"], ltp)
        ema_kobp = kobp_data["ema_kobp"]
        _raw_k = kobp_data.get("net_kobp")
        raw_kobp = float(ema_kobp if _raw_k is None else _raw_k)

        # Kinetic Order Book Passive Replenishment & Iceberg Reload Tracking
        if not hasattr(self, "futures_lob_refill_trackers"):
            self.futures_lob_refill_trackers = {}
        curr_b0_p = float(best_bid)
        curr_b0_q = float(depth["buy"][0]["quantity"])
        curr_a0_p = float(best_ask)
        curr_a0_q = float(depth["sell"][0]["quantity"])
        sym_lot = float(self.universe_metadata.get(symbol, {}).get("lot_size", 65.0) or 65.0)

        if symbol not in self.futures_lob_refill_trackers:
            self.futures_lob_refill_trackers[symbol] = {
                "prev_ask_p": curr_a0_p,
                "prev_ask_q": curr_a0_q,
                "prev_bid_p": curr_b0_p,
                "prev_bid_q": curr_b0_q,
                "ema_refill_ask": 0.0,
                "ema_refill_bid": 0.0,
            }
        else:
            refill_state = self.futures_lob_refill_trackers[symbol]
            p_ap = refill_state["prev_ask_p"]
            p_aq = refill_state["prev_ask_q"]
            p_bp = refill_state["prev_bid_p"]
            p_bq = refill_state["prev_bid_q"]

            # Ask refill on buy volume (Calm Seller Iceberg)
            if delta_vol > 0 and delta_mid >= 0 and p_ap > 0:
                if abs(curr_a0_p - p_ap) < 1e-5:
                    dq_ask = curr_a0_q - p_aq
                    refill_ask = max(0.0, dq_ask + delta_vol)
                    rho_inst_ask = refill_ask / max(delta_vol, sym_lot)
                    refill_state["ema_refill_ask"] = 0.80 * refill_state["ema_refill_ask"] + 0.20 * min(5.0, rho_inst_ask)
                elif curr_a0_p > p_ap:
                    refill_state["ema_refill_ask"] = 0.50 * refill_state["ema_refill_ask"]
            elif delta_vol == 0 and abs(curr_a0_p - p_ap) < 1e-5 and curr_a0_q > p_aq:
                dq_ask = curr_a0_q - p_aq
                rho_inst_ask = dq_ask / sym_lot
                refill_state["ema_refill_ask"] = 0.85 * refill_state["ema_refill_ask"] + 0.15 * min(5.0, rho_inst_ask)

            # Bid refill on sell volume (Calm Buyer Accumulation)
            if delta_vol > 0 and delta_mid <= 0 and p_bp > 0:
                if abs(curr_b0_p - p_bp) < 1e-5:
                    dq_bid = curr_b0_q - p_bq
                    refill_bid = max(0.0, dq_bid + delta_vol)
                    rho_inst_bid = refill_bid / max(delta_vol, sym_lot)
                    refill_state["ema_refill_bid"] = 0.80 * refill_state["ema_refill_bid"] + 0.20 * min(5.0, rho_inst_bid)
                elif curr_b0_p < p_bp:
                    refill_state["ema_refill_bid"] = 0.50 * refill_state["ema_refill_bid"]
            elif delta_vol == 0 and abs(curr_b0_p - p_bp) < 1e-5 and curr_b0_q > p_bq:
                dq_bid = curr_b0_q - p_bq
                rho_inst_bid = dq_bid / sym_lot
                refill_state["ema_refill_bid"] = 0.85 * refill_state["ema_refill_bid"] + 0.15 * min(5.0, rho_inst_bid)

            refill_state["prev_ask_p"] = curr_a0_p
            refill_state["prev_ask_q"] = curr_a0_q
            refill_state["prev_bid_p"] = curr_b0_p
            refill_state["prev_bid_q"] = curr_b0_q
        
        # --- ZERO-LATENCY STRUCTURAL SL EVALUATION ---
        if symbol in self.open_positions:
            open_trades = self.open_positions[symbol]
            for trade in open_trades:
                direction = trade.get("direction")
                entry = trade.get("entry_price")
                if not entry:
                    continue
                
                from src.core.clock import age_seconds
                entry_ts = trade.get("entry_timestamp")
                trade_age = age_seconds(entry_ts) if entry_ts else 0
                
                mfe_rupees = (ltp - entry) if direction == "BUY" else (entry - ltp)
                mfe_atr = mfe_rupees / current_atr if current_atr > 0 else 0
                
                if current_atr > 0:
                    atr_bps = (current_atr / ltp) * 10000
                    dynamic_threshold = min(0.8, 0.4 + (atr_bps * 0.01))
                    
                    is_exit = False
                    exit_reason = ""
                    
                    if mfe_atr < 0.5:
                        if direction == "BUY" and ema_kobp < -dynamic_threshold - 0.4:
                            is_exit, exit_reason = True, f"🛑 STRUCTURAL SL BREAKDOWN (KOBP: {ema_kobp:.2f})"
                        elif direction == "SELL" and ema_kobp > dynamic_threshold + 0.4:
                            is_exit, exit_reason = True, f"🛑 STRUCTURAL SL BREAKDOWN (KOBP: {ema_kobp:.2f})"
                        
                        elif trade_age > 60 and mfe_atr < 0:
                            if direction == "BUY" and ema_kobp < -0.25:
                                is_exit, exit_reason = True, f"🔪 TIME-DECAY SCRATCH (Age: {int(trade_age)}s, KOBP: {ema_kobp:.2f})"
                            elif direction == "SELL" and ema_kobp > 0.25:
                                is_exit, exit_reason = True, f"🔪 TIME-DECAY SCRATCH (Age: {int(trade_age)}s, KOBP: {ema_kobp:.2f})"
                    
                    # Alpha Exhaustion Harvest: Lock profit once peak move reached >= +0.50 ATR and momentum exhausts
                    if not is_exit and mfe_atr >= 0.50 and trade_age >= 25:
                        if direction == "BUY" and ema_kobp <= 0.05:
                            is_exit, exit_reason = True, f"🎯 ALPHA EXHAUSTION HARVEST (MFE: +{mfe_atr:.2f} ATR, Age: {int(trade_age)}s)"
                        elif direction == "SELL" and ema_kobp >= -0.05:
                            is_exit, exit_reason = True, f"🎯 ALPHA EXHAUSTION HARVEST (MFE: +{mfe_atr:.2f} ATR, Age: {int(trade_age)}s)"
                    
                    if is_exit:
                        print(f"🚨 {exit_reason} | {symbol} {direction} | LTP: {ltp}")
                        self.sender.send_alert(
                            symbol=symbol,
                            reason=exit_reason,
                            ltp=ltp,
                            direction="EMERGENCY_LIQUIDATE",
                            trade_id=trade.get("trade_id", symbol),
                            depth=depth,
                            entropy=0.0,
                            residual=0.0,
                            kyles_lambda=0.0,
                            atr=current_atr,
                            ofi_z=0.0,
                            ofi_invalid=True,
                            timestamp=self._audit_timestamp(tick),
                            local_receipt_ts=self._epoch(tick.get("local_receipt_ts")),
                            exchange_timestamp=self._epoch(tick.get("exchange_timestamp")),
                            ofi_raw=0.0,
                            ofi_moment=0.0,
                            ofi_sigma=0.0,
                            ofi_n_obs=0,
                            ster_state="N/A",
                            ster_smoothed_imbalance=0.0,
                            lower_circuit_limit=tick.get("lower_circuit_limit"),
                            upper_circuit_limit=tick.get("upper_circuit_limit"),
                        )
        # --- END ZERO-LATENCY SL ---

        self.ofi_trackers[symbol].update(depth)
        self._advance_degraded_recovery_after_ofi(symbol, tick_health_ts)
        tracker = self.ofi_trackers[symbol]
        raw_ofi_z = tracker.innovation_z
        ofi_invalid = not tracker.is_ready or not math.isfinite(raw_ofi_z)

        # Diamond is fed only by a packet whose current daemon metadata has
        # passed the full identity cross-check. Cached universe metadata alone
        # is not sufficient evidence for the current tick.
        is_index_fut = index_future_underlying is not None
        if getattr(self, "shadow_observables_enabled", False):
            self._update_shadow_futures_observables(
                symbol=symbol,
                tick=tick,
                depth=depth,
                ltp=ltp,
                raw_ofi=getattr(tracker, "latest_raw_ofi", math.nan),
                is_index_fut=is_index_fut,
            )
        if is_index_fut:
            if not hasattr(self, "diamond_engines") or not isinstance(self.diamond_engines, dict):
                self.diamond_engines = {}
            if symbol not in self.diamond_engines:
                # A symbol reset may retain its immediately preceding failed
                # observation for audit. A newly constructed engine always
                # starts a fresh diagnostic epoch.
                for name in ("diamond_telemetry", "diamond_diagnostics"):
                    state = getattr(self, name, None)
                    if isinstance(state, dict):
                        state.pop(symbol, None)
                meta = self.universe_metadata.get(symbol, {})
                lot_size = meta.get("lot_size", 65.0)
                try:
                    lot_size = float(lot_size)
                except (TypeError, ValueError, OverflowError):
                    lot_size = 65.0
                self.diamond_engines[symbol] = DiamondMicrostructureEngine(lot_size=max(1.0, lot_size))

        diamond = getattr(self, "diamond_engines", {}).get(symbol)
        if diamond is not None:
            local_ts = self._epoch(tick.get("local_receipt_ts"))
            # Exchange timestamps are second-resolution on the feed and repeat
            # across many packets. Receipt time is the ordering clock for the
            # observational sidecar; exchange time remains provenance only.
            diamond_ts = local_ts if local_ts > 0.0 else None
            if diamond_ts is None:
                self.diamond_telemetry[symbol] = {
                    "valid": False,
                    "reason": "TIMESTAMP_UNAVAILABLE",
                    "confidence": 0.0,
                    "displacement_ratio": 0.0,
                    "net_refill_ratio": 0.0,
                    "deep_retention": 0.5,
                    "absorption_score": 0.5,
                    "effective_depth": 1.0,
                    "depth_capacity": 0.0,
                }
                if not hasattr(self, "diamond_diagnostics") or not isinstance(self.diamond_diagnostics, dict):
                    self.diamond_diagnostics = {}
                diag = self.diamond_diagnostics.setdefault(symbol, {
                    "tick_count": 0,
                    "valid_count": 0,
                    "last_eval_ns": 0,
                    "last_reason": "",
                })
                diag["tick_count"] += 1
                diag["last_reason"] = "TIMESTAMP_UNAVAILABLE"
            else:
                raw_direction = tracker.latest_raw_ofi
                diamond_z = raw_ofi_z if math.isfinite(raw_ofi_z) else (
                    1.0 if raw_direction > 0.0 else -1.0 if raw_direction < 0.0 else 0.0
                )
                try:
                    t0 = time.perf_counter_ns()
                    diamond_metrics = diamond.on_futures_tick(
                        depth,
                        diamond_ts,
                        ofi_z=diamond_z,
                        cumulative_volume=cumulative_vol,
                        ltp=ltp,
                        sigma_atr=current_atr,
                    )
                    t_eval_ns = time.perf_counter_ns() - t0
                    self.diamond_telemetry[symbol] = {
                        "valid": diamond_metrics.valid,
                        "reason": diamond_metrics.reason,
                        "confidence": diamond_metrics.confidence,
                        "displacement_ratio": diamond_metrics.displacement_ratio,
                        "net_refill_ratio": diamond_metrics.net_refill_ratio,
                        "deep_retention": diamond_metrics.deep_retention,
                        "absorption_score": diamond_metrics.absorption_score,
                        "effective_depth": diamond_metrics.effective_depth,
                        "depth_capacity": diamond_metrics.depth_capacity,
                    }
                    if not hasattr(self, "diamond_diagnostics") or not isinstance(self.diamond_diagnostics, dict):
                        self.diamond_diagnostics = {}
                    diag = self.diamond_diagnostics.setdefault(symbol, {
                        "tick_count": 0,
                        "valid_count": 0,
                        "last_eval_ns": 0,
                        "last_reason": "",
                    })
                    diag["tick_count"] += 1
                    if diamond_metrics.valid:
                        diag["valid_count"] += 1
                    diag["last_eval_ns"] = t_eval_ns
                    diag["last_reason"] = diamond_metrics.reason
                except Exception as exc:
                    logger.error("[DiamondMicrostructure] sidecar exception on %s: %s", symbol, exc)
                    self.diamond_telemetry[symbol] = {
                        "valid": False,
                        "reason": "ENGINE_EXCEPTION",
                        "confidence": 0.0,
                        "displacement_ratio": 0.0,
                        "net_refill_ratio": 0.0,
                        "deep_retention": 0.5,
                        "absorption_score": 0.5,
                        "effective_depth": 1.0,
                        "depth_capacity": 0.0,
                    }
                    if not hasattr(self, "diamond_diagnostics") or not isinstance(self.diamond_diagnostics, dict):
                        self.diamond_diagnostics = {}
                    diag = self.diamond_diagnostics.setdefault(symbol, {
                        "tick_count": 0,
                        "valid_count": 0,
                        "last_eval_ns": 0,
                        "last_reason": "",
                    })
                    diag["tick_count"] += 1
                    diag["last_reason"] = "ENGINE_EXCEPTION"

        from src.math.trading_calcy import TradingCalcy
        inst_type = self.universe_metadata.get(symbol, {}).get("instrument_type") or "OPT"
        # Use the daemon's instrument-master tick for derivatives.  The generic
        # price-band helper cannot distinguish an index future's venue tick from
        # an option tick and previously treated both as ₹0.05.
        raw_tick_size = tick.get("tick_size")
        try:
            candidate_tick_size = float(raw_tick_size)
        except (TypeError, ValueError, OverflowError):
            candidate_tick_size = float("nan")
        tick_size = (
            candidate_tick_size
            if math.isfinite(candidate_tick_size) and candidate_tick_size > 0.0
            else TradingCalcy.get_tick_size(ltp, instrument_type=inst_type)
        )
        spread = best_ask - best_bid

        if index_future_underlying is not None:
            official_vwap_early = float(
                tick.get("average_price") or tick.get("average_traded_price") or tick.get("vwap") or 0.0
            )
            tracker_vwap_early = getattr(getattr(self, "vwap_trackers", {}).get(symbol), "vwap", 0.0)
            vwap_for_state = (
                official_vwap_early
                if official_vwap_early > 0.0
                else (tracker_vwap_early if tracker_vwap_early > 0.0 else ltp)
            )
            self._apply_futures_state_updates_once(
                index_underlying=index_future_underlying,
                future_symbol=symbol,
                tick=tick,
                depth=depth,
                ltp=ltp,
                vwap_fut=vwap_for_state,
                cumulative_vol=cumulative_vol,
                atr_fut=current_atr,
                t_state=t_now,
                tick_size=tick_size,
            )
            if index_future_underlying in ("NIFTY", "NIFTY 50") and getattr(self, "entry_engine_mode", EntryMode.OLD) != EntryMode.OLD:
                v2_rec = self._evaluate_entry_engine_v2_on_futures_tick(
                    future_symbol=symbol,
                    index_underlying=index_future_underlying,
                    tick=tick,
                    depth=depth,
                    ltp=ltp,
                    vwap_fut=vwap_for_state,
                    cumulative_vol=cumulative_vol,
                    atr_fut=current_atr,
                    tick_health_ts=tick_health_ts,
                    ofi_z=raw_ofi_z if math.isfinite(raw_ofi_z) else 0.0,
                    kobp_fut=ema_kobp,
                )
                if getattr(self, "entry_engine_mode", EntryMode.OLD) == EntryMode.NEW:
                    if (
                        v2_rec is not None
                        and v2_rec.decision == "ENTER"
                        and not self._in_signal_cooldown(signal_key, now=t_now)
                    ):
                        v2_audit_fields = self._evaluate_shadow(
                            symbol,
                            tick,
                            depth,
                            tracker,
                            {"state": v2_rec.current_flow_state},
                            tick_size=tick_size,
                            spread=spread,
                        )
                        promoted = self._promote_entry_v2_candidate(
                            rec=v2_rec,
                            future_symbol=symbol,
                            index_underlying=index_future_underlying,
                            tick=tick,
                            future_atr=current_atr,
                            future_depth=depth,
                            audit_fields=v2_audit_fields,
                            ofi_z=raw_ofi_z if math.isfinite(raw_ofi_z) else 0.0,
                            ofi_invalid=ofi_invalid,
                        )
                        if promoted:
                            self.last_signal_time[signal_key] = t_now
                    return

        if ofi_invalid:
            # Shadow telemetry remains observational during OFI warm-up.  Do
            # not update STER or active decision state just to create a record.
            self._evaluate_shadow(
                symbol,
                tick,
                depth,
                tracker,
                {"state": "OFI_NOT_READY"},
                tick_size=tick_size,
                spread=spread,
            )
            return

        # Preserve the full, finite candidate stream even when cooldown or a
        # later STER veto suppresses the entry.  This is the tuning/audit feed.
        self._record_ofi_observation(
            symbol,
            raw_ofi_z,
            timestamp=self._audit_timestamp(tick),
        )

        ster_res = self.ster_engines[symbol].update(
            ts=t_now,
            delta_mid=delta_mid,
            signed_volume=signed_volume,
            raw_depth_imbalance=raw_depth_imb,
            ofi=tracker.latest_raw_ofi
        )
        
        entropy = ster_res["entropy_production"]
        residual = ster_res["absorption_residual"]
        lam = ster_res["kyles_lambda"]

        signal_quality_reason = self._signal_quality_reason(signal_key)
        if signal_quality_reason:
            self.signal_rejection_reasons[signal_key] = signal_quality_reason
            self._evaluate_shadow(
                symbol,
                tick,
                depth,
                tracker,
                ster_res,
                tick_size=tick_size,
                spread=spread,
            )
            return

        # Entropy & Residual Triggers
        # Long: Entropy expanding (state dispersion) + Negative Residual (Absorption of selling pressure)
        # Short: Entropy expanding + Positive Residual (Absorption of buying pressure)

        entropy_threshold = 2.0
        residual_threshold = current_atr * 0.1  # Dynamic residual threshold based on micro volatility

        official_vwap = float(tick.get("average_price") or tick.get("average_traded_price") or tick.get("vwap") or 0.0)
        vwap = official_vwap if official_vwap > 0.0 else self.vwap_trackers[symbol].vwap
        from src.execution.paper_umpire import classify_instrument_ticker, get_lot_size
        inst_type = classify_instrument_ticker(symbol)
        is_fno = inst_type in ("OPT", "FUT")
        lot_size = get_lot_size(symbol) if is_fno else 1

        # Dynamic Expiry Regime & Volatility profile
        macro_now = self._macro_now()
        macro_state = self.macro_tracker.get_state(now=macro_now) if hasattr(self, "macro_tracker") else {}
        vix_info = macro_state.get("INDIA VIX", {})
        raw_vix_delta = vix_info.get("delta_5m") or 0.0
        vix_delta = raw_vix_delta / 100.0 if raw_vix_delta > 1.0 else raw_vix_delta

        # Global Macro Panic Circuit Breaker (VIX shock, USDINR spike, Crude shock)
        if hasattr(self, "macro_tracker"):
            is_panic, panic_reason = self.macro_tracker.check_macro_panic(
                now=macro_now,
                vix_level_limit=28.0,
                vix_spike_pct=8.0,
                usdinr_spike_pct=0.40,
                crude_spike_pct=2.5,
            )
            if is_panic:
                logger.warning(f"Macro Panic Circuit Breaker active: {panic_reason}. Vetoing {symbol}.")
                return

        # Baseline thresholding; DTE profiles dynamically govern derivative regimes.
        min_ofi_z = 3.5
        target_mult = 2.5
        clean_symbol = str(symbol).strip().upper()
        if is_fno or clean_symbol in INDEX_CANONICAL_NAME:
            import re

            canonical_underlying = OPTION_INDEX_SYMBOLS.get(
                symbol,
                INDEX_CANONICAL_NAME.get(clean_symbol),
            )
            if canonical_underlying is None:
                match = re.match(r"^([A-Z]+)", clean_symbol)
                canonical_underlying = (
                    INDEX_CANONICAL_NAME.get(match.group(1), match.group(1))
                    if match is not None
                    else ""
                )

            today_date = getattr(self, "current_trading_day", None) or self._trading_day()
            if isinstance(today_date, datetime):
                eval_ts = today_date
            else:
                exch_epoch = self._epoch(tick.get("exchange_timestamp"))
                if exch_epoch > 0:
                    t_dt = datetime.fromtimestamp(exch_epoch, tz=IST)
                    if dt_time(9, 15) <= t_dt.time() <= dt_time(15, 40):
                        eval_ts = t_dt
                    else:
                        eval_ts = datetime.combine(today_date, dt_time(10, 0), tzinfo=IST)
                else:
                    now = datetime.fromtimestamp(self._epoch_now(tick), IST)
                    if dt_time(9, 15) <= now.time() <= dt_time(15, 40):
                        eval_ts = datetime.combine(today_date, now.time(), tzinfo=IST)
                    else:
                        eval_ts = datetime.combine(today_date, dt_time(10, 0), tzinfo=IST)

            resolver = getattr(self, "option_resolver", None)
            if resolver is None:
                default_path = Path(__file__).resolve().parents[2] / "data" / "instruments.json"
                if default_path.exists():
                    try:
                        resolver = OptionResolver(default_path)
                        self.option_resolver = resolver
                    except (OSError, ValueError, TypeError) as res_err:
                        logger.debug("OptionResolver fallback initialization failed in scanner: %s", res_err)
                        resolver = None
            regime_profile = ExpiryRegimeManager.get_regime_profile(
                eval_ts,
                vix_delta=vix_delta,
                resolver=resolver,
                underlying=canonical_underlying,
            )
            # Expiry profiles may tighten the gate, but can never lower the
            # global statistical admission floor.  This keeps normal and 0-DTE
            # lanes on one auditable OFI contract.
            min_ofi_z = max(OFI_Z_ENTRY_THRESHOLD, regime_profile.min_ofi_z_threshold)
            target_mult = 2.5 * regime_profile.target_multiplier

        # Macro Veto: If Crude Oil surges > 2.5% in 5m, veto long breakouts on crude-sensitive underlyings
        crude_info = macro_state.get("CRUDEOIL", {})
        crude_delta = crude_info.get("delta_5m") or 0.0
        crude_veto_long = (
            crude_delta > 2.5 and (
                symbol.startswith("NIFTY")
                or symbol in {"NIFTY", "NIFTY 50", "BANKNIFTY", "NIFTY BANK"}
            )
        )

        # NIFTY 50 Macro Directional Beta Alignment
        nifty_info = macro_state.get("NIFTY 50", {})
        nifty_delta = nifty_info.get("delta_5m")

        # Directive #005/#008/#011 shadow seam.  It is evaluated only after the
        # active DepthOFI/STER values are complete and returns a fail-closed
        # payload on any shadow-side exception.
        ofi_z = tracker.latest_innovation_z
        audit_fields = self._evaluate_shadow(
            symbol,
            tick,
            depth,
            tracker,
            ster_res,
            tick_size=tick_size,
            spread=spread,
        )
        if symbol in getattr(self, "diamond_telemetry", {}):
            audit_fields["diamond_microstructure"] = dict(self.diamond_telemetry[symbol])


        if not hasattr(self, "consecutive_ofi_hits"):
            self.consecutive_ofi_hits = {}
        min_ofi_hits = getattr(self, "min_consecutive_ofi_ticks", None)
        if min_ofi_hits is None:
            min_ofi_hits = 2 if index_future_underlying else SCANNER_MIN_OFI_CONSECUTIVE_TICKS

        min_raw_ofi = max(int(15 * lot_size), 300) if index_future_underlying else 3000
        high_conv_raw_ofi = max(int(45 * lot_size), 900) if index_future_underlying else 6000
        if ofi_z > min_ofi_z and (tracker.latest_moment_ofi > min_raw_ofi or tracker.latest_raw_ofi > min_raw_ofi):
            hits = self.consecutive_ofi_hits.get(symbol, 0) + 1
            self.consecutive_ofi_hits[symbol] = hits
            self.consecutive_ofi_hits[symbol + "_SHORT"] = 0
            if not hasattr(self, "_ofi_hit_last_qual_time"):
                self._ofi_hit_last_qual_time = {}
            self._ofi_hit_last_qual_time[symbol] = t_now
            if not hasattr(self, "breakout_anchor_price"):
                self.breakout_anchor_price = {}
            if not hasattr(self, "breakout_anchor_microprice"):
                self.breakout_anchor_microprice = {}
            if hits == 1:
                self.breakout_anchor_price[symbol] = ltp
                self.breakout_anchor_microprice[symbol] = curr_micro
            is_high_conviction = ofi_z >= 4.5 and (
                tracker.latest_moment_ofi >= high_conv_raw_ofi
                or tracker.latest_raw_ofi >= high_conv_raw_ofi
            )
            required_hits = 1 if is_high_conviction and not index_future_underlying else min_ofi_hits
            if hits < required_hits:
                return # Require consecutive ticks confirming breakout persistence unless high conviction institutional sweep
            anchor_price = self.breakout_anchor_price.get(symbol, ltp)
            anchor_micro = self.breakout_anchor_microprice.get(symbol, curr_micro)
            micro_lifted = (delta_micro > 0.0) or (curr_micro > anchor_micro)
            refill_state = getattr(self, "futures_lob_refill_trackers", {}).get(symbol, {})
            rho_ask_val = refill_state.get("ema_refill_ask", 0.0)
            flat_ask_depleting = (ltp == anchor_price and micro_lifted and rho_ask_val < 1.0)
            if index_future_underlying and hits >= 2 and ltp <= anchor_price and not flat_ask_depleting:
                logger.info(
                    "Veto %s BUY: Absorption wall - zero price impact (LTP %.2f <= anchor %.2f despite %d hits OFI Z %.2f)",
                    symbol, ltp, anchor_price, hits, ofi_z,
                )
                if ltp < anchor_price:
                    self.consecutive_ofi_hits[symbol] = 0
                    self.breakout_anchor_price.pop(symbol, None)
                    self.breakout_anchor_microprice.pop(symbol, None)
                return # Veto: Passive seller absorbing buying flow
            if ltp < anchor_price:
                logger.info(
                    "Veto %s BUY: Absorption wall (LTP %.2f < anchor %.2f despite OFI Z %.2f)",
                    symbol, ltp, anchor_price, ofi_z,
                )
                self.consecutive_ofi_hits[symbol] = 0
                self.breakout_anchor_price.pop(symbol, None)
                self.breakout_anchor_microprice.pop(symbol, None)
                return # Veto: Passive seller absorbing buying flow
            if crude_veto_long:
                return # Veto: Macro Crude surge adverse pressure
            live_bull_turn = (
                (holt_trend > 0.10 * tick_size and ema_kobp >= 0.05)
                or (micro_lifted and raw_kobp >= 0.05)
            )
            underlying_macro_name = index_future_underlying or (
                "NIFTY 50" if "NIFTY" in symbol and "BANK" not in symbol else (
                    "NIFTY BANK" if "BANK" in symbol else "NIFTY 50"
                )
            )
            idx_state = macro_state.get(underlying_macro_name, {})
            idx_delta = idx_state.get("delta_5m")
            if idx_delta is None and underlying_macro_name != "NIFTY 50":
                idx_delta = nifty_delta
            if idx_delta is not None and idx_delta < -0.20 and not live_bull_turn:
                logger.info(f"Veto {symbol} BUY: {underlying_macro_name} adverse index momentum (delta_5m={idx_delta:.2f}% < -0.20%)")
                return
            regime_z = getattr(tracker, "regime_z", 0.0)
            if isinstance(regime_z, (int, float)) and regime_z < -0.35 and not live_bull_turn:
                return # Veto: Adverse order flow regime (severe sell pressure)
            max_spread = self._signal_spread_limit(
                spread=spread,
                atr=current_atr,
                tick_size=tick_size,
                is_index_future=index_future_underlying is not None,
            )
            if spread > max_spread:
                logger.info(f"Veto {symbol} BUY: Spread {spread:.2f} > max allowed {max_spread:.2f}")
                return # Veto: Spread

            # KOBP Hostile Wall Veto (Axiom 4: Never buy into severe seller absorption wall)
            from src.core.config import FUTURES_HOSTILE_WALL_KOBP, FUTURES_ICEBERG_RELOAD_THRESHOLD
            kobp_wall_limit = -FUTURES_HOSTILE_WALL_KOBP
            if ema_kobp < kobp_wall_limit and raw_kobp < 0.0:
                logger.info(f"Veto {symbol} BUY: Hostile seller wall (KOBP ema={ema_kobp:.4f}, raw={raw_kobp:.4f} < {kobp_wall_limit:.2f})")
                return # Veto: Severe seller wall blocking upward displacement

            # Futures Iceberg Ask Reload Veto (Calm Seller Absorption Wall)
            if rho_ask_val >= FUTURES_ICEBERG_RELOAD_THRESHOLD and ltp <= anchor_price:
                logger.info(
                    "Veto %s BUY: Calm seller iceberg absorption wall (rho_ask=%.2f >= %.2f at anchor %.2f)",
                    symbol, rho_ask_val, FUTURES_ICEBERG_RELOAD_THRESHOLD, anchor_price
                )
                return # Veto: Passive seller iceberg absorption wall

            # Fee viability gate
            target_price = ltp + target_mult * current_atr
            
            raw_qty = int((self.risk_profile["deployable_capital"] * self.risk_profile["max_single_position_exposure_pct"]) / ltp)
            expected_qty = max(lot_size, (raw_qty // lot_size) * lot_size)
            
            if not index_future_underlying and not TradingCalcy.check_fee_viability_gate(
                entry_price=ltp,
                target_price=target_price,
                qty=expected_qty,
                instrument_type=inst_type,
                is_fno=is_fno,
                direction="BUY"
            ):
                return # Veto: Expected ATR cannot cover friction hurdle

            # Options Strike Wall Defense: Veto long entries directly into heavy Call OI walls unless high-conviction surge
            if (
                index_future_underlying is not None
                and not is_high_conviction
                and hasattr(self, "regime_layer")
                and hasattr(self.regime_layer, "is_near_options_wall")
            ):
                wall_spot = float(tick.get("underlying_spot", 0.0) or 0.0)
                if wall_spot <= 0.0:
                    wall_spot = float(self.latest_ltp.get(index_future_underlying, ltp))
                if self.regime_layer.is_near_options_wall(index_future_underlying, wall_spot, "LONG") is True:
                    logger.info(f"Veto {symbol} BUY: Near round-strike options wall (Spot {wall_spot:.2f} on {index_future_underlying})")
                    return

            # Micro-Trend Alignment: Veto counter-trend knife catching unless zero-lag microprice+book confirms turn
            if index_future_underlying is not None and not live_bull_turn and (
                holt_trend < -0.25 * tick_size or (holt_trend < -0.15 * tick_size and ltp <= holt_level)
            ):
                logger.info(f"Veto {symbol} BUY: Counter-trend knife catch (LTP {ltp:.2f}, Level {holt_level:.2f}, Trend {holt_trend:.4f} < 0)")
                return

            # VWAP Trend, Equilibrium & Stretch Filter (Generic & Universal Across All Regimes)
            if vwap > 0:
                deadband = 0.35 * current_atr if index_future_underlying is not None else 0.0
                base_stretch = (
                    max(3.5 * current_atr, 60.0 * tick_size)
                    if index_future_underlying is not None
                    else max(10.0 * current_atr, ltp * 0.15)
                )
                is_trend_continuation = (
                    index_future_underlying is not None
                    and live_bull_turn
                    and ltp >= anchor_price
                    and (ofi_z >= 2.5 or is_high_conviction)
                )

                # 1. Equilibrium Zone Veto (|LTP - VWAP| < deadband)
                # When price is oscillating right inside the equilibrium fair-value node,
                # veto chop unless high conviction institutional surge.
                if abs(ltp - vwap) < deadband and not is_high_conviction and not live_bull_turn:
                    logger.info(f"Veto {symbol} BUY: Inside VWAP equilibrium node (LTP {ltp:.2f} within VWAP {vwap:.2f} +/- deadband {deadband:.2f})")
                    return # Veto: Equilibrium chop

                # 2. Below VWAP Evaluation:
                # Allow 0.9999999 inflection entries below VWAP only when momentum, book pressure,
                # and runway to VWAP are all positive (symmetric with Supra-VWAP SHORT).
                if ltp < vwap:
                    # Require positive micro-trend / zero-lag book turn (not falling knife)
                    if not live_bull_turn:
                        logger.info(f"Veto {symbol} BUY: Sub-VWAP lacking positive momentum ignition (LTP {ltp:.2f} < VWAP {vwap:.2f}, Trend {holt_trend:.4f}, KOBP {ema_kobp:.4f})")
                        return
                    # Require sufficient runway back to VWAP resistance ceiling (>= 1.5 ATR) unless active trend reclaim
                    runway_to_vwap = vwap - ltp
                    min_runway = 1.5 * current_atr
                    if not is_trend_continuation and runway_to_vwap < min_runway:
                        logger.info(f"Veto {symbol} BUY: Insufficient runway to VWAP ceiling (LTP {ltp:.2f}, VWAP {vwap:.2f}, Runway {runway_to_vwap:.2f} < min {min_runway:.2f})")
                        return

                # 3. Above VWAP Climax vs Trend Continuation:
                # In confirmed trend continuation (super-trending regime), allow trend following;
                # downstream Q4 lead-lag and Q8 dynamic Welford dispersion guards protect against exhaustion.
                # In non-continuation / stale pushes, veto climax extension beyond base_stretch.
                if not is_trend_continuation and ltp > (vwap + base_stretch):
                    logger.info(f"Veto {symbol} BUY: Extreme climax extension without trend continuation (LTP {ltp:.2f} > VWAP {vwap:.2f} + stretch {base_stretch:.2f})")
                    return # Veto: Climax extension
                
            print(f"⚡ OFI TRIGGER (LONG) | {symbol} | OFI Z: {ofi_z:.2f} (min {min_ofi_z:.1f}) | KOBP: {ema_kobp:.4f} | LTP: {ltp} | VWAP: {vwap:.2f}")
            if index_future_underlying is not None:
                promoted = self._promote_index_future_option_candidate(
                    future_symbol=symbol,
                    index_underlying=index_future_underlying,
                    tick=tick,
                    direction="BUY",
                    future_atr=current_atr,
                    future_depth=depth,
                    reason="OFI_SURGE",
                    audit_fields=audit_fields,
                    ofi_z=ofi_z,
                    ofi_invalid=ofi_invalid,
                )
                if promoted or not getattr(self, "step1_bugfix_enabled", False):
                    self.last_signal_time[signal_key] = t_now
                return
            option_telemetry = self._maybe_evaluate_option_shadow(
                symbol,
                tick,
                ltp,
                direction="BUY",
                underlying_atr=current_atr,
                candidate=True,
            )
            self.sender.send_alert(
                symbol=symbol,
                reason="OFI Surge",
                ltp=ltp,
                direction="BUY",
                depth=depth,
                entropy=entropy,
                residual=residual,
                kyles_lambda=lam,
                atr=current_atr,
                ofi_z=ofi_z,
                ofi_invalid=ofi_invalid,
                instrument_type=inst_type,
                lot_size=lot_size,
                **{k: v for k, v in audit_fields.items() if k != "diamond_microstructure"},
            )
            # Promote to option contract alert when enabled and shadow approves
            if OPTIONS_TRADING_ENABLED:
                opt_audit_fields = (
                    {**audit_fields, "fwd_source": self.last_weekly_fwd_source}
                    if getattr(self, "last_weekly_fwd_source", None) is not None
                    else audit_fields
                )
                self._emit_option_alert(
                    option_telemetry,
                    spot_ltp=ltp,
                    spot_depth=depth,
                    spot_atr=current_atr,
                    reason="OFI Surge",
                    audit_fields=opt_audit_fields,
                    ofi_z=ofi_z,
                    ofi_invalid=ofi_invalid,
                )
            self.last_signal_time[signal_key] = t_now

        elif ofi_z < -min_ofi_z and (tracker.latest_moment_ofi < -min_raw_ofi or tracker.latest_raw_ofi < -min_raw_ofi):
            hits = self.consecutive_ofi_hits.get(symbol + "_SHORT", 0) + 1
            self.consecutive_ofi_hits[symbol + "_SHORT"] = hits
            self.consecutive_ofi_hits[symbol] = 0
            if not hasattr(self, "_ofi_hit_last_qual_time"):
                self._ofi_hit_last_qual_time = {}
            self._ofi_hit_last_qual_time[symbol + "_SHORT"] = t_now
            if not hasattr(self, "breakout_anchor_price"):
                self.breakout_anchor_price = {}
            if not hasattr(self, "breakout_anchor_microprice"):
                self.breakout_anchor_microprice = {}
            if hits == 1:
                self.breakout_anchor_price[symbol + "_SHORT"] = ltp
                self.breakout_anchor_microprice[symbol + "_SHORT"] = curr_micro
            is_high_conviction = ofi_z <= -4.5 and (
                tracker.latest_moment_ofi <= -high_conv_raw_ofi
                or tracker.latest_raw_ofi <= -high_conv_raw_ofi
            )
            required_hits = 1 if is_high_conviction and not index_future_underlying else min_ofi_hits
            if hits < required_hits:
                return # Require consecutive ticks confirming breakdown persistence unless high conviction institutional sweep
            anchor_price = self.breakout_anchor_price.get(symbol + "_SHORT", ltp)
            anchor_micro = self.breakout_anchor_microprice.get(symbol + "_SHORT", curr_micro)
            micro_dropped = (delta_micro < 0.0) or (curr_micro < anchor_micro)
            refill_state = getattr(self, "futures_lob_refill_trackers", {}).get(symbol, {})
            rho_bid_val = refill_state.get("ema_refill_bid", 0.0)
            flat_bid_depleting = (ltp == anchor_price and micro_dropped and rho_bid_val < 1.0)
            if index_future_underlying and hits >= 2 and ltp >= anchor_price and not flat_bid_depleting:
                logger.info(
                    "Veto %s SELL: Absorption floor - zero price impact (LTP %.2f >= anchor %.2f despite %d hits OFI Z %.2f)",
                    symbol, ltp, anchor_price, hits, ofi_z,
                )
                if ltp > anchor_price:
                    self.consecutive_ofi_hits[symbol + "_SHORT"] = 0
                    self.breakout_anchor_price.pop(symbol + "_SHORT", None)
                    self.breakout_anchor_microprice.pop(symbol + "_SHORT", None)
                return # Veto: Passive buyer absorbing selling flow
            if ltp > anchor_price:
                logger.info(
                    "Veto %s SELL: Absorption floor (LTP %.2f > anchor %.2f despite OFI Z %.2f)",
                    symbol, ltp, anchor_price, ofi_z,
                )
                self.consecutive_ofi_hits[symbol + "_SHORT"] = 0
                self.breakout_anchor_price.pop(symbol + "_SHORT", None)
                self.breakout_anchor_microprice.pop(symbol + "_SHORT", None)
                return # Veto: Passive buyer absorbing selling flow
            live_bear_turn = (
                (holt_trend < -0.10 * tick_size and ema_kobp <= -0.05)
                or (micro_dropped and raw_kobp <= -0.05)
            )
            underlying_macro_name = index_future_underlying or (
                "NIFTY 50" if "NIFTY" in symbol and "BANK" not in symbol else (
                    "NIFTY BANK" if "BANK" in symbol else "NIFTY 50"
                )
            )
            idx_state = macro_state.get(underlying_macro_name, {})
            idx_delta = idx_state.get("delta_5m")
            if idx_delta is None and underlying_macro_name != "NIFTY 50":
                idx_delta = nifty_delta
            if idx_delta is not None and idx_delta > 0.20 and not live_bear_turn:
                logger.info(f"Veto {symbol} SELL: {underlying_macro_name} adverse index momentum (delta_5m={idx_delta:.2f}% > +0.20%)")
                return
            regime_z = getattr(tracker, "regime_z", 0.0)
            if isinstance(regime_z, (int, float)) and regime_z > 0.35 and not live_bear_turn:
                return # Veto: Adverse order flow regime (severe buy pressure)
            max_spread = self._signal_spread_limit(
                spread=spread,
                atr=current_atr,
                tick_size=tick_size,
                is_index_future=index_future_underlying is not None,
            )
            if spread > max_spread:
                logger.info(f"Veto {symbol} SELL: Spread {spread:.2f} > max allowed {max_spread:.2f}")
                return # Veto: Spread

            # KOBP Hostile Wall Veto (Axiom 4: Never short into severe buyer absorption wall)
            from src.core.config import FUTURES_HOSTILE_WALL_KOBP, FUTURES_ICEBERG_RELOAD_THRESHOLD
            kobp_wall_limit = FUTURES_HOSTILE_WALL_KOBP
            if ema_kobp > kobp_wall_limit and raw_kobp > 0.0:
                logger.info(f"Veto {symbol} SELL: Hostile buyer wall (KOBP ema={ema_kobp:.4f}, raw={raw_kobp:.4f} > {kobp_wall_limit:.2f})")
                return # Veto: Severe buyer wall blocking downward displacement

            # Futures Iceberg Bid Reload Veto (Calm Buyer Absorption Floor)
            if rho_bid_val >= FUTURES_ICEBERG_RELOAD_THRESHOLD and ltp >= anchor_price:
                logger.info(
                    "Veto %s SELL: Calm buyer iceberg absorption floor (rho_bid=%.2f >= %.2f at anchor %.2f)",
                    symbol, rho_bid_val, FUTURES_ICEBERG_RELOAD_THRESHOLD, anchor_price
                )
                return # Veto: Passive buyer iceberg absorption floor

            # Fee viability gate
            target_price = ltp - target_mult * current_atr
            
            raw_qty = int((self.risk_profile["deployable_capital"] * self.risk_profile["max_single_position_exposure_pct"]) / ltp)
            expected_qty = max(lot_size, (raw_qty // lot_size) * lot_size)
            
            if not index_future_underlying and not TradingCalcy.check_fee_viability_gate(
                entry_price=ltp,
                target_price=target_price,
                qty=expected_qty,
                instrument_type=inst_type,
                is_fno=is_fno,
                direction="SELL"
            ):
                return # Veto: Expected ATR cannot cover friction hurdle

            # Options Strike Wall Defense: Veto short entries directly into heavy Put OI walls unless high-conviction dump
            if (
                index_future_underlying is not None
                and not is_high_conviction
                and hasattr(self, "regime_layer")
                and hasattr(self.regime_layer, "is_near_options_wall")
            ):
                wall_spot = float(tick.get("underlying_spot", 0.0) or 0.0)
                if wall_spot <= 0.0:
                    wall_spot = float(self.latest_ltp.get(index_future_underlying, ltp))
                if self.regime_layer.is_near_options_wall(index_future_underlying, wall_spot, "SHORT") is True:
                    logger.info(f"Veto {symbol} SELL: Near round-strike options wall (Spot {wall_spot:.2f} on {index_future_underlying})")
                    return

            # Micro-Trend Alignment: Veto counter-trend shorting unless zero-lag microprice+book confirms turn
            if index_future_underlying is not None and not live_bear_turn and (
                holt_trend > 0.25 * tick_size or (holt_trend > 0.15 * tick_size and ltp >= holt_level)
            ):
                logger.info(f"Veto {symbol} SELL: Counter-trend short into rally (LTP {ltp:.2f}, Level {holt_level:.2f}, Trend {holt_trend:.4f} > 0)")
                return

            # VWAP Trend, Equilibrium & Stretch Filter (Generic & Universal Across All Regimes)
            if vwap > 0:
                deadband = 0.35 * current_atr if index_future_underlying is not None else 0.0
                base_stretch = (
                    max(3.5 * current_atr, 60.0 * tick_size)
                    if index_future_underlying is not None
                    else max(10.0 * current_atr, ltp * 0.15)
                )
                is_trend_continuation = (
                    index_future_underlying is not None
                    and live_bear_turn
                    and ltp <= anchor_price
                    and (ofi_z <= -2.5 or is_high_conviction)
                )

                # 1. Equilibrium Zone Veto (|LTP - VWAP| < deadband)
                # When price is oscillating right inside the equilibrium fair-value node,
                # veto chop unless high conviction institutional surge.
                if abs(ltp - vwap) < deadband and not is_high_conviction and not live_bear_turn:
                    logger.info(f"Veto {symbol} SELL: Inside VWAP equilibrium node (LTP {ltp:.2f} within VWAP {vwap:.2f} +/- deadband {deadband:.2f})")
                    return # Veto: Equilibrium chop

                # 2. Above VWAP Evaluation:
                # Allow 0.9999999 inflection entries above VWAP only when momentum, book pressure,
                # and runway to VWAP are all negative (symmetric with Sub-VWAP BUY).
                if ltp > vwap:
                    # Require negative micro-trend / zero-lag book turn (not shorting into rally)
                    if not live_bear_turn:
                        logger.info(f"Veto {symbol} SELL: Supra-VWAP lacking negative momentum ignition (LTP {ltp:.2f} > VWAP {vwap:.2f}, Trend {holt_trend:.4f}, KOBP {ema_kobp:.4f})")
                        return
                    # Require sufficient runway back down to VWAP support floor (>= 1.5 ATR) unless active trend breakdown
                    runway_to_vwap = ltp - vwap
                    min_runway = 1.5 * current_atr
                    if not is_trend_continuation and runway_to_vwap < min_runway:
                        logger.info(f"Veto {symbol} SELL: Insufficient runway to VWAP floor (LTP {ltp:.2f}, VWAP {vwap:.2f}, Runway {runway_to_vwap:.2f} < min {min_runway:.2f})")
                        return

                # 3. Below VWAP Climax vs Trend Continuation:
                # In confirmed trend continuation (super-trending regime), allow breakdown scalps;
                # downstream Q4 lead-lag and Q8 dynamic Welford dispersion guards protect against capitulation.
                # In non-continuation / stale pushes, veto climax extension beyond base_stretch.
                if not is_trend_continuation and ltp < (vwap - base_stretch):
                    logger.info(f"Veto {symbol} SELL: Extreme climax extension without trend continuation (LTP {ltp:.2f} < VWAP {vwap:.2f} - stretch {base_stretch:.2f})")
                    return # Veto: Climax extension
                
            print(f"⚡ OFI TRIGGER (SHORT) | {symbol} | OFI Z: {ofi_z:.2f} (min {min_ofi_z:.1f}) | KOBP: {ema_kobp:.4f} | LTP: {ltp} | VWAP: {vwap:.2f}")
            if index_future_underlying is not None:
                promoted = self._promote_index_future_option_candidate(
                    future_symbol=symbol,
                    index_underlying=index_future_underlying,
                    tick=tick,
                    direction="SELL",
                    future_atr=current_atr,
                    future_depth=depth,
                    reason="OFI_DUMP",
                    audit_fields=audit_fields,
                    ofi_z=ofi_z,
                    ofi_invalid=ofi_invalid,
                )
                if promoted or not getattr(self, "step1_bugfix_enabled", False):
                    self.last_signal_time[signal_key] = t_now
                return
            option_telemetry = self._maybe_evaluate_option_shadow(
                symbol,
                tick,
                ltp,
                direction="SELL",
                underlying_atr=current_atr,
                candidate=True,
            )
            self.sender.send_alert(
                symbol=symbol,
                reason="OFI Dump",
                ltp=ltp,
                direction="SELL",
                depth=depth,
                entropy=entropy,
                residual=residual,
                kyles_lambda=lam,
                atr=current_atr,
                ofi_z=ofi_z,
                ofi_invalid=ofi_invalid,
                instrument_type=inst_type,
                lot_size=lot_size,
                **{k: v for k, v in audit_fields.items() if k != "diamond_microstructure"},
            )
            # Promote to option contract alert when enabled and shadow approves
            if OPTIONS_TRADING_ENABLED:
                opt_audit_fields = (
                    {**audit_fields, "fwd_source": self.last_weekly_fwd_source}
                    if getattr(self, "last_weekly_fwd_source", None) is not None
                    else audit_fields
                )
                self._emit_option_alert(
                    option_telemetry,
                    spot_ltp=ltp,
                    spot_depth=depth,
                    spot_atr=current_atr,
                    reason="OFI Dump",
                    audit_fields=opt_audit_fields,
                    ofi_z=ofi_z,
                    ofi_invalid=ofi_invalid,
                )
            self.last_signal_time[signal_key] = t_now
        else:
            # Time-based decay: allow institutional flow to persist across neutral
            # intermediate ticks. OFI is a first-difference (impulse), so a single
            # institutional sweep produces one qualifying tick then reverts to ~0.
            # Allow up to 10.0 seconds of silence to accommodate order book wall absorption.
            _OFI_PERSISTENCE_WINDOW_S = 10.0
            if hasattr(self, "consecutive_ofi_hits"):
                hit_times = getattr(self, '_ofi_hit_last_qual_time', {})
                for suffix in (symbol, symbol + "_SHORT"):
                    current_hits = self.consecutive_ofi_hits.get(suffix, 0)
                    if current_hits > 0:
                        last_qual = hit_times.get(suffix, 0.0)
                        if (t_now - last_qual) > _OFI_PERSISTENCE_WINDOW_S:
                            self.consecutive_ofi_hits[suffix] = 0
                            if hasattr(self, "breakout_anchor_price"):
                                self.breakout_anchor_price.pop(suffix, None)
                            if hasattr(self, "breakout_anchor_microprice"):
                                self.breakout_anchor_microprice.pop(suffix, None)
                    # else: no hits to decay

    def _zmq_listen_loop(self):
        print("Starting ZeroMQ Tick Consumer Reactor...")
        while not self._stop_event.is_set():
            # Atomically guard the rollover so it fires exactly once per day boundary
            today = self._trading_day()
            if today != self.current_trading_day:
                self._execute_daily_rollover(today)
            # The tick owner also refreshes during quiet feeds, before attempting recv.
            self._refresh_universe_if_due()

            processed_priority = False
            priority_socket = getattr(self, "zmq_priority_sub", None)
            if priority_socket is not None:
                # Drain the bounded derivative lane first, while leaving a
                # finite per-loop budget so ordinary feed health still makes
                # forward progress if a malformed producer floods this lane.
                for _ in range(64):
                    try:
                        msg = priority_socket.recv_string(flags=zmq.DONTWAIT)
                    except zmq.Again:
                        break
                    try:
                        tick = json.loads(msg)
                        self._process_tick(tick)
                    except Exception as e:
                        logging.error(f"Error processing priority ZMQ tick: {e}", exc_info=True)
                    processed_priority = True
            try:
                msg = self.zmq_sub.recv_string(flags=zmq.DONTWAIT)
                tick = json.loads(msg)
                self._process_tick(tick)
            except zmq.Again:
                if not processed_priority:
                    time.sleep(0.001) # 1ms sleep to prevent 100% CPU on empty ZMQ queue
            except Exception as e:
                import traceback
                print(f"Error parsing ZMQ tick: {e}")
                traceback.print_exc()

    def _sync_positions_loop(self):
        import logging
        from src.broker.factory import BrokerFactory
        broker = BrokerFactory.get_broker()
        logging.info("Starting Scanner Position Sync Loop...")
        prev_open_symbols = set()
        while not self._stop_event.is_set():
            try:
                open_trades = broker.get_open_positions()
                positions_by_sym = {}
                curr_open_symbols = set()
                for t in open_trades:
                    sym = t["symbol"]
                    curr_open_symbols.add(sym)
                    if sym not in positions_by_sym:
                        positions_by_sym[sym] = []
                    positions_by_sym[sym].append(t)
                self.open_positions = positions_by_sym

                # Auto-detect closed positions and trigger post-loss quarantine if closed at a loss
                closed_syms = prev_open_symbols - curr_open_symbols
                if closed_syms and hasattr(broker, "get_trades_for_date"):
                    try:
                        all_trades = broker.get_trades_for_date()
                        now_epoch = self._now()
                        for tr in all_trades:
                            tr_sym = tr.get("symbol") or tr.get("ticker")
                            if tr_sym in closed_syms and tr.get("status") in ("CLOSED", "COMPLETE"):
                                pnl = float(tr.get("pnl_rupees") or 0.0)
                                if pnl < -1e-6:
                                    und = "NIFTY" if "NIFTY" in str(tr_sym).upper() and "BANK" not in str(tr_sym).upper() else ("BANKNIFTY" if "BANK" in str(tr_sym).upper() else str(tr_sym))
                                    self.record_loss(und, now_epoch)
                                    self.record_loss(str(tr_sym), now_epoch)
                                    logging.warning("[Scanner] Post-loss quarantine activated for %s (loss: ₹%.2f)", und, pnl)
                    except Exception as err:
                        logging.debug("Post-loss sync check failed: %s", err)

                prev_open_symbols = curr_open_symbols
            except Exception as e:
                logging.error(f"Scanner position sync error: {e}")
            if self._stop_event.wait(1.0):
                break

    def _heartbeat_loop(self):
        import logging
        while not self._stop_event.is_set():
            if self._stop_event.wait(30):
                break

            self._expire_inactive_shadow_state()
            
            self._write_ofi_histogram_csv(self.log_path)
            
            # Read the last computed OFI innovation Z value from the active index futures
            nifty_sym = next((sym for sym in self.ofi_trackers if sym.startswith("NIFTY") and sym.endswith("FUT")), "NIFTY 50")
            banknifty_sym = next((sym for sym in self.ofi_trackers if sym.startswith("BANKNIFTY") and sym.endswith("FUT")), "NIFTY BANK")
            nifty_tracker = self.ofi_trackers.get(nifty_sym) or self.ofi_trackers.get("NIFTY 50")
            banknifty_tracker = self.ofi_trackers.get(banknifty_sym) or self.ofi_trackers.get("NIFTY BANK")

            def _fmt_tracker(tracker):
                if not tracker:
                    return "Offline"
                if not tracker.is_ready:
                    return f"Warmup ({tracker.n_obs}/{tracker.warmup_ticks} ticks)"
                z = tracker.latest_innovation_z
                regime = tracker.regime_z
                z_str = f"{z:+.2f}" if math.isfinite(z) else "+0.00"
                regime_str = f"{regime:+.2f}" if math.isfinite(regime) else "+0.00"
                return f"Z: {z_str} (Regime: {regime_str})"

            nifty_info = _fmt_tracker(nifty_tracker)
            banknifty_info = _fmt_tracker(banknifty_tracker)

            logging.info(f"💓 [Scanner Heartbeat] Active. Seq: {self.expected_seq} | NIFTY ({nifty_sym}): {nifty_info} | BANKNIFTY ({banknifty_sym}): {banknifty_info}")

    def start(self):
        print("Booting 110% Independent SCALPING Scanner (ZMQ Edition)...")
        self.load_local_universe()
        
        hb_thread = threading.Thread(target=self._heartbeat_loop, name="scanner-heartbeat", daemon=True)
        hb_thread.start()
        self._threads.append(hb_thread)

        sync_thread = threading.Thread(target=self._sync_positions_loop, name="scanner-sync", daemon=True)
        sync_thread.start()
        self._threads.append(sync_thread)

        zmq_thread = threading.Thread(target=self._zmq_listen_loop, name="scanner-zmq", daemon=True)
        zmq_thread.start()
        self._threads.append(zmq_thread)

        try:
            while not self._stop_event.is_set():
                time.sleep(1)
                
                # Fail-closed watchdog: break out if core tick consumer dies
                if not zmq_thread.is_alive():
                    logging.critical("🚨 [CRITICAL WATCHDOG] scanner-zmq thread died! Exiting process for supervisor recovery.")
                    break

                # Watchdog Check
                now_ist = datetime.now(IST)
                market_start = now_ist.replace(hour=9, minute=15, second=0, microsecond=0)
                market_end = now_ist.replace(hour=15, minute=30, second=0, microsecond=0)
                
                if market_start <= now_ist <= market_end:
                    if time.perf_counter() - self.global_last_tick_time > 30 and not self.is_offline_alerted:
                        print("\n\033[91m🚨 [CRITICAL ALERT] ZMQ WEBSOCKET STALLED / TICKER-DAEMON DROPPED!")
                        print("🚨 NO TICKS RECEIVED FOR >30 SECONDS DURING MARKET HOURS.")
                        print("🚨 ACTION REQUIRED: Check ticker_daemon.py status immediately!\033[0m\n")
                        import logging
                        logging.critical("[CRITICAL ALERT] ZMQ STALLED / TICKER-DAEMON DROPPED! No ticks for >30s.")
                        self.is_offline_alerted = True
        except KeyboardInterrupt:
            print("Shutting down scanner...")
        finally:
            self.stop()

    def stop(self) -> None:
        """Stop worker loops and close every ZeroMQ resource deterministically."""
        if self._closed:
            return
        self._stop_event.set()
        current = threading.current_thread()
        for thread in self._threads:
            if thread is not current and thread.is_alive():
                thread.join(timeout=2.0)

        if getattr(self, "zmq_sub", None) is not None and not self.zmq_sub.closed:
            self.zmq_sub.setsockopt(zmq.LINGER, 0)
            self.zmq_sub.close()
        if getattr(self, "zmq_priority_sub", None) is not None and not self.zmq_priority_sub.closed:
            self.zmq_priority_sub.setsockopt(zmq.LINGER, 0)
            self.zmq_priority_sub.close()
        sender_socket = getattr(getattr(self, "sender", None), "sock", None)
        if sender_socket is not None and not sender_socket.closed:
            sender_socket.setsockopt(zmq.LINGER, 0)
            sender_socket.close()
        sender_context = getattr(getattr(self, "sender", None), "context", None)
        if sender_context is not None and not sender_context.closed:
            sender_context.term()
        if getattr(self, "context", None) is not None and not self.context.closed:
            self.context.term()
        self._closed = True

if __name__ == "__main__":
    scanner = SovereignScanner()
    scanner.start()
