"""
src/math/argon_c_binding.py
Backward compatibility shim. Re-exports from src.math.queue_gate_c_binding.
"""

from src.math.queue_gate_c_binding import (
    QueueGateSessionParams,
    ArgonSessionParams,
    QueueInvariantFastGate,
    ArgonFastGate,
    get_libqueue_gate,
    GRID_NU,
    GRID_NV,
    GRID_TOTAL_ELEMENTS,
)

get_libargon = get_libqueue_gate
