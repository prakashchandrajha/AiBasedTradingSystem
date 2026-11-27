"""Pure-Python IEEE-754 binary64 monotone ULP difference calculator and environment fingerprinting."""

from __future__ import annotations

import platform
import struct
import sys
from typing import Any, Dict


def _ordered(x: float) -> int:
    """Monotone mapping from IEEE-754 binary64 float to signed 64-bit integer.

    Preserves exact lexicographical order across the entire real line and
    maps -0.0 == +0.0 seamlessly.
    """
    i = struct.unpack("<q", struct.pack("<d", x))[0]
    return i if i >= 0 else -(1 << 63) - i


def ulp_diff(a: float, b: float) -> int:
    """Computes exact ULP (Unit in the Last Place) distance between two floats.

    Returns the absolute integer difference in IEEE-754 binary64 representations.
    """
    return abs(_ordered(a) - _ordered(b))


def ulp_diff_relative(candidate: float, reference: float) -> float:
    """Computes signed or relative distance in ULPs against reference."""
    return float(_ordered(candidate) - _ordered(reference))


def verify_ulp_budget(candidate: float, reference: float, max_ulp: float) -> bool:
    """Returns True if the absolute ULP distance is within the certified budget."""
    return ulp_diff(candidate, reference) <= max_ulp


def get_float_environment_fingerprint() -> Dict[str, Any]:
    """Generates the institutional floating-point execution environment fingerprint.

    Captures CPython version, NumPy version, mpmath version, platform architecture,
    machine details, and float format representation to ensure that hardware or
    runtime updates are distinguishable from code regressions.
    """
    fingerprint: Dict[str, Any] = {
        "python_version": sys.version.split()[0],
        "platform": platform.platform(),
        "machine": platform.machine(),
        "processor": platform.processor(),
        "float_info": {
            "max": sys.float_info.max,
            "min": sys.float_info.min,
            "epsilon": sys.float_info.epsilon,
            "mant_dig": sys.float_info.mant_dig,
            "radix": sys.float_info.radix,
        },
    }

    try:
        import numpy as np  # type: ignore

        fingerprint["numpy_version"] = np.__version__
    except ImportError:
        fingerprint["numpy_version"] = None

    try:
        import mpmath  # type: ignore

        fingerprint["mpmath_version"] = mpmath.__version__
        fingerprint["mpmath_dps"] = mpmath.mp.dps
    except ImportError:
        fingerprint["mpmath_version"] = None

    return fingerprint
