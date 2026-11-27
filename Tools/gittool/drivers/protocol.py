"""Language-agnostic Intermediate Representation (IR) and Driver Protocol for GitTool v3.

Decouples code analysis, call graphs, API compatibility, and smoke checks from Python AST,
allowing TypeScript, Go, Rust, and Python drivers to share the exact same verification engine.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol, Sequence


SymbolKind = Literal["function", "class", "method", "variable", "interface", "type", "module"]
EdgeKind = Literal["CALL", "IMPORT", "INHERIT", "TYPE_REF"]
Precision = Literal["exact", "approx"]
DriverTier = Literal["A", "B", "C"]


@dataclass(frozen=True)
class SymbolIR:
    """Language-neutral symbolic representation."""
    id: str                                  # prefixed ID: sym:<lang>:<path>#<qualname>
    lang: str                                # python | typescript | go | rust
    kind: SymbolKind
    path: str                                # repo-relative POSIX path
    span: tuple[int, int, int, int]          # (line_start, col_start, line_end, col_end)
    sig_hash: str                            # SHA256/xxhash of normalized signature
    body_hash: str                           # SHA256/xxhash of normalized AST body
    exported: bool                           # True if part of public/exported module API
    docstring: str = ""


@dataclass(frozen=True)
class EdgeIR:
    """Dependency graph edge between symbols."""
    src: str                                 # Source SymbolIR.id
    dst: str                                 # Target SymbolIR.id
    kind: EdgeKind
    precision: Precision = "exact"


@dataclass
class DriverCapabilities:
    """Advertised capabilities for a language driver."""
    tier: DriverTier
    supports_ast_parse: bool = True
    supports_callgraph: bool = True
    supports_smoke: bool = False
    supports_coverage: bool = False
    supports_types: bool = False


class LanguageDriver(Protocol):
    """Protocol implemented by every language driver in GitTool v3."""
    name: str
    file_extensions: tuple[str, ...]
    capabilities: DriverCapabilities

    def detect(self, repo_root: Path) -> bool:
        """Returns True if this driver is applicable for the given repository."""
        ...

    def parse_file(self, file_path: Path, source_bytes: bytes) -> tuple[list[SymbolIR], list[EdgeIR]]:
        """Extracts language-neutral symbols and call/import edges from file content."""
        ...

    def smoke_check(self, repo_root: Path, changed_files: Sequence[str]) -> tuple[bool, str]:
        """Runs fast compiler smoke check (e.g. python -m py_compile, tsc --noEmit, go vet, cargo check)."""
        ...
