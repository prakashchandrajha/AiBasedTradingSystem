"""Central configuration.

One place that answers "which gates run, with what budget, with what timeouts".
Precedence: dataclass default < ``contract/gittool.toml`` ``[gittool]`` table <
``GITTOOL_<FIELD>`` environment variable. Unknown keys are rejected so a typo in
the contract file fails loudly instead of silently doing nothing.
"""
from __future__ import annotations

import dataclasses
import os
from dataclasses import dataclass
from typing import get_type_hints

from gittool.platform_compat import HAS_MONITORING, HAS_TOMLLIB


@dataclass
class GittoolConfig:
    # --- session ---
    verify_budget: int = 5
    snapshot_all_files: bool = True

    # --- process timeouts (seconds) ---
    harvest_timeout_s: int = 600
    replay_timeout_s: int = 600
    test_timeout_s: int = 600

    # --- harvest/replay ---
    max_records_per_function: int = 500
    shadow_args: bool = True

    # --- gates ---
    coverage_enabled: bool = True
    latency_enabled: bool = False
    api_gate_enabled: bool = True
    conventions_enabled: bool = True
    test_delta_enabled: bool = True
    import_smoke_enabled: bool = True
    #: "all" imports every project module (thorough, executes module-level code
    #: in an isolated child process); "top" imports only top-level packages.
    import_smoke_modules: str = "top"
    import_smoke_timeout_s: int = 90

    # --- thresholds ---
    latency_wall_threshold: float = 1.05
    latency_insn_threshold: float = 1.10

    # --- AI safety / repo trust gate ---
    ai_safety_enabled: bool = True
    trust_mode: str = "strict"
    allow_unverified: bool = False
    minimum_trust: str = "SAFE"

    # --- token economy ---
    cache_enabled: bool = True
    report_char_budget: int = 12_000

    @property
    def cache_dir(self) -> str:
        return os.path.join(".gittool", "cache")

    def with_monitoring_available(self) -> "GittoolConfig":
        """Disable monitoring-based gates when the interpreter cannot support them.

        Keeps the session runnable (as UNVERIFIED where a gate was skipped)
        instead of crashing on CPython < 3.12.
        """
        if HAS_MONITORING:
            return self
        return dataclasses.replace(self, coverage_enabled=False, latency_enabled=False)


def _coerce(field_type, raw: str):
    if field_type is bool:
        low = raw.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
        raise ValueError(f"not a boolean: {raw!r}")
    if field_type is int:
        return int(raw)
    if field_type is float:
        return float(raw)
    return raw


def load_config(project_root: str | None = None) -> GittoolConfig:
    """Build a config for *project_root* (default: cwd)."""
    cfg = GittoolConfig()
    root = project_root or os.getcwd()
    path = os.path.join(root, "contract", "gittool.toml")
    if HAS_TOMLLIB and os.path.isfile(path):
        import tomllib

        with open(path, "rb") as fh:
            data = tomllib.load(fh)
        table = data.get("gittool", {})
        fields = {f.name: f.type for f in dataclasses.fields(GittoolConfig)}
        unknown = set(table) - set(fields)
        if unknown:
            raise ValueError(
                f"{path}: unknown keys in [gittool]: {sorted(unknown)}; "
                f"known: {sorted(fields)}"
            )
        for key, value in table.items():
            setattr(cfg, key, value)

    type_hints = get_type_hints(GittoolConfig)
    for field in dataclasses.fields(GittoolConfig):
        env = os.environ.get("GITTOOL_" + field.name.upper())
        if env is not None:
            setattr(cfg, field.name, _coerce(type_hints[field.name], env))

    return cfg.with_monitoring_available()
