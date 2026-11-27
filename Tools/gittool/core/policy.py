"""Git-Tool Path Governance Policy Enforcer."""

from __future__ import annotations

import fnmatch
from pathlib import Path
from typing import List, Tuple

from gittool.core.config import PathPolicyConfig


class PathPolicyEnforcer:
    """Evaluates glob patterns for writable, protected, and ignored filesystem paths."""

    def __init__(self, config: PathPolicyConfig, repo_root: Path) -> None:
        self.config = config
        self.repo_root = repo_root

    def _normalize(self, path: str | Path) -> str:
        p = Path(path)
        if p.is_absolute():
            try:
                rel = p.relative_to(self.repo_root)
            except ValueError:
                rel = p
        else:
            rel = p
        return str(rel).replace("\\", "/")

    def _matches_any(self, path_str: str, patterns: List[str]) -> bool:
        for pat in patterns:
            pat_clean = pat.rstrip("/")
            if fnmatch.fnmatch(path_str, pat):
                return True
            if fnmatch.fnmatch(path_str, f"{pat_clean}/**") or fnmatch.fnmatch(path_str, f"{pat_clean}/*"):
                return True
            if path_str.startswith(f"{pat_clean}/"):
                return True
            if pat == "*" or pat == "**":
                return True
        return False

    def is_ignored(self, path: str | Path) -> bool:
        norm = self._normalize(path)
        return self._matches_any(norm, self.config.ignore)

    def is_protected(self, path: str | Path) -> bool:
        norm = self._normalize(path)
        return self._matches_any(norm, self.config.protected)

    def is_writable(self, path: str | Path) -> bool:
        norm = self._normalize(path)
        if self.is_protected(norm):
            return False
        return self._matches_any(norm, self.config.writable)

    def check_paths(self, paths: List[str]) -> Tuple[List[str], List[str]]:
        """Returns (allowed_paths, violations) for a given batch of modified file paths."""
        allowed: List[str] = []
        violations: List[str] = []
        for p in paths:
            norm = self._normalize(p)
            if self.is_protected(norm):
                violations.append(norm)
            elif self.is_writable(norm):
                allowed.append(norm)
            else:
                violations.append(norm)
        return allowed, violations
