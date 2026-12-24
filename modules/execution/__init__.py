"""modules.execution package — Synthetic Spot-Triggered Execution & Ratchet Lifecycle Engine."""
from modules.execution.engine import (
    ExecutionEngine,
    SyntheticOrderPlan,
    RatchetEvaluationResult,
    DeliveryProtectionResult,
    round_nse_tick,
)

# Re-export broker execution abstractions
try:
    from execution.trade.broker_execution import (
        BaseExecutionBroker,
        PaperExecutionBroker,
        LiveZerodhaBroker,
        get_execution_broker,
    )
except ImportError:
    BaseExecutionBroker = None  # type: ignore
    PaperExecutionBroker = None  # type: ignore
    LiveZerodhaBroker = None  # type: ignore
    get_execution_broker = None  # type: ignore

SyntheticExecutionEngine = ExecutionEngine

__all__ = [
    "ExecutionEngine",
    "SyntheticExecutionEngine",
    "SyntheticOrderPlan",
    "RatchetEvaluationResult",
    "DeliveryProtectionResult",
    "round_nse_tick",
    "BaseExecutionBroker",
    "PaperExecutionBroker",
    "LiveZerodhaBroker",
    "get_execution_broker",
]
