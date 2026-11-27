"""Import every top-level package in an isolated process and compare.

This is the cheapest possible integration check and the one that catches the
most catastrophic class of change: the code no longer loads at all.

Three things make it more than a trivial ``python -c "import x"``:

* it runs in a **separate process**, because importing a real project can call
  ``sys.exit``, mutate the environment, or hang;
* results are written to a **file**, not stdout, because project code prints;
* the failure is **classified** - a missing third-party package, a missing
  environment variable, a POSIX-only call on Windows, a syntax error and a
  genuine runtime error are five different problems for five different people.

Crucially it compares baseline against candidate, so pre-existing brokenness is
reported as context and only *new* failures count as regressions.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass

from gittool.platform_compat import child_env

OK, MISSING_DEP, PROJECT_IMPORT, ENV_OR_CONFIG = "OK", "MISSING_DEP", "PROJECT_IMPORT", "ENV_OR_CONFIG"
PLATFORM, SYNTAX, RUNTIME, CRASH, TIMEOUT = "PLATFORM", "SYNTAX", "RUNTIME", "CRASH", "TIMEOUT"

PROBE = r'''
import importlib, json, os, sys, traceback
roots = json.loads(os.environ["GT_ROOTS"])
names = json.loads(os.environ["GT_NAMES"])
out_path = os.environ["GT_OUT"]
sys.path[:0] = [r for r in roots if r]
results = []
for name in names:
    try:
        importlib.import_module(name)
        results.append({"module": name, "status": "ok"})
    except SystemExit as exc:
        results.append({"module": name, "status": "error", "exc": "SystemExit",
                        "detail": "SystemExit(%r)" % (exc.code,)})
    except BaseException as exc:
        missing = getattr(exc, "name", None)
        detail = "%s: %s" % (type(exc).__name__, exc)
        results.append({"module": name, "status": "error", "exc": type(exc).__name__,
                        "detail": detail[:400], "missing": missing})
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump(results, fh)
'''

_POSIX_ONLY = (
    "statvfs", "sched_getaffinity", "sched_setaffinity", "getuid", "geteuid",
    "fork", "fcntl", "termios", "resource", "setsid", "killpg", "getegid",
    "O_DIRECT", "SIGKILL", "SIGHUP", "SIGUSR1", "sendfile", "pipe2", "wait4",
)
_POSIX_RE = re.compile("|".join(_POSIX_ONLY))
_IMPORT_NAME_RE = re.compile(r"cannot import name '([^']+)'")


@dataclass(frozen=True)
class ImportResult:
    module: str
    status: str                 # ok | error
    kind: str = OK
    detail: str = ""
    missing: str | None = None

    def to_dict(self) -> dict:
        return {"module": self.module, "status": self.status, "kind": self.kind,
                "detail": self.detail, "missing": self.missing}


@dataclass
class ImportSmokeReport:
    candidate: tuple[ImportResult, ...] = ()
    new_failures: tuple[ImportResult, ...] = ()
    preexisting: tuple[ImportResult, ...] = ()
    fixed: tuple[ImportResult, ...] = ()
    verdict: str = "PASS"
    ran: bool = True
    note: str = ""

    def to_dict(self, limit: int = 20) -> dict:
        return {
            "verdict": self.verdict,
            "ran": self.ran,
            "note": self.note,
            "checked": len(self.candidate),
            "new_failure_count": len(self.new_failures),
            "preexisting_failure_count": len(self.preexisting),
            "fixed_count": len(self.fixed),
            "new_failures": [r.to_dict() for r in self.new_failures[:limit]],
            "preexisting_failures": [r.to_dict() for r in self.preexisting[:limit]],
        }


def classify(exc_class: str, detail: str, missing: str | None,
             project_tops: frozenset[str]) -> str:
    """Turn a raw import exception into a diagnosis someone can act on."""
    if exc_class == "SystemExit":
        return ENV_OR_CONFIG
    if exc_class in ("ModuleNotFoundError", "ImportError"):
        name = missing or ""
        if not name:
            match = _IMPORT_NAME_RE.search(detail)
            name = match.group(1) if match else ""
        top = name.split(".")[0]
        if top and top in project_tops:
            return PROJECT_IMPORT
        return MISSING_DEP
    if exc_class == "SyntaxError":
        return SYNTAX
    if exc_class in ("AttributeError", "OSError", "NotImplementedError") and _POSIX_RE.search(detail):
        return PLATFORM
    return RUNTIME


def run_import_smoke(tree: str, roots, names, *, project_tops=frozenset(),
                     env: dict | None = None, timeout: int = 90,
                     python: str | None = None) -> tuple[ImportResult, ...]:
    """Import every name in a child process; never raises."""
    if not names:
        return ()
    python = python or sys.executable
    with tempfile.TemporaryDirectory(prefix="gittool_smoke_") as tmp:
        out_path = os.path.join(tmp, "results.json")
        child = child_env(**(env or {}))
        child["GT_ROOTS"] = json.dumps(list(roots))
        child["GT_NAMES"] = json.dumps(list(names))
        child["GT_OUT"] = out_path
        try:
            subprocess.run([python, "-c", PROBE], cwd=tree, env=child,
                           capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return (ImportResult("<probe>", "error", TIMEOUT,
                                 f"import probe exceeded {timeout}s"),)
        if not os.path.isfile(out_path):
            return (ImportResult("<probe>", "error", CRASH,
                                 "child process died before writing results"),)
        try:
            with open(out_path, encoding="utf-8") as handle:
                rows = json.load(handle)
        except (OSError, ValueError) as exc:
            return (ImportResult("<probe>", "error", CRASH, f"unreadable results: {exc}"),)

    results = []
    for row in rows:
        if row.get("status") == "ok":
            results.append(ImportResult(row["module"], "ok", OK))
        else:
            kind = classify(row.get("exc", ""), row.get("detail", ""),
                            row.get("missing"), project_tops)
            results.append(ImportResult(row["module"], "error", kind,
                                        row.get("detail", ""), row.get("missing")))
    return tuple(results)


def compare_import_smoke(base: tuple[ImportResult, ...],
                         candidate: tuple[ImportResult, ...]) -> ImportSmokeReport:
    """Only *new* failures are regressions; pre-existing ones are context."""
    base_fail = {r.module: r for r in base if r.status != "ok"}
    cand_fail = {r.module: r for r in candidate if r.status != "ok"}

    new_failures = tuple(cand_fail[m] for m in sorted(set(cand_fail) - set(base_fail)))
    preexisting = tuple(cand_fail[m] for m in sorted(set(cand_fail) & set(base_fail)))
    fixed = tuple(ImportResult(m, "ok") for m in sorted(set(base_fail) - set(cand_fail)))

    verdict = "FAIL" if new_failures else "PASS"
    return ImportSmokeReport(candidate, new_failures, preexisting, fixed, verdict)
