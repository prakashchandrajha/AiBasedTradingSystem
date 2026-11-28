"""Forwarding shim for modules.varuma sub-package."""
from modules.varuma import (
    VarumaEngine,
    VarumaCandidate,
    VarumaSelectionResult,
    NseOfficialMcpClient,
    format_varuma_report,
)

__all__ = [
    "VarumaEngine",
    "VarumaCandidate",
    "VarumaSelectionResult",
    "NseOfficialMcpClient",
    "format_varuma_report",
]

if __name__ == "__main__":
    from modules.varuma.engine import main
    main()
