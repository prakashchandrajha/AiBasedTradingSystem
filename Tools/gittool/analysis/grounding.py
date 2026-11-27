"""Immutable AST and Bytecode Grounding Engine for GitTool v4/v5.

Implements Milestone M1 of GT-UPGRADE-EPISTEMIC-1:
- Atomic tree grounding guarded by strict hash_before == hash_after invariant.
- Rejects concurrent mutation with STALE_READ; guarantees no mixed-tree graphs.
- Maps functions and methods to canonical SymbolKey and SymbolID.
- Aligns AST nodes with compiled bytecode boundaries; records BYTECODE_CONFLICT.
- Surfaces unknown edges for dynamic imports, eval/exec, and reflection.
"""

from __future__ import annotations

import ast
import hashlib
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, NamedTuple, Optional, Set, Tuple

from gittool.analysis.bytecode import (
    BytecodeBoundary,
    extract_bytecode_boundaries,
    verify_ast_bytecode_alignment,
)
from gittool.epistemic.ledger import EpistemicProofLedger
from gittool.epistemic.model import (
    EdgeStatus,
    Fact,
    ProofRef,
    SymbolID,
    SymbolKey,
    TreeOID,
    canonical_digest,
    derive_symbol_id,
    derive_tree_oid,
)
from gittool.platform_compat import iter_project_files
from gittool.snapshot import tree_hash

logger = logging.getLogger(__name__)


class StaleReadError(RuntimeError):
    """Raised when a workspace tree is mutated concurrently during grounding."""


class Edge(NamedTuple):
    """Directed, typed epistemic edge connecting two architectural entities."""

    source: SymbolID
    target: SymbolID | str
    kind: Literal["CALL", "IMPORT", "READ", "WRITE", "MUTATE", "RAISE", "EFFECT"]
    direction: Literal["CALLER_TO_CALLEE", "CALLEE_TO_CALLER", "DATAFLOW"]
    status: EdgeStatus
    callsites: tuple[str, ...]
    proofs: tuple[ProofRef, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": str(self.source),
            "target": str(self.target),
            "kind": self.kind,
            "direction": self.direction,
            "status": self.status,
            "callsites": list(self.callsites),
            "proofs": [p.to_dict() for p in self.proofs],
        }


@dataclass(frozen=True)
class GroundedSymbol:
    """A verified symbol entity grounded in an immutable tree."""

    symbol_id: SymbolID
    key: SymbolKey
    rel_path: str
    line_start: int
    line_end: int
    docstring: Optional[str]
    bytecode: Optional[BytecodeBoundary]
    is_conflict: bool = False
    conflict_reason: Optional[str] = None


@dataclass
class GroundedGraph:
    """The complete content-addressed evidence graph for tree T."""

    tree: TreeOID
    symbols: Dict[SymbolID, GroundedSymbol] = field(default_factory=dict)
    symbols_by_qualname: Dict[str, SymbolID] = field(default_factory=dict)
    edges: List[Edge] = field(default_factory=list)
    unknown_cut: List[str] = field(default_factory=list)
    conflicts: List[str] = field(default_factory=list)

    def find_symbol(self, module: str, qualname: str) -> Optional[GroundedSymbol]:
        key = f"{module}:{qualname}"
        sym_id = self.symbols_by_qualname.get(key)
        if sym_id:
            return self.symbols.get(sym_id)
        return None

    def get_callees(self, symbol_id: SymbolID) -> List[Edge]:
        return [
            e for e in self.edges
            if e.source == symbol_id and e.direction == "CALLER_TO_CALLEE"
        ]

    def get_callers(self, symbol_id: SymbolID) -> List[Edge]:
        return [
            e for e in self.edges
            if e.target == symbol_id and e.direction == "CALLER_TO_CALLEE"
        ]


class _SymbolCollector(ast.NodeVisitor):
    """Walks Python AST to discover functions, methods, classes, and call sites."""

    def __init__(self, rel_path: str, module_name: str, source_bytes: bytes) -> None:
        self.rel_path = rel_path
        self.module_name = module_name
        self.source_bytes = source_bytes
        self.symbols: list[dict[str, Any]] = []
        self._scope_stack: list[str] = []

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._scope_stack.append(node.name)
        self.generic_visit(node)
        self._scope_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._record_func(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._record_func(node)

    def _record_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        qualname_parts = self._scope_stack + [node.name]
        qualname = ".".join(qualname_parts)

        # Extract function body hash and signature hash
        body_src = ast.unparse(node.body) if hasattr(ast, "unparse") else node.name
        sig_args = [arg.arg for arg in node.args.args]
        sig_src = f"{node.name}({','.join(sig_args)})"

        body_hash = hashlib.sha256(body_src.encode("utf-8")).hexdigest()
        sig_hash = hashlib.sha256(sig_src.encode("utf-8")).hexdigest()

        # Collect direct call sites within this function
        calls: list[tuple[str, int]] = []
        for child in ast.walk(node):
            if isinstance(child, ast.Call):
                call_name = _resolve_call_target(child.func)
                calls.append((call_name, getattr(child, "lineno", node.lineno)))

        self.symbols.append({
            "name": node.name,
            "qualname": qualname,
            "line_start": node.lineno,
            "line_end": getattr(node, "end_lineno", node.lineno),
            "body_hash": body_hash,
            "signature_hash": sig_hash,
            "docstring": ast.get_docstring(node),
            "calls": calls,
        })

        # Recurse for nested functions
        self._scope_stack.append(node.name)
        for stmt in node.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self.visit(stmt)
        self._scope_stack.pop()


def _resolve_call_target(func_node: ast.expr) -> str:
    """Extracts lexical or attribute call target name."""
    if isinstance(func_node, ast.Name):
        return func_node.id
    if isinstance(func_node, ast.Attribute):
        value_prefix = _resolve_call_target(func_node.value)
        return f"{value_prefix}.{func_node.attr}" if value_prefix else func_node.attr
    return "<dynamic>"


def _rel_path_to_module(rel_path: str) -> str:
    """Converts relative file path to normalized Python dotted module name."""
    norm = os.path.normpath(rel_path)
    if norm.endswith(".py"):
        norm = norm[:-3]
    parts = norm.split(os.sep)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


class GroundingEngine:
    """Extracts and verifies atomic epistemic code graphs from an immutable tree."""

    @classmethod
    def ground(
        cls,
        project_path: str,
        *,
        ledger: Optional[EpistemicProofLedger] = None,
    ) -> GroundedGraph:
        """Grounds project workspace into an immutable GroundedGraph.

        Fails closed with StaleReadError if tree_hash before != tree_hash after.
        """
        project_path = os.path.abspath(project_path)

        # 1. Compute tree hash before reading
        hash_before = tree_hash(project_path, all_files=True)
        tree_oid = derive_tree_oid(hash_before)

        graph = GroundedGraph(tree=tree_oid)

        # 2. Iterate eligible python files and extract AST + Bytecode
        raw_symbols_collected: list[tuple[str, str, dict[str, Any], Optional[BytecodeBoundary]]] = []

        for rel_path, abs_path in iter_project_files(project_path, all_files=False):
            if not rel_path.endswith(".py"):
                continue

            try:
                with open(abs_path, "rb") as f:
                    source_bytes = f.read()
            except OSError as exc:
                logger.warning("Failed to read %s during grounding: %s", rel_path, exc)
                continue

            # Bytecode boundary extraction
            bc_map = extract_bytecode_boundaries(source_bytes, rel_path, tree_oid)

            # Check for module-level dynamic boundary
            mod_bc = bc_map.get("<module>")
            if mod_bc and mod_bc.has_dynamic_boundary:
                for dyn in mod_bc.dynamic_calls:
                    graph.unknown_cut.append(f"{rel_path}: <module> uses dynamic capability '{dyn}'")

            # AST symbol extraction
            try:
                tree_ast = ast.parse(source_bytes, filename=rel_path)
            except SyntaxError as exc:
                logger.warning("SyntaxError parsing %s: %s", rel_path, exc)
                graph.conflicts.append(f"SyntaxError in {rel_path}: {exc}")
                continue

            module_name = _rel_path_to_module(rel_path)
            collector = _SymbolCollector(rel_path, module_name, source_bytes)
            collector.visit(tree_ast)

            for sym_dict in collector.symbols:
                qualname = sym_dict["qualname"]
                bc_boundary = bc_map.get(qualname)
                raw_symbols_collected.append((rel_path, module_name, sym_dict, bc_boundary))

        # 3. Register symbols into graph
        for rel_path, module_name, sym_dict, bc_boundary in raw_symbols_collected:
            qualname = sym_dict["qualname"]
            sym_key = SymbolKey(
                tree=tree_oid,
                module=module_name,
                qualname=qualname,
                body_hash=sym_dict["body_hash"],
                signature_hash=sym_dict["signature_hash"],
            )
            sym_id = derive_symbol_id(sym_key)

            # Check AST vs bytecode alignment
            is_conflict = False
            conflict_msg: Optional[str] = None
            if bc_boundary is not None:
                aligned, err = verify_ast_bytecode_alignment(
                    qualname,
                    sym_dict["line_start"],
                    sym_dict["line_end"],
                    bc_boundary,
                )
                if not aligned:
                    is_conflict = True
                    conflict_msg = err
                    graph.conflicts.append(err or "BYTECODE_CONFLICT")

            grounded_sym = GroundedSymbol(
                symbol_id=sym_id,
                key=sym_key,
                rel_path=rel_path,
                line_start=sym_dict["line_start"],
                line_end=sym_dict["line_end"],
                docstring=sym_dict["docstring"],
                bytecode=bc_boundary,
                is_conflict=is_conflict,
                conflict_reason=conflict_msg,
            )
            graph.symbols[sym_id] = grounded_sym
            graph.symbols_by_qualname[f"{module_name}:{qualname}"] = sym_id

        # 4. Resolve static and dynamic call edges
        for rel_path, module_name, sym_dict, bc_boundary in raw_symbols_collected:
            caller_key = f"{module_name}:{sym_dict['qualname']}"
            caller_id = graph.symbols_by_qualname.get(caller_key)
            if not caller_id:
                continue

            # If bytecode flagged dynamic execution inside this function
            if bc_boundary and bc_boundary.has_dynamic_boundary:
                for dyn in bc_boundary.dynamic_calls:
                    graph.unknown_cut.append(f"{caller_key} calls dynamic '{dyn}'")
                    edge_unk = Edge(
                        source=caller_id,
                        target=f"dynamic:{dyn}",
                        kind="CALL",
                        direction="CALLER_TO_CALLEE",
                        status="UNKNOWN",
                        callsites=(f"{rel_path}:{sym_dict['line_start']}",),
                        proofs=(),
                    )
                    graph.edges.append(edge_unk)

            for target_name, line_no in sym_dict["calls"]:
                callsite_str = f"{rel_path}:{line_no}"
                if target_name in ("<dynamic>", "exec", "eval", "__import__"):
                    graph.unknown_cut.append(f"{caller_key} -> dynamic call at line {line_no}")
                    edge = Edge(
                        source=caller_id,
                        target=target_name,
                        kind="CALL",
                        direction="CALLER_TO_CALLEE",
                        status="UNKNOWN",
                        callsites=(callsite_str,),
                        proofs=(),
                    )
                    graph.edges.append(edge)
                else:
                    # Attempt lexical resolution within same module
                    local_target_key = f"{module_name}:{target_name}"
                    target_id = graph.symbols_by_qualname.get(local_target_key)
                    if target_id:
                        edge = Edge(
                            source=caller_id,
                            target=target_id,
                            kind="CALL",
                            direction="CALLER_TO_CALLEE",
                            status="EXACT",
                            callsites=(callsite_str,),
                            proofs=(),
                        )
                        graph.edges.append(edge)
                    else:
                        # Cross-module or unindexed call
                        edge = Edge(
                            source=caller_id,
                            target=target_name,
                            kind="CALL",
                            direction="CALLER_TO_CALLEE",
                            status="POSSIBLE",
                            callsites=(callsite_str,),
                            proofs=(),
                        )
                        graph.edges.append(edge)

        # 5. Atomic tree guard: verify tree did not change during analysis
        hash_after = tree_hash(project_path, all_files=True)
        if hash_before != hash_after:
            raise StaleReadError(
                f"STALE_READ: Workspace tree mutated during grounding read "
                f"(hash_before={hash_before[:12]}, hash_after={hash_after[:12]})"
            )

        # 6. Record grounding proof in ledger if supplied
        if ledger is not None:
            ledger.append_proof(
                tree=tree_oid,
                kind="AST",
                source="grounding_engine",
                payload={
                    "symbols_count": len(graph.symbols),
                    "edges_count": len(graph.edges),
                    "unknown_cut_count": len(graph.unknown_cut),
                    "conflicts_count": len(graph.conflicts),
                },
            )

        return graph


def ground_tree(project_path: str, *, ledger: Optional[EpistemicProofLedger] = None) -> GroundedGraph:
    """Convenience functional wrapper to ground an immutable code graph."""
    return GroundingEngine.ground(project_path, ledger=ledger)
