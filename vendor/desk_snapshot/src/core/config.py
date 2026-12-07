#!/usr/bin/env python3
from __future__ import annotations
import logging
import os
import sqlite3
import sys
from pathlib import Path
from typing import Final, TypedDict

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
PROJECT_ROOT = ROOT_DIR.parent
DATA_DIR = PROJECT_ROOT / "data" if (PROJECT_ROOT / "data").exists() else (ROOT_DIR / "data")
MASTER_DB = DATA_DIR / "database" / "smart_trading.db"
if not MASTER_DB.exists() and (DATA_DIR / "databases" / "smart_trading.db").exists():
    MASTER_DB = DATA_DIR / "databases" / "smart_trading.db"
elif not MASTER_DB.exists() and (DATA_DIR / "smart_trading.db").exists():
    MASTER_DB = DATA_DIR / "smart_trading.db"

# ---------------------------------------------------------------------------
# LOAD APPLICATION PROPERTIES (.env)
# ---------------------------------------------------------------------------
def _load_env_properties():
    env_file = ROOT_DIR / ".env"
    if env_file.exists():
        with open(env_file, "r") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    if "=" in line:
                        k, v = line.split("=", 1)
                        k = k.strip()
                        if k not in os.environ:
                            os.environ[k] = v.strip()

def _load_application_yaml() -> dict:
    yaml_file = ROOT_DIR / "config" / "application.yml"
    if yaml_file.exists():
        try:
            import yaml
            with open(yaml_file, "r", encoding="utf-8") as f:
                return yaml.safe_load(f) or {}
        except Exception as exc:
            import logging
            logging.getLogger(__name__).debug("Failed loading application.yml: %s", exc)
    return {}

APP_CONFIG: Final[dict] = _load_application_yaml()

if not os.environ.get("_SMART_TRADING_NO_DOTENV"):
    _load_env_properties()

_mode = os.environ.get("TRADING_MODE") or APP_CONFIG.get("active_mode") or "PAPER"
_mode = str(_mode).strip().upper()
if _mode not in ("LIVE", "PAPER"):
    import sys
    print(f"CRITICAL ERROR: TRADING_MODE must be explicitly set to 'LIVE' or 'PAPER'. Got: '{_mode}'. Check application.yml or .env.")
    sys.exit(1)
TRADING_MODE: Final[str] = _mode

# Centralized ledger table: every module imports this instead of hardcoding
# "paper_trades" or "live_trades". The broker, desk_server, eod_auditor, and
# scanner position-sync all reference this single symbol.
TRADES_TABLE: Final[str] = "live_trades" if TRADING_MODE == "LIVE" else "paper_trades"


# ---------------------------------------------------------------------------
# EPHEMERAL TICK CACHE (tmpfs)
# ---------------------------------------------------------------------------
# `ltp_cache` is a *reconstructible* cache: the ticker daemon refills it from the
# websocket within seconds of boot, so it must never be durable. `paper_trades` is the
# exact opposite -- an append-only ledger that must survive a crash. Splitting them lets
# the cache live in RAM (/dev/shm) and be written with synchronous=OFF, which removes the
# NVMe fsync() stall from the tick hot path, while the ledger keeps full WAL durability.
#
# This also removes the accidental coupling where a ledger write could touch the cache
# database at all.
#
# Override with SMART_TRADING_LTP_CACHE_DIR. If /dev/shm is missing or too small the engine
# degrades to a disk-backed cache and records why in EPHEMERAL_CACHE_FALLBACK_REASON so
# boot logs state the truth instead of silently regressing the latency budget.
_TMPFS_CANDIDATE = Path("/dev/shm")
_MIN_TMPFS_BYTES = 64 * 1024 * 1024  # 64 MB: ample for a few hundred symbols of L2 depth


def _resolve_ephemeral_cache_dir() -> tuple[Path, str | None]:
    """Pick the fastest writable home for the tick cache.

    Returns ``(directory, fallback_reason)``. ``fallback_reason`` is ``None`` when a
    RAM-backed filesystem was secured; otherwise it explains the disk fallback.
    """
    override = os.environ.get("SMART_TRADING_LTP_CACHE_DIR")
    if override:
        candidate = Path(override).expanduser()
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            return candidate, None
        except OSError as exc:
            return DATA_DIR / "databases", f"SMART_TRADING_LTP_CACHE_DIR={override!r} unusable ({exc})"

    try:
        stats = os.statvfs(_TMPFS_CANDIDATE)
        free_bytes = stats.f_bavail * stats.f_frsize
        if free_bytes < _MIN_TMPFS_BYTES:
            return DATA_DIR / "databases", (
                f"{_TMPFS_CANDIDATE} has only {free_bytes / 1e6:.1f} MB free "
                f"(need {_MIN_TMPFS_BYTES / 1e6:.0f} MB)"
            )
        cache_dir = _TMPFS_CANDIDATE / "smart_trading"
        cache_dir.mkdir(parents=True, exist_ok=True)
        return cache_dir, None
    except OSError as exc:
        return DATA_DIR / "databases", f"{_TMPFS_CANDIDATE} unavailable ({exc})"


LTP_CACHE_DIR, EPHEMERAL_CACHE_FALLBACK_REASON = _resolve_ephemeral_cache_dir()

#: Volatile tick cache. Never holds state that cannot be rebuilt from the feed.
LTP_CACHE_DB: Final[Path] = LTP_CACHE_DIR / "ltp_cache.db"

#: True when the tick cache is RAM-backed.
LTP_CACHE_IS_EPHEMERAL: Final[bool] = EPHEMERAL_CACHE_FALLBACK_REASON is None

class PaperRiskProfile(TypedDict):
    deployable_capital: float
    starting_risk_pct: float
    max_risk_pct: float
    max_single_position_exposure_pct: float
    max_total_exposure_pct: float
    max_open_positions: int
    daily_drawdown_lockout_pct: float
    min_reward_risk_ratio: float
    min_reward_to_fee_ratio: float
    max_daily_trades: int

# The entry gate must clear four times the estimated round-trip friction.  Keep
# this named so the paper/live profiles and the fee gate cannot drift apart.
REWARD_TO_FEE_MIN: Final[float] = 4.0

_paper_cfg = APP_CONFIG.get("profiles", {}).get("paper", {}) if isinstance(APP_CONFIG, dict) else {}
_live_cfg = APP_CONFIG.get("profiles", {}).get("live", {}) if isinstance(APP_CONFIG, dict) else {}

DAILY_MAX_LOSS: Final[float] = float(
    os.environ.get("SMART_TRADING_DAILY_MAX_LOSS")
    or _paper_cfg.get("daily_max_loss")
    or ("3500.0" if TRADING_MODE == "PAPER" else "1800.0")
)

PAPER_RISK_PROFILE: Final[PaperRiskProfile] = {
    "deployable_capital": float(_paper_cfg.get("deployable_capital", 50_000.0)),
    "starting_risk_pct": float(_paper_cfg.get("starting_risk_pct", 0.030)),
    "max_risk_pct": float(_paper_cfg.get("max_risk_pct", 0.035)),
    "max_single_position_exposure_pct": float(_paper_cfg.get("max_single_position_exposure_pct", 1.0)),
    "max_total_exposure_pct": float(_paper_cfg.get("max_total_exposure_pct", 1.0)),
    "max_open_positions": int(_paper_cfg.get("max_open_positions", 4)),
    "daily_drawdown_lockout_pct": float(_paper_cfg.get("daily_drawdown_lockout_pct", 1.0)),
    "min_reward_risk_ratio": float(_paper_cfg.get("min_reward_risk_ratio", 1.5)),
    "min_reward_to_fee_ratio": float(_paper_cfg.get("min_reward_to_fee_ratio", REWARD_TO_FEE_MIN)),
    "max_daily_trades": int(os.environ.get("MAX_DAILY_TRADES", _paper_cfg.get("max_daily_trades", 9999))),
}

# ---------------------------------------------------------------------------
# STATUTORY AND TAX CHARGES (SEBI & GST)
# ---------------------------------------------------------------------------
SEBI_TURNOVER_CHARGE_RATE: Final[float] = 0.000001
GST_RATE: Final[float] = 0.18

# F&O and Pure Options Schedule for TradingCalcy and friction engines
FO_BROKERAGE_PER_LEG: Final[float] = 20.0
FO_FUTURES_STT_SELL_RATE: Final[float] = 0.0002
FO_OPTIONS_STT_SELL_RATE: Final[float] = 0.0015
FO_STAMP_DUTY_BUY_RATE: Final[float] = 0.00003
NSE_FUT_TRANSACTION_CHARGE_RATE: Final[float] = 0.0000173
NSE_OPT_TRANSACTION_CHARGE_RATE: Final[float] = 0.0003553
# ---------------------------------------------------------------------------
# PRODUCT MANDATE: PURE OPTIONS ENGINE (0% EQUITY)
# ---------------------------------------------------------------------------
# Cover Orders (CO) are strictly barred for Options on NSE.
# The Pure CE/PE Options Architecture routes exclusively via MIS with software
# ratchets (tiered_ratchet_engine.py / wicket_keeper.py) and disaster stops.
DEFAULT_PRODUCT_TYPE: Final[str] = "MIS"
PRODUCT_TYPE_MIS_FALLBACK: Final[str] = "MIS"
VALID_PRODUCT_TYPES: Final[tuple[str, ...]] = ("MIS",)
CO_FALLBACK_TO_MIS: Final[bool] = False
# A local sanity guard only.  Kite enforces the venue's dynamic CO range; this
# prevents an obviously unsafe trigger from ever being submitted.  LIVE remains
# factory-blocked until venue-specific validation is implemented and tested.
CO_MAX_STOP_DISTANCE_PCT: Final[float] = 0.20

# ---------------------------------------------------------------------------
# OPTIONS (F&O) EXECUTION CONFIGURATION
# ---------------------------------------------------------------------------
OPTIONS_TRADING_ENABLED: Final[bool] = (
    os.environ.get("SMART_TRADING_OPTIONS_TRADING_ENABLED", "0")
).strip().lower() in {"1", "true", "yes"}
OPTIONS_PRODUCT_TYPE: Final[str] = "MIS"
OPTIONS_EXCHANGE: Final[str] = "NFO"
_options_cfg = _paper_cfg if TRADING_MODE == "PAPER" else _live_cfg
OPTIONS_MAX_CAPITAL_PER_TRADE: Final[float] = float(
    os.environ.get(
        "SMART_TRADING_OPTIONS_MAX_CAPITAL_PER_TRADE",
        str(_options_cfg.get("max_capital_per_trade", 40_000.0)),
    )
)
OPTIONS_MAX_LOTS: Final[int] = int(
    os.environ.get("SMART_TRADING_OPTIONS_MAX_LOTS", str(_options_cfg.get("max_lots", 1)))
)
OPTIONS_MIN_LOTS: Final[int] = int(
    os.environ.get("SMART_TRADING_OPTIONS_MIN_LOTS", str(_options_cfg.get("min_lots", 1)))
)
OPTIONS_MAX_HOLD_SECONDS: Final[int] = 180
OPTIONS_MIS_FORCE_EXIT_TIME: Final[str] = (
    os.environ.get("SMART_TRADING_OPTIONS_MIS_FORCE_EXIT_TIME", "15:20")
)
OPTIONS_MAX_RISK_PER_TRADE: Final[float] = float(
    os.environ.get(
        "SMART_TRADING_OPTIONS_MAX_RISK_PER_TRADE",
        str(_options_cfg.get("max_risk_per_trade", 1_500.0)),
    )
)
SCANNER_MIN_OFI_CONSECUTIVE_TICKS: Final[int] = int(
    os.environ.get("SMART_TRADING_SCANNER_MIN_OFI_TICKS", "1")
)

# ---------------------------------------------------------------------------
# ARGON QUANTITATIVE MICROSTRUCTURE & SCALPING GEOMETRY PARAMETERS
# ---------------------------------------------------------------------------
# Round-trip statutory friction hurdles (pts) [STT + Turnover + SEBI + GST + Stamp]
# NIFTY 65-unit lot: ₹90.20 / 65 = 1.3877 pts (~28 ticks at ₹0.05)
# BANKNIFTY 30-unit lot: ₹90.20 / 30 = 3.0067 pts (~60 ticks at ₹0.05)
F_STAT_NIFTY: Final[float] = 1.3877
F_STAT_BANKNIFTY: Final[float] = 3.0067

# Bounded Symmetric Micro-Scalp Bracket (Pts)
SCALP_HARD_STOP_PTS_NORMAL: Final[float] = 3.80
SCALP_HARD_STOP_PTS_0DTE: Final[float] = 2.80
SCALP_TARGET_PTS_NORMAL: Final[float] = 6.50
SCALP_TARGET_PTS_0DTE: Final[float] = 12.00

# Velocity Invalidation & Holding Horizons (Seconds)
SCALP_FAST_STALL_SECONDS: Final[float] = 12.0           # Was 45.0 — inflated 7x caused theta bleed
SCALP_FAST_STALL_SECONDS_0DTE: Final[float] = 6.0       # Was 20.0 — 0DTE momentum half-life ~4-6s
SCALP_MACRO_HOLD_CAP_SECONDS: Final[float] = 60.0       # Was 300.0 (5min!) — scalps must not become swings
SCALP_MACRO_HOLD_CAP_SECONDS_0DTE: Final[float] = 30.0  # Was 120.0 (2min!) — 0DTE theta burns fast
SCALP_MIN_MFE_FOR_TRAIL_ARM_PTS: Final[float] = 2.00  # Arms breakeven lock at +2.0 pts

# Tiered Dynamic Profit Ratchet (Pts) - NIFTY
SCALP_TIER1_MFE_PTS: Final[float] = 2.00   # Arm BE lock (+1.40 pts)
SCALP_TIER1_LOCK_PTS: Final[float] = 1.40
SCALP_TIER2_MFE_PTS: Final[float] = 5.50   # Lock +4.00 pts
SCALP_TIER2_LOCK_PTS: Final[float] = 4.00
SCALP_TIER3_MFE_PTS: Final[float] = 8.50   # Lock +6.50 pts
SCALP_TIER3_LOCK_PTS: Final[float] = 6.50

# Tiered Dynamic Profit Ratchet (Pts) - BANKNIFTY
SCALP_TIER1_MFE_PTS_BN: Final[float] = 8.50   # Arm BE lock (+5.00 pts)
SCALP_TIER1_LOCK_PTS_BN: Final[float] = 5.00
SCALP_TIER2_MFE_PTS_BN: Final[float] = 14.00  # Lock +9.50 pts
SCALP_TIER2_LOCK_PTS_BN: Final[float] = 9.50
SCALP_TIER3_MFE_PTS_BN: Final[float] = 22.00  # Lock +16.00 pts
SCALP_TIER3_LOCK_PTS_BN: Final[float] = 16.00

# Passive Queue Placement Policy (Best Bid + 1 tick)
PASSIVE_PEG_ENABLED: Final[bool] = (
    os.environ.get("SMART_TRADING_PASSIVE_PEG_ENABLED", "0")
).lower() in ("1", "true")
PASSIVE_PEG_TICK_OFFSET: Final[int] = 1
PASSIVE_CANCEL_DWELL_SECONDS: Final[float] = 2.8

# Kinetic Order Book Pressure (KOBP) Hard Gate
KOBP_ENTRY_THRESHOLD_NORMAL: Final[float] = 0.20
KOBP_ENTRY_THRESHOLD_0DTE: Final[float] = 0.35
# Option Contract Hostile Absorption Wall Veto (Axiom 4: 4:1 Ask Stack Boundary)
OPTION_BOOK_ABSORPTION_WALL_KOBP: Final[float] = -0.60
# Underlying Futures Hostile Absorption Wall Veto (Axiom 4: 2:1 Opposing Depth Stack Boundary)
FUTURES_HOSTILE_WALL_KOBP: Final[float] = 0.50
# Underlying Futures Passive Limit Replenishment Iceberg Threshold (Calm Maker Absorption Wall)
FUTURES_ICEBERG_RELOAD_THRESHOLD: Final[float] = 1.50


# ---------------------------------------------------------------------------
# OFI ADVERSE ORDER FLOW GATE
# ---------------------------------------------------------------------------
# When True, the reactor rejects entries where OFI Z-score indicates adverse
# order flow (buying into sell pressure or selling into buy pressure).
# Set False to revert to shadow-mode logging without blocking.
OFI_GATE_ENFORCED: Final[bool] = True

# OFI Z-score threshold for scanner entry triggers (2.0-sigma standard statistical admission floor).
OFI_Z_ENTRY_THRESHOLD: Final[float] = float(
    os.environ.get("OFI_Z_ENTRY_THRESHOLD", "2.0")
)

# OFI statistics are computed from observations that precede the current tick.  The
# 200-innovation warm-up avoids treating the opening snapshots as a calibrated
# distribution.  The dynamic sigma floor is half the rolling median absolute OFI;
# one contract unit is the named zero-variance fallback so an inactive book cannot
# produce infinity.
OFI_WARMUP_TICKS: Final[int] = 200
OFI_WINSOR_K: Final[float] = 5.0
OFI_SIGMA_FLOOR_MULTIPLIER: Final[float] = 0.5
OFI_MIN_SIGMA_FLOOR: Final[float] = 5.0

# ---------------------------------------------------------------------------
# DIRECTIVE #004/006/007: CONFLATION KERNEL & ADAPTIVE TARGETS (MANIFEST-GATED SHADOW)
# ---------------------------------------------------------------------------
from src.core.manifest_gate import get_effective_capabilities

EFFECTIVE_CAPABILITIES: Final[dict] = get_effective_capabilities()
CONFLATION_OFI_ENABLED: Final[bool] = EFFECTIVE_CAPABILITIES["CONFLATION_OFI_ENABLED"]
ADAPTIVE_TARGET_ENABLED: Final[bool] = EFFECTIVE_CAPABILITIES["ADAPTIVE_TARGET_ENABLED"]
ADAPTIVE_TARGET_HORIZON_SECONDS: Final[int] = int(
    os.environ.get("SMART_TRADING_ADAPTIVE_TARGET_HORIZON_SECONDS", "60")
)
ADAPTIVE_TARGET_FILL_THRESHOLD: Final[float] = float(
    os.environ.get("SMART_TRADING_ADAPTIVE_TARGET_FILL_THRESHOLD", "0.50")
)
BAYESIAN_RANKER_ENABLED: Final[bool] = EFFECTIVE_CAPABILITIES["BAYESIAN_RANKER_ENABLED"]
LIQUIDITY_GEOMETRY_ENABLED: Final[bool] = EFFECTIVE_CAPABILITIES["LIQUIDITY_GEOMETRY_ENABLED"]
QUEUE_DEPLETION_ENABLED: Final[bool] = EFFECTIVE_CAPABILITIES["QUEUE_DEPLETION_ENABLED"]
LEAD_LAG_ENABLED: Final[bool] = EFFECTIVE_CAPABILITIES["LEAD_LAG_ENABLED"]
HAWKES_FRONTIER_ENABLED: Final[bool] = EFFECTIVE_CAPABILITIES["HAWKES_FRONTIER_ENABLED"]


# ---------------------------------------------------------------------------
# SIGNAL COOLDOWN & TIME WINDOWS
# ---------------------------------------------------------------------------
# Minimum seconds between two entry signals for the SAME symbol.
# At tick-level computation speeds, this prevents the scanner from hammering the
# reactor with repeated triggers on the same microstructure event.
SIGNAL_COOLDOWN_SECONDS: Final[float] = 60.0  # Was 180.0 — 3min blinded scanner to continuation setups

# Opening quarantine & Lunch Lull entry block windows (IST, HH:MM format).
OPENING_QUARANTINE_END: Final[str] = os.environ.get("OPENING_QUARANTINE_END", "09:15")
LUNCH_LULL_ENABLED: Final[bool] = os.environ.get("LUNCH_LULL_ENABLED", "0").lower() in ("1", "true", "yes")
LUNCH_LULL_START: Final[str] = os.environ.get("LUNCH_LULL_START", "12:00")
LUNCH_LULL_END: Final[str] = os.environ.get("LUNCH_LULL_END", "12:30")

# HY10: Cost-normalized activity ratio parameters
HY10_MIN_ACTIVITY_RATIO: Final[float] = 1.0
HY10_MAX_SPREAD_EXPANSION_RATIO: Final[float] = 2.50
HY10_ESTIMATED_HOLD_SECONDS: Final[float] = 180.0

LTP_STALENESS_THRESHOLD_SEC: float = 5.0

# Exchange tick timestamp staleness threshold.
# KiteConnect WebSocket sends exchange timestamps rounded to integer seconds (.000).
# Combined with normal network transit (~200ms), real-time ticks naturally have 1.8-2.3s lag.
# Threshold of 3.5s allows healthy live signals while safely vetoing stale market feeds (>3.5s).
EXCHANGE_STALENESS_THRESHOLD_SEC: Final[float] = 3.5

# ---------------------------------------------------------------------------
# NSE CIRCUIT-BREAKER HALT HANDLING
# ---------------------------------------------------------------------------
# While a scrip is frozen at a circuit limit, modify requests are futile (and on some
# brokers, count against the rate limit), the resting SL trigger sits inert at a price
# the book cannot reach, and the "naked position" alarm is actively harmful: it would
# liquidate into the worst fill available. Wicket-keeper latches a HALTED state, stops
# poking the exchange, and resumes the moment the book frees up.
HALT_BOOK_EMPTY_STREAK: Final[int] = 3          # consecutive one-sided-empty polls => halt
HALT_MODIFY_SUPPRESS_SEC: Final[float] = 60.0   # do not send modify calls inside this window
HALT_BACKOFF_MAX_SEC: Final[float] = 30.0       # cap on per-symbol probe backoff

ENTRY_LOCKOUT_TIME: Final[str] = "15:10"       # EOD Square-Off Guard to avoid VWAP blenders and Expiry auto-square-off penalties

LIVE_RISK_PROFILE: Final[PaperRiskProfile] = {
    "deployable_capital": float(_live_cfg.get("deployable_capital", 100_000.0)),
    "starting_risk_pct": float(_live_cfg.get("starting_risk_pct", 0.010)),
    "max_risk_pct": float(_live_cfg.get("max_risk_pct", 0.012)),
    "max_single_position_exposure_pct": float(_live_cfg.get("max_single_position_exposure_pct", 0.40)),
    "max_total_exposure_pct": float(_live_cfg.get("max_total_exposure_pct", 0.80)),
    "max_open_positions": int(_live_cfg.get("max_open_positions", 4)),
    "daily_drawdown_lockout_pct": float(_live_cfg.get("daily_drawdown_lockout_pct", 0.030)),
    "min_reward_risk_ratio": float(_live_cfg.get("min_reward_risk_ratio", 1.5)),
    "min_reward_to_fee_ratio": float(_live_cfg.get("min_reward_to_fee_ratio", REWARD_TO_FEE_MIN)),
    "max_daily_trades": int(_live_cfg.get("max_daily_trades", 9999)),
}

def get_risk_profile(mode: str) -> dict:
    if mode == "LIVE":
        return LIVE_RISK_PROFILE
    if mode == "PAPER":
        return PAPER_RISK_PROFILE
    raise ValueError(f"Unrecognized trading mode: {mode!r}")

ACTIVE_RISK_PROFILE: Final[PaperRiskProfile] = get_risk_profile(TRADING_MODE)

def get_db_connection(db_path: Path | str, timeout: float = 10.0) -> sqlite3.Connection:
    p = Path(db_path)
    if not p.parent.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=timeout)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA temp_store=MEMORY;")
    except sqlite3.OperationalError as err:
        logging.getLogger(__name__).debug("SQLite pragma optimization failed: %s", err)
    return conn


def configure_database_paths(
    db_path: Path | str | None = None,
    cache_path: Path | str | None = None,
) -> tuple[Path, Path]:
    """Set the process-local database paths used by paper-mode components.

    The original daemons imported these paths as module globals.  Keeping one small
    configuration seam preserves that API while allowing a replay to use a completely
    private ledger and cache.  Already-imported modules which copied the globals are
    updated as well; this is intentionally process-local and is not a persistence
    mechanism.
    """
    global MASTER_DB, LTP_CACHE_DB, LTP_CACHE_DIR, LTP_CACHE_IS_EPHEMERAL

    if db_path is not None:
        MASTER_DB = Path(db_path).expanduser()
    if cache_path is not None:
        LTP_CACHE_DB = Path(cache_path).expanduser()
        LTP_CACHE_DIR = LTP_CACHE_DB.parent
        LTP_CACHE_IS_EPHEMERAL = False

    # A few legacy modules imported the values rather than looking them up from this
    # module.  Keep those consumers on the same injected paths without changing their
    # public APIs or the broker safety model.
    for module_name in (
        "src.database.schema",
        "src.execution.paper_umpire",
        "src.execution.eod_auditor",
        "src.execution.reactor",
        "src.execution.wicket_keeper",
        "src.broker.paper_broker",
        "src.broker.live_broker",
        "src.broker.ticker_daemon",
    ):
        module = sys.modules.get(module_name)
        if module is None:
            continue
        if db_path is not None and hasattr(module, "MASTER_DB"):
            module.MASTER_DB = MASTER_DB
        if cache_path is not None and hasattr(module, "LTP_CACHE_DB"):
            module.LTP_CACHE_DB = LTP_CACHE_DB

    return MASTER_DB, LTP_CACHE_DB


def get_ltp_db_connection(
    timeout: float = 5.0,
    *,
    cache_path: Path | str | None = None,
) -> sqlite3.Connection:
    """Connection to the volatile tick cache.

    Deliberately different durability settings from the ledger: ``synchronous=OFF`` is
    safe here because every row is reconstructible, and dropping the fsync is the whole
    point of moving this table to RAM. Readers must still honour the staleness guard.
    """
    selected_path = Path(cache_path) if cache_path is not None else LTP_CACHE_DB
    selected_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(selected_path), timeout=timeout)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=OFF;")
        conn.execute("PRAGMA temp_store=MEMORY;")
    except sqlite3.OperationalError as err:
        logging.getLogger(__name__).debug("SQLite cache pragma optimization failed: %s", err)
    return conn

def normalize_symbol(ticker: str) -> str:
    return ticker.upper().replace(".NS", "").replace(".BO", "")
