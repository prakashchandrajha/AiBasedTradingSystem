"""local_telemetry.py — local telemetry source (replaces the old SmartTrading Desk).

What it replaces
----------------
The old path read a SmartTrading Desk pulse file, a Desk SQLite database and a shared Kite session
through `common.connector`. That made this project depend on another project's files and
schema. This module keeps the same small interface, but builds the evidence here:

  * prices and India VIX come from our own Kite feed (`LiveKiteFeed`);
  * open symbols come from our own paper ledger;
  * fees come from `modules.telemetry.engine.TelemetryEngine`.

It is read-only. It never writes into another project.
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from modules.telemetry.engine import MarketPulse, TelemetryEngine

IST = ZoneInfo("Asia/Kolkata")
PROJECT_ROOT = Path(__file__).resolve().parents[2]


class LocalTelemetryBridge:
    """Small read-only bridge: Kite session, instruments file, pulse and open positions."""

    def __init__(
        self,
        session_path: Optional[Path] = None,
        instruments_path: Optional[Path] = None,
    ) -> None:
        self.session_path = Path(session_path) if session_path else PROJECT_ROOT / ".kite_session"
        self.instruments_path = Path(instruments_path) if instruments_path else None
        self.pulse_provider = None
        self.positions_provider = None

    @staticmethod
    def _read_json(path: Path) -> Dict[str, Any]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def get_kite_session(self) -> Dict[str, Any]:
        return self._read_json(self.session_path)

    def get_session_credentials(self) -> Dict[str, Any]:
        return self.get_kite_session()

    def get_master_instruments_path(self) -> Path:
        candidates = [
            self.instruments_path,
            PROJECT_ROOT / "data" / "instruments.json",
            PROJECT_ROOT / "execution" / "instruments.json",
            PROJECT_ROOT.parent / "common" / "data" / "instruments.json",
            PROJECT_ROOT.parent / "common" / "zerodha" / "instruments.json",
            Path("/tmp/instruments.json"),
        ]
        for candidate in candidates:
            if candidate and Path(candidate).exists():
                return Path(candidate)
        return Path("/tmp/instruments.json")

    def get_market_pulse(self) -> Dict[str, Any]:
        if self.pulse_provider is None:
            return {}
        try:
            pulse = self.pulse_provider()
        except Exception:
            return {}
        return {
            "timestamp": pulse.timestamp,
            "macro_tide": {
                "INDIA_VIX": {"ltp": pulse.india_vix},
                "NIFTY": {"spot": pulse.nifty_ltp},
                "BANKNIFTY": {"spot": pulse.banknifty_ltp},
            },
            "frontier": {"regime": pulse.macro_regime},
            "macro_confidence": pulse.macro_confidence,
            "recent_scanner_bursts": [],
            "source": "local_kite",
        }

    def get_open_positions(self) -> List[Dict[str, Any]]:
        if self.positions_provider is None:
            return []
        try:
            return list(self.positions_provider() or [])
        except Exception:
            return []

    def get_daily_regime(self) -> Dict[str, Any]:
        pulse = self.get_market_pulse()
        return {
            "regime": ((pulse.get("frontier") or {}).get("regime") or "NEUTRAL"),
            "vix": ((pulse.get("macro_tide") or {}).get("INDIA_VIX") or {}).get("ltp", 0.0),
            "source": "local_kite",
        }

    def get_morning_intel(self) -> Dict[str, Any]:
        return {"bias": "NEUTRAL", "fii_net_cr": 0.0, "source": "local_kite"}

    def get_recent_alerts(self) -> List[Any]:
        return []


class LocalTelemetryEngine(TelemetryEngine):
    """Telemetry built from our own Kite feed and ledger.

    A local pulse file still wins when one exists, so a replay or a test can pin the pulse.
    Otherwise the pulse is computed live from Kite.
    """

    def __init__(
        self,
        feed: Optional[Any] = None,
        ledger: Optional[Any] = None,
        pulse_path: Optional[Path] = None,
        max_pulse_age_seconds: float = 15.0,
        min_vix: float = 10.5,
        max_vix: float = 28.0,
    ) -> None:
        super().__init__(
            pulse_path=pulse_path,
            master_db_path=None,
            max_pulse_age_seconds=max_pulse_age_seconds,
            min_vix=min_vix,
            max_vix=max_vix,
            bridge=None,
        )
        self.feed = feed
        self.ledger = ledger

    def get_open_symbols(self) -> List[str]:
        symbols: List[str] = []
        if self.ledger is not None:
            try:
                for trade in self.ledger.get_open_trades() or []:
                    sym = str(trade.get("symbol") or trade.get("underlying") or "").upper().strip()
                    if sym and sym not in symbols:
                        symbols.append(sym)
            except Exception:
                pass
        return symbols

    def read_pulse(self, now_timestamp: Optional[float] = None) -> MarketPulse:
        if self.resolve_pulse_file() is not None:
            return super().read_pulse(now_timestamp)

        now = float(now_timestamp if now_timestamp is not None else time.time())
        nifty = banknifty = vix = 0.0
        advances = declines = 0
        if self.feed is not None:
            try:
                breadth = self.feed.fetch_live_market_breadth([]) or {}
                indices = breadth.get("indices") or {}
                nifty = float((indices.get("NIFTY 50") or {}).get("ltp") or 0.0)
                banknifty = float((indices.get("NIFTY BANK") or {}).get("ltp") or 0.0)
                vix = float((indices.get("INDIA VIX") or {}).get("ltp") or 0.0)
                advances = int(breadth.get("advances") or 0)
                declines = int(breadth.get("declines") or 0)
            except Exception:
                pass
            if nifty <= 0 or banknifty <= 0:
                try:
                    spots = self.feed.fetch_spot_ltps(["NIFTY", "BANKNIFTY"]) or {}
                    nifty = nifty or float(spots.get("NIFTY") or 0.0)
                    banknifty = banknifty or float(spots.get("BANKNIFTY") or 0.0)
                except Exception:
                    pass

        vix_regime, is_viable = self._classify_vix(vix) if vix > 0 else ("UNKNOWN", False)
        macro_regime = "NEUTRAL"
        confidence = 0.0
        if advances + declines > 0:
            ratio = advances / max(1, declines)
            if ratio >= 1.5:
                macro_regime, confidence = "BULLISH_SQUEEZE", min(1.0, (ratio - 1.0) / 2.0)
            elif ratio <= 0.67:
                macro_regime, confidence = "BEARISH_LIQUIDATION", -min(1.0, (1.0 / max(ratio, 0.01) - 1.0) / 2.0)

        return MarketPulse(
            timestamp=now,
            iso_time=datetime.fromtimestamp(now, IST).isoformat(),
            age_seconds=0.0,
            is_fresh=bool(nifty > 0 or banknifty > 0 or vix > 0),
            nifty_ltp=round(nifty, 2),
            banknifty_ltp=round(banknifty, 2),
            india_vix=round(vix, 2),
            macro_regime=macro_regime,
            macro_confidence=round(confidence, 2),
            vix_regime=vix_regime,
            is_vix_viable=bool(is_viable),
            open_symbols=self.get_open_symbols(),
            metadata={"source": "local_kite"},
        )


__all__ = ["LocalTelemetryBridge", "LocalTelemetryEngine"]
