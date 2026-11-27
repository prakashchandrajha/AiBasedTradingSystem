"""Diagnostic and environment introspection engine for GitTool v3 (`gittool doctor`)."""
from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from gittool.manifest import load_project_manifest
from gittool.report import emit_envelope
from gittool.schema.commands import DoctorData


def inspect_environment(repo_root: str | Path | None = None) -> DoctorData:
    """Collects comprehensive environment and toolchain capabilities."""
    root = Path(repo_root or os.getcwd()).resolve()
    manifest = load_project_manifest(root)

    # Git version check
    git_bin = shutil.which("git")
    git_ver = "unknown"
    if git_bin:
        try:
            out = subprocess.check_output([git_bin, "--version"], text=True, stderr=subprocess.DEVNULL)
            git_ver = out.strip()
        except (subprocess.SubprocessError, OSError):
            git_ver = "error"

    # Loaded language drivers
    loaded_drivers: list[str] = ["python (AST / PEP 669)"]
    if shutil.which("tsc"):
        loaded_drivers.append("typescript (native tsc)")
    if shutil.which("go"):
        loaded_drivers.append("go (native go)")
    if shutil.which("cargo"):
        loaded_drivers.append("rust (native cargo)")

    # Active verification gates
    active_gates = [
        "api_compat (AST signature/export)",
        "smells (monotonic AST debt)",
        "coverage (PEP 669 sys.monitoring)",
        "latency (bootstrap percentile ratio)",
        "math_integrity (ULP divergence check)",
    ]

    repo_state: dict[str, Any] = {
        "is_git": (root / ".git").exists() or (root.parent / ".git").exists(),
        "manifest_loaded": bool(manifest.raw_config or manifest.name),
        "test_runner": manifest.test_runner,
        "writable_paths": len(manifest.writable_paths),
    }

    return DoctorData(
        gittool_version="3.0.0",
        python_version=platform.python_version(),
        git_version=git_ver,
        project_root=str(root),
        project_type=manifest.project_type,
        loaded_drivers=loaded_drivers,
        active_gates=active_gates,
        repo_state=repo_state,
    )


def handle_doctor(repo_root: str | Path | None = None, as_json: bool = True) -> int:
    """CLI handler for `gittool doctor`."""
    doc_data = inspect_environment(repo_root)

    if as_json:
        out = emit_envelope(
            cmd_name="doctor",
            data=doc_data.model_dump(),
            verdict="pass",
            next_steps=[{"cmd": "gittool status", "why": "inspect session state"}],
        )
        print(out)
    else:
        print("🩺 [GitTool v3 Doctor — Environment Health Radar]")
        print(f"  GitTool Version:  {doc_data.gittool_version}")
        print(f"  Python Version:   {doc_data.python_version} ({platform.python_implementation()})")
        print(f"  Git Binary:       {doc_data.git_version}")
        print(f"  Project Root:     {doc_data.project_root}")
        print(f"  Project Type:     {doc_data.project_type}")
        print("\n  📦 Loaded Language Drivers:")
        for d in doc_data.loaded_drivers:
            print(f"    ✓ {d}")
        print("\n  🛡️  Active Verification Gates:")
        for g in doc_data.active_gates:
            print(f"    ✓ {g}")
        print(f"\n  Repository State: Git={doc_data.repo_state.get('is_git')}, Runner={doc_data.repo_state.get('test_runner')}")
    return 0
