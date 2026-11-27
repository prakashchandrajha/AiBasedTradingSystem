"""Whole-project model: files, module indexes, import roots, test roots.

Built for a *downloaded* tree, not a git checkout: nothing shells out to git and
import roots are detected from the filesystem, so an unzipped
``project-main/`` folder behaves exactly like a clone.

Import-root rule (learned from a real src-layout project):
* tree root is itself a package (has ``__init__.py``) -> its parent is the root;
* otherwise the tree root is a root, and ``src/`` is added **only** when it is a
  plain directory (no ``__init__.py``) - adding it when it *is* a package would
  let ``src.core`` be imported twice under two different names.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from gittool.analysis.pyast import module_name_from_path
from gittool.analysis.relations import ModuleIndex, build_index
from gittool.platform_compat import iter_project_files

TEST_PREFIXES = ("test_", "check_", "reality_check_", "fire_drill")


def is_package_dir(path: str) -> bool:
    return os.path.isfile(os.path.join(path, "__init__.py"))


def detect_import_roots(root: str) -> tuple[str, ...]:
    """Directories that must be on ``sys.path`` for the project's imports to resolve."""
    root = os.path.abspath(root)
    if is_package_dir(root):
        return (os.path.dirname(root),)
    roots = [root]
    src = os.path.join(root, "src")
    if os.path.isdir(src) and not is_package_dir(src):
        roots.append(src)
    return tuple(dict.fromkeys(roots))


def package_prefix(root: str) -> str:
    """When the tree root is itself a package, its importable name; else ``""``."""
    root = os.path.abspath(root)
    if is_package_dir(root):
        return re.sub(r"\W", "_", os.path.basename(root))
    return ""


def is_test_file(rel_posix: str) -> bool:
    parts = rel_posix.split("/")
    if any(p in ("fixtures", "scratch", "scripts", "docs") for p in parts):
        return False
    name = parts[-1]
    if not name.endswith(".py"):
        return False
    if name.startswith("test_") and not name.startswith("__"):
        return True
    if "tests" in parts and not name.startswith("__"):
        return True
    return False


def test_roots(root: str) -> tuple[str, ...]:
    """Existing pytest targets, most specific first.

    A real repo mixes ``tests/`` with root-level ``test_*.py`` files, so both are
    offered; ``pytest.ini`` is respected simply by running pytest from the root.
    """
    root = os.path.abspath(root)
    found: list[str] = []
    tests_dir = os.path.join(root, "tests")
    if os.path.isdir(tests_dir):
        found.append(tests_dir)
    root_tests = sorted(
        f for f in os.listdir(root)
        if f.startswith("test_") and f.endswith(".py") and os.path.isfile(os.path.join(root, f))
    )
    found.extend(os.path.join(root, f) for f in root_tests)
    return tuple(found)


@dataclass
class ProjectModel:
    root: str
    files: dict[str, str] = field(default_factory=dict)           # rel_posix -> abs
    indexes: dict[str, ModuleIndex] = field(default_factory=dict)  # rel_posix -> index
    modules: dict[str, str] = field(default_factory=dict)         # dotted -> rel_posix
    import_roots: tuple[str, ...] = ()
    prefix: str = ""

    def module_for(self, rel_posix: str) -> str:
        name = module_name_from_path(rel_posix)
        if self.prefix:
            return f"{self.prefix}.{name}" if name else self.prefix
        return name

    def rel_of_module(self, dotted: str) -> str | None:
        return self.modules.get(dotted)

    def index_for_module(self, dotted: str) -> ModuleIndex | None:
        rel = self.modules.get(dotted)
        return self.indexes.get(rel) if rel is not None else None

    def defs_for_module(self, dotted: str) -> dict:
        index = self.index_for_module(dotted)
        return index.defs if index else {}

    def module_names(self) -> tuple[str, ...]:
        return tuple(sorted(self.modules))

    def top_level_packages(self) -> tuple[str, ...]:
        """Importable top-level names, for the import-smoke gate."""
        names = set()
        for dotted in self.modules:
            if dotted:
                names.add(dotted.split(".")[0])
        return tuple(sorted(names))

    def test_targets(self) -> tuple[str, ...]:
        return test_roots(self.root)

    def to_summary(self) -> dict:
        unparsable = sorted(r for r in self.files if r.endswith(".py") and r not in self.indexes)
        return {
            "root": self.root,
            "prefix": self.prefix,
            "import_roots": list(self.import_roots),
            "file_count": len(self.files),
            "python_file_count": len(self.indexes),
            "module_count": len(self.modules),
            "top_level_packages": list(self.top_level_packages()),
            "test_targets": [os.path.relpath(t, self.root).replace(os.sep, "/")
                             for t in self.test_targets()],
            "unparsable": unparsable,
        }


def build_project_model(root: str) -> ProjectModel:
    """Scan *root* and build a relation index for every parsable Python file."""
    root = os.path.abspath(root)
    model = ProjectModel(root=root, import_roots=detect_import_roots(root),
                         prefix=package_prefix(root))
    for rel, abspath in iter_project_files(root):
        model.files[rel] = abspath
        if not rel.endswith(".py"):
            continue
        index = build_index(abspath, rel)
        if index is None:
            continue
        index.module = model.module_for(rel)
        model.indexes[rel] = index
        model.modules[index.module] = rel
    return model
