"""AiBasedTradingSystem Modular Engine Suite.

Provides clean, decoupled, machine-first quantitative components organized in dedicated sub-packages:
- varuma: Institutional Cash Delivery Accumulation & Pre-Market Auction Equilibrium (Gate 0)
- telemetry: Telemetry, Shared Memory Pulse & Statutory Fee Engine Bridge (Gate 1)
- coiled_ema: 9/20/40 Direction-Agnostic Absolute Ribbon Envelope & Microstructure Sensor (Gate 2)
- sensibull: Sub-Second Option Chain Surface & 4x2 Dealer Positioning Proxy (Gate 3)
- execution: Capital Hopper Execution Router, Ratchets & Order Lifecycle (Gates 4 & 5)
"""
from modules.varuma import (
    VarumaEngine,
    VarumaCandidate,
    VarumaSelectionResult,
    NseOfficialMcpClient,
    format_varuma_report,
)
from modules.telemetry import (
    TelemetryEngine,
    MarketPulse,
    FrictionEstimate,
    TelemetryPermissionResult,
)
from modules.coiled_ema import (
    CoiledEmaEngine,
    CandleBar,
    CoiledEmaEvaluation,
)
from modules.sensibull import (
    SensibullEngine,
    OptionStrikeData,
    SensibullAnalysisResult,
)
from modules.execution import (
    ExecutionEngine,
    SyntheticOrderPlan,
    RatchetEvaluationResult,
    DeliveryProtectionResult,
    round_nse_tick,
)

__all__ = [
    "VarumaEngine",
    "VarumaCandidate",
    "VarumaSelectionResult",
    "NseOfficialMcpClient",
    "format_varuma_report",
    "TelemetryEngine",
    "MarketPulse",
    "FrictionEstimate",
    "TelemetryPermissionResult",
    "CoiledEmaEngine",
    "CandleBar",
    "CoiledEmaEvaluation",
    "SensibullEngine",
    "OptionStrikeData",
    "SensibullAnalysisResult",
    "ExecutionEngine",
    "SyntheticOrderPlan",
    "RatchetEvaluationResult",
    "DeliveryProtectionResult",
    "round_nse_tick",
]
