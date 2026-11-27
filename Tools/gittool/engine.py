"""gittool engine — the orchestrator that ties snapshot, harvest, replay, compare, and verdict together.

Runs in-process (advisory enforcement) or as a separate uid (enforced).
Manages session state, tree hashing, worker dispatch, and the crypto ledger.
Augmented with whole-project AST static analysis, API compatibility verification,
isolated import smoke gating, and blast-radius impact analysis.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid
from dataclasses import fields
from pathlib import Path
from typing import Literal

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

from gittool.state import step, allowed, IllegalTransition
from gittool.crypto import Ledger, digest
from gittool.config import load_config, GittoolConfig
from gittool.platform_compat import child_env
from gittool.trust import classify_trust
from gittool.analysis.project import ProjectModel, build_project_model
from gittool.analysis.diffmodel import diff_projects
from gittool.analysis.callgraph import CallGraph, build_call_graph
from gittool.analysis.impact import compute_impact
from gittool.analysis.conventions import load_conventions, check_conventions
from gittool.analysis.smells import compare_smells
from gittool.gates.api_compat import check_api_compat
from gittool.gates.import_smoke import run_import_smoke, compare_import_smoke
from gittool.snapshot import SnapshotError, TreeSnapshot, tree_hash as _snapshot_tree_hash
from gittool.custom_vcs import assert_trusted_begin_baseline


def _tree_hash(
    project: str,
    tracked_globs: list[str] | None = None,
    *,
    all_files: bool = False,
) -> str:
    """Return the shared fail-closed tree hash.

    ``all_files=False`` preserves the historical helper's Python-only default
    for callers outside the session engine.  Session hashes use the configured
    snapshot scope, so rollback and verification compare the same manifest.
    ``tracked_globs`` remains accepted for compatibility; the snapshot
    boundary, rather than a second ad-hoc walker, is the source of truth.
    """
    del tracked_globs
    return _snapshot_tree_hash(project, all_files=all_files)


def _snapshot_dir(session_dir: str) -> str:
    return os.path.join(session_dir, "snapshot_s0")


class _AnalysisCache:
    """Cache AST models and call graphs for one engine/session scope.

    The scope is part of every cache key so a baseline model can never be
    returned for a candidate lookup (or vice versa).  A tree hash change for a
    root drops that root's previous entries immediately; retaining entries for
    a different root is safe and useful for ad-hoc audit roots.
    """

    def __init__(self) -> None:
        self._models: dict[tuple[str, str, str], ProjectModel] = {}
        self._graphs: dict[tuple[str, str, str], CallGraph] = {}
        self._observed: dict[tuple[str, str], str] = {}

    def _key(self, scope: str, root: str, tree_hash: str) -> tuple[str, str, str]:
        root = os.path.abspath(root)
        scope_key = (scope, root)
        previous = self._observed.get(scope_key)
        if previous != tree_hash:
            self._observed[scope_key] = tree_hash
            self._models = {
                key: value
                for key, value in self._models.items()
                if key[:2] != scope_key
            }
            self._graphs = {
                key: value
                for key, value in self._graphs.items()
                if key[:2] != scope_key
            }
        return scope, root, tree_hash

    def observe(self, scope: str, root: str, tree_hash: str) -> None:
        """Record an identity and invalidate entries when it advances."""
        self._key(scope, root, tree_hash)

    def model(self, scope: str, root: str, tree_hash: str) -> ProjectModel:
        key = self._key(scope, root, tree_hash)
        model = self._models.get(key)
        if model is None:
            model = build_project_model(root)
            self._models[key] = model
        return model

    def graph(
        self,
        scope: str,
        root: str,
        tree_hash: str,
        model: ProjectModel,
    ) -> CallGraph:
        key = self._key(scope, root, tree_hash)
        graph = self._graphs.get(key)
        if graph is None:
            graph = build_call_graph(model)
            self._graphs[key] = graph
        return graph

    def invalidate(self, scope: str, root: str | None = None) -> None:
        """Drop cached analysis for a scope, optionally limited to one root."""
        if root is None:
            self._observed = {
                key: value
                for key, value in self._observed.items()
                if key[0] != scope
            }
            self._models = {
                key: value for key, value in self._models.items() if key[0] != scope
            }
            self._graphs = {
                key: value for key, value in self._graphs.items() if key[0] != scope
            }
            return

        root = os.path.abspath(root)
        scope_key = (scope, root)
        self._observed.pop(scope_key, None)
        self._models = {
            key: value
            for key, value in self._models.items()
            if key[:2] != scope_key
        }
        self._graphs = {
            key: value
            for key, value in self._graphs.items()
            if key[:2] != scope_key
        }

    def clear(self) -> None:
        self._models.clear()
        self._graphs.clear()
        self._observed.clear()


class SymbolNotFound(ValueError):
    """Raised when a pre-flight symbol query has no AST ground truth."""

    def __init__(self, module: str, qualname: str):
        self.module = module
        self.qualname = qualname
        super().__init__(f"symbol not found: {module}:{qualname}")


class Session:
    """One edit-verify-close cycle."""

    def __init__(self, project: str, intent: str = "refactor", targets: dict[str, list[str]] | None = None,
                 session_dir: str | None = None, intent_contract: dict | None = None,
                 event_callback: Any = None):
        self.project = os.path.abspath(project)
        self.config: GittoolConfig = load_config(self.project)
        self._analysis_cache = _AnalysisCache()
        self.intent = intent
        from gittool.intent import IntentContract
        self.intent_contract = (
            IntentContract.from_dict(intent_contract)
            if intent_contract
            else IntentContract(
                intent=intent,
                target_symbols=[f"{m}:{q}" for m, qs in (targets or {}).items() for q in qs],
            )
        )
        self.targets = targets or {}  # {module: [qualnames]}
        self.session_dir = session_dir or tempfile.mkdtemp(prefix="gittool_")
        os.makedirs(self.session_dir, exist_ok=True)
        self.state = "BEGUN"
        # A session created after untracked edits cannot prove that those edits
        # belong to this cycle.  Refuse that state before capturing S0 instead
        # of silently turning the edits into a false NO_CHANGE baseline.
        assert_trusted_begin_baseline(self.project)
        self.snapshot = TreeSnapshot.capture(
            self.project,
            _snapshot_dir(self.session_dir),
            all_files=self.config.snapshot_all_files,
        )
        self.h0 = self.snapshot.tree_hash
        self.h_verified: str | None = None
        self.baseline_label = "S0"
        self.run_id: str | None = None
        self._key = Ed25519PrivateKey.generate()
        self.ledger = Ledger(self._key)
        self.ledger.append({"t": "begin", "intent": intent, "h0": self.h0})
        self.failure_fingerprints: list[str] = []
        self.verify_budget = self.config.verify_budget
        self.last_report: dict | None = None
        self.used_nonces: set[str] = set()
        self.events: list[dict] = []
        self._events_path = os.path.join(self.session_dir, "events.ndjson")
        self.event_callback = event_callback
        self._log_event("begin", {"intent": intent, "h0": self.h0})

    def to_cli_state(self) -> dict:
        """Serialize the live session so the multi-process CLI can resume it.

        The MCP server keeps one ``Engine`` in memory, but every invocation of
        ``python -m gittool`` is a new process.  Persist only session metadata,
        the external sealed snapshot location, and the append-only ledger; the
        project tree itself remains the source of truth and is never embedded in
        this state file.
        """
        key = self._key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
        return {
            "schema_version": 1,
            "project": self.project,
            "state": self.state,
            "intent": self.intent,
            "intent_contract": self.intent_contract.to_dict(),
            "targets": self.targets,
            "session_dir": self.session_dir,
            "snapshot": {
                "path": self.snapshot.path,
                "tree_hash": self.snapshot.tree_hash,
                "all_files": self.snapshot.all_files,
            },
            "h0": self.h0,
            "h_verified": self.h_verified,
            "baseline_label": self.baseline_label,
            "run_id": self.run_id,
            "verify_budget": self.verify_budget,
            "failure_fingerprints": list(self.failure_fingerprints),
            "used_nonces": sorted(self.used_nonces),
            "last_report": self.last_report,
            "events": self.events,
            "config": {
                field.name: getattr(self.config, field.name)
                for field in fields(self.config)
            },
            "ledger_key": key.hex(),
            "ledger_rows": list(self.ledger.rows),
        }

    @classmethod
    def from_cli_state(cls, state: dict, project: str) -> "Session":
        """Reopen a session written by :meth:`to_cli_state` safely."""
        expected_project = os.path.abspath(project)
        if state.get("schema_version") != 1:
            raise SnapshotError("unsupported CLI session state version")
        if os.path.abspath(state.get("project", "")) != expected_project:
            raise SnapshotError("CLI session belongs to a different project")

        snapshot_data = state.get("snapshot") or {}
        snapshot_path = os.path.abspath(snapshot_data.get("path", ""))
        if not snapshot_path or not os.path.isdir(snapshot_path):
            raise SnapshotError(
                "CLI session sealed snapshot is missing; abort the stale session "
                "or start a new one"
            )

        from gittool.intent import IntentContract

        session = cls.__new__(cls)
        session.project = expected_project
        session.config = GittoolConfig(**{
            field.name: value
            for field in fields(GittoolConfig)
            if (value := (state.get("config") or {}).get(field.name, getattr(GittoolConfig(), field.name)))
            is not None
        }).with_monitoring_available()
        session.intent = state.get("intent", "refactor")
        session.intent_contract = IntentContract.from_dict(state.get("intent_contract"))
        session.targets = {
            str(module): [str(qualname) for qualname in qualnames]
            for module, qualnames in (state.get("targets") or {}).items()
        }
        session.session_dir = os.path.abspath(state.get("session_dir", ""))
        session._events_path = os.path.join(session.session_dir, "events.ndjson")
        session.snapshot = TreeSnapshot(
            snapshot_path,
            str(snapshot_data.get("tree_hash", "")),
            snapshot_data.get("all_files"),
        )
        session.h0 = str(state.get("h0", session.snapshot.tree_hash))
        session.h_verified = state.get("h_verified")
        session.baseline_label = state.get("baseline_label", "S0")
        session.run_id = state.get("run_id")
        session.state = state.get("state", "BEGUN")
        allowed(session.state)  # reject corrupted/unknown persisted states
        session._key = Ed25519PrivateKey.from_private_bytes(
            bytes.fromhex(state.get("ledger_key", ""))
        )
        session.ledger = Ledger(session._key)
        session.ledger.rows = list(state.get("ledger_rows") or [])
        session.failure_fingerprints = list(state.get("failure_fingerprints") or [])
        session.verify_budget = int(state.get("verify_budget", session.config.verify_budget))
        session.last_report = state.get("last_report")
        session.used_nonces = set(state.get("used_nonces") or [])
        session.events = list(state.get("events") or [])
        session.event_callback = None
        session._analysis_cache = _AnalysisCache()
        return session

    def _snapshot_path(self) -> str:
        """Return the active immutable baseline directory."""
        return self.snapshot.path

    def _transition(self, tool: str) -> str:
        self.state = step(self.state, tool)
        self.ledger.append({"t": tool, "state": self.state})
        self._log_event(tool, {"state": self.state})
        return self.state

    def _log_event(self, tool: str, data: dict | None = None) -> None:
        """Append an append-only event to the session's events.ndjson for crash recovery."""
        event = {"t": tool, "ts": time.time(), "state": self.state}
        if data:
            event.update(data)
        self.events.append(event)
        try:
            with open(self._events_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(event, sort_keys=True) + "\n")
        except OSError:
            pass

    def _emit_event(self, event: dict) -> None:
        """Emit a progress event to the registered callback (if any)."""
        cb = getattr(self, "event_callback", None)
        if cb:
            try:
                cb(event)
            except Exception:
                pass

    def current_hash(self) -> str:
        current = _tree_hash(self.project, all_files=self.config.snapshot_all_files)
        self._analysis_cache.observe("candidate", self.project, current)
        return current

    def _ensure_candidate_analysis_current(self, expected_hash: str) -> str:
        """Reject an AST result if the candidate tree changed while reading it."""
        current = self.current_hash()
        if current != expected_hash:
            self._analysis_cache.invalidate("candidate", self.project)
            raise SnapshotError(
                "project changed during AST analysis "
                f"(was {expected_hash}, now {current}); retry the query"
            )
        return current

    def _analysis(
        self,
        scope: Literal["baseline", "candidate"],
        *,
        with_graph: bool = False,
    ) -> tuple[ProjectModel, CallGraph | None, str]:
        """Return cached analysis tied to one immutable tree identity."""
        if scope == "candidate":
            root = self.project
            tree_hash = self.current_hash()
        else:
            root = self._snapshot_path()
            tree_hash = self.snapshot.tree_hash

        model = self._analysis_cache.model(scope, root, tree_hash)
        graph = (
            self._analysis_cache.graph(scope, root, tree_hash, model)
            if with_graph
            else None
        )

        if scope == "candidate":
            self._ensure_candidate_analysis_current(tree_hash)
        return model, graph, tree_hash

    def status(self) -> dict:
        return {
            "state": self.state,
            "tree_hash": self.current_hash(),
            "h0": self.h0,
            "baseline_label": self.baseline_label,
            "intent": self.intent,
            "allowed": allowed(self.state),
            "verify_budget_remaining": self.verify_budget,
            "enforcement": "advisory",
        }

    def trust_summary(self, report: dict | None = None) -> dict:
        """Return the repo safety verdict for an AI edit cycle.

        This is intentionally conservative: unverified or failed work is never
        considered safe to ship.  The configured minimum trust floor is enforced
        separately so the verdict stays honest even when the raw result is only
        `RISKY` or `UNSAFE`.
        """
        payload = report if report is not None else (self.last_report or {})
        trust = classify_trust(
            payload,
            allow_unverified=self.config.allow_unverified,
            trust_mode=self.config.trust_mode,
            minimum_trust=self.config.minimum_trust,
        )
        return trust

    def guard(self) -> dict:
        """Return the current repo-safety gate result for AI-edit sessions.

        This is the user-facing `guard` primitive: evaluate the last verification
        report against the configured minimum trust floor and show whether it is
        acceptable to continue or ship.
        """
        if self.last_report is None:
            return {
                "verdict": "UNSAFE",
                "safe_to_ship": False,
                "minimum_trust": self.config.minimum_trust.upper(),
                "minimum_trust_met": False,
                "reasons": ["no_verification_report"],
                "state": self.state,
            }
        return self.trust_summary(self.last_report)

    def edit_ack(self) -> dict:
        self._transition("edit_ack")
        return self.status()

    def review(self) -> dict:
        self._transition("review")
        h_now = self.current_hash()
        changed = h_now != self.h0
        return {
            **self.status(),
            "tree_changed": changed,
            "diff_hash": h_now,
        }

    def inspect_symbol(self, module: str, qualname: str) -> dict:
        """Return AST-grounded callers, callees, signature, and blind spots.

        This is intentionally a read-only query.  It builds the current
        candidate model without importing the target project, so an agent can
        ask for the blast radius before changing code.  Dynamic/unresolved
        calls remain visible as blind spots rather than being presented as
        proven-safe edges.
        """
        model, graph, tree_hash = self._analysis("candidate", with_graph=True)
        # Normalize file path format (e.g., 'src/database/schema.py') to dotted module
        clean_mod = module.replace("/", ".").replace("\\", ".")
        if clean_mod.endswith(".py"):
            clean_mod = clean_mod[:-3]
        clean_mod = clean_mod.strip(".")

        info = model.defs_for_module(clean_mod).get(qualname)
        rel_path = model.rel_of_module(clean_mod)
        if rel_path is None or info is None:
            raise SymbolNotFound(module, qualname)
        module = clean_mod

        incoming = [
            {
                "module": edge.caller_module,
                "qualname": edge.caller,
                "file": model.rel_of_module(edge.caller_module),
                "line": edge.lineno,
            }
            for edge in graph.edges
            if edge.target_module == module and edge.target == qualname
        ]
        outgoing = [
            {
                "module": edge.target_module,
                "qualname": edge.target,
                "file": model.rel_of_module(edge.target_module),
                "line": edge.lineno,
            }
            for edge in graph.edges
            if edge.caller_module == module and edge.caller == qualname
        ]
        unresolved = [
            {
                "module": item.module,
                "qualname": item.caller,
                "callee": item.callee,
                "line": item.lineno,
                "kind": item.kind,
            }
            for item in graph.relevant_blind_spots()
            if item.module == module and (
                item.caller == qualname or item.caller.startswith(qualname + ".")
            )
        ]
        local_edges = [
            edge for edge in graph.edges
            if edge.caller_module == module and (
                edge.caller == qualname or edge.caller.startswith(qualname + ".")
            )
        ]
        local_unresolved = [
            item for item in graph.unresolved
            if item.module == module and (
                item.caller == qualname or item.caller.startswith(qualname + ".")
            )
        ]
        local_total = len(local_edges) + len(local_unresolved)
        local_blind = len(unresolved)
        local_ratio = local_blind / local_total if local_total else 0.0
        assert graph is not None
        global_ratio = graph.blind_spot_ratio()

        tree_hash = self._ensure_candidate_analysis_current(tree_hash)
        self._transition("inspect_symbol")
        self.ledger.append({
            "t": "inspect_symbol", "module": module, "qualname": qualname,
            "tree_hash": tree_hash,
        })
        return {
            "state": self.state,
            "tree_hash": tree_hash,
            "module": module,
            "qualname": qualname,
            "definition": {
                **info.to_dict(),
                "file": rel_path,
            },
            "incoming_callers": incoming,
            "outgoing_calls": outgoing,
            "blind_spots": unresolved,
            "blind_spot_ratio": local_ratio,
            "project_blind_spot_ratio": global_ratio,
            "blind_spot_warning": (
                "Static analysis is incomplete for this symbol; review dynamic "
                "dispatch before editing."
                if local_blind else None
            ),
        }

    def verify_start(self, expected_state_hash: str | None = None) -> dict:
        if self.state == "VERIFYING":
            return {"run_id": getattr(self, "run_id", "active"), "state": self.state}
        if expected_state_hash and expected_state_hash != self.current_hash():
            raise ValueError(
                "state hash changed before verification: "
                f"expected {expected_state_hash[:16]}, now {self.current_hash()[:16]}"
            )
        self._transition("verify_start")
        self.run_id = str(uuid.uuid4())[:8]
        self.verify_budget -= 1
        return {"run_id": self.run_id, "state": self.state}

    def verify_execute(self, run_id: str | None = None) -> dict:
        """Run the full harvest→replay→compare pipeline. Returns a VerifyReport dict."""
        if self.state != "VERIFYING":
            raise IllegalTransition(self.state, "verify_execute")
        if run_id and run_id != self.run_id:
            raise ValueError(
                f"unknown verification run_id {run_id!r}; active run is {self.run_id!r}"
            )

        project = self.project
        snap = self._snapshot_path()

        # Load policy
        policy_path = os.path.join(project, "contract", "policy.toml")
        if os.path.exists(policy_path):
            with open(policy_path, "rb") as f:
                policy = tomllib.load(f)
        else:
            policy = {}

        report = {
            "state": "VERIFIED",
            "intent": getattr(self, "intent", "refactor"),
            "tree_hash": self.current_hash(),
            "enforcement": "advisory",
            "evidence_level": "STATIC",
            "new_test_failures": [],
            "broken_callers": [],
            "math_integrity": {"verdict": "PASS", "changed_line_coverage": 0.0,
                               "diverging": [], "unverified_reasons": []},
            "latency": {"verdict": "UNVERIFIED", "mode": "instructions",
                        "ratio_ci95": None, "scaling_slope_delta": None,
                        "top_regressions": []},
            "advisories_suppressed": 0,
            "next_actions": [],
        }

        # ── 1. Static Project Models, AST Diff & Blast-Radius Impact ──
        base_model, _, _ = self._analysis("baseline")
        cand_model, graph, candidate_tree_hash = self._analysis(
            "candidate", with_graph=True
        )
        assert graph is not None
        report["tree_hash"] = candidate_tree_hash
        diff = diff_projects(base_model, cand_model)
        impact = compute_impact(diff, cand_model, graph)
        report["diff"] = diff.to_dict()
        report["impact"] = impact.to_dict()

        self._emit_event({
            "phase": "grounding",
            "gate": "ast_diff",
            "verdict": "pass",
            "elapsed_ms": 0,
            "details": {"symbols": len(symbols) if (symbols := getattr(graph, 'symbols', None)) else 0,
                        "edges": len(graph.edges) if hasattr(graph, 'edges') else 0,
                        "changed_files": len(diff.changed_files) if hasattr(diff, 'changed_files') else 0},
        })

        # Scope reporting for incremental verify
        try:
            from gittool.incremental import compute_incremental_scope
            scope = compute_incremental_scope(self)
            report["scope"] = scope.model_dump()
            report["sound"] = scope.sound
        except (ImportError, Exception) as exc:
            report["scope"] = {"mode": "full", "sound": True, "fallback_reason": str(exc)}
            report["sound"] = True

        # A truly unchanged repo is a clean no-op, not a false negative caused
        # by there being no callable target to validate.  This keeps the safety
        # gate useful for repo-wide trust checks without requiring an artificial
        # target set for a baseline-identical tree.
        if diff.is_empty():
            report["evidence_level"] = "NO_CHANGE"
            report["math_integrity"]["verdict"] = "PASS"
            report["math_integrity"]["unverified_reasons"] = []
            self._ensure_candidate_analysis_current(candidate_tree_hash)
            self._finalize_report(report, failed=False)
            report["trust"] = classify_trust(
                report,
                allow_unverified=self.config.allow_unverified,
                trust_mode=self.config.trust_mode,
                minimum_trust=self.config.minimum_trust,
            )
            self.last_report = report
            return report

        # A syntax error is a static failure, not an engine crash and not a
        # reason to run dynamic workers against a partially indexed tree.
        base_unparsable = {
            rel for rel in base_model.files
            if rel.endswith(".py") and rel not in base_model.indexes
        }
        cand_unparsable = {
            rel for rel in cand_model.files
            if rel.endswith(".py") and rel not in cand_model.indexes
        }
        new_syntax_errors = sorted(cand_unparsable - base_unparsable)
        if new_syntax_errors:
            report["new_test_failures"].extend(
                f"syntax error: {rel}" for rel in new_syntax_errors
            )
            report["static_errors"] = [
                {"kind": "SYNTAX_ERROR", "file": rel}
                for rel in new_syntax_errors
            ]

        # Auto-discover harvest targets universally if none or partial were explicitly provided
        effective_targets: dict[str, list[str]] = {}
        for m, quals in self.targets.items():
            effective_targets.setdefault(m, []).extend(quals)
        if not effective_targets:
            for m, quals in impact.harvest_targets.items():
                if not (m.startswith("tests.") or m.startswith("test_") or "conftest" in m or m.startswith("gittool.") or m.startswith("scripts.")):
                    effective_targets.setdefault(m, []).extend(quals)
        effective_targets = {m: sorted(set(qs)) for m, qs in effective_targets.items() if qs}

        # ── 2. Static Gate: Isolated Import Smoke Test ──
        smoke_failures = []
        if self.config.import_smoke_enabled:
            smoke_modules = (cand_model.module_names()
                             if self.config.import_smoke_modules == "all"
                             else cand_model.top_level_packages())
            base_smoke = run_import_smoke(
                snap, base_model.import_roots, smoke_modules,
                timeout=self.config.import_smoke_timeout_s
            )
            cand_smoke = run_import_smoke(
                project, cand_model.import_roots, smoke_modules,
                timeout=self.config.import_smoke_timeout_s
            )
            smoke_report = compare_import_smoke(base_smoke, cand_smoke)
            report["import_smoke"] = smoke_report.to_dict()
            if smoke_report.verdict == "FAIL":
                smoke_failures = [f"{r.module}: {r.kind} - {r.detail}" for r in smoke_report.new_failures]
                report["new_test_failures"].extend(smoke_failures)
            self._emit_event({
                "phase": "import_smoke",
                "gate": "import_smoke",
                "verdict": smoke_report.verdict,
                "elapsed_ms": 0,
                "details": {"failures": len(smoke_report.new_failures)},
            })

        # ── 2.5 Multi-Language Driver Toolchain Smoke Gate ──
        driver_smoke_failures = []
        detected_driver_names: list[str] = []
        try:
            from pathlib import Path
            from gittool.drivers.registry import detect_drivers_for_repo
            detected_drivers = detect_drivers_for_repo(Path(project))
            detected_driver_names = [d.name for d in detected_drivers]
            changed_file_list = list(getattr(cand_model, "files", []))
            for d in detected_drivers:
                gate_verdict = "pass"
                gate_details: dict[str, Any] = {"driver": d.name, "tier": d.capabilities.tier}
                if d.capabilities.supports_smoke:
                    ok, msg = d.smoke_check(Path(project), changed_file_list)
                    gate_details["message"] = msg
                    if not ok:
                        gate_verdict = "fail"
                        driver_smoke_failures.append(f"driver:{d.name}: {msg}")
                else:
                    gate_details["message"] = "smoke check not supported by this driver"
                    gate_verdict = "skipped"
                report.setdefault("gates", {})[f"driver:{d.name}"] = {
                    "gate": f"driver:{d.name}",
                    "verdict": gate_verdict,
                    "elapsed_ms": 0,
                    "details": gate_details,
                }
        except (ImportError, OSError, Exception) as exc:
            logger.debug("Driver smoke check skipped or logged: %s", exc)

        if driver_smoke_failures:
            report["new_test_failures"].extend(driver_smoke_failures)

        report["loaded_drivers"] = detected_driver_names

        self._emit_event({
            "phase": "driver_smoke",
            "gate": "driver_smoke",
            "verdict": "pass" if not driver_smoke_failures else "fail",
            "elapsed_ms": 0,
            "details": {"drivers": detected_driver_names, "failures": len(driver_smoke_failures)},
        })

        # ── 3. Static Gate: API Compatibility (Arity, Kwargs, Removed Symbols) ──
        if self.config.api_gate_enabled:
            api_report = check_api_compat(base_model, cand_model, diff, graph)
            report["api_compat"] = api_report.to_dict()
            if api_report.broken:
                report["broken_callers"] = [
                    b.to_dict()
                    for b in api_report.broken
                ]
            self._emit_event({
                "phase": "api_compat",
                "gate": "api_compat",
                "verdict": "fail" if api_report.broken else "pass",
                "elapsed_ms": 0,
                "details": {"broken_callers": len(api_report.broken) if api_report.broken else 0},
            })

        # ── 4. Static Gate: Architectural Conventions & Cycles ──
        if self.config.conventions_enabled:
            conventions = load_conventions(project)
            _, base_graph, _ = self._analysis("baseline", with_graph=True)
            assert base_graph is not None
            new_edges = tuple((e.caller_module, e.target_module) for e in graph.edges
                              if (e.caller_module, e.target_module) not in
                              {(be.caller_module, be.target_module) for be in base_graph.edges}
                              and e.caller_module != e.target_module)
            conv_report = check_conventions(conventions, base_model, cand_model, graph, new_edges)
            report["conventions"] = conv_report.to_dict()
            conv_failed = getattr(conv_report, "failed", getattr(conv_report, "verdict", "PASS") == "FAIL")
            self._emit_event({
                "phase": "conventions",
                "gate": "conventions",
                "verdict": "fail" if conv_failed else "pass",
                "elapsed_ms": 0,
                "details": {"violations": len(getattr(conv_report, 'violations', [])) if conv_failed else 0},
            })

        # ── 5. Static Advisories: Code Smells Delta ──
        smell_report = compare_smells(base_model, cand_model, diff)
        report["smells"] = smell_report.to_dict()
        self._emit_event({
            "phase": "smells",
            "gate": "smells",
            "verdict": "fail" if smell_report.introduced else "pass",
            "elapsed_ms": 0,
            "details": {"new_smells": len(smell_report.introduced)},
        })

        # ── 5.5 Static Gate: Mock-Shadow Detection ──
        from gittool.analysis.mock_detector import detect_mock_shadows
        mock_shadow_reports = []
        for m_mod, m_quals in effective_targets.items():
            for m_qual in m_quals:
                m_rep = detect_mock_shadows(cand_model, m_mod, m_qual)
                if m_rep.is_mock_shadowed:
                    mock_shadow_reports.append(m_rep.to_dict())
                    if m_rep.warning:
                        report["math_integrity"]["unverified_reasons"].append(m_rep.warning)

        if mock_shadow_reports:
            report["mock_shadows"] = mock_shadow_reports
            req_unmocked = False
            if self.intent_contract:
                if hasattr(self.intent_contract, "require_unmocked"):
                    req_unmocked = bool(self.intent_contract.require_unmocked)
                elif isinstance(self.intent_contract, dict):
                    req_unmocked = bool(self.intent_contract.get("require_unmocked", False))
            if req_unmocked:
                report["new_test_failures"].append(
                    "MOCK_SHADOW_VIOLATION: Target functions are mock-shadowed in tests, violating require_unmocked contract"
                )

        self._emit_event({
            "phase": "mock_shadow",
            "gate": "mock_shadow",
            "verdict": "fail" if mock_shadow_reports else "pass",
            "elapsed_ms": 0,
            "details": {"mock_shadows": len(mock_shadow_reports)},
        })

        # ── 5.6 Static Gate: Symbolic Path & Branch Equivalence ──
        from gittool.analysis.symbolic_paths import diff_symbolic_paths
        symbolic_diffs = []
        for s_mod, s_quals in effective_targets.items():
            s_rel = cand_model.rel_of_module(s_mod) or f"{s_mod.replace('.', '/')}.py"
            cand_p = os.path.join(project, s_rel)
            snap_p = os.path.join(snap, s_rel)
            if os.path.exists(cand_p) and os.path.exists(snap_p):
                cand_code = Path(cand_p).read_text(encoding="utf-8")
                snap_code = Path(snap_p).read_text(encoding="utf-8")
                for s_qual in s_quals:
                    s_res = diff_symbolic_paths(snap_code, cand_code, s_mod, s_qual)
                    if s_res.get("verdict") == "DIVERGENT":
                        symbolic_diffs.append(s_res)
        if symbolic_diffs:
            report["symbolic_path_divergences"] = symbolic_diffs
            if getattr(self, "intent", "refactor") == "refactor":
                for sd in symbolic_diffs:
                    for div in sd.get("divergences", []):
                        report["math_integrity"]["diverging"].append({
                            "function": f"{sd['module']}:{sd['qualname']}",
                            "kind": "SYMBOLIC_BRANCH_DIVERGENCE",
                            "condition_path": " && ".join(div["condition_path"]),
                            "baseline": div["baseline_outcome"],
                            "candidate": div["candidate_outcome"],
                            "max_ulp": 999999,
                            "prescription": f"Symbolic AST branch altered on condition '{' && '.join(div['condition_path'])}'. Candidate changed outcome from {div['baseline_outcome']} to {div['candidate_outcome']}",
                        })
                report["math_integrity"]["verdict"] = "FAIL"
        if report.get("static_errors") or report["broken_callers"] or smoke_failures or (
            report.get("conventions", {}).get("verdict") == "FAIL"
        ) or report.get("new_test_failures"):
            self._ensure_candidate_analysis_current(candidate_tree_hash)
            self._finalize_report(report, failed=True)
            return report

        self._emit_event({
            "phase": "symbolic_paths",
            "gate": "symbolic_paths",
            "verdict": "fail" if symbolic_diffs else "pass",
            "elapsed_ms": 0,
            "details": {"divergences": len(symbolic_diffs)},
        })

        # ── 6. Dynamic Pipeline: Harvest → Replay → Compare ──
        plan_json = json.dumps(effective_targets)
        has_harvest_targets = bool(effective_targets)

        with tempfile.TemporaryDirectory(prefix="gittool_verify_") as tmpd:
            harvest_out = os.path.join(tmpd, "harvest.jsonl")
            replay_out = os.path.join(tmpd, "replay.jsonl")

            test_runner = self._find_test_runner(snap, targets=effective_targets, model=base_model)
            # Ensure git environment, shared libraries, and calibration fixtures are accessible in snap
            git_link = os.path.join(snap, ".git")
            if not os.path.exists(git_link):
                try:
                    real_git = subprocess.check_output(
                        ["git", "rev-parse", "--git-dir"],
                        cwd=project,
                        text=True,
                        stderr=subprocess.DEVNULL,
                    ).strip()
                    if real_git and os.path.exists(os.path.join(project, real_git)):
                        os.symlink(os.path.abspath(os.path.join(project, real_git)), git_link)
                except (subprocess.CalledProcessError, OSError) as err:
                    git_link = None
            for so_candidate in (
                os.path.join("src", "math", "c_kernel", "libqueue_gate.so"),
                os.path.join("desk", "src", "math", "c_kernel", "libqueue_gate.so"),
            ):
                so_src = os.path.join(project, so_candidate)
                if os.path.exists(so_src):
                    for dst_sub in ("src", os.path.join("desk", "src")):
                        so_dst = os.path.join(snap, dst_sub, "math", "c_kernel", "libqueue_gate.so")
                        if not os.path.exists(so_dst):
                            try:
                                os.makedirs(os.path.dirname(so_dst), exist_ok=True)
                                shutil.copy2(so_src, so_dst)
                            except OSError as err:
                                so_dst = None
                    break
            for c_src in (os.path.join(project, "data", "calibration"), os.path.join(project, "desk", "data", "calibration")):
                if os.path.exists(c_src):
                    for c_dst in (os.path.join(snap, "data", "calibration"), os.path.join(snap, "desk", "data", "calibration")):
                        if not os.path.exists(c_dst):
                            try:
                                shutil.copytree(c_src, c_dst, dirs_exist_ok=True)
                            except OSError as err:
                                logger.debug("Snapshot calib copy skipped: %s", err)
                    break

            for data_file in ("instruments.json", "universe.json"):
                for src_dir in (os.path.join(project, "data"), os.path.join(project, "desk", "data")):
                    f_src = os.path.join(src_dir, data_file)
                    if os.path.exists(f_src):
                        for dst_dir in (os.path.join(snap, "data"), os.path.join(snap, "desk", "data")):
                            f_dst = os.path.join(dst_dir, data_file)
                            if not os.path.exists(f_dst):
                                try:
                                    os.makedirs(dst_dir, exist_ok=True)
                                    os.symlink(os.path.abspath(f_src), f_dst)
                                except OSError as err:
                                    logger.debug("Snapshot data link skipped: %s", err)
                        break
            # Universal SQLite database discovery (manifest configured or common project db dirs)
            db_src = None
            try:
                from gittool.manifest import load_project_manifest
                manifest = load_project_manifest(project)
                cfg_db = manifest.raw_config.get("data_check", {}).get("database_path")
                if cfg_db and os.path.exists(os.path.join(project, cfg_db)):
                    db_src = os.path.join(project, cfg_db)
            except (OSError, ImportError, AttributeError, KeyError) as err:
                logger.debug("Manifest database lookup failed: %s", err)
            if not db_src:
                for db_dir in ("database", "databases", "db", ""):
                    target_dir = os.path.join(project, "data", db_dir) if db_dir else os.path.join(project, "data")
                    if os.path.isdir(target_dir):
                        for f in os.listdir(target_dir):
                            if f.endswith((".db", ".sqlite3", ".sqlite")):
                                candidate_path = os.path.join(target_dir, f)
                                if os.path.isfile(candidate_path):
                                    db_src = candidate_path
                                    break
                    if db_src:
                        break
            if db_src:
                rel = os.path.relpath(db_src, project)
                db_dst = os.path.join(snap, rel)
                try:
                    os.makedirs(os.path.dirname(db_dst), exist_ok=True)
                    shutil.copy2(db_src, db_dst)
                except OSError as err:
                    logger.debug("Failed copying database to snapshot: %s", err)

            env_src = os.path.join(project, ".env")
            env_dst = os.path.join(snap, ".env")
            if os.path.exists(env_src) and not os.path.exists(env_dst):
                try:
                    os.symlink(os.path.abspath(env_src), env_dst)
                except OSError as err:
                    env_dst = None

            ini_src = os.path.join(project, "pytest.ini")
            ini_dst = os.path.join(snap, "pytest.ini")
            if os.path.exists(ini_src) and not os.path.exists(ini_dst):
                try:
                    shutil.copy2(ini_src, ini_dst)
                except OSError:
                    pass
            suite_dir = os.path.join(snap, "fixtures") if (os.path.isdir(os.path.join(snap, "fixtures")) and test_runner == ["suite:run"]) else None
            harvest_cmd = [
                sys.executable, "-m", "gittool.workers.harvest",
                "--tree", snap,
                "--plan", plan_json,
                "--out", harvest_out,
            ]
            if suite_dir:
                harvest_cmd.extend(["--suite-dir", suite_dir])

            harvest_cmd.extend(["--"] + test_runner)

            extra_base = list(base_model.import_roots)
            if os.path.isdir(os.path.join(snap, "desk")):
                extra_base.append(os.path.join(snap, "desk"))
            harvest_env = child_env(pythonpath_extra=extra_base)
            harvest_env.setdefault("TRADING_MODE", "PAPER")
            harvest_env.setdefault("_SMART_TRADING_NO_DOTENV", "1")
            harvest_env.setdefault("_SCALPING_NO_DOTENV", "1")

            extra_cand = list(cand_model.import_roots)
            if os.path.isdir(os.path.join(project, "desk")):
                extra_cand.append(os.path.join(project, "desk"))
            replay_env = child_env(pythonpath_extra=extra_cand)
            replay_env.setdefault("TRADING_MODE", "PAPER")
            replay_env.setdefault("_SMART_TRADING_NO_DOTENV", "1")
            replay_env.setdefault("_SCALPING_NO_DOTENV", "1")

            # Replay is behavioral evidence and does not require the optional
            # CPython ``sys.monitoring`` coverage gate.  ``with_monitoring_available``
            # disables coverage on Python < 3.12; coupling replay to that flag
            # silently downgraded a successful harvest/replay run to TESTED (or
            # STATIC) on those interpreters.  Keep the two gates independent:
            # target calls are replayed whenever targets exist, while the
            # coverage setting only controls coverage-specific work.
            if has_harvest_targets:
                try:
                    subprocess.run(harvest_cmd, check=True, capture_output=True, text=True,
                                   env=harvest_env, cwd=snap, timeout=self.config.harvest_timeout_s)
                except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
                    err_msg = getattr(e, "stderr", "") or getattr(e, "stdout", "") or str(e)
                    if isinstance(err_msg, bytes):
                        err_msg = err_msg.decode("utf-8", errors="replace")
                    report["math_integrity"]["verdict"] = "UNVERIFIED"
                    report["math_integrity"]["unverified_reasons"].append(
                        f"harvest failed: {err_msg[:400]}"
                    )
                    self._ensure_candidate_analysis_current(candidate_tree_hash)
                    self._finalize_report(report, failed=True)
                    return report

                if os.path.exists(harvest_out) and os.path.getsize(harvest_out) > 0:
                    replay_cmd = [
                        sys.executable, "-m", "gittool.workers.replay",
                        "--tree", project,
                        "--in", harvest_out,
                        "--out", replay_out,
                    ]
                    if suite_dir:
                        replay_cmd.extend(["--suite-dir", suite_dir])
                    try:
                        subprocess.run(replay_cmd, check=True, capture_output=True, text=True,
                                       env=replay_env, cwd=project, timeout=self.config.replay_timeout_s)
                    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
                        err_msg = getattr(e, "stderr", "") or getattr(e, "stdout", "") or str(e)
                        if isinstance(err_msg, bytes):
                            err_msg = err_msg.decode("utf-8", errors="replace")
                        report["math_integrity"]["verdict"] = "UNVERIFIED"
                        report["math_integrity"]["unverified_reasons"].append(
                            f"replay failed: {err_msg[:400]}"
                        )
                        self._ensure_candidate_analysis_current(candidate_tree_hash)
                        self._finalize_report(report, failed=True)
                        return report

                    from gittool.gates.compare import compare
                    with open(harvest_out) as f:
                        base_records = [json.loads(line) for line in f]
                    with open(replay_out) as f:
                        cand_records = [json.loads(line) for line in f]

                    comp = compare(base_records, cand_records, policy)
                    # Merge dynamic divergences with any prior symbolic divergences
                    existing_diverging = report["math_integrity"].get("diverging", [])
                    dynamic_diverging = comp.get("diverging", [])
                    report["math_integrity"]["diverging"] = existing_diverging + dynamic_diverging
                    # Verdict is FAIL if either gate failed
                    if existing_diverging or comp["verdict"] == "FAIL":
                        report["math_integrity"]["verdict"] = "FAIL"
                    else:
                        report["math_integrity"]["verdict"] = comp["verdict"]
                        report["evidence_level"] = "REPLAYED"
                    if comp.get("unverified"):
                        report["math_integrity"]["unverified_reasons"].extend(comp["unverified"])

                    # Enrich divergences with AST diagnostics
                    from gittool.analysis.diagnostics import diagnose_function_divergence
                    diagnostics_list = []
                    for div in report["math_integrity"]["diverging"]:
                        fn = div.get("function", "")
                        mod_name, qual = fn.split(":", 1) if ":" in fn else (fn, "")
                        rel_path = cand_model.rel_of_module(mod_name) or f"{mod_name.replace('.', '/')}.py"
                        cand_file = os.path.join(project, rel_path)
                        snap_file = os.path.join(snap, rel_path)
                        cand_src = open(cand_file, encoding="utf-8").read() if os.path.exists(cand_file) else ""
                        snap_src = open(snap_file, encoding="utf-8").read() if os.path.exists(snap_file) else None
                        d_info = diagnose_function_divergence(rel_path, qual, cand_src, snap_src, div)
                        diagnostics_list.append(d_info)
                        if d_info.get("remedy"):
                            div["prescription"] = d_info["remedy"]
                    report["diagnostics"] = diagnostics_list
                else:
                    if (self.targets or effective_targets) and getattr(self, "intent", "refactor") not in ("new_feature", "behavior_change", "feature_purge", "algo_evolve"):
                        report["math_integrity"]["verdict"] = "UNVERIFIED"
                        report["math_integrity"]["unverified_reasons"].append("harvest produced no records for targets (test suite did not execute them)")
            else:
                domain_touched = any(not (m.startswith("tests.") or m.startswith("gittool.")) for m in effective_targets)
                if not has_harvest_targets and domain_touched and getattr(self, "intent", "refactor") not in ("new_feature", "behavior_change", "feature_purge", "algo_evolve"):
                    report["math_integrity"]["verdict"] = "UNVERIFIED"
                    report["math_integrity"]["unverified_reasons"].append("no callable targets detected in diff for modified domain modules")
                elif not has_harvest_targets and not domain_touched:
                    report["math_integrity"]["verdict"] = "PASS"

        # ── 7. Run Existing Test Suite (New-Failure Delta) ──
        if self.config.test_delta_enabled:
            test_failures = self._run_tests(project, cand_model.import_roots)
            baseline_failures = self._run_tests(snap, base_model.import_roots)
            new_failures = [f for f in test_failures if f not in baseline_failures]
            report["new_test_failures"].extend(new_failures)
            if (
                os.path.isdir(os.path.join(project, "tests"))
                and not new_failures
                and report["math_integrity"]["verdict"] == "PASS"
                and report["evidence_level"] == "STATIC"
            ):
                report["evidence_level"] = "TESTED"

        # ── 7.5 Intent Contract Evaluation ──
        from gittool.intent import evaluate_intent_gates
        contract = getattr(self, "intent_contract", None)
        if contract:
            if not contract.target_symbols and effective_targets and getattr(contract, "intent", "") in ("algo_evolve", "behavior_change", "new_feature"):
                for m, qs in effective_targets.items():
                    for q in qs:
                        contract.target_symbols.append(f"{m}:{q}")
            intent_res = evaluate_intent_gates(contract, report["math_integrity"], report.get("broken_callers", []))
            report["intent_evaluation"] = intent_res
            report["math_integrity"]["verdict"] = intent_res["effective_verdict"]
            if intent_res["effective_verdict"] == "PASS":
                report["evidence_level"] = "REPLAYED"

        # ── 8. Final Verdict Consolidation ──
        math_fail = report["math_integrity"]["verdict"] == "FAIL"
        has_new_failures = len(report["new_test_failures"]) > 0
        is_unverified = (
            report["math_integrity"]["verdict"] == "UNVERIFIED"
            and bool(self.targets)
            and getattr(self, "intent", "refactor") not in ("new_feature", "behavior_change", "feature_purge", "algo_evolve")
        )

        if math_fail or has_new_failures or is_unverified:
            culprits = set()
            for b in report.get("broken_callers", []):
                culprits.add(getattr(b, "file", str(b)))
            for d in report.get("diagnostics", []):
                if d.get("file"):
                    culprits.add(d["file"])
            report["culprit_files"] = sorted(culprits)
            self._ensure_candidate_analysis_current(candidate_tree_hash)
            self._finalize_report(report, failed=True)
        else:
            self._ensure_candidate_analysis_current(candidate_tree_hash)
            self._finalize_report(report, failed=False)

        self._emit_event({
            "phase": "complete",
            "gate": "verify",
            "verdict": "pass" if not (math_fail or has_new_failures or is_unverified) else "fail",
            "elapsed_ms": 0,
            "details": {
                "broken_callers": len(report.get("broken_callers", [])),
                "new_failures": len(report.get("new_test_failures", [])),
                "sound": report.get("sound", True),
            },
        })

        report["trust"] = classify_trust(
            report,
            allow_unverified=self.config.allow_unverified,
            trust_mode=self.config.trust_mode,
            minimum_trust=self.config.minimum_trust,
        )
        self.last_report = report
        return report

    def _find_test_runner(
        self,
        tree: str,
        targets: dict[str, list[str]] | None = None,
        model: ProjectModel | None = None,
    ) -> list[str]:
        """Intelligently route test runner based on target modules and call graph."""
        # 1. If specific targets are provided, find test files that import or call them, or synthesize probes!
        if targets and model:
            matching_test_files: list[str] = []
            target_mods = set(targets.keys())
            from gittool.analysis.project import is_test_file
            for rel, idx in model.indexes.items():
                if not is_test_file(rel):
                    continue
                imported = set(idx.import_targets())
                if any(t_mod in imported or any(imp.startswith(t_mod + ".") for imp in imported) for t_mod in target_mods):
                    matching_test_files.append(os.path.join(tree, rel))
                else:
                    abs_p = model.files.get(rel)
                    if abs_p and os.path.exists(abs_p):
                        try:
                            content = Path(abs_p).read_text(encoding="utf-8")
                            for t in target_mods:
                                parts = t.split(".")
                                submod = ".".join(parts[-2:]) if len(parts) >= 2 else t
                                if t in content or submod in content:
                                    matching_test_files.append(os.path.join(tree, rel))
                                    break
                        except Exception:
                            pass

            if matching_test_files:
                unique_tests = sorted(set(matching_test_files))
                return ["pytest", *unique_tests, "-q"]

            # If no existing tests match targets, synthesize autonomous boundary probes!
            from gittool.probe.synthesizer import synthesize_probe_for_function
            probe_paths: list[str] = []
            # Keep engine-generated probes outside the candidate tree so their
            # own files cannot invalidate the source analysis being verified.
            probe_out_dir = os.path.join(self.session_dir, "gt_probes")
            for mod, quals in targets.items():
                for qual in quals:
                    probe = synthesize_probe_for_function(model, mod, qual, output_dir=probe_out_dir)
                    if probe and os.path.exists(probe.probe_path):
                        probe_paths.append(probe.probe_path)

            if probe_paths:
                return ["pytest", *sorted(set(probe_paths)), "-q"]

        # 2. Fallbacks if no targets or targets did not match
        invariants = os.path.join(tree, "tests", "invariants")
        if os.path.isdir(invariants):
            return ["pytest", invariants, "-q"]

        tests_dir = os.path.join(tree, "tests")
        if os.path.isdir(tests_dir):
            return ["pytest", tests_dir, "-q"]

        proj_test_dirs = [
            os.path.join(tree, d) for d in ("trader", "desk/tests")
            if os.path.isdir(os.path.join(tree, d))
        ]
        if proj_test_dirs:
            return ["pytest", *proj_test_dirs, "-q"]

        fixtures_suite = os.path.join(tree, "fixtures", "suite.py")
        if os.path.exists(fixtures_suite):
            return ["suite:run"]

        return ["pytest", "-q"]

    def _run_tests(self, tree: str, import_roots: tuple[str, ...] = ()) -> list[str]:
        """Run pytest and return a bounded failure list.

        A runner error or collection failure is itself evidence.  Returning an
        empty list for a subprocess exception would make an unverified tree
        look like a clean baseline, so errors are represented by a stable
        sentinel that participates in candidate-vs-baseline delta comparison.
        """
        tests_dir = os.path.join(tree, "tests")
        if not os.path.isdir(tests_dir):
            return []
        invariants_dir = os.path.join(tests_dir, "invariants")
        if os.path.isdir(invariants_dir):
            target = invariants_dir
        else:
            target = tests_dir

        try:
            extra = list(import_roots) if import_roots else [tree]
            result = subprocess.run(
                [sys.executable, "-m", "pytest", target, "-q", "--tb=no",
                 "--ignore=tests/test_acceptance.py"],
                capture_output=True, text=True,
                env=child_env(pythonpath_extra=extra),
                cwd=tree, timeout=self.config.test_timeout_s,
            )
            if result.returncode == 0:
                return []
            failures = []
            for line in result.stdout.splitlines():
                if "FAILED" in line:
                    failures.append(line.strip())
            if not failures:
                detail = (result.stderr or result.stdout or "pytest failed").strip()
                detail = " ".join(detail.split())[-500:]
                failures.append(f"__GITTOOL_TEST_RUN_ERROR__: {detail}")
            return failures
        except Exception as exc:
            return [f"__GITTOOL_TEST_RUN_ERROR__: {type(exc).__name__}: {exc}"]

    def _finalize_report(self, report: dict, failed: bool):
        if failed:
            fp = digest({"diverging": report["math_integrity"].get("diverging", []),
                         "failures": report.get("new_test_failures", []),
                         "broken_callers": report.get("broken_callers", [])})
            self.failure_fingerprints.append(fp)
            report["state"] = "FAILED"
            self.state = "FAILED"
            report["next_actions"] = ["edit_ack", "abort", "request_override"]

            # Auto-escalate after 3 same fingerprints or budget exhausted
            if self.failure_fingerprints.count(fp) >= 3 or self.verify_budget <= 0:
                report["next_actions"] = ["abort", "request_override"]
                report["auto_escalate"] = "STALLED: same failure 3x or budget exhausted"
        else:
            report["state"] = "VERIFIED"
            self.state = "VERIFIED"
            self.h_verified = report["tree_hash"]
            report["next_actions"] = ["close", "edit_ack", "abort"]

        self.last_report = report
        report["trust"] = classify_trust(
            report,
            allow_unverified=self.config.allow_unverified,
            trust_mode=self.config.trust_mode,
            minimum_trust=self.config.minimum_trust,
        )
        self.ledger.append({"t": "verify_result", "state": self.state,
                            "verdict": report["math_integrity"]["verdict"],
                            "trust": report["trust"]})

    def close(self, expected_hash: str | None = None) -> dict:
        current = self.current_hash()
        if expected_hash and current != expected_hash:
            raise ValueError(
                f"close expected tree {expected_hash[:16]}, now {current[:16]}"
            )
        if self.h_verified and current != self.h_verified:
            raise ValueError(
                f"Tree modified after VERIFIED (was {self.h_verified[:16]}, "
                f"now {current[:16]}). Edit-after-verify blocked."
            )
        # Require sound verification scope before sealing
        last_report = getattr(self, "last_report", None) or {}
        scope = last_report.get("scope") or {}
        if isinstance(scope, dict) and not scope.get("sound", True):
            raise ValueError(
                "Close blocked: verification scope is unsound. "
                "Fix failing gates or run full verify before closing."
            )
        self._transition("close")
        self.ledger.append({"t": "close", "tree_hash": current})
        return {"state": self.state, "tree_hash": current}

    def checkpoint(self, label: str) -> dict:
        """Promote a verified candidate into the active rollback baseline."""
        label = (label or "").strip()
        if not label:
            raise ValueError("checkpoint label must not be empty")
        if len(label) > 160:
            raise ValueError("checkpoint label is too long (maximum 160 characters)")
        current = self.current_hash()
        if self.h_verified is None or current != self.h_verified:
            raise ValueError(
                "checkpoint requires an unchanged VERIFIED tree; run verification again"
            )

        # Capture first.  If the candidate changes or the destination becomes
        # unsafe, the old baseline remains active and no state is promoted.
        destination = os.path.join(
            self.session_dir, f"snapshot_checkpoint_{uuid.uuid4().hex}"
        )
        promoted = TreeSnapshot.capture(
            self.project,
            destination,
            all_files=self.config.snapshot_all_files,
        )
        old_hash = self.h0
        self._transition("checkpoint")
        self.snapshot = promoted
        self.h0 = promoted.tree_hash
        self.h_verified = None
        self.baseline_label = label
        self.last_report = None
        self._analysis_cache.clear()
        self.ledger.append({
            "t": "checkpoint", "label": label, "previous_h0": old_hash,
            "h0": self.h0,
        })
        return {
            **self.status(),
            "checkpoint": {"label": label, "tree_hash": self.h0},
            "message": "Verified candidate promoted to the new rollback baseline.",
        }

    def abort(self, expected_state_hash: str | None = None) -> dict:
        current = self.current_hash()
        if expected_state_hash and current != expected_state_hash:
            raise ValueError(
                f"abort expected tree {expected_state_hash[:16]}, now {current[:16]}"
            )
        # Restore the active baseline, which may be a checkpoint rather than S0.
        restored_hash = self.snapshot.restore(self.project)
        self._analysis_cache.invalidate("candidate", self.project)
        self._transition("abort")
        self.ledger.append({"t": "abort", "baseline": self.baseline_label})
        return {"state": self.state, "tree_hash": restored_hash}

    def request_override(self, claim: dict, scope: dict) -> dict:
        self._transition("request_override")
        self.ledger.append({"t": "request_override", "claim": claim})
        return {
            "state": self.state,
            "action": "yield_to_user",
            "message": "Override requested. Waiting for human approval.",
            "claim": claim,
            "scope": scope,
        }

    def revert_files(self, paths: list[str]) -> dict:
        """Surgically restore specific files from baseline snapshot without wiping other work."""
        before_hash = self.current_hash()
        restored = self.snapshot.restore_files(self.project, paths)
        after_hash = self.current_hash()
        if after_hash != before_hash:
            if self.state in {"FAILED", "REVIEWED", "VERIFIED"}:
                self._transition("edit_ack")
            self.h_verified = None
            self.last_report = None
            self._analysis_cache.invalidate("candidate", self.project)
        self.ledger.append({
            "t": "revert_files",
            "restored_files": restored,
            "before_tree_hash": before_hash,
            "after_tree_hash": after_hash,
        })
        return {"state": self.state, "restored_files": restored, "tree_hash": after_hash}


class Engine:
    """Manages sessions. One session at a time."""

    def __init__(self, project: str):
        self.project = os.path.abspath(project)
        self.session: Session | None = None
        self._analysis_cache = _AnalysisCache()
        self.event_callback: Any = None

    def export_session(self) -> dict | None:
        """Return serializable state for the CLI process boundary."""
        return self.session.to_cli_state() if self.session is not None else None

    def restore_session(self, state: dict) -> None:
        """Restore one persisted CLI session after validating its project binding."""
        if self.session is not None:
            raise ValueError("an engine session is already active")
        self.session = Session.from_cli_state(state, self.project)
        self._analysis_cache.clear()

    def _has_active_session(self) -> bool:
        return self.session is not None and self.session.state not in ("CLOSED", "ABORTED")

    def _emit_event(self, event: dict) -> None:
        """Emit a progress event to the registered callback (if any)."""
        if self.event_callback:
            try:
                self.event_callback(event)
            except Exception:
                pass

    def _candidate_analysis(
        self,
        root: str | None = None,
        *,
        with_graph: bool = False,
    ) -> tuple[ProjectModel, CallGraph | None, str]:
        """Return candidate analysis from the active session or idle cache."""
        root = os.path.abspath(root if root is not None else self.project)
        if root == self.project and self._has_active_session():
            return self.session._analysis("candidate", with_graph=with_graph)

        all_files = load_config(root).snapshot_all_files if root == self.project else True
        tree_hash = _tree_hash(root, all_files=all_files)
        self._analysis_cache.observe("candidate", root, tree_hash)
        model = self._analysis_cache.model("candidate", root, tree_hash)
        graph = (
            self._analysis_cache.graph("candidate", root, tree_hash, model)
            if with_graph
            else None
        )
        current = _tree_hash(root, all_files=all_files)
        if current != tree_hash:
            self._analysis_cache.invalidate("candidate", root)
            raise SnapshotError(
                "project changed during AST analysis "
                f"(was {tree_hash}, now {current}); retry the query"
            )
        return model, graph, tree_hash

    def _ensure_candidate_analysis_current(self, root: str, expected_hash: str) -> str:
        """Fail closed if a read-only query observed a later tree edit."""
        root = os.path.abspath(root)
        if root == self.project and self._has_active_session():
            return self.session._ensure_candidate_analysis_current(expected_hash)

        all_files = load_config(root).snapshot_all_files if root == self.project else True
        current = _tree_hash(root, all_files=all_files)
        self._analysis_cache.observe("candidate", root, current)
        if current != expected_hash:
            self._analysis_cache.invalidate("candidate", root)
            raise SnapshotError(
                "project changed during AST analysis "
                f"(was {expected_hash}, now {current}); retry the query"
            )
        return current

    def _observe_candidate_tree(self, root: str) -> str:
        """Refresh candidate-cache identity after a query with side effects."""
        root = os.path.abspath(root)
        if root == self.project and self._has_active_session():
            return self.session.current_hash()

        all_files = load_config(root).snapshot_all_files if root == self.project else True
        current = _tree_hash(root, all_files=all_files)
        self._analysis_cache.observe("candidate", root, current)
        return current

    async def call(self, name: str, **kw) -> dict:
        """Dispatch a tool call to the engine."""

        if name == "begin":
            return self._begin(**kw)
        if name == "status":
            return self._status()
        if name == "resume":
            return self._resume(takeover=kw.get("takeover", False))
        if name == "guard":
            if self.session is None:
                return {"error": {"code": "NO_SESSION", "message": "No active session. Call begin first."}}
            return self.session.guard()
        if name == "audit_health":
            from gittool.analysis.health import audit_project_health
            target_root = kw.get("root") or self.project
            root = os.path.abspath(target_root)
            model, _, tree_hash = self._candidate_analysis(root)
            result = audit_project_health(root, model=model).to_dict()
            self._ensure_candidate_analysis_current(root, tree_hash)
            return result
        if name == "synthesize_probe":
            from gittool.probe.synthesizer import synthesize_probe_for_function
            model, _, _ = self._candidate_analysis()
            probe = synthesize_probe_for_function(model, kw.get("module", ""), kw.get("qualname", ""))
            if probe:
                self._observe_candidate_tree(self.project)
                return probe.to_dict()
        if name == "audit_symbolic_paths":
            from gittool.analysis.symbolic_paths import analyze_symbolic_paths
            model, _, tree_hash = self._candidate_analysis()
            mod = kw.get("module", "")
            qual = kw.get("qualname", "")
            rel = model.rel_of_module(mod) or f"{mod.replace('.', '/')}.py"
            p = os.path.join(self.project, rel)
            if not os.path.exists(p):
                return {"error": {"code": "FILE_NOT_FOUND", "message": f"Module {mod} not found at {rel}"}}
            code = Path(p).read_text(encoding="utf-8")
            prof = analyze_symbolic_paths(code, mod, qual)
            if not prof:
                return {"error": {"code": "SYMBOL_NOT_FOUND", "message": f"Could not analyze {mod}:{qual}"}}
            self._ensure_candidate_analysis_current(self.project, tree_hash)
            return prof.to_dict()

        if name == "diff_symbolic_paths":
            from gittool.analysis.symbolic_paths import diff_symbolic_paths
            if self.session is None:
                return {"error": {"code": "NO_SESSION", "message": "diff_symbolic_paths requires an active session to compare baseline snapshot with candidate."}}
            mod = kw.get("module", "")
            qual = kw.get("qualname", "")
            cand_model, _, tree_hash = self._candidate_analysis()
            rel = cand_model.rel_of_module(mod) or f"{mod.replace('.', '/')}.py"
            cand_p = os.path.join(self.project, rel)
            snap_p = os.path.join(self.session.snapshot.path, rel)
            if not os.path.exists(cand_p) or not os.path.exists(snap_p):
                return {"error": {"code": "FILE_NOT_FOUND", "message": f"Module {mod} not found in candidate or baseline"}}
            cand_code = Path(cand_p).read_text(encoding="utf-8")
            snap_code = Path(snap_p).read_text(encoding="utf-8")
            result = diff_symbolic_paths(snap_code, cand_code, mod, qual)
            self._ensure_candidate_analysis_current(self.project, tree_hash)
            return result

        if name == "audit_mutants":
            from gittool.analysis.mutation import generate_mutants
            model, _, tree_hash = self._candidate_analysis()
            mod = kw.get("module", "")
            qual = kw.get("qualname", "")
            rel = model.rel_of_module(mod) or f"{mod.replace('.', '/')}.py"
            p = os.path.join(self.project, rel)
            if not os.path.exists(p):
                return {"error": {"code": "FILE_NOT_FOUND", "message": f"Module {mod} not found at {rel}"}}
            code = Path(p).read_text(encoding="utf-8")
            mutants = generate_mutants(code, qual, max_mutants=kw.get("max_mutants", 5))
            self._ensure_candidate_analysis_current(self.project, tree_hash)
            return {"module": mod, "qualname": qual, "mutants_count": len(mutants), "mutants": [m.to_dict() for m in mutants]}

        if name == "inspect_symbol":
            if self._has_active_session():
                return self.session.inspect_symbol(kw.get("module", ""), kw.get("qualname", ""))
            raw_mod = kw.get("module", "")
            mod = raw_mod.replace("/", ".").replace("\\", ".")
            if mod.endswith(".py"):
                mod = mod[:-3]
            mod = mod.strip(".")
            qual = kw.get("qualname", "")
            model, graph, tree_hash = self._candidate_analysis(with_graph=True)
            info = model.defs_for_module(mod).get(qual)
            rel_path = model.rel_of_module(mod)
            if rel_path is None or info is None:
                return {"error": {"code": "SYMBOL_NOT_FOUND", "module": raw_mod, "qualname": qual, "message": f"symbol not found: {raw_mod}:{qual}"}}
            assert graph is not None
            incoming = [
                {"module": e.caller_module, "qualname": e.caller, "file": model.rel_of_module(e.caller_module), "line": e.lineno}
                for e in graph.edges if e.target_module == mod and e.target == qual
            ]
            outgoing = [
                {"module": e.target_module, "qualname": e.target, "file": model.rel_of_module(e.target_module), "line": e.lineno}
                for e in graph.edges if e.caller_module == mod and e.caller == qual
            ]
            unresolved = [
                {"module": i.module, "qualname": i.caller, "callee": i.callee, "line": i.lineno, "kind": i.kind}
                for i in graph.relevant_blind_spots() if i.module == mod and (i.caller == qual or i.caller.startswith(qual + "."))
            ]
            local_edges = [e for e in graph.edges if e.caller_module == mod and (e.caller == qual or e.caller.startswith(qual + "."))]
            local_unresolved = [i for i in graph.unresolved if i.module == mod and (i.caller == qual or i.caller.startswith(qual + "."))]
            local_total = len(local_edges) + len(local_unresolved)
            local_ratio = len(unresolved) / local_total if local_total else 0.0
            tree_hash = self._ensure_candidate_analysis_current(self.project, tree_hash)
            return {
                "state": "IDLE",
                "tree_hash": tree_hash,
                "module": mod,
                "qualname": qual,
                "definition": info.to_dict(),
                "incoming_callers": incoming,
                "outgoing_calls": outgoing,
                "blind_spots": unresolved,
                "blind_spot_ratio": local_ratio,
                "project_blind_spot_ratio": graph.blind_spot_ratio(),
            }

        # All other calls require an active session
        if self.session is None or self.session.state in ("CLOSED", "ABORTED"):
            if name == "verify_start":
                begin_res = self._begin()
                if "error" in begin_res:
                    return begin_res
                self.session.edit_ack()
                self.session.review()
            else:
                return {"error": {"code": "NO_SESSION", "message": "No active session. Call begin first."}}

        try:
            if name == "edit_ack":
                return self.session.edit_ack()
            elif name == "review":
                return self.session.review()
            elif name == "inspect_symbol":
                return self.session.inspect_symbol(
                    kw.get("module", ""), kw.get("qualname", "")
                )
            elif name == "verify_start":
                if self.session.state in ("FAILED", "VERIFIED", "REJECTED"):
                    self.session.edit_ack()
                    self.session.review()
                elif self.session.state == "EDITING":
                    self.session.review()
                elif self.session.state == "BEGUN":
                    self.session.edit_ack()
                    self.session.review()
                elif self.session.state == "VERIFYING":
                    return {"run_id": getattr(self.session, "run_id", "active"), "state": self.session.state}
                return self.session.verify_start(kw.get("expected_state_hash") or None)
            elif name == "verify_result":
                return self.session.verify_execute(kw.get("run_id") or None)
            elif name == "checkpoint":
                return self.session.checkpoint(kw.get("label", ""))
            elif name == "close":
                result = self.session.close(kw.get("expected_hash"))
                self.session = None  # Session done
                self._analysis_cache.clear()
                return result
            elif name == "abort":
                result = self.session.abort(kw.get("expected_state_hash") or None)
                self.session = None  # Session done
                self._analysis_cache.clear()
                return result
            elif name == "request_override":
                return self.session.request_override(
                    kw.get("claim", {}), kw.get("scope", {}))
            elif name == "revert_files":
                return self.session.revert_files(kw.get("paths", []))
            else:
                return {"error": {"code": "UNKNOWN_TOOL", "message": f"Unknown tool: {name}"}}
        except IllegalTransition as e:
            return {"error": {
                "code": "ILLEGAL_TRANSITION",
                "state": self.session.state,
                "allowed": allowed(self.session.state),
                "message": str(e),
            }}
        except SymbolNotFound as e:
            return {"error": {
                "code": "SYMBOL_NOT_FOUND",
                "module": e.module,
                "qualname": e.qualname,
                "message": str(e),
            }}
        except SnapshotError as e:
            return {"error": {"code": "SNAPSHOT_ERROR", "message": str(e)}}
        except ValueError as e:
            return {"error": {"code": "VALIDATION_ERROR", "message": str(e)}}

    def _begin(self, intent: str = "refactor", targets: dict | None = None, **kw) -> dict:
        if self.session is not None and self.session.state not in ("CLOSED", "ABORTED"):
            return {"error": {"code": "SESSION_ACTIVE",
                              "message": f"Session already active in state {self.session.state}. Abort or close first.",
                              "allowed": allowed(self.session.state)}}

        targets = targets or {}
        try:
            self.session = Session(self.project, intent, targets, intent_contract=kw.get("intent_contract"),
                                   event_callback=self._emit_event)
        except SnapshotError as exc:
            return {"error": {"code": "SNAPSHOT_ERROR", "message": str(exc)}}
        self._analysis_cache.clear()
        # Persist session to the session store for crash recovery
        try:
            from gittool.session_store import create_session_dir, write_session_state, append_event
            sess = self.session
            sid = f"s_{sess.h0[:12]}"
            create_session_dir(self.project, sid)
            write_session_state(self.project, sid, sess.to_cli_state())
            append_event(self.project, sid, {"t": "begin", "state": sess.state, "ts": time.time()})
        except Exception:
            pass
        return self.session.status()

    def _status(self) -> dict:
        if self.session is None:
            return {"state": "IDLE", "message": "No active session."}
        return self.session.status()

    def _resume(self, takeover: bool = False) -> dict:
        """Resume a persisted session from .gittool/cli-session.json or session store.

        Detects working-tree drift against the last recorded tree hash.
        If drift is detected and takeover is False, returns E_DRIFT_DETECTED
        with drifted_files so the agent can run edit-ack before continuing.
        """
        cli_state_path = os.path.join(self.project, ".gittool", "cli-session.json")
        state = None
        if os.path.exists(cli_state_path):
            import json as _json
            try:
                with open(cli_state_path, "r", encoding="utf-8") as f:
                    state = _json.load(f)
            except (OSError, _json.JSONDecodeError):
                state = None

        # Fallback: check session store for any recoverable session
        if state is None:
            try:
                from gittool.session_store import list_sessions, read_session_state as _read_store_state
                sessions = list_sessions(self.project)
                # Find the most recent non-closed/non-aborted session
                for s in sessions:
                    if s.get("state") not in ("CLOSED", "ABORTED"):
                        state = _read_store_state(self.project, s["session_id"])
                        if state:
                            break
            except Exception:
                pass

        if state is None:
            return {"error": {"code": "E_NO_SESSION", "message": "No persisted session found. Call begin first."}}

        try:
            self.session = Session.from_cli_state(state, self.project)
        except SnapshotError as exc:
            return {"error": {"code": "E_STALE_SESSION", "message": str(exc)}}

        # Drift detection: compare working tree hash with last recorded
        current = self.session.current_hash()
        recorded = self.session.h0
        drifted_files: list[str] = []
        if current != recorded:
            try:
                out = subprocess.check_output(
                    ["git", "-C", self.project, "diff-tree", "-r", "--name-only", "--no-commit-id", recorded, current],
                    text=True, stderr=subprocess.DEVNULL,
                )
                drifted_files = [l.strip() for l in out.splitlines() if l.strip()]
            except (subprocess.SubprocessError, OSError):
                drifted_files = []

        if drifted_files and not takeover:
            self._log_event("resume_drift", {"drifted_files": drifted_files})
            return {
                "error": {
                    "code": "E_DRIFT_DETECTED",
                    "message": f"Working tree drifted: {len(drifted_files)} file(s) modified without edit_ack",
                    "drifted_files": drifted_files,
                    "retryable": True,
                    "hint": "Run 'gittool edit-ack' to record touched files, or 'gittool resume --takeover' to force resume.",
                }
            }

        self._log_event("resume", {"takeover": takeover, "drifted": len(drifted_files) > 0})
        return {
            **self.session.status(),
            "resumed": True,
            "drifted": len(drifted_files) > 0,
            "drifted_files": drifted_files,
            "events": self.session.events,
        }
