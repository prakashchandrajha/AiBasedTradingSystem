"""GitTool Project Manifest Engine (.gittool.toml).

Provides 100% domain-agnostic, project-independent configuration loading.
Decouples all project-specific rules, paths, invariants, test runners,
and domain plugins from the generic GitTool core.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

try:
    import tomllib  # Python 3.11+ standard library
except ImportError:
    import tomli as tomllib  # type: ignore[no-redef]

logger = logging.getLogger(__name__)


@dataclass
class ProjectManifest:
    """Project-specific configuration loaded from .gittool.toml."""

    name: str = "generic_project"
    project_type: str = "python"
    root: Path = field(default_factory=Path.cwd)
    writable_paths: list[str] = field(default_factory=lambda: ["*"])
    protected_paths: list[str] = field(default_factory=lambda: [".git/", "tests/invariants/"])
    test_runner: str = "pytest"
    test_args: list[str] = field(default_factory=lambda: ["-q"])
    smell_gate_enabled: bool = True
    enforce_monotonic_debt: bool = True
    ed25519_required: bool = True
    custom_plugins: dict[str, str] = field(default_factory=dict)
    raw_config: dict[str, Any] = field(default_factory=dict)

    @property
    def is_protected(self) -> Any:
        import fnmatch

        def _check(rel_path: str) -> bool:
            norm = rel_path.replace("\\", "/").strip("/")
            for p in self.protected_paths:
                p_norm = p.replace("\\", "/").strip("/")
                prefix = p_norm.removesuffix("/**").removesuffix("/*").rstrip("/")
                if norm == p_norm or norm.startswith(prefix + "/") or fnmatch.fnmatch(norm, p_norm) or fnmatch.fnmatch(norm, f"{prefix}/*"):
                    return True
            return False
        return _check


def load_project_manifest(repo_root: str | Path | None = None) -> ProjectManifest:
    """Loads .gittool.toml from repo root, falling back to clean generic defaults."""
    root = Path(repo_root or os.getcwd()).resolve()
    toml_path = root / ".gittool.toml"

    if not toml_path.exists():
        # Check parent directory or desk subdirectory
        if (root.parent / ".gittool.toml").exists():
            root = root.parent
            toml_path = root / ".gittool.toml"
        elif (root / "desk" / ".gittool.toml").exists():
            root = root / "desk"
            toml_path = root / ".gittool.toml"

    if not toml_path.exists():
        logger.debug("No .gittool.toml found at %s; using generic default manifest", root)
        # Auto-detect test runner
        test_runner = "pytest" if (root / "pytest.ini").exists() or (root / "tests").is_dir() else "python -m unittest"
        return ProjectManifest(
            name=root.name,
            root=root,
            test_runner=test_runner,
        )

    try:
        data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        logger.warning("Failed parsing %s: %s; falling back to generic defaults", toml_path, exc)
        return ProjectManifest(name=root.name, root=root)

    proj_cfg = data.get("project", {})
    paths_cfg = data.get("paths", {})
    test_cfg = data.get("tests", {})
    gates_cfg = data.get("gates", {})
    plugins_cfg = data.get("plugins", {})

    return ProjectManifest(
        name=str(proj_cfg.get("name", root.name)),
        project_type=str(proj_cfg.get("type", "python")),
        root=root,
        writable_paths=list(paths_cfg.get("writable", ["*"])),
        protected_paths=list(paths_cfg.get("protected", [".git/", "tests/invariants/"])),
        test_runner=str(test_cfg.get("runner", "pytest")),
        test_args=list(test_cfg.get("args", ["-q"])),
        smell_gate_enabled=bool(gates_cfg.get("smell_gate", True)),
        enforce_monotonic_debt=bool(gates_cfg.get("monotonic_debt", True)),
        ed25519_required=bool(gates_cfg.get("ed25519_attestation", True)),
        custom_plugins=dict(plugins_cfg),
        raw_config=data,
    )
