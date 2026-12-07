import json
import logging
import math
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

logger = logging.getLogger("UniverseLoader")
MACRO_SYMBOLS = ["INDIA VIX", "NIFTY 50", "NIFTY BANK", "USDINR", "CRUDEOIL"]
UNIVERSE_PATH = Path(__file__).resolve().parents[2] / "data" / "universe.json"
IST = ZoneInfo("Asia/Kolkata")


def universe_file_version(path: str | Path = UNIVERSE_PATH) -> tuple | None:
    """Cheap replacement-aware version; discovery only, not proof of validity."""
    try:
        info = Path(path).stat()
    except FileNotFoundError as exc:
        logger.debug("Suppressed %s in fallback: %s", type(exc).__name__, exc)
        return None
    return (info.st_ino, info.st_mtime_ns, info.st_size)


def load_universe_with_metadata(
    universe_path: str | Path | None = None,
    *,
    strict: bool = False,
    now: datetime | None = None,
) -> dict:
    """
    Loads the canonical trading universe with full metadata.
    Returns: Dict mapping symbol -> metadata dict
             e.g., {"NIFTY26OCT23650CE": {"symbol": "NIFTY26OCT23650CE", "strike": 23650.0, "instrument_type": "CE", ...}}
    """
    # Bootstrap may use the known fallback. Refresh callers use strict=True:
    # stale/empty/partial writes must not silently replace a live, valid list.
    universe_metadata = {sym: {"symbol": sym} for sym in MACRO_SYMBOLS}
    path = Path(universe_path) if universe_path is not None else UNIVERSE_PATH
    current = now or datetime.now(IST)
    current = current.replace(tzinfo=IST) if current.tzinfo is None else current.astimezone(IST)
    try:
        before = universe_file_version(path)
        if before is None:
            raise ValueError("universe file is missing")
        file_day = datetime.fromtimestamp(path.stat().st_mtime, IST).date()
        if file_day != current.date():
            raise ValueError(f"universe file is stale/future ({file_day}; expected {current.date()})")
        with path.open(encoding="utf-8") as handle:
            data = json.load(handle)
        if universe_file_version(path) != before:
            raise ValueError("universe file changed during read")
        if not isinstance(data, dict) or not isinstance(data.get("symbols"), list):
            raise ValueError("universe must contain a symbols list")
        if strict:
            # Strict consumers must read the same lineage-sealed artifact as
            # preflight.  A same-day symbol list without the canonical envelope
            # is not sufficient provenance for a subscription refresh.
            from src.scanner import pre_market_contract as contract

            contract.validate_artifact(
                data,
                schema=contract.UNIVERSE_SCHEMA,
                source=contract.UNIVERSE_SOURCE,
                validator=contract.validate_universe_payload,
                now=current,
            )
        for item in data["symbols"]:
            meta = dict(item) if isinstance(item, dict) else {"symbol": item}
            sym = meta.get("symbol")
            if not isinstance(sym, str) or not sym.strip() or sym.strip() != sym:
                raise ValueError("universe contains an invalid symbol")
            if sym in universe_metadata and sym not in MACRO_SYMBOLS:
                raise ValueError(f"duplicate universe symbol: {sym}")
            if sym in MACRO_SYMBOLS:
                continue
            for field in ("adv", "gap_pct"):
                value = meta.get(field)
                if value is None:
                    continue  # Legacy symbol-only lists remain supported.
                try:
                    finite = (not isinstance(value, bool) and isinstance(value, (int, float))
                              and math.isfinite(value))
                except OverflowError:
                    finite = False
                if not finite or (field == "adv" and value <= 0):
                    raise ValueError(f"invalid {field} for {sym}")
            universe_metadata[sym] = meta
        if not set(universe_metadata).difference(MACRO_SYMBOLS):
            raise ValueError("universe contains no trading symbols")
        logger.info("Loaded %d symbols with metadata (fresh IST session)", len(universe_metadata))
        return universe_metadata
    except (OSError, ValueError, TypeError) as error:
        if strict:
            raise ValueError(f"universe update unavailable: {error}") from error
        logger.warning("Universe bootstrap fallback: %s", error)

    # Nonempty fallback is deliberate at initial boot only, never a reload ack.
    universe_metadata = {sym: {"symbol": sym} for sym in MACRO_SYMBOLS}
    fallback = ["NIFTY26OCT23650CE", "NIFTY26OCT23650PE", "BANKNIFTY26OCT56500CE", "BANKNIFTY26OCT56500PE", "NIFTY26OCTFUT"]
    for sym in fallback:
        universe_metadata[sym] = {
            "symbol": sym,
            "universe_fallback": True,
            "live_eligible": False,
        }
        
    return universe_metadata

def load_universe(universe_path: str | Path | None = None, *, strict: bool = False) -> list[str]:
    """
    Loads the canonical trading universe.
    Backwards compatible wrapper that returns a list of string symbols.
    """
    return list(load_universe_with_metadata(universe_path, strict=strict).keys())

if __name__ == "__main__":
    uni = load_universe()
    print(f"Loaded {len(uni)} symbols:", uni[:10])
