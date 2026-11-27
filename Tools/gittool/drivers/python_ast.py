"""Python Native AST Language Driver."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Tuple

from gittool.core.ast_gate import ASTViolation, GenericASTGate
from gittool.core.context import PythonASTSymbolExtractor, SymbolNode


class PythonASTDriver:
    """Language driver for Python using the standard library ast module."""

    language_id: str = "python"
    file_extensions: Tuple[str, ...] = (".py", ".pyi")

    def parse_file_symbols(
        self, file_path: Path, source_bytes: bytes
    ) -> Tuple[Dict[str, SymbolNode], List[Dict[str, Any]]]:
        rel_str = str(file_path).replace("\\", "/")
        extractor = PythonASTSymbolExtractor(rel_str, source_bytes)
        sym_list, edges, _ = extractor.extract()
        symbols_dict = {s.fqn: s for s in extractor.symbols.values()}
        return symbols_dict, edges

    def evaluate_ast_gates(
        self,
        file_path: str,
        source_bytes: bytes,
        smell_config: Any,
        safebox_rules: List[Any],
    ) -> List[ASTViolation]:
        gate = GenericASTGate(file_path, smell_config, safebox_rules)
        return gate.analyze(source_bytes.decode("utf-8", errors="replace"))
