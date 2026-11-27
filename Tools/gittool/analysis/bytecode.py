"""Deterministic Bytecode Mapping and Opcode Boundary Extraction for GitTool v4/v5.

Implements Section 5.1 of GT-UPGRADE-EPISTEMIC-1:
- Compiles exclusively from immutable snapshot bytes.
- Computes deterministic CodeKey = (TreeOID, rel_path, qualname, first_line, co_code_hash, co_consts_hash).
- Discovers dynamic execution boundaries (exec, eval, compile, __import__, marshal, C-extensions).
- Verifies AST-bytecode alignment; flags discrepancies as BYTECODE_CONFLICT.
"""

from __future__ import annotations

import ast
import dis
import hashlib
import logging
import types
from dataclasses import dataclass
from typing import Any, Final, Optional

from gittool.epistemic.model import TreeOID, canonical_digest, canonical_dumps

logger = logging.getLogger(__name__)

# Opcodes and global names indicating open-world or dynamic execution boundaries
DYNAMIC_NAMES: Final[frozenset[str]] = frozenset({
    "exec",
    "eval",
    "compile",
    "__import__",
    "importlib",
    "marshal",
    "ctypes",
    "cffi",
    "builtins",
})


@dataclass(frozen=True)
class BytecodeBoundary:
    """Bytecode metadata for an isolated code object within tree T."""

    tree: TreeOID
    rel_path: str
    qualname: str
    first_line: int
    co_code_hash: str
    co_consts_hash: str
    dynamic_calls: tuple[str, ...]
    has_dynamic_boundary: bool

    @property
    def code_key(self) -> tuple[str, str, str, int, str, str]:
        return (
            str(self.tree),
            self.rel_path,
            self.qualname,
            self.first_line,
            self.co_code_hash,
            self.co_consts_hash,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "tree": str(self.tree),
            "rel_path": self.rel_path,
            "qualname": self.qualname,
            "first_line": self.first_line,
            "co_code_hash": self.co_code_hash,
            "co_consts_hash": self.co_consts_hash,
            "dynamic_calls": list(self.dynamic_calls),
            "has_dynamic_boundary": self.has_dynamic_boundary,
        }


def canonical_constants_repr(consts: tuple[Any, ...]) -> tuple[Any, ...]:
    """Recursively normalizes code object constants, hashing nested code objects."""
    clean: list[Any] = []
    for item in consts:
        if isinstance(item, types.CodeType):
            clean.append({
                "_type": "code",
                "name": item.co_name,
                "firstlineno": item.co_firstlineno,
                "code_hash": hashlib.sha256(item.co_code).hexdigest(),
            })
        elif isinstance(item, (int, float, str, bool, type(None))):
            clean.append(item)
        elif isinstance(item, tuple):
            clean.append(canonical_constants_repr(item))
        else:
            clean.append(str(item))
    return tuple(clean)


def extract_bytecode_boundaries(
    source_bytes: bytes,
    rel_path: str,
    tree: TreeOID,
) -> dict[str, BytecodeBoundary]:
    """Compiles source bytes and extracts bytecode boundaries for all code objects."""
    try:
        root_code = compile(
            source_bytes,
            filename=rel_path,
            mode="exec",
            dont_inherit=True,
            optimize=0,
        )
    except (SyntaxError, ValueError) as exc:
        logger.debug("Failed to compile %s for bytecode analysis: %s", rel_path, exc)
        return {}

    results: dict[str, BytecodeBoundary] = {}
    _collect_code_objects(root_code, rel_path, tree, prefix="", out=results)
    return results


def _collect_code_objects(
    code_obj: types.CodeType,
    rel_path: str,
    tree: TreeOID,
    prefix: str,
    out: dict[str, BytecodeBoundary],
) -> None:
    qualname = f"{prefix}.{code_obj.co_name}" if prefix else code_obj.co_name
    if qualname == "<module>":
        display_qualname = "<module>"
    else:
        display_qualname = qualname.lstrip(".")

    co_code_hash = hashlib.sha256(code_obj.co_code).hexdigest()
    consts_repr = canonical_constants_repr(code_obj.co_consts)
    co_consts_hash = canonical_digest(consts_repr)

    # Scan instructions for dynamic boundaries
    dynamic_calls: list[str] = []
    try:
        for instr in dis.get_instructions(code_obj):
            if instr.opname in ("LOAD_GLOBAL", "LOAD_NAME"):
                name = str(instr.argval)
                if name in DYNAMIC_NAMES:
                    dynamic_calls.append(name)
            elif instr.opname in ("IMPORT_NAME", "IMPORT_FROM"):
                name = str(instr.argval)
                if any(dyn in name for dyn in DYNAMIC_NAMES):
                    dynamic_calls.append(name)
    except (ValueError, TypeError) as exc:
        logger.debug("Instruction scanning error in %s: %s", rel_path, exc)

    boundary = BytecodeBoundary(
        tree=tree,
        rel_path=rel_path,
        qualname=display_qualname,
        first_line=code_obj.co_firstlineno,
        co_code_hash=co_code_hash,
        co_consts_hash=co_consts_hash,
        dynamic_calls=tuple(sorted(set(dynamic_calls))),
        has_dynamic_boundary=len(dynamic_calls) > 0,
    )
    out[display_qualname] = boundary

    # Recurse into nested code objects
    for item in code_obj.co_consts:
        if isinstance(item, types.CodeType):
            child_prefix = display_qualname if display_qualname != "<module>" else ""
            _collect_code_objects(item, rel_path, tree, prefix=child_prefix, out=out)


def verify_ast_bytecode_alignment(
    func_name: str,
    ast_start_line: int,
    ast_end_line: int,
    boundary: BytecodeBoundary,
) -> tuple[bool, Optional[str]]:
    """Verifies that an AST symbol and its corresponding bytecode object agree on coordinates."""
    if boundary.first_line < ast_start_line or boundary.first_line > ast_end_line:
        msg = (
            f"BYTECODE_CONFLICT: Line mismatch for {func_name} in {boundary.rel_path} "
            f"(AST: {ast_start_line}-{ast_end_line}, Bytecode first_line: {boundary.first_line})"
        )
        return False, msg

    return True, None
