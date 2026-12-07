"""Build the canonical pre-market universe for pure Index Options (NIFTY & BANKNIFTY).

Delegates directly to build_options_universe. Eliminates all legacy cash equity dependencies.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from src.scanner.options_premarket import build_options_universe


def build_scalping_universe(
    *,
    base_dir: str | Path | None = None,
    now: datetime | None = None,
    market_cap_unit: str | None = None,
) -> dict[str, Any]:
    """Atomically publish pure options universe (spots, near futures, ATM/ITM/OTM strikes)."""
    return build_options_universe(base_dir=base_dir, now=now)


if __name__ == "__main__":
    print(build_scalping_universe())
