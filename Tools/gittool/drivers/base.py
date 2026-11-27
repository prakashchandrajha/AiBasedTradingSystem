"""Git-Tool Abstract Language Driver Protocol."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Protocol, Tuple

from gittool.core.ast_gate import ASTViolation
from gittool.core.context import SymbolNode


class LanguageDriver(Protocol):
    """Plug-and-play parser contract for native AST or Tree-Sitter language backends."""

    language_id: str
    file_extensions: Tuple[str, ...]

    def parse_file_symbols(
        self, file_path: Path, source_bytes: bytes
    ) -> Tuple[Dict[str, SymbolNode], List[Dict[str, Any]]]:
        """Returns (symbols_by_fqn, call_edges) for the given source file."""
        ...

    def evaluate_ast_gates(
        self,
        file_path: str,
        source_bytes: bytes,
        smell_config: Any,
        safebox_rules: List[Any],
    ) -> List[ASTViolation]:
        """Evaluates exception debt predicates and Safe-Box constant rules."""
        ...
