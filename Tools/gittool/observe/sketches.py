"""Deterministic Sketches and Redacted Argument Distributions for GitTool v4/v5.

Implements Section 4.2 and Section 4.3 of GT-UPGRADE-EPISTEMIC-1:
- Zero raw secrets stored: arguments are redacted into type families, arity, nullability, and buckets.
- Deterministic reservoir-based latency sketches with explicit seeds and sample counts.
- Quantiles (p50, p95, p99, max) calculated with mathematical reproducibility.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from typing import Any, Final, List, Literal, NamedTuple, Optional, Sequence

from gittool.epistemic.model import canonical_digest, canonical_dumps


SKETCH_SCHEMA_V: Final[str] = "1.0"
DEFAULT_RESERVOIR_CAPACITY: Final[int] = 512


@dataclass(frozen=True)
class ArgumentShape:
    """Bounded, typed abstraction of function arguments with zero raw secrets."""

    arity: int
    has_varargs: bool
    has_varkw: bool
    type_families: tuple[str, ...]
    nullability_mask: tuple[bool, ...]
    length_buckets: tuple[int, ...]
    numeric_buckets: tuple[str, ...]
    shape_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "arity": self.arity,
            "has_varargs": self.has_varargs,
            "has_varkw": self.has_varkw,
            "type_families": list(self.type_families),
            "nullability_mask": list(self.nullability_mask),
            "length_buckets": list(self.length_buckets),
            "numeric_buckets": list(self.numeric_buckets),
            "shape_digest": self.shape_digest,
        }


def extract_argument_shape(args: Sequence[Any], kwargs: dict[str, Any]) -> ArgumentShape:
    """Extracts non-sensitive structural shapes from runtime arguments."""
    total_args = list(args) + list(kwargs.values())
    arity = len(total_args)

    type_families: list[str] = []
    nullability: list[bool] = []
    len_buckets: list[int] = []
    num_buckets: list[str] = []

    for item in total_args:
        nullability.append(item is None)
        if item is None:
            type_families.append("NoneType")
            len_buckets.append(0)
            num_buckets.append("none")
        elif isinstance(item, bool):
            type_families.append("bool")
            len_buckets.append(1)
            num_buckets.append("bool")
        elif isinstance(item, (int, float)):
            type_families.append("numeric")
            len_buckets.append(1)
            # Bucket numeric magnitude into log scale
            if item == 0:
                num_buckets.append("zero")
            elif item > 0:
                num_buckets.append(f"pos_10e{int(math.log10(max(abs(item), 1e-9)))}")
            else:
                num_buckets.append(f"neg_10e{int(math.log10(max(abs(item), 1e-9)))}")
        elif isinstance(item, str):
            type_families.append("str")
            length = len(item)
            len_buckets.append(10 ** int(math.log10(max(length, 1))))
            num_buckets.append("none")
        elif isinstance(item, (list, tuple, set, frozenset)):
            type_families.append(type(item).__name__)
            length = len(item)
            len_buckets.append(10 ** int(math.log10(max(length, 1))))
            num_buckets.append("none")
        elif isinstance(item, dict):
            type_families.append("dict")
            length = len(item)
            len_buckets.append(10 ** int(math.log10(max(length, 1))))
            num_buckets.append("none")
        else:
            type_families.append(item.__class__.__name__)
            len_buckets.append(1)
            num_buckets.append("custom")

    raw_data = {
        "arity": arity,
        "types": type_families,
        "nulls": nullability,
        "lens": len_buckets,
        "nums": num_buckets,
    }
    shape_digest = canonical_digest(raw_data)

    return ArgumentShape(
        arity=arity,
        has_varargs=False,
        has_varkw=len(kwargs) > 0,
        type_families=tuple(type_families),
        nullability_mask=tuple(nullability),
        length_buckets=tuple(len_buckets),
        numeric_buckets=tuple(num_buckets),
        shape_digest=shape_digest,
    )


@dataclass
class LatencySketch:
    """Deterministic reservoir-based latency distribution sketch."""

    capacity: int = DEFAULT_RESERVOIR_CAPACITY
    seed: int = 42
    total_count: int = 0
    min_ns: int = 0
    max_ns: int = 0
    samples: List[int] = field(default_factory=list)

    def record(self, duration_ns: int) -> None:
        """Records a single latency observation in nanoseconds."""
        duration_ns = max(0, duration_ns)
        if self.total_count == 0:
            self.min_ns = duration_ns
            self.max_ns = duration_ns
        else:
            if duration_ns < self.min_ns:
                self.min_ns = duration_ns
            if duration_ns > self.max_ns:
                self.max_ns = duration_ns

        self.total_count += 1

        if len(self.samples) < self.capacity:
            self.samples.append(duration_ns)
        else:
            # Deterministic linear-congruential pseudo-random replacement
            # X_{n+1} = (a * X_n + c) % m
            self.seed = (1103515245 * self.seed + 12345) % (2**31)
            idx = self.seed % self.total_count
            if idx < self.capacity:
                self.samples[idx] = duration_ns

    def get_quantiles(self) -> dict[str, Any]:
        """Calculates deterministic p50, p95, p99, and max from collected samples."""
        if not self.samples:
            return {
                "count": 0,
                "p50_ns": 0,
                "p95_ns": 0,
                "p99_ns": 0,
                "min_ns": 0,
                "max_ns": 0,
                "sample_count": 0,
            }

        sorted_samples = sorted(self.samples)
        n = len(sorted_samples)

        def _percentile(p: float) -> int:
            k = int(p * (n - 1))
            return sorted_samples[k]

        return {
            "count": self.total_count,
            "sample_count": n,
            "min_ns": self.min_ns,
            "max_ns": self.max_ns,
            "p50_ns": _percentile(0.50),
            "p95_ns": _percentile(0.95),
            "p99_ns": _percentile(0.99),
        }

    def to_dict(self) -> dict[str, Any]:
        quantiles = self.get_quantiles()
        quantiles["schema_version"] = SKETCH_SCHEMA_V
        return quantiles
