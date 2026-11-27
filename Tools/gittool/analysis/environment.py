"""Runtime environment the project needs to even import.

Discovered, not declared by the agent. Three independent sources are merged:

1. ``.env.example`` / ``.env`` files, parsed for uncommented keys (the expected
   values a developer is told to provide);
2. every ``os.environ`` / ``os.getenv`` read found in the AST, so a variable the
   code needs is known even when no example file documents it;
3. declared dependencies from ``requirements.txt`` / ``pyproject.toml``.

Why this exists: a real project aborted at import time because ``TRADING_MODE``
was unset, and called ``os.statvfs`` (Linux-only). Any harvest/replay/import gate
that runs before the environment is satisfied reports nothing but a mystery
traceback. Here the tool discovers the requirement and can state it plainly.
"""
from __future__ import annotations

import ast
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from gittool.analysis.pyast import parse_module

#: Applied low-to-high precedence; a later file overrides an earlier one.
ENV_FILE_ORDER = (".env.example", ".env", ".env.local")

_ENV_CALL_NAMES = {"getenv"}
_ENV_READ_OBJECTS = {"environ", "os"}


def parse_env_file(text: str) -> tuple[dict[str, str], tuple[str, ...]]:
    """Return (uncommented key=value pairs, keys that are commented out)."""
    values: dict[str, str] = {}
    commented: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            body = line.lstrip("#").strip()
            if "=" in body:
                key = body.split("=", 1)[0].strip()
                if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                    commented.append(key)
            continue
        if "=" in line:
            key, value = line.split("=", 1)
            key = key.strip()
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                values[key] = value.strip().strip('"').strip("'")
    return values, tuple(commented)


def _env_reads(tree: ast.Module) -> set[str]:
    """Every literal env-var name the module reads."""
    found: set[str] = set()

    def is_environ(chain: ast.AST) -> bool:
        parts: list[str] = []
        while isinstance(chain, ast.Attribute):
            parts.append(chain.attr)
            chain = chain.value
        if isinstance(chain, ast.Name):
            parts.append(chain.id)
        return any(p in _ENV_READ_OBJECTS for p in parts) and (
            "environ" in parts or parts[-1:] == ["os"]
        )

    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) \
                and isinstance(node.slice.value, str):
            if is_environ(node.value):
                found.add(node.slice.value)
        elif isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name in _ENV_CALL_NAMES and node.args \
                    and isinstance(node.args[0], ast.Constant) \
                    and isinstance(node.args[0].value, str):
                found.add(node.args[0].value)
            elif isinstance(func, ast.Attribute) and func.attr == "get" and is_environ(func.value) \
                    and node.args and isinstance(node.args[0], ast.Constant) \
                    and isinstance(node.args[0].value, str):
                found.add(node.args[0].value)
    return found


def _normalise_dist(name: str) -> str:
    return re.split(r"[<>=!~\[; ]", name.strip(), 1)[0].strip().lower().replace("_", "-")


def declared_dependencies(root: str) -> frozenset[str]:
    """Best-effort third-party distributions the project declares."""
    root = os.path.abspath(root)
    deps: set[str] = set()

    req = os.path.join(root, "requirements.txt")
    if os.path.isfile(req):
        for line in Path(req).read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.split("#", 1)[0].strip()
            if line and not line.startswith("-"):
                deps.add(_normalise_dist(line))

    pyproject = os.path.join(root, "pyproject.toml")
    if os.path.isfile(pyproject):
        try:
            import tomllib

            with open(pyproject, "rb") as handle:
                data = tomllib.load(handle)
            for spec in data.get("project", {}).get("dependencies", []) or []:
                deps.add(_normalise_dist(spec))
            for spec in data.get("build-system", {}).get("requires", []) or []:
                deps.add(_normalise_dist(spec))
        except Exception:
            pass

    setup_py = os.path.join(root, "setup.py")
    if os.path.isfile(setup_py):
        text = Path(setup_py).read_text(encoding="utf-8", errors="replace")
        for match in re.finditer(r"['\"]([A-Za-z0-9_.\-]+)\s*[<>=!~]", text):
            deps.add(_normalise_dist(match.group(1)))

    deps.discard("")
    return frozenset(deps)


@dataclass
class EnvironmentSpec:
    sources: tuple[str, ...] = ()
    defaults: dict[str, str] = field(default_factory=dict)
    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()
    referenced: dict[str, tuple[str, ...]] = field(default_factory=dict)
    declared_dependencies: frozenset[str] = frozenset()

    def all_names(self) -> tuple[str, ...]:
        return tuple(sorted(set(self.defaults) | set(self.referenced) | set(self.required)))

    def bootstrap(self, base: dict | None = None) -> dict:
        """Copy of *base* (default: os.environ) with example defaults filled in.

        Process environment always wins; a `.env.example` value is only a fallback
        so a developer's real configuration is never overwritten.
        """
        env = dict(os.environ if base is None else base)
        for key, value in self.defaults.items():
            env.setdefault(key, value)
        return env

    def missing_required(self, env: dict) -> list[str]:
        return sorted(name for name in self.required if not env.get(name))

    def to_dict(self) -> dict:
        return {
            "sources": list(self.sources),
            "required": list(self.required),
            "optional": list(self.optional),
            "referenced_but_undeclared": sorted(set(self.referenced) - set(self.required)
                                                - set(self.optional)),
            "declared_dependencies": sorted(self.declared_dependencies),
        }


def discover_environment(root: str, files: dict[str, str] | None = None) -> EnvironmentSpec:
    """Merge env files and AST env-reads into one spec."""
    root = os.path.abspath(root)
    spec = EnvironmentSpec(declared_dependencies=declared_dependencies(root))

    sources: list[str] = []
    defaults: dict[str, str] = {}
    required: list[str] = []
    optional: list[str] = []
    for name in ENV_FILE_ORDER:
        path = os.path.join(root, name)
        if not os.path.isfile(path):
            continue
        sources.append(name)
        values, commented = parse_env_file(
            Path(path).read_text(encoding="utf-8", errors="replace"))
        defaults.update(values)
        if name == ".env.example":
            required.extend(values)
            optional.extend(commented)

    referenced: dict[str, list[str]] = {}
    search = files if files is not None else None
    items = (search.items() if search is not None
             else ((rel, os.path.join(root, rel)) for rel in _iter_py(root)))
    for rel, abspath in items:
        if not rel.endswith(".py"):
            continue
        tree = parse_module(abspath, rel)
        if tree is None:
            continue
        module = rel[:-3].replace("/", ".")
        for var in _env_reads(tree):
            referenced.setdefault(var, []).append(module)

    spec.sources = tuple(sources)
    spec.defaults = defaults
    spec.required = tuple(dict.fromkeys(required))
    spec.optional = tuple(dict.fromkeys(k for k in optional if k not in set(required)))
    spec.referenced = {k: tuple(sorted(set(v))) for k, v in sorted(referenced.items())}
    return spec


def _iter_py(root: str):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in
                       ("__pycache__", ".git", ".venv", "node_modules", ".gittool")]
        for name in filenames:
            if name.endswith(".py"):
                abspath = os.path.join(dirpath, name)
                yield os.path.relpath(abspath, root).replace(os.sep, "/")
