"""Git-Tool Context Radar and GTS-1 AST Serialization.

Extracts symbol contracts, call edges, dynamic primitives, and serializes into <300 token GTS-1 format.
"""

from __future__ import annotations

import ast
import hashlib
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple


@dataclass(frozen=True)
class SymbolNode:
    fqn: str
    kind: str  # "fn" | "async_fn" | "cls" | "meth"
    file_path: str
    start_line: int
    end_line: int
    signature: str
    docstring_summary: str
    raises: Tuple[str, ...] = field(default_factory=tuple)
    dynamic_calls: Tuple[str, ...] = field(default_factory=tuple)
    guards: Tuple[str, ...] = field(default_factory=tuple)
    keys_read: Dict[str, List[str]] = field(default_factory=dict)
    mutates: Tuple[str, ...] = field(default_factory=tuple)


@dataclass
class ContextPacket:
    target: SymbolNode
    upstream: List[Tuple[Any, ...]] = field(default_factory=list)  # (fqn, file, line) or (fqn, file, line, snippet)
    downstream: List[str] = field(default_factory=list)
    b2_nodes: Set[str] = field(default_factory=set)
    unknown_cut_set: Dict[str, List[str]] = field(default_factory=dict)
    test_files: List[str] = field(default_factory=list)
    safebox_bounds: str = ""
    members: List[str] = field(default_factory=list)
    cluster: List[str] = field(default_factory=list)

    def to_gts1(
        self,
        max_callers: int = 12,
        max_callees: int = 12,
        max_tests: int = 5,
    ) -> str:
        """Serializes symbol context into rich Git-Tool Symbol Descriptor."""
        t = self.target

        # Format Upstream Callers: @UP[k] mod.fn(file:L#): snippet
        if self.upstream:
            up_items = []
            for item in self.upstream[:max_callers]:
                if len(item) >= 4 and item[3]:
                    up_items.append(f"{item[0]}({item[1]}:L{item[2]}): {item[3]}")
                else:
                    up_items.append(f"{item[0]}({item[1]}:L{item[2]})")
            up_str = f"@UP[{len(self.upstream)}] " + ", ".join(up_items)
        else:
            up_str = "@UP[0] NONE"

        # Format Downstream Callees: @DN[k] mod.fn
        if self.downstream:
            dn_items = self.downstream[:max_callees]
            dn_str = f"@DN[{len(self.downstream)}] " + ", ".join(dn_items)
        else:
            dn_str = "@DN[0] NONE"

        # Format Associated Tests: @TST[m] test_file
        if self.test_files:
            tst_items = self.test_files[:max_tests]
            tst_str = f"@TST[{len(self.test_files)}] " + ", ".join(tst_items)
        else:
            tst_str = "@TST[0] NONE"

        # Format Invariants: @INV raises=[...] | safebox=[...]
        raises_part = f"raises=[{', '.join(t.raises)}]" if t.raises else "raises=[]"
        safebox_part = f" | safebox=[{self.safebox_bounds}]" if self.safebox_bounds else ""
        inv_str = f"@INV {raises_part}{safebox_part}"

        # Format Unknown Cut Set: @CUT
        if self.unknown_cut_set:
            cut_entries = [f"{k}:{{{'/'.join(v)}}}" for k, v in list(self.unknown_cut_set.items())[:3]]
            cut_str = f"@CUT WARN ({len(self.unknown_cut_set)} dynamic dispatch boundaries; |B2|={len(self.b2_nodes)}): " + ", ".join(cut_entries)
        else:
            cut_str = f"@CUT NONE (0 dynamic dispatch blindspots in B2 closure; |B2|={len(self.b2_nodes)} nodes)"

        doc_summary = t.docstring_summary.replace("\n", " ").strip() or "No docstring provided."

        lines = [
            f"@SYM {t.fqn} [{t.kind}] {t.file_path}:L{t.start_line}-{t.end_line}",
            f"@SIG {t.signature}",
        ]
        if self.members:
            lines.append(f"@MEM[{len(self.members)}] " + ", ".join(self.members[:8]))
        if t.mutates:
            lines.append(f"@MUT[{len(t.mutates)}] " + ", ".join(t.mutates[:8]))
        if t.keys_read:
            k_items = [f"{var}:[{','.join(keys[:10])}]" for var, keys in list(t.keys_read.items())[:6]]
            lines.append(f"@KEYS " + "; ".join(k_items))
        if t.guards:
            g_items = [g[:140] for g in t.guards[:6]]
            lines.append(f"@GRD[{len(t.guards)}] " + " | ".join(g_items))
        lines.extend([
            f"@DOC {doc_summary}",
            inv_str,
            up_str,
            dn_str,
            tst_str,
            cut_str,
        ])
        if self.cluster:
            lines.append(f"@REL[{len(self.cluster)}] " + ", ".join(self.cluster[:6]))
        return "\n".join(lines)


class PythonASTSymbolExtractor(ast.NodeVisitor):
    """Extracts symbols, type signatures, call edges, and dynamic primitives from a Python source file."""

    DYNAMIC_PRIMITIVES = {"getattr", "setattr", "eval", "exec", "import_module", "__import__"}

    def __init__(self, rel_path: str, source_bytes: bytes) -> None:
        self.rel_path = rel_path
        self.source_bytes = source_bytes
        self.source_text = source_bytes.decode("utf-8", errors="replace")
        self.scope_stack: List[str] = []
        self.symbols: Dict[str, SymbolNode] = {}
        self.edges: List[Dict[str, Any]] = []
        self.imports: List[Dict[str, Any]] = []

    def extract(self) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
        try:
            tree = ast.parse(self.source_text, filename=self.rel_path)
            self.visit(tree)
        except SyntaxError as exc:
            logging.getLogger("gittool").debug("AST parse syntax error in %s: %s", self.rel_path, exc)

        sym_list = []
        for s in self.symbols.values():
            sym_list.append(
                {
                    "fqn": s.fqn,
                    "kind": s.kind,
                    "start_line": s.start_line,
                    "end_line": s.end_line,
                    "signature": s.signature,
                    "docstring": s.docstring_summary,
                    "raises": list(s.raises),
                    "dynamic_calls": list(s.dynamic_calls),
                    "guards": list(s.guards),
                    "keys_read": dict(s.keys_read),
                    "mutates": list(s.mutates),
                    "ast_hash": hashlib.blake2b(f"{s.fqn}:{s.signature}".encode()).hexdigest()[:16],
                }
            )
        return sym_list, self.edges, self.imports

    def _current_fqn(self, name: str) -> str:
        mod = self.rel_path.replace("/", ".").removesuffix(".py")
        if self.scope_stack:
            return f"{mod}.{'.'.join(self.scope_stack)}.{name}"
        return f"{mod}.{name}"

    def _extract_doc(self, node: ast.AST) -> str:
        doc = ast.get_docstring(node)
        if not doc:
            return ""
        first_block = doc.strip().split("\n\n")[0]
        return first_block.replace("\n", " ").strip()[:180]

    def _extract_signature(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
        args_src = ast.unparse(node.args)
        ret_src = f" -> {ast.unparse(node.returns)}" if node.returns else ""
        return f"({args_src}){ret_src}"

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.imports.append(
                {"imported_module": alias.name, "imported_name": "", "alias": alias.asname or ""}
            )
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        mod = node.module or ""
        for alias in node.names:
            self.imports.append(
                {"imported_module": mod, "imported_name": alias.name, "alias": alias.asname or ""}
            )
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        fqn = self._current_fqn(node.name)
        bases = ", ".join(ast.unparse(b) for b in node.bases)
        sig = f"class {node.name}({bases})" if bases else f"class {node.name}"
        class_mutates: Set[str] = set()
        for child in ast.walk(node):
            if isinstance(child, ast.Assign):
                for target in child.targets:
                    if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == "self":
                        class_mutates.add(f"self.{target.attr}")
            elif isinstance(child, ast.AugAssign):
                if isinstance(child.target, ast.Attribute) and isinstance(child.target.value, ast.Name) and child.target.value.id == "self":
                    class_mutates.add(f"self.{child.target.attr}")

        self.symbols[fqn] = SymbolNode(
            fqn=fqn,
            kind="cls",
            file_path=self.rel_path,
            start_line=node.lineno,
            end_line=node.end_lineno or node.lineno,
            signature=sig,
            docstring_summary=self._extract_doc(node),
            mutates=tuple(sorted(class_mutates)),
        )
        self.scope_stack.append(node.name)
        self.generic_visit(node)
        self.scope_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._handle_func(node, kind="meth" if self.scope_stack else "fn")

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._handle_func(node, kind="async_fn")

    def _handle_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef, kind: str) -> None:
        fqn = self._current_fqn(node.name)
        sig = self._extract_signature(node)

        # Inspect body for raised exceptions, call edges, dynamic calls, guards, keys, and mutates
        raises: Set[str] = set()
        dynamic_calls: Set[str] = set()
        guards: List[str] = []
        keys_read_dict: Dict[str, Set[str]] = {}
        mutates_set: Set[str] = set()

        # Extract guards from top-level If nodes
        for stmt in getattr(node, "body", []):
            if isinstance(stmt, ast.If):
                test_str = ast.unparse(stmt.test).replace("\n", " ").strip()
                if len(test_str) > 110:
                    test_str = test_str[:107] + "..."
                action = ""
                for s in stmt.body:
                    if isinstance(s, ast.Return):
                        if s.value:
                            val_str = f"return {ast.unparse(s.value).replace(chr(10), ' ').strip()}"
                            if len(val_str) > 55:
                                val_str = val_str[:52] + "..."
                        else:
                            val_str = "return"
                        action = val_str
                        break
                    elif isinstance(s, ast.Raise):
                        if s.exc:
                            exc_str = f"raise {ast.unparse(s.exc).replace(chr(10), ' ').strip()}"
                            if len(exc_str) > 55:
                                exc_str = exc_str[:52] + "..."
                        else:
                            exc_str = "raise"
                        action = exc_str
                        break
                if action:
                    guards.append(f"if {test_str} -> {action}")
                else:
                    guards.append(f"if {test_str}")

        for child in ast.walk(node):
            if isinstance(child, ast.Raise):
                if child.exc:
                    if isinstance(child.exc, ast.Name):
                        raises.add(child.exc.id)
                    elif isinstance(child.exc, ast.Call) and isinstance(child.exc.func, ast.Name):
                        raises.add(child.exc.func.id)
            elif isinstance(child, ast.Call):
                call_name = ""
                if isinstance(child.func, ast.Name):
                    call_name = child.func.id
                elif isinstance(child.func, ast.Attribute):
                    call_name = child.func.attr

                if call_name:
                    call_snippet = ast.unparse(child).replace("\n", " ").strip()
                    if len(call_snippet) > 130:
                        call_snippet = call_snippet[:127] + "..."
                    self.edges.append(
                        {
                            "caller_fqn": fqn,
                            "callee_name": call_name,
                            "call_type": "dynamic" if call_name in self.DYNAMIC_PRIMITIVES else "static",
                            "line_number": child.lineno,
                            "snippet": call_snippet,
                        }
                    )
                    if call_name in self.DYNAMIC_PRIMITIVES:
                        dynamic_calls.add(f"{call_name}@L{child.lineno}")

                # Extract .get('key') dictionary key access
                if isinstance(child.func, ast.Attribute) and child.func.attr == "get":
                    if child.args and isinstance(child.args[0], ast.Constant) and isinstance(child.args[0].value, str):
                        var_name = ast.unparse(child.func.value).replace("\n", " ").strip()[:25]
                        keys_read_dict.setdefault(var_name, set()).add(child.args[0].value)

            elif isinstance(child, ast.Subscript):
                if isinstance(child.slice, ast.Constant) and isinstance(child.slice.value, str):
                    var_name = ast.unparse(child.value).replace("\n", " ").strip()[:25]
                    keys_read_dict.setdefault(var_name, set()).add(child.slice.value)

            elif isinstance(child, ast.Assign):
                for target in child.targets:
                    if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == "self":
                        mutates_set.add(f"self.{target.attr}")
            elif isinstance(child, ast.AugAssign):
                if isinstance(child.target, ast.Attribute) and isinstance(child.target.value, ast.Name) and child.target.value.id == "self":
                    mutates_set.add(f"self.{child.target.attr}")

        self.symbols[fqn] = SymbolNode(
            fqn=fqn,
            kind=kind,
            file_path=self.rel_path,
            start_line=node.lineno,
            end_line=node.end_lineno or node.lineno,
            signature=sig,
            docstring_summary=self._extract_doc(node),
            raises=tuple(sorted(raises)),
            dynamic_calls=tuple(sorted(dynamic_calls)),
            guards=tuple(guards),
            keys_read={k: sorted(v) for k, v in keys_read_dict.items()},
            mutates=tuple(sorted(mutates_set)),
        )

        self.scope_stack.append(node.name)
        self.generic_visit(node)
        self.scope_stack.pop()
