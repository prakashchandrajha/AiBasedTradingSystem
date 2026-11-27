"""Per-module relations: imports and call sites.

This is the raw material the call graph and impact analysis are built from. It
records *what each module references and how*, without resolving anything yet -
resolution happens in ``callgraph.py`` because it needs the whole project.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass, field

from gittool.analysis.pyast import (DefInfo, collect_defs, is_package_path,
                                    module_name_from_path, parse_module)


@dataclass(frozen=True)
class ImportEdge:
    """One binding introduced by an import statement."""

    local: str          # name bound in this module ("np", "Money", "util")
    module: str         # dotted source module ("numpy", "pkg.core.money"); "" if none
    name: str | None    # imported attribute for ``from X import name``; else None
    level: int          # relative-import level (0 = absolute)
    lineno: int

    def resolve(self, current: str, is_package: bool) -> str:
        """Absolute dotted module this edge refers to."""
        if self.level:
            return _relative_base(current, is_package, self.level, self.module)
        return self.module

    def candidate_targets(self, current: str, is_package: bool) -> tuple[str, ...]:
        """Modules that could satisfy this edge: the module itself and module.attr."""
        base = self.resolve(current, is_package)
        out = [base] if base else []
        if base and self.name:
            out.append(f"{base}.{self.name}")
        return tuple(out)


@dataclass(frozen=True)
class CallSite:
    caller: str                    # enclosing qualname, or "<module>"
    callee: str                    # dotted as written: "billing.charge", "self.total"
    lineno: int
    n_positional: int
    keywords: tuple[str, ...]
    has_star: bool                 # a *args was passed: positional count unknown
    has_starstar: bool             # a **kwargs was passed: keyword set unknown


@dataclass
class ModuleIndex:
    rel_path: str
    module: str
    is_package: bool
    defs: dict[str, DefInfo] = field(default_factory=dict)
    imports: dict[str, ImportEdge] = field(default_factory=dict)
    calls: tuple[CallSite, ...] = ()
    star_imports: tuple[str, ...] = ()

    def import_targets(self) -> tuple[str, ...]:
        out: list[str] = []
        for edge in self.imports.values():
            out.extend(edge.candidate_targets(self.module, self.is_package))
        return tuple(dict.fromkeys(out))


def _relative_base(current: str, is_package: bool, level: int, module: str | None) -> str:
    parts = current.split(".") if current else []
    if not is_package:
        parts = parts[:-1]
    drop = level - 1
    if drop > 0:
        parts = parts[:-drop] if drop <= len(parts) else []
    if module:
        parts = parts + module.split(".")
    return ".".join(p for p in parts if p)


def extract_imports(tree: ast.Module) -> tuple[dict[str, ImportEdge], tuple[str, ...]]:
    edges: dict[str, ImportEdge] = {}
    stars: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                edges[local] = ImportEdge(local, alias.name, None, 0, node.lineno)
        elif isinstance(node, ast.ImportFrom):
            level = node.level or 0
            base_mod = node.module or ""
            for alias in node.names:
                if alias.name == "*":
                    stars.append(base_mod)
                    continue
                local = alias.asname or alias.name
                edges[local] = ImportEdge(local, base_mod, alias.name, level, node.lineno)
    return edges, tuple(stars)


def _dotted(node: ast.AST) -> str | None:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


class _CallWalker(ast.NodeVisitor):
    def __init__(self) -> None:
        self.scope: list[str] = []
        self.calls: list[CallSite] = []

    def _descend(self, node) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._descend(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._descend(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._descend(node)

    def visit_Call(self, node: ast.Call) -> None:
        callee = _dotted(node.func)
        if callee:
            n_pos, has_star = 0, False
            for arg in node.args:
                if isinstance(arg, ast.Starred):
                    has_star = True
                else:
                    n_pos += 1
            keywords, has_starstar = [], False
            for kw in node.keywords:
                if kw.arg is None:
                    has_starstar = True
                else:
                    keywords.append(kw.arg)
            self.calls.append(CallSite(
                caller=".".join(self.scope) or "<module>",
                callee=callee, lineno=node.lineno, n_positional=n_pos,
                keywords=tuple(keywords), has_star=has_star, has_starstar=has_starstar,
            ))
        self.generic_visit(node)


def extract_calls(tree: ast.Module) -> tuple[CallSite, ...]:
    walker = _CallWalker()
    walker.visit(tree)
    return tuple(walker.calls)


def build_index(abs_path: str, rel_posix: str) -> ModuleIndex | None:
    """Build the full relation index for one file, or None when unparsable."""
    tree = parse_module(abs_path, rel_posix)
    if tree is None:
        return None
    module = module_name_from_path(rel_posix)
    is_package = is_package_path(rel_posix)
    imports, stars = extract_imports(tree)
    return ModuleIndex(
        rel_path=rel_posix, module=module, is_package=is_package,
        defs=collect_defs(tree, module), imports=imports,
        calls=extract_calls(tree), star_imports=stars,
    )
