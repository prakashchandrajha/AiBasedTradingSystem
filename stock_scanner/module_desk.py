"""Forwarding proxy for modules.desk."""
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
