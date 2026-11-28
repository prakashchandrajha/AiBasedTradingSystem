"""Forwarding shim for modules.desk sub-package."""
from modules.desk import (
    DeskTelemetryEngine,
    DeskPulse,
    FrictionEstimate,
    DeskPermissionResult,
)

__all__ = [
    "DeskTelemetryEngine",
    "DeskPulse",
    "FrictionEstimate",
    "DeskPermissionResult",
]
