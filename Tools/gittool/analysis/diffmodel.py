"""What actually changed between the sealed snapshot and the current tree.

Change detection is AST-level, not textual: reformatting, comment edits and
docstring edits do not register, while any logic or signature change does. This
is what keeps the tool from refactoring code that was only reindented, and it is
the seed the impact analysis walks outward from.
"""
from __future__ import annotations

import ast
import copy
import hashlib
from dataclasses import dataclass, field

from gittool.analysis.pyast import DefInfo, module_name_from_path, parse_module

_LOC_FIELDS = ("lineno", "end_lineno", "col_offset", "end_col_offset")


def _strip_locations(node: ast.AST) -> None:
    for item in ast.walk(node):
        for attr in _LOC_FIELDS:
            if hasattr(item, attr):
                setattr(item, attr, 0)


def _drop_docstring(node: ast.AST) -> None:
    body = getattr(node, "body", None)
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
            and isinstance(body[0].value.value, str):
        body.pop(0)


def _stub_nested_defs(node: ast.AST) -> None:
    """Replace every nested function/class body with just its name.

    A class is reported as changed only when its *own* content changes; a method
    body edit is reported once, against the method, not again against the class
    that contains it.
    """
    for item in list(ast.walk(node)):
        body = getattr(item, "body", None)
        if not isinstance(body, list):
            continue
        replaced = []
        for stmt in body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                marker = ast.Expr(value=ast.Constant(value=stmt.name))
                replaced.append(ast.copy_location(marker, stmt))
            else:
                replaced.append(stmt)
        item.body = replaced


def def_fingerprint(node: ast.AST) -> str:
    """Stable hash of a definition, ignoring formatting, locations and docstrings."""
    clone = copy.deepcopy(node)
    _drop_docstring(clone)
    _stub_nested_defs(clone)
    _strip_locations(clone)
    return hashlib.sha256(ast.dump(clone).encode()).hexdigest()[:16]


def _walk_defs(node: ast.AST, scope: tuple[str, ...], out: dict) -> None:
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.ClassDef):
            qual = ".".join(scope + (child.name,))
            out[qual] = child
            _walk_defs(child, scope + (child.name,), out)
        elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            qual = ".".join(scope + (child.name,))
            out[qual] = child
            _walk_defs(child, scope + (child.name,), out)


def walk_defs(model, rel: str) -> dict:
    """qualname -> AST node for every definition in one file of a model."""
    tree = parse_module(model.files[rel], rel)
    if tree is None:
        return {}
    nodes: dict[str, ast.AST] = {}
    _walk_defs(tree, (), nodes)
    return nodes


def module_fingerprints(model, rel: str) -> dict:
    """qualname -> (fingerprint, DefInfo|None) for one file of a project model."""
    nodes = walk_defs(model, rel)
    index = model.indexes.get(rel)
    defs: dict[str, DefInfo] = index.defs if index else {}
    return {qual: (def_fingerprint(node), defs.get(qual)) for qual, node in nodes.items()}


def all_fingerprints(model) -> dict:
    return {rel: module_fingerprints(model, rel) for rel in model.indexes}


@dataclass(frozen=True)
class DefChange:
    module: str
    qualname: str
    kind: str                 # added | removed | modified | signature_changed
    old_signature: str | None = None
    new_signature: str | None = None
    lineno: int | None = None

    def to_dict(self) -> dict:
        return {
            "module": self.module, "qualname": self.qualname, "kind": self.kind,
            "old_signature": self.old_signature, "new_signature": self.new_signature,
            "lineno": self.lineno,
        }


@dataclass
class DiffModel:
    added_files: tuple[str, ...] = ()
    removed_files: tuple[str, ...] = ()
    changed_files: tuple[str, ...] = ()
    changes: tuple[DefChange, ...] = ()
    base_files: dict[str, str] = field(default_factory=dict)     # cand rel -> base rel

    def is_empty(self) -> bool:
        return not (self.added_files or self.removed_files or self.changes)

    def changed_modules(self) -> tuple[str, ...]:
        return tuple(sorted({c.module for c in self.changes}))

    def changed_qualnames(self) -> dict[str, tuple[str, ...]]:
        out: dict[str, list[str]] = {}
        for change in self.changes:
            out.setdefault(change.module, []).append(change.qualname)
        return {m: tuple(sorted(set(q))) for m, q in sorted(out.items())}

    def by_kind(self, kind: str) -> tuple[DefChange, ...]:
        return tuple(c for c in self.changes if c.kind == kind)

    def to_dict(self, limit: int = 40) -> dict:
        counts: dict[str, int] = {}
        for change in self.changes:
            counts[change.kind] = counts.get(change.kind, 0) + 1
        return {
            "added_files": list(self.added_files),
            "removed_files": list(self.removed_files),
            "changed_file_count": len(self.changed_files),
            "definition_change_counts": dict(sorted(counts.items())),
            "changes": [c.to_dict() for c in self.changes[:limit]],
            "truncated": max(len(self.changes) - limit, 0),
        }


def diff_projects(base, cand) -> DiffModel:
    """Compare two project models (base = sealed snapshot, cand = working tree)."""
    base_rels = set(base.indexes)
    cand_rels = set(cand.indexes)
    added = sorted(cand_rels - base_rels)
    removed = sorted(base_rels - cand_rels)
    common = sorted(base_rels & cand_rels)

    changes: list[DefChange] = []
    changed_files: list[str] = []
    base_files: dict[str, str] = {}

    for rel in removed:
        base_files[rel] = rel

    for rel in added:
        index = cand.indexes[rel]
        for qual, info in sorted(index.defs.items()):
            changes.append(DefChange(index.module, qual, "added",
                                     new_signature=info.signature.describe(),
                                     lineno=info.lineno))

    for rel in common:
        base_fp = module_fingerprints(base, rel)
        cand_fp = module_fingerprints(cand, rel)
        if set(base_fp) != set(cand_fp) or any(
                base_fp[q][0] != cand_fp[q][0] for q in set(base_fp) & set(cand_fp)):
            changed_files.append(rel)
        module = cand.indexes[rel].module
        for qual in sorted(set(cand_fp) - set(base_fp)):
            info = cand_fp[qual][1]
            changes.append(DefChange(module, qual, "added",
                                     new_signature=info.signature.describe() if info else None,
                                     lineno=info.lineno if info else None))
        for qual in sorted(set(base_fp) - set(cand_fp)):
            info = base_fp[qual][1]
            changes.append(DefChange(module, qual, "removed",
                                     old_signature=info.signature.describe() if info else None,
                                     lineno=info.lineno if info else None))
        for qual in sorted(set(base_fp) & set(cand_fp)):
            old_hash, old_info = base_fp[qual]
            new_hash, new_info = cand_fp[qual]
            if old_hash == new_hash:
                continue
            old_sig = old_info.signature.describe() if old_info else None
            new_sig = new_info.signature.describe() if new_info else None
            kind = "signature_changed" if old_sig != new_sig else "modified"
            changes.append(DefChange(module, qual, kind, old_sig, new_sig,
                                     new_info.lineno if new_info else None))

    changes.sort(key=lambda c: (c.module, c.qualname))
    return DiffModel(tuple(added), tuple(removed), tuple(sorted(changed_files)),
                     tuple(changes), base_files)
