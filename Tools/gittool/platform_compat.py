"""Cross-platform and interpreter-version compatibility layer.

Every OS- or version-dependent decision lives here so no other module calls
``os.sched_*``, assumes POSIX path separators, or touches ``sys.monitoring``
without a capability check. This is what makes a session verified on Linux
closeable on Windows and vice-versa.
"""
from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

IS_WINDOWS = os.name == "nt"
IS_POSIX = os.name == "posix"

#: CPython 3.12+ exposes ``sys.monitoring``; the coverage and instruction gates need it.
HAS_MONITORING = hasattr(sys, "monitoring")
#: ``tomllib`` is stdlib from 3.11.
HAS_TOMLLIB = sys.version_info >= (3, 11)

#: Directories never treated as project source anywhere in the tree.
SKIP_DIRS = frozenset({
    "__pycache__", ".git", ".gittool", ".hg", ".svn", ".venv", ".venv_test", "venv", "env",
    "node_modules", ".mypy_cache", ".pytest_cache", ".ruff_cache",
    "data", "logs", "scratch",
})

#: Top-level directories that store data/logs/runtime artifacts but may match
#: valid source package names inside src/ (e.g. src/database).
TOP_LEVEL_SKIP_DIRS = frozenset({
    "logs", "runtime", "data", "database", ".gittool", "scratch",
})

# ``git-tool-2`` is a protected reference implementation.  Keep both spellings
# out of the source walk even when somebody places a copy below another
# project directory.
PROTECTED_DIRS = frozenset({"git-tool-2", "gittool-2"})

#: Files never copied into a snapshot or hashed as source.
SKIP_SUFFIXES = (".pyc", ".pyo", ".pyd", ".so", ".dylib", ".dll", ".exe")

# These are intentionally path/name rules rather than content sniffing rules.
# Snapshotting must never open a credential-looking file merely to decide that
# it is a secret.  The list covers common dotenv, private-key, and credential
# naming conventions while avoiding broad matches such as ``keyboard.py``.
SECRET_SUFFIXES = (
    ".key", ".pem", ".der", ".p12", ".pfx", ".jks", ".keystore",
)
SECRET_BASENAMES = frozenset({
    "credentials", "credential", "secrets", "secret", "tokens", "token",
    "password", "passwd", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    "authorized_keys", "api_key", "apikey", "private_key", "access_key",
    "client_secret", "oauth_token", ".kite_session", ".netrc", ".npmrc",
    ".pypirc", ".htpasswd", ".git-credentials", "kubeconfig",
})
SECRET_NAME_PARTS = frozenset({
    "key", "keys", "credential", "credentials", "secret", "secrets",
    "token", "tokens", "password", "passwd",
})


def norm_relpath(path: str | os.PathLike, root: str | os.PathLike) -> str:
    """Return *path* relative to *root* as a forward-slash string.

    Tree hashes must be byte-identical across hosts, so ``a\\b.py`` and
    ``a/b.py`` must normalise to the same key.
    """
    p, r = Path(path), Path(root)
    try:
        rel = p.resolve().relative_to(r.resolve())
    except (ValueError, OSError):
        rel = p
    return "/".join(rel.parts)


def _skip_dir_name(name: str) -> bool:
    """Return whether *name* is a directory outside the source boundary."""
    # ``venv-prefixed`` includes names such as ``venv_test`` and ``venv313``;
    # the dotted form is handled explicitly for the common ``.venv_test``
    # fixture used by this project.
    return (
        name in SKIP_DIRS
        or name in PROTECTED_DIRS
        or name == ".venv_test"
        or name.startswith("venv")
        or name.startswith(".venv")
    )


def _is_secret_name(name: str) -> bool:
    """Return whether a basename is a credential/secret naming convention.

    This function only examines the basename.  In particular, it never opens
    the candidate file, so a secret remains outside both hashing and copying.
    """
    lower = name.lower()
    if lower == ".env.example":
        return False
    if lower == ".env" or lower.startswith(".env."):
        return True
    if lower in SECRET_BASENAMES or lower.endswith(SECRET_SUFFIXES):
        return True
    # Treat separators as token boundaries so ``api_key.txt`` and
    # ``service.credentials.json`` are excluded without excluding ``keyboard``.
    tokens = {
        token
        for token in lower.replace("-", "_").replace(".", "_").split("_")
        if token
    }
    return bool(tokens & SECRET_NAME_PARTS)


def is_skipped(rel_posix: str) -> bool:
    """True when a POSIX path is outside the snapshot source boundary.

    The decision is made solely from path components and file names.  No file
    contents are read here; callers can safely use this predicate before any
    open/read operation.
    """
    parts = rel_posix.split("/")
    if parts and parts[0] in TOP_LEVEL_SKIP_DIRS:
        return True
    if any(_skip_dir_name(part) for part in parts[:-1]):
        return True
    name = parts[-1] if parts else ""
    # A ``venv*`` rule applies to directories only.  Keep exact protected
    # names excluded as files too, but do not turn a source file such as
    # ``venv_notes.py`` into an accidental virtual-environment exclusion.
    if name in SKIP_DIRS or name in PROTECTED_DIRS or (len(parts) == 1 and name in TOP_LEVEL_SKIP_DIRS):
        return True
    if name.endswith(SKIP_SUFFIXES):
        return True
    return _is_secret_name(name)


def _walk_project(root: str | os.PathLike):
    """Yield ``(relative-path, absolute-path, is-directory)`` without links.

    ``os.walk`` is deliberately not used here.  Its default error handler can
    silently omit a directory after a race, and a snapshot must turn that into
    an error rather than hashing an incomplete tree.
    """
    base = os.path.abspath(os.fspath(root))
    try:
        root_stat = os.lstat(base)
    except OSError:
        raise
    if stat.S_ISLNK(root_stat.st_mode):
        raise OSError(f"project root is a symlink: {base}")
    if not stat.S_ISDIR(root_stat.st_mode):
        raise NotADirectoryError(base)

    pending = [("", base)]
    while pending:
        rel_dir, directory = pending.pop()
        try:
            with os.scandir(directory) as scan:
                entries = sorted(scan, key=lambda entry: entry.name)
        except OSError:
            raise

        child_dirs = []
        for entry in entries:
            rel = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
            try:
                entry_stat = entry.stat(follow_symlinks=False)
            except OSError:
                # A disappearing or unreadable entry is an integrity failure,
                # not an eligible-file exclusion.
                raise
            mode = entry_stat.st_mode
            if stat.S_ISLNK(mode):
                # Symlinks are never followed or copied.  They remain outside
                # the eligible scope and are left untouched by restore.
                continue
            if stat.S_ISDIR(mode):
                if _skip_dir_name(entry.name) or is_skipped(rel):
                    continue
                child_dirs.append((rel, entry.path))
                yield rel, entry.path, True
                continue
            if not stat.S_ISREG(mode):
                # Devices, sockets, and FIFOs are not source files.  They are
                # skipped without opening them, and therefore cannot block a
                # hash or snapshot operation.
                continue
            if is_skipped(rel):
                continue
            yield rel, entry.path, False

        # Depth-first traversal with deterministic lexical order.
        pending.extend(reversed(child_dirs))


def iter_project_files(root: str | os.PathLike, *, all_files: bool = True):
    """Yield ``(rel_posix_path, absolute_path)`` for every real project file.

    Deterministic order, skip dirs and binary artefacts excluded.  When
    ``all_files`` is false, the same path boundary is used but only Python
    source files are eligible.  Symlinks and special files are never followed
    or opened.
    """
    for rel, abspath, is_directory in _walk_project(root):
        if is_directory:
            continue
        if not all_files and not rel.endswith(".py"):
            continue
        yield rel, str(abspath)


def iter_project_dirs(root: str | os.PathLike):
    """Yield eligible, non-symlink project directories in deterministic order."""
    for rel, abspath, is_directory in _walk_project(root):
        if is_directory:
            yield rel, str(abspath)


def merge_pythonpath(extra_entries, base: str | None = None) -> str:
    """Prepend *extra_entries* to the existing ``PYTHONPATH`` without clobbering it.

    The original engine wrote ``"PYTHONPATH": project``, which discarded any
    caller-supplied path and could make the ``gittool`` package itself
    unimportable in the child process.
    """
    current = base if base is not None else os.environ.get("PYTHONPATH", "")
    parts = [os.path.abspath(str(e)) for e in extra_entries if e]
    for chunk in current.split(os.pathsep):
        if chunk and chunk not in parts:
            parts.append(chunk)
    return os.pathsep.join(parts)


def child_env(**overrides) -> dict:
    """A copy of the environment with deterministic hashing and merged PYTHONPATH."""
    env = dict(os.environ)
    extra = list(overrides.pop("pythonpath_extra", ()))
    # Ensure the parent directory of gittool package is accessible in child worker processes
    gt_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if gt_root not in extra:
        extra.append(gt_root)
    env["PYTHONPATH"] = merge_pythonpath(extra, base=env.get("PYTHONPATH"))
    env["PYTHONHASHSEED"] = "0"
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    env.update({k: str(v) for k, v in overrides.items()})
    return env


def pin_to_one_cpu() -> bool:
    """Best-effort pinning of the current process to a single CPU.

    Linux: ``os.sched_setaffinity``. Windows: ``SetProcessAffinityMask`` via
    ctypes. Anywhere else, or on failure, returns False and benchmarking simply
    accepts a higher noise floor rather than crashing.
    """
    try:
        if IS_POSIX and hasattr(os, "sched_getaffinity"):
            cpus = sorted(os.sched_getaffinity(0))
            if len(cpus) > 1:
                os.sched_setaffinity(0, {cpus[-1]})
            return True
        if IS_WINDOWS:
            import ctypes
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            return bool(ctypes.windll.kernel32.SetProcessAffinityMask(handle, 1))
    except Exception:
        return False
    return False


def free_monitoring_tool_id(preferred=(3, 4, 5, 2)) -> int:
    """Claim a free ``sys.monitoring`` tool id or raise a precise error.

    Fails loudly on interpreters without ``sys.monitoring`` instead of raising
    an opaque ``AttributeError`` deep inside a gate.
    """
    if not HAS_MONITORING:
        raise RuntimeError(
            "sys.monitoring is unavailable: coverage and instruction gates need "
            f"CPython >= 3.12 (running {sys.version.split()[0]}). Set "
            "coverage_enabled=false and latency_enabled=false to run without them."
        )
    for tid in preferred:
        try:
            sys.monitoring.use_tool_id(tid, "gittool")
            return tid
        except ValueError:
            continue
    raise RuntimeError("no free sys.monitoring tool id (another profiler is active)")


def release_monitoring_tool_id(tid: int) -> None:
    """Return a claimed tool id; safe to call when monitoring is absent."""
    if not HAS_MONITORING:
        return
    try:
        sys.monitoring.free_tool_id(tid)
    except Exception:
        pass
