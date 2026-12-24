"""modules.telemetry package — local telemetry, freshness guard and fee engine.

The old SmartTrading bridge re-exports were removed on 2026-12-15. The live replacement is
`execution.data.local_telemetry.LocalTelemetryEngine`, which builds the pulse from our own Kite feed
and reads open symbols from our own paper ledger.
"""
from modules.telemetry.engine import (
    TelemetryEngine,
    MarketPulse,
    FrictionEstimate,
    TelemetryPermissionResult,
)

MarketPulseResult = MarketPulse

__all__ = [
    "TelemetryEngine",
    "MarketPulse",
    "MarketPulseResult",
    "FrictionEstimate",
    "TelemetryPermissionResult",
]
