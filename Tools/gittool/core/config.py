"""Git-Tool Universal Configuration Parser.

Parses .gittool.toml into strongly-typed dataclasses.
Provides permissive fallback defaults when no configuration file exists.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib  # type: ignore


@dataclass(frozen=True)
class PathPolicyConfig:
    writable: List[str] = field(default_factory=lambda: ["*"])
    protected: List[str] = field(default_factory=lambda: [".gittool.toml", "tests/invariants/**", "security/**"])
    ignore: List[str] = field(default_factory=lambda: ["**/__pycache__/**", "**/.venv/**", "**/node_modules/**", "**/dist/**"])


@dataclass(frozen=True)
class ContextRadarConfig:
    max_token_budget: int = 350
    tokenizer_encoding: str = "cl100k_base"
    max_docstring_lines: int = 3
    max_upstream_callers: int = 12
    max_downstream_callees: int = 12
    max_associated_tests: int = 5
    blast_radius_hops: int = 2
    flag_dynamic_dispatch: bool = True
    dynamic_primitives: List[str] = field(
        default_factory=lambda: ["getattr", "setattr", "eval", "exec", "import_module", "__import__"]
    )


@dataclass(frozen=True)
class TestSlicingConfig:
    runner_cmd: str = "pytest -q --tb=short --no-header"
    full_suite_cmd: str = "pytest -q"
    test_file_patterns: List[str] = field(default_factory=lambda: ["tests/**/test_*.py", "tests/**/*_test.py"])
    slice_timeout_seconds: float = 5.0
    full_suite_timeout_seconds: float = 120.0
    fallback_on_unknown_cut_set: str = "run_module_tests"


@dataclass(frozen=True)
class SmellRadarConfig:
    enforce_monotonic_debt: bool = True
    allow_new_swallowed_exceptions: int = 0
    allow_new_broad_catches: int = 0
    ban_bare_except: bool = True
    broad_exception_types: Set[str] = field(default_factory=lambda: {"Exception", "BaseException"})
    swallowed_body_statements: Set[str] = field(default_factory=lambda: {"Pass", "Continue", "ReturnConstant"})
    exempt_decorators: List[str] = field(default_factory=lambda: ["contextlib.suppress", "pytest.fixture"])
    exempt_paths: List[str] = field(default_factory=lambda: ["tests/fixtures/**"])


@dataclass(frozen=True)
class SafeBoxRule:
    id: str
    scope_glob: str
    symbol_pattern: str
    node_type: str = "Assign"
    value_type: str = "float"
    min_value: Optional[float] = None
    max_value: Optional[float] = None
    allowed_set: Optional[List[str]] = None
    severity: str = "error"
    rationale: str = ""


@dataclass(frozen=True)
class SafeBoxConfig:
    enabled: bool = True
    block_dynamic_override: bool = True
    rules: List[SafeBoxRule] = field(default_factory=list)


@dataclass(frozen=True)
class SandboxConfig:
    auto_adopt_dirty_workspace: bool = True
    max_snapshots_retained: int = 50
    shadow_ref_namespace: str = "refs/gittool/snapshots"


@dataclass(frozen=True)
class AttestationConfig:
    enabled: bool = True
    algorithm: str = "ed25519"
    private_key_env: str = "GITTOOL_ED25519_SECRET_KEY"
    private_key_file: str = "~/.config/gittool/signing.key"
    public_keys_file: str = ".gittool.pubkeys"
    attestation_ref_namespace: str = "refs/gittool/attestations"
    hook_mode: str = "enforced"


@dataclass(frozen=True)
class GitToolConfig:
    schema_version: str = "2.0"
    project_name: str = "unnamed_project"
    default_branch: str = "main"
    cache_dir: str = ".git/gittool"
    paths: PathPolicyConfig = field(default_factory=PathPolicyConfig)
    context: ContextRadarConfig = field(default_factory=ContextRadarConfig)
    test: TestSlicingConfig = field(default_factory=TestSlicingConfig)
    smells: SmellRadarConfig = field(default_factory=SmellRadarConfig)
    safebox: SafeBoxConfig = field(default_factory=SafeBoxConfig)
    sandbox: SandboxConfig = field(default_factory=SandboxConfig)
    attestation: AttestationConfig = field(default_factory=AttestationConfig)
    sealed_invariants: List[Dict[str, Any]] = field(default_factory=list)

    @classmethod
    def load(cls, repo_root: Path) -> GitToolConfig:
        manifest_file = repo_root / ".gittool.toml"
        if not manifest_file.exists():
            return cls()

        try:
            with open(manifest_file, "rb") as f:
                data = tomllib.load(f)
        except Exception:
            return cls()

        project_sec = data.get("project", {})
        paths_sec = data.get("paths", {})
        context_sec = data.get("context", {})
        test_sec = data.get("test", {}) or data.get("tests", {})
        smells_sec = data.get("smells", {})
        safebox_sec = data.get("safebox", {}) or data.get("safe_box", {})
        sandbox_sec = data.get("sandbox", {})
        attestation_sec = data.get("attestation", {})

        # Parse SafeBox rules
        safebox_rules = []
        for r in data.get("safebox", {}).get("rules", []):
            safebox_rules.append(SafeBoxRule(**r))
        for r in data.get("safebox_rules", []):
            safebox_rules.append(SafeBoxRule(**r))

        # Sealed invariants
        sealed_invs = data.get("invariants", {}).get("sealed", [])

        return cls(
            schema_version=str(project_sec.get("schema_version", "2.0")),
            project_name=str(project_sec.get("name", "unnamed_project")),
            default_branch=str(project_sec.get("default_branch", "main")),
            cache_dir=str(project_sec.get("cache_dir", ".git/gittool")),
            paths=PathPolicyConfig(
                writable=list(paths_sec.get("writable", ["*"])),
                protected=list(paths_sec.get("protected", [".gittool.toml", "tests/invariants/**"])),
                ignore=list(paths_sec.get("ignore", ["**/__pycache__/**", "**/.venv/**"])),
            ),
            context=ContextRadarConfig(
                max_token_budget=int(context_sec.get("max_token_budget", 350)),
                tokenizer_encoding=str(context_sec.get("tokenizer_encoding", "cl100k_base")),
                max_docstring_lines=int(context_sec.get("max_docstring_lines", 3)),
                max_upstream_callers=int(context_sec.get("max_upstream_callers", 12)),
                max_downstream_callees=int(context_sec.get("max_downstream_callees", 12)),
                max_associated_tests=int(context_sec.get("max_associated_tests", 5)),
                blast_radius_hops=int(context_sec.get("blast_radius_hops", 2)),
                flag_dynamic_dispatch=bool(context_sec.get("flag_dynamic_dispatch", True)),
                dynamic_primitives=list(
                    context_sec.get(
                        "dynamic_primitives",
                        ["getattr", "setattr", "eval", "exec", "import_module", "__import__"],
                    )
                ),
            ),
            test=TestSlicingConfig(
                runner_cmd=str(test_sec.get("runner_cmd", "pytest -q --tb=short --no-header")),
                full_suite_cmd=str(test_sec.get("full_suite_cmd", "pytest -q")),
                test_file_patterns=list(
                    test_sec.get("test_file_patterns", ["tests/**/test_*.py", "tests/**/*_test.py"])
                ),
                slice_timeout_seconds=float(test_sec.get("slice_timeout_seconds", 5.0)),
                full_suite_timeout_seconds=float(test_sec.get("full_suite_timeout_seconds", 120.0)),
                fallback_on_unknown_cut_set=str(test_sec.get("fallback_on_unknown_cut_set", "run_module_tests")),
            ),
            smells=SmellRadarConfig(
                enforce_monotonic_debt=bool(smells_sec.get("enforce_monotonic_debt", True)),
                allow_new_swallowed_exceptions=int(smells_sec.get("allow_new_swallowed_exceptions", 0)),
                allow_new_broad_catches=int(smells_sec.get("allow_new_broad_catches", 0)),
                ban_bare_except=bool(smells_sec.get("ban_bare_except", True)),
                broad_exception_types=set(smells_sec.get("broad_exception_types", ["Exception", "BaseException"])),
                swallowed_body_statements=set(
                    smells_sec.get("swallowed_body_statements", ["Pass", "Continue", "ReturnConstant"])
                ),
                exempt_decorators=list(smells_sec.get("exempt_decorators", ["contextlib.suppress", "pytest.fixture"])),
                exempt_paths=list(smells_sec.get("exempt_paths", ["tests/fixtures/**"])),
            ),
            safebox=SafeBoxConfig(
                enabled=bool(safebox_sec.get("enabled", True)),
                block_dynamic_override=bool(safebox_sec.get("block_dynamic_override", True)),
                rules=safebox_rules,
            ),
            sandbox=SandboxConfig(
                auto_adopt_dirty_workspace=bool(sandbox_sec.get("auto_adopt_dirty_workspace", True)),
                max_snapshots_retained=int(sandbox_sec.get("max_snapshots_retained", 50)),
                shadow_ref_namespace=str(sandbox_sec.get("shadow_ref_namespace", "refs/gittool/snapshots")),
            ),
            attestation=AttestationConfig(
                enabled=bool(attestation_sec.get("enabled", True)),
                algorithm=str(attestation_sec.get("algorithm", "ed25519")),
                private_key_env=str(attestation_sec.get("private_key_env", "GITTOOL_ED25519_SECRET_KEY")),
                private_key_file=str(attestation_sec.get("private_key_file", "~/.config/gittool/signing.key")),
                public_keys_file=str(attestation_sec.get("public_keys_file", ".gittool.pubkeys")),
                attestation_ref_namespace=str(
                    attestation_sec.get("attestation_ref_namespace", "refs/gittool/attestations")
                ),
                hook_mode=str(attestation_sec.get("hook_mode", "enforced")),
            ),
            sealed_invariants=sealed_invs,
        )
