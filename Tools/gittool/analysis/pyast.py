"""Parsing primitives: module naming, function signatures, and exposed definitions.

Pure AST, cached by (path, mtime, size). Nothing here imports or executes the
target project, so it is safe on any tree and cheap enough to run on every
verify.
"""
from __future__ import annotations

import ast
import os
from dataclasses import dataclass
from pathlib import Path

_PARSE_CACHE: dict[tuple[str, float, int], "ast.Module | None"] = {}


def module_name_from_path(rel_posix: str) -> str:
    """``pkg/sub/mod.py`` -> ``pkg.sub.mod``; ``pkg/sub/__init__.py`` -> ``pkg.sub``."""
    stem = rel_posix[:-3] if rel_posix.endswith(".py") else rel_posix
    parts = [p for p in stem.split("/") if p and p != "."]
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def is_package_path(rel_posix: str) -> bool:
    return rel_posix == "__init__.py" or rel_posix.endswith("/__init__.py")


def parse_module(abs_path: str, rel_posix: str) -> "ast.Module | None":
    """Parse a file, cached by mtime+size. Returns None on syntax error."""
    try:
        st = os.stat(abs_path)
    except OSError:
        return None
    key = (rel_posix, st.st_mtime, st.st_size)
    if key in _PARSE_CACHE:
        return _PARSE_CACHE[key]
    try:
        src = Path(abs_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        _PARSE_CACHE[key] = None
        return None
    try:
        tree = ast.parse(src, rel_posix)
    except (SyntaxError, ValueError):
        tree = None
    _PARSE_CACHE[key] = tree
    return tree


def clear_parse_cache() -> None:
    _PARSE_CACHE.clear()


@dataclass(frozen=True)
class Signature:
    """A callable's parameter shape, enough to decide call compatibility."""

    positional: tuple[str, ...]
    required_positional: int
    keyword_only: tuple[str, ...]
    required_keyword_only: tuple[str, ...]
    has_vararg: bool
    has_kwarg: bool

    @staticmethod
    def from_arguments(a: ast.arguments) -> "Signature":
        pos = tuple(x.arg for x in list(a.posonlyargs) + list(a.args))
        required = max(len(pos) - len(a.defaults), 0)
        kwonly = tuple(x.arg for x in a.kwonlyargs)
        required_kwonly = tuple(n for n, d in zip(kwonly, a.kw_defaults) if d is None)
        return Signature(pos, required, kwonly, required_kwonly,
                         a.vararg is not None, a.kwarg is not None)

    @staticmethod
    def unknown() -> "Signature":
        """Accept anything: used for classes without analysable ``__init__``."""
        return Signature((), 0, (), (), True, True)

    def check_call(self, n_positional: int, keyword_names, drop_first: bool = False) -> list[str]:
        """Return a list of incompatibilities, empty when the call is valid."""
        pos = self.positional[1:] if drop_first else self.positional
        required = max(self.required_positional - (1 if drop_first else 0), 0)
        problems: list[str] = []
        if not self.has_vararg and n_positional > len(pos):
            problems.append(f"TOO_MANY_POSITIONAL({n_positional}>{len(pos)})")
        bound = set(pos[:n_positional])
        for name in pos[:required]:
            if name not in bound and name not in keyword_names:
                problems.append(f"MISSING_ARG:{name}")
        for kw in keyword_names:
            if kw not in pos and kw not in self.keyword_only and not self.has_kwarg:
                problems.append(f"UNKNOWN_KWARG:{kw}")
        for name in self.required_keyword_only:
            if name not in keyword_names and name not in bound:
                problems.append(f"MISSING_KWONLY:{name}")
        return problems

    def describe(self) -> str:
        required = list(self.positional[:self.required_positional])
        optional = [f"{p}=..." for p in self.positional[self.required_positional:]]
        tail: list[str] = []
        if self.has_vararg:
            tail.append("*args")
        elif self.keyword_only:
            tail.append("*")
        tail += list(self.required_keyword_only)
        tail += [f"{k}=..." for k in self.keyword_only if k not in self.required_keyword_only]
        if self.has_kwarg:
            tail.append("**kwargs")
        return "(" + ", ".join(required + optional + tail) + ")"

    def to_dict(self) -> dict:
        return {
            "positional": list(self.positional),
            "required_positional": self.required_positional,
            "keyword_only": list(self.keyword_only),
            "required_keyword_only": list(self.required_keyword_only),
            "vararg": self.has_vararg,
            "kwarg": self.has_kwarg,
        }


@dataclass(frozen=True)
class DefInfo:
    qualname: str
    name: str
    kind: str            # function | async_function | method | async_method | class
    lineno: int
    end_lineno: int
    signature: Signature
    decorators: tuple[str, ...]
    is_public: bool

    @property
    def is_method(self) -> bool:
        return self.kind in ("method", "async_method")

    @property
    def is_function(self) -> bool:
        return self.kind in ("function", "async_function")

    def to_dict(self) -> dict:
        return {
            "qualname": self.qualname, "kind": self.kind,
            "lineno": self.lineno, "end_lineno": self.end_lineno,
            "signature": self.signature.describe(), "decorators": list(self.decorators),
            "is_public": self.is_public,
        }


def _decorator_names(node: ast.AST) -> tuple[str, ...]:
    out = []
    for dec in getattr(node, "decorator_list", []):
        target = dec.func if isinstance(dec, ast.Call) else dec
        try:
            out.append(ast.unparse(target))
        except Exception:
            out.append("?")
    return tuple(out)


def _class_signature(node: ast.ClassDef) -> Signature:
    for stmt in node.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name == "__init__":
            return Signature.from_arguments(stmt.args)
    return Signature.unknown()


def is_public_qualname(qualname: str) -> bool:
    return not any(part.startswith("_") for part in qualname.split("."))


def collect_defs(tree: ast.Module, module: str) -> dict[str, DefInfo]:
    """Map ``qualname`` -> ``DefInfo`` for every function, method and class."""
    found: dict[str, DefInfo] = {}

    def visit(node: ast.AST, scope: tuple[str, ...], in_class: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                qual = ".".join(scope + (child.name,))
                found[qual] = DefInfo(qual, child.name, "class", child.lineno,
                                      getattr(child, "end_lineno", child.lineno),
                                      _class_signature(child), _decorator_names(child),
                                      is_public_qualname(qual))
                visit(child, scope + (child.name,), True)
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = ".".join(scope + (child.name,))
                is_async = isinstance(child, ast.AsyncFunctionDef)
                if in_class:
                    kind = "async_method" if is_async else "method"
                else:
                    kind = "async_function" if is_async else "function"
                found[qual] = DefInfo(qual, child.name, kind, child.lineno,
                                      getattr(child, "end_lineno", child.lineno),
                                      Signature.from_arguments(child.args),
                                      _decorator_names(child), is_public_qualname(qual))
                visit(child, scope + (child.name,), in_class)
    visit(tree, (), False)
    return found
