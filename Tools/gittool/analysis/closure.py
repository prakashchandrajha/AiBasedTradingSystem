"""De Bruijn AST alpha-normalization and Merkle symbol closure hash engine."""

from __future__ import annotations

import ast
import hashlib
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple


class DeBruijnNormalizer(ast.NodeTransformer):
    """Alpha-normalizes AST nodes into canonical De Bruijn positional form.

    Replaces variable identifiers with positional binding indices (v_0, v_1, ...),
    strips docstrings and formatting metadata, and sorts commutative operators.
    """

    def __init__(self) -> None:
        self.var_map: Dict[str, str] = {}
        self.counter: int = 0

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
        # Strip docstring if present
        if (
            node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        ):
            node.body = node.body[1:]

        # Normalize argument names to positional indices
        for arg in node.args.args:
            if arg.arg not in self.var_map:
                self.var_map[arg.arg] = f"v_{self.counter}"
                self.counter += 1
            arg.arg = self.var_map[arg.arg]

        self.generic_visit(node)
        node.name = "canonical_fn"
        return node

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AST:
        if (
            node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        ):
            node.body = node.body[1:]

        for arg in node.args.args:
            if arg.arg not in self.var_map:
                self.var_map[arg.arg] = f"v_{self.counter}"
                self.counter += 1
            arg.arg = self.var_map[arg.arg]

        self.generic_visit(node)
        node.name = "canonical_async_fn"
        return node

    def visit_Name(self, node: ast.Name) -> ast.AST:
        if node.id not in self.var_map:
            self.var_map[node.id] = f"v_{self.counter}"
            self.counter += 1
        node.id = self.var_map[node.id]
        return node

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST:
        self.generic_visit(node)
        # For commutative operators (Add, Mult, BitOr, BitAnd, BitXor), sort operands deterministically
        if isinstance(node.op, (ast.Add, ast.Mult, ast.BitOr, ast.BitAnd, ast.BitXor)):
            left_dump = ast.dump(node.left, include_attributes=False)
            right_dump = ast.dump(node.right, include_attributes=False)
            if left_dump > right_dump:
                node.left, node.right = node.right, node.left
        return node


def compute_body_hash(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """Computes a position-independent, comment-independent De Bruijn hash of a function body."""
    normalized_tree = DeBruijnNormalizer().visit(ast.parse(ast.unparse(fn_node)).body[0])
    raw_dump = ast.dump(normalized_tree, include_attributes=False)
    return hashlib.blake2b(raw_dump.encode("utf-8"), digest_size=32).hexdigest()


def compute_closure_hash(
    body_hash: str,
    callee_closure_hashes: List[str],
    constant_hashes: List[str],
) -> str:
    """Computes Merkle symbol closure hash combining body hash, callee closure hashes, and constants.

    H_closure(S) = BLAKE2b-256( H_body(S) || XOR(callee_hashes) || XOR(constant_hashes) )
    """
    combined_callee_xor = bytearray(32)
    for h in sorted(callee_closure_hashes):
        h_bytes = bytes.fromhex(h[:64].ljust(64, "0"))
        for i in range(32):
            combined_callee_xor[i] ^= h_bytes[i]

    combined_const_xor = bytearray(32)
    for c in sorted(constant_hashes):
        c_bytes = bytes.fromhex(c[:64].ljust(64, "0"))
        for i in range(32):
            combined_const_xor[i] ^= c_bytes[i]

    hasher = hashlib.blake2b(digest_size=32)
    hasher.update(bytes.fromhex(body_hash[:64].ljust(64, "0")))
    hasher.update(combined_callee_xor)
    hasher.update(combined_const_xor)
    return hasher.hexdigest()


@dataclass
class SymbolNode:
    qualified_name: str
    body_hash: str
    callees: Set[str] = field(default_factory=set)
    constants: Set[str] = field(default_factory=set)
    closure_hash: Optional[str] = None


class CallGraphVisitor(ast.NodeVisitor):
    def __init__(self, module_qualname: str) -> None:
        self.module_qualname = module_qualname
        self.symbols: Dict[str, SymbolNode] = {}
        self.module_constants: Set[str] = set()
        self._current_symbol: Optional[str] = None

    def visit_Assign(self, node: ast.Assign) -> None:
        if self._current_symbol is None:
            # Module-level constant assignment
            for target in node.targets:
                if isinstance(target, ast.Name):
                    const_repr = ast.unparse(node.value)
                    const_hash = hashlib.blake2b(const_repr.encode("utf-8")).hexdigest()
                    self.module_constants.add(const_hash)
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        qualname = f"{self.module_qualname}.{node.name}"
        prev = self._current_symbol
        self._current_symbol = qualname

        b_hash = compute_body_hash(node)
        self.symbols[qualname] = SymbolNode(
            qualified_name=qualname,
            body_hash=b_hash,
            constants=set(self.module_constants),
        )

        self.generic_visit(node)
        self._current_symbol = prev

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        qualname = f"{self.module_qualname}.{node.name}"
        prev = self._current_symbol
        self._current_symbol = qualname

        b_hash = compute_body_hash(node)
        self.symbols[qualname] = SymbolNode(
            qualified_name=qualname,
            body_hash=b_hash,
            constants=set(self.module_constants),
        )

        self.generic_visit(node)
        self._current_symbol = prev

    def visit_Call(self, node: ast.Call) -> None:
        if self._current_symbol is not None:
            callee_name = ""
            if isinstance(node.func, ast.Name):
                callee_name = f"{self.module_qualname}.{node.func.id}"
            elif isinstance(node.func, ast.Attribute):
                callee_name = node.func.attr
            if callee_name:
                self.symbols[self._current_symbol].callees.add(callee_name)
        self.generic_visit(node)


def extract_module_symbols(tree: ast.AST, module_qualname: str) -> Dict[str, SymbolNode]:
    """Parses module AST and returns extracted SymbolNodes."""
    visitor = CallGraphVisitor(module_qualname)
    visitor.visit(tree)
    return visitor.symbols


def compute_module_closure_hashes(tree: ast.AST, module_qualname: str) -> Dict[str, str]:
    """Computes Merkle closure hashes for all symbols in a module, bottom-up over call graph.

    Cycles are collapsed so mutual recursion terminates deterministically.
    """
    symbols = extract_module_symbols(tree, module_qualname)
    closure_hashes: Dict[str, str] = {}

    # Topological bottom-up computation with cycle detection
    visited: Set[str] = set()
    visiting: Set[str] = set()

    def resolve(sym_name: str) -> str:
        if sym_name in closure_hashes:
            return closure_hashes[sym_name]
        if sym_name not in symbols:
            # External or untracked callee; return hash of its identifier
            h = hashlib.blake2b(sym_name.encode("utf-8")).hexdigest()
            closure_hashes[sym_name] = h
            return h

        if sym_name in visiting:
            # Cycle detected; return body hash to break recursion
            return symbols[sym_name].body_hash

        visiting.add(sym_name)
        node = symbols[sym_name]

        callee_hashes = [resolve(callee) for callee in sorted(node.callees)]
        c_hash = compute_closure_hash(node.body_hash, callee_hashes, list(node.constants))

        visiting.remove(sym_name)
        visited.add(sym_name)
        closure_hashes[sym_name] = c_hash
        node.closure_hash = c_hash
        return c_hash

    for name in symbols:
        resolve(name)

    return {k: v for k, v in closure_hashes.items() if k in symbols}
