"""Runtime Witness and Causal Observation Module for GitTool v4/v5.

Implements Milestone M2 of GT-UPGRADE-EPISTEMIC-1.
"""

from gittool.observe.runtime import (
    BoundedObserver,
    ForbiddenEffectError,
    StaleWitnessError,
    observe_callable,
)
from gittool.observe.sketches import (
    ArgumentShape,
    LatencySketch,
    extract_argument_shape,
)
from gittool.observe.summary import (
    BranchWitness,
    CallWitness,
    CoverageWitness,
    EffectWitness,
    ExceptionWitness,
    RuntimeWitness,
    WitnessStatus,
    WorkloadSpec,
)

__all__ = [
    "ArgumentShape",
    "BoundedObserver",
    "BranchWitness",
    "CallWitness",
    "CoverageWitness",
    "EffectWitness",
    "ExceptionWitness",
    "ForbiddenEffectError",
    "LatencySketch",
    "RuntimeWitness",
    "StaleWitnessError",
    "WitnessStatus",
    "WorkloadSpec",
    "extract_argument_shape",
    "observe_callable",
]
