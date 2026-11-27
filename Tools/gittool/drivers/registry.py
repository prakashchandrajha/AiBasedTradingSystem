"""Driver registry and native toolchain smoke gates for GitTool v3."""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from pathlib import Path
from typing import Sequence

from gittool.drivers.protocol import (
    DriverCapabilities,
    EdgeIR,
    LanguageDriver,
    SymbolIR,
)


class PythonDriver:
    """Reference Python Driver implementing LanguageDriver protocol."""
    name: str = "python"
    file_extensions: tuple[str, ...] = (".py", ".pyi")
    capabilities = DriverCapabilities(
        tier="B",
        supports_ast_parse=True,
        supports_callgraph=True,
        supports_smoke=True,
        supports_coverage=True,
        supports_types=True,
    )

    def detect(self, repo_root: Path) -> bool:
        if (repo_root / "pytest.ini").exists() or (repo_root / "desk").is_dir() or (repo_root / "trader").is_dir():
            return True
        return any((repo_root / p).exists() for p in ("pyproject.toml", "setup.py", "requirements.txt")) or any(repo_root.glob("*.py"))

    def parse_file(self, file_path: Path, source_bytes: bytes) -> tuple[list[SymbolIR], list[EdgeIR]]:
        import ast
        symbols: list[SymbolIR] = []
        edges: list[EdgeIR] = []
        try:
            tree = ast.parse(source_bytes)
        except SyntaxError:
            return symbols, edges

        rel_path = str(file_path).replace("\\", "/")
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                kind = "class" if isinstance(node, ast.ClassDef) else "function"
                sig_str = f"{node.name}:{getattr(node, 'args', '')}"
                sig_h = hashlib.sha256(sig_str.encode("utf-8")).hexdigest()[:16]
                body_h = hashlib.sha256(ast.dump(node).encode("utf-8")).hexdigest()[:16]
                span = (node.lineno, node.col_offset, getattr(node, "end_lineno", node.lineno), getattr(node, "end_col_offset", 0))

                sym_id = f"sym:python:{rel_path}#{node.name}"
                symbols.append(SymbolIR(
                    id=sym_id,
                    lang="python",
                    kind=kind,
                    path=rel_path,
                    span=span,
                    sig_hash=sig_h,
                    body_hash=body_h,
                    exported=not node.name.startswith("_"),
                    docstring=ast.get_docstring(node) or "",
                ))
        return symbols, edges

    def smoke_check(self, repo_root: Path, changed_files: Sequence[str]) -> tuple[bool, str]:
        py_files = [f for f in changed_files if f.endswith(".py")]
        if not py_files:
            return True, "No Python files modified"
        for f in py_files:
            full_path = repo_root / f
            if full_path.exists():
                try:
                    subprocess.check_output(
                        ["python3", "-m", "py_compile", str(full_path)],
                        stderr=subprocess.STDOUT,
                        text=True,
                    )
                except subprocess.CalledProcessError as exc:
                    return False, f"Syntax compilation failed on {f}: {exc.output}"
        return True, f"Python smoke passed for {len(py_files)} files"


class TypeScriptDriver:
    """TypeScript / JavaScript Driver with native tsc compiler smoke gate."""
    name: str = "typescript"
    file_extensions: tuple[str, ...] = (".ts", ".tsx", ".js", ".jsx")
    capabilities = DriverCapabilities(
        tier="B",
        supports_ast_parse=False,
        supports_callgraph=False,
        supports_smoke=True,
        supports_coverage=False,
        supports_types=True,
    )

    def detect(self, repo_root: Path) -> bool:
        return any((repo_root / p).exists() for p in ("tsconfig.json", "package.json"))

    def parse_file(self, file_path: Path, source_bytes: bytes) -> tuple[list[SymbolIR], list[EdgeIR]]:
        # Fast line-level hash for TS symbols
        h = hashlib.sha256(source_bytes).hexdigest()[:16]
        sym = SymbolIR(
            id=f"sym:ts:{file_path.name}",
            lang="typescript",
            kind="module",
            path=str(file_path),
            span=(1, 0, 1, 0),
            sig_hash=h,
            body_hash=h,
            exported=True,
        )
        return [sym], []

    def smoke_check(self, repo_root: Path, changed_files: Sequence[str]) -> tuple[bool, str]:
        tsc_bin = shutil.which("tsc")
        if not tsc_bin:
            return True, "tsc toolchain not found; smoke check skipped"
        try:
            out = subprocess.check_output([tsc_bin, "--noEmit"], cwd=str(repo_root), stderr=subprocess.STDOUT, text=True)
            return True, f"tsc type-check passed: {out.strip()}"
        except subprocess.CalledProcessError as exc:
            return False, f"TypeScript type-check failed: {exc.output}"


class GoDriver:
    """Go Driver with native go build/vet compiler smoke gate."""
    name: str = "go"
    file_extensions: tuple[str, ...] = (".go",)
    capabilities = DriverCapabilities(
        tier="B",
        supports_ast_parse=False,
        supports_callgraph=False,
        supports_smoke=True,
        supports_coverage=False,
        supports_types=True,
    )

    def detect(self, repo_root: Path) -> bool:
        return (repo_root / "go.mod").exists() or any(repo_root.glob("*.go"))

    def parse_file(self, file_path: Path, source_bytes: bytes) -> tuple[list[SymbolIR], list[EdgeIR]]:
        h = hashlib.sha256(source_bytes).hexdigest()[:16]
        sym = SymbolIR(
            id=f"sym:go:{file_path.name}",
            lang="go",
            kind="module",
            path=str(file_path),
            span=(1, 0, 1, 0),
            sig_hash=h,
            body_hash=h,
            exported=True,
        )
        return [sym], []

    def smoke_check(self, repo_root: Path, changed_files: Sequence[str]) -> tuple[bool, str]:
        go_bin = shutil.which("go")
        if not go_bin:
            return True, "go toolchain not found; smoke check skipped"
        try:
            subprocess.check_output([go_bin, "vet", "./..."], cwd=str(repo_root), stderr=subprocess.STDOUT, text=True)
            return True, "go vet passed"
        except subprocess.CalledProcessError as exc:
            return False, f"go vet failed: {exc.output}"


class RustDriver:
    """Rust Driver with native cargo check compiler smoke gate."""
    name: str = "rust"
    file_extensions: tuple[str, ...] = (".rs",)
    capabilities = DriverCapabilities(
        tier="B",
        supports_ast_parse=False,
        supports_callgraph=False,
        supports_smoke=True,
        supports_coverage=False,
        supports_types=True,
    )

    def detect(self, repo_root: Path) -> bool:
        return (repo_root / "Cargo.toml").exists()

    def parse_file(self, file_path: Path, source_bytes: bytes) -> tuple[list[SymbolIR], list[EdgeIR]]:
        h = hashlib.sha256(source_bytes).hexdigest()[:16]
        sym = SymbolIR(
            id=f"sym:rust:{file_path.name}",
            lang="rust",
            kind="module",
            path=str(file_path),
            span=(1, 0, 1, 0),
            sig_hash=h,
            body_hash=h,
            exported=True,
        )
        return [sym], []

    def smoke_check(self, repo_root: Path, changed_files: Sequence[str]) -> tuple[bool, str]:
        cargo_bin = shutil.which("cargo")
        if not cargo_bin:
            return True, "cargo toolchain not found; smoke check skipped"
        try:
            subprocess.check_output([cargo_bin, "check", "--quiet"], cwd=str(repo_root), stderr=subprocess.STDOUT, text=True)
            return True, "cargo check passed"
        except subprocess.CalledProcessError as exc:
            return False, f"cargo check failed: {exc.output}"


ALL_DRIVERS: list[LanguageDriver] = [
    PythonDriver(),
    TypeScriptDriver(),
    GoDriver(),
    RustDriver(),
]


def detect_drivers_for_repo(repo_root: Path) -> list[LanguageDriver]:
    """Auto-detects active drivers for a target repository."""
    return [d for d in ALL_DRIVERS if d.detect(repo_root)]
