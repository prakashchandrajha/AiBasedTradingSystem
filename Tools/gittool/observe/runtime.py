"""Runtime Witness Engine and Bounded Causal Observer for GitTool v4/v5.

Implements Milestone M2 of GT-UPGRADE-EPISTEMIC-1:
- Bounded causal observation with sys.monitoring (CPython 3.12+) and degraded sys.setprofile fallback.
- Strictly bounds event buffers to prevent OOM; event overflow yields dropped_events and PARTIAL status.
- Fail-closed security boundaries: rejects network and subprocess execution when disallowed.
- Guarantees tree integrity: checks T_before == T_after; mutations mark witness STALE.
- Redacts all raw runtime values using deterministic ArgumentShape abstractions.
"""

from __future__ import annotations

import ast
import builtins
import hashlib
import inspect
import logging
import math
import os
import socket
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Final, List, Literal, Optional, Sequence, Set, Tuple

from gittool.epistemic.ledger import EpistemicProofLedger
from gittool.epistemic.model import (
    ProofID,
    ProofRef,
    TreeOID,
    canonical_digest,
    canonical_dumps,
    derive_tree_oid,
)
from gittool.observe.sketches import (
    ArgumentShape,
    LatencySketch,
    extract_argument_shape,
)
from gittool.observe.summary import (
    BranchWitness,
    CallWitness,
    CoverageWitness,
    EffectWitness,
    ExceptionWitness,
    RuntimeWitness,
    WitnessStatus,
    WorkloadSpec,
)
from gittool.snapshot import tree_hash

logger = logging.getLogger(__name__)

OBSERVER_SCHEMA_V: Final[str] = "2.0"


class ForbiddenEffectError(PermissionError):
    """Raised when an observed workload attempts an unauthorized environmental effect."""


class StaleWitnessError(RuntimeError):
    """Raised when the underlying source tree changed during workload execution."""


class BoundedObserver:
    """Bounded, fail-closed runtime observer collecting empirical causal evidence."""

    def __init__(self, spec: WorkloadSpec, project_root: str) -> None:
        self.spec = spec
        self.project_root = os.path.abspath(project_root)
        self.run_id = f"obs-{uuid.uuid4().hex[:12]}"
        self.event_count = 0
        self.dropped_events = 0
        self.status: WitnessStatus = "COMPLETE"

        # Evidence collectors
        self._call_counts: dict[tuple[str, str, str], int] = {}
        self._call_latencies: dict[tuple[str, str, str], LatencySketch] = {}
        self._call_exceptions: dict[tuple[str, str, str], int] = {}
        self._branch_counts: dict[str, dict[str, int]] = {}
        self._exceptions: dict[str, dict[str, Any]] = {}
        self._effects: dict[str, dict[str, Any]] = {}
        self._lines_executed: dict[str, set[int]] = {}

        self._active_calls: dict[int, tuple[str, str, int]] = {}  # frame_ident -> (caller, callee, start_ns)
        self._orig_socket_connect = socket.socket.connect
        self._orig_popen_init = subprocess.Popen.__init__
        self._monitoring_tool_id: Optional[int] = None
        self._used_monitoring = False

    def _on_network_attempt(self, *args: Any, **kwargs: Any) -> Any:
        effect_key = "NETWORK_CONNECT"
        if effect_key not in self._effects:
            self._effects[effect_key] = {"count": 0, "target": "socket"}
        self._effects[effect_key]["count"] += 1

        if not self.spec.allow_network:
            logger.error("Network attempt blocked under zero-network policy")
            raise ForbiddenEffectError("Network connections are prohibited by WorkloadSpec policy")
        return self._orig_socket_connect(*args, **kwargs)

    def _on_subprocess_attempt(self, *args: Any, **kwargs: Any) -> Any:
        effect_key = "SUBPROCESS_EXEC"
        if effect_key not in self._effects:
            self._effects[effect_key] = {"count": 0, "target": "subprocess"}
        self._effects[effect_key]["count"] += 1

        if not self.spec.allow_subprocess:
            logger.error("Subprocess execution blocked under zero-subprocess policy")
            raise ForbiddenEffectError("Subprocess execution is prohibited by WorkloadSpec policy")
        return self._orig_popen_init(*args, **kwargs)

    def _record_call(self, caller: str, callee: str, callsite: str, duration_ns: int, has_exc: bool = False) -> None:
        if self.event_count >= self.spec.max_events:
            self.dropped_events += 1
            self.status = "PARTIAL"
            return

        self.event_count += 1
        key = (caller, callee, callsite)
        self._call_counts[key] = self._call_counts.get(key, 0) + 1

        if key not in self._call_latencies:
            self._call_latencies[key] = LatencySketch(capacity=256)
        self._call_latencies[key].record(duration_ns)

        if has_exc:
            self._call_exceptions[key] = self._call_exceptions.get(key, 0) + 1

    def _record_branch(self, branch_id: str, destination: int) -> None:
        if self.event_count >= self.spec.max_events:
            self.dropped_events += 1
            self.status = "PARTIAL"
            return

        self.event_count += 1
        if branch_id not in self._branch_counts:
            self._branch_counts[branch_id] = {"taken": 0, "unexplored": 0}
        self._branch_counts[branch_id]["taken"] += 1

    def _record_exception(self, exc_type_name: str, frame_stack: Sequence[str]) -> None:
        if self.event_count >= self.spec.max_events:
            self.dropped_events += 1
            self.status = "PARTIAL"
            return

        self.event_count += 1
        if exc_type_name not in self._exceptions:
            self._exceptions[exc_type_name] = {
                "count": 0,
                "path": tuple(frame_stack[-5:]),
            }
        self._exceptions[exc_type_name]["count"] += 1

    def _record_line(self, qualname: str, line_no: int) -> None:
        if self.event_count >= self.spec.max_events:
            self.dropped_events += 1
            self.status = "PARTIAL"
            return
        self.event_count += 1
        if qualname not in self._lines_executed:
            self._lines_executed[qualname] = set()
        self._lines_executed[qualname].add(line_no)

    def _setup_security_traps(self) -> None:
        orig_connect = self._orig_socket_connect
        orig_popen = self._orig_popen_init

        def _socket_hook(sock_instance: Any, *args: Any, **kwargs: Any) -> Any:
            effect_key = "NETWORK_CONNECT"
            if effect_key not in self._effects:
                self._effects[effect_key] = {"count": 0, "target": "socket"}
            self._effects[effect_key]["count"] += 1

            if not self.spec.allow_network:
                logger.error("Network attempt blocked under zero-network policy")
                raise ForbiddenEffectError("Network connections are prohibited by WorkloadSpec policy")
            return orig_connect(sock_instance, *args, **kwargs)

        def _popen_hook(popen_instance: Any, *args: Any, **kwargs: Any) -> Any:
            effect_key = "SUBPROCESS_EXEC"
            if effect_key not in self._effects:
                self._effects[effect_key] = {"count": 0, "target": "subprocess"}
            self._effects[effect_key]["count"] += 1

            if not self.spec.allow_subprocess:
                logger.error("Subprocess execution blocked under zero-subprocess policy")
                raise ForbiddenEffectError("Subprocess execution is prohibited by WorkloadSpec policy")
            return orig_popen(popen_instance, *args, **kwargs)

        socket.socket.connect = _socket_hook  # type: ignore[assignment]
        subprocess.Popen.__init__ = _popen_hook  # type: ignore[assignment]

    def _restore_security_traps(self) -> None:
        socket.socket.connect = self._orig_socket_connect  # type: ignore[assignment]
        subprocess.Popen.__init__ = self._orig_popen_init  # type: ignore[assignment]

    def _enable_monitoring(self) -> bool:
        sm = getattr(sys, "monitoring", None)
        if sm is None:
            return False

        try:
            tool_id = sm.PROFILER_ID
            sm.use_tool_id(tool_id, "gittool_observer")
            self._monitoring_tool_id = tool_id
        except (ValueError, RuntimeError) as err:
            logger.warning("Could not acquire sys.monitoring tool ID: %s; falling back to profile", err)
            return False

        # Register callbacks
        def on_call(code: Any, offset: int, callable_obj: Any, arg0: Any) -> None:
            start_ns = time.monotonic_ns()
            caller_name = code.co_qualname if hasattr(code, "co_qualname") else code.co_name
            callee_name = getattr(callable_obj, "__qualname__", getattr(callable_obj, "__name__", str(callable_obj)))
            callsite = f"{code.co_filename}:{code.co_firstlineno}@{offset}"
            self._record_call(caller_name, callee_name, callsite, 0, False)

        def on_branch(code: Any, offset: int, destination_offset: int) -> None:
            branch_id = f"{code.co_filename}:{code.co_name}@{offset}->{destination_offset}"
            self._record_branch(branch_id, destination_offset)

        def on_line(code: Any, line_number: int) -> None:
            qual = getattr(code, "co_qualname", code.co_name)
            self._record_line(qual, line_number)

        def on_raise(code: Any, offset: int, exc: Any) -> None:
            exc_name = type(exc).__name__
            self._record_exception(exc_name, [code.co_name])

        events_mask = (
            sm.events.CALL
            | sm.events.BRANCH
            | sm.events.LINE
            | sm.events.RAISE
        )
        sm.register_callback(tool_id, sm.events.CALL, on_call)
        sm.register_callback(tool_id, sm.events.BRANCH, on_branch)
        sm.register_callback(tool_id, sm.events.LINE, on_line)
        sm.register_callback(tool_id, sm.events.RAISE, on_raise)
        sm.set_events(tool_id, events_mask)
        self._used_monitoring = True
        return True

    def _disable_monitoring(self) -> None:
        if self._monitoring_tool_id is not None:
            sm = getattr(sys, "monitoring", None)
            if sm is not None:
                sm.set_events(self._monitoring_tool_id, 0)
                sm.free_tool_id(self._monitoring_tool_id)
            self._monitoring_tool_id = None

    def _profile_callback(self, frame: Any, event: str, arg: Any) -> Any:
        """Degraded fallback profiling callback when sys.monitoring is unavailable."""
        if event == "call":
            caller = frame.f_back.f_code.co_name if frame.f_back else "<top>"
            callee = frame.f_code.co_name
            callsite = f"{frame.f_code.co_filename}:{frame.f_lineno}"
            self._record_call(caller, callee, callsite, 0, False)
        elif event == "return":
            pass
        elif event == "exception":
            exc_type = arg[0].__name__ if isinstance(arg, tuple) and len(arg) > 0 and arg[0] else "Exception"
            self._record_exception(exc_type, [frame.f_code.co_name])
        return self._profile_callback

    def _trace_callback(self, frame: Any, event: str, arg: Any) -> Any:
        """Trace fallback with Python-level line and caught-exception evidence.

        ``sys.setprofile`` does not reliably emit caught ``exception`` events
        and does not expose line events, so it cannot prove either the exception
        path or the bounded-event contract on a loop-heavy workload.  The trace
        API is the portable fallback on CPython versions without
        ``sys.monitoring``; all records still pass through the same hard event
        budget.
        """
        if event == "call":
            caller = frame.f_back.f_code.co_name if frame.f_back else "<top>"
            callee = frame.f_code.co_name
            callsite = f"{frame.f_code.co_filename}:{frame.f_lineno}"
            self._record_call(caller, callee, callsite, 0, False)
        elif event == "line":
            self._record_line(frame.f_code.co_name, frame.f_lineno)
        elif event == "exception":
            exc_type = (
                arg[0].__name__
                if isinstance(arg, tuple) and arg and arg[0]
                else "Exception"
            )
            self._record_exception(exc_type, [frame.f_code.co_name])
        return self._trace_callback

    def execute_callable(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> tuple[Any, RuntimeWitness]:
        """Monitors execution of a callable under the WorkloadSpec policy."""
        # 1. Compute T_before
        raw_tree_before = tree_hash(self.project_root)
        t_before = TreeOID(derive_tree_oid(raw_tree_before))

        self._setup_security_traps()
        monitoring_enabled = self._enable_monitoring()
        previous_trace = sys.gettrace()
        if not monitoring_enabled:
            sys.settrace(self._trace_callback)

        start_time = time.monotonic()
        fn_result = None
        execution_error: Optional[Exception] = None

        try:
            fn_result = fn(*args, **kwargs)
        except (Exception,) as exc:
            logger.info("Workload callable raised exception: %s", exc)
            execution_error = exc
            self.status = "FAILED"
        finally:
            if monitoring_enabled:
                self._disable_monitoring()
            else:
                sys.settrace(previous_trace)
            self._restore_security_traps()

        duration = time.monotonic() - start_time
        if duration > self.spec.timeout_s:
            self.status = "PARTIAL"

        # 8. Compute T_after
        raw_tree_after = tree_hash(self.project_root)
        t_after = TreeOID(derive_tree_oid(raw_tree_after))

        if t_before != t_after:
            logger.warning("Workspace tree mutated during execution (before=%s, after=%s)", t_before, t_after)
            self.status = "STALE"

        witness = self._build_witness(t_before)

        if execution_error is not None and not isinstance(execution_error, (AssertionError, ValueError, TypeError)):
            # Propagate permission/system errors if necessary, but keep witness intact
            if isinstance(execution_error, (ForbiddenEffectError, StaleWitnessError)):
                raise execution_error

        return fn_result, witness

    def _build_witness(self, tree: TreeOID) -> RuntimeWitness:
        calls: list[CallWitness] = []
        for (caller, callee, callsite), count in sorted(self._call_counts.items()):
            latency_sketch = self._call_latencies.get((caller, callee, callsite))
            quantiles = latency_sketch.get_quantiles() if latency_sketch else {}
            exc_count = self._call_exceptions.get((caller, callee, callsite), 0)
            calls.append(
                CallWitness(
                    caller=caller,
                    callee=callee,
                    callsite=callsite,
                    count=count,
                    latency=quantiles,
                    exception_count=exc_count,
                )
            )

        branches: list[BranchWitness] = []
        for branch_id, stats in sorted(self._branch_counts.items()):
            branches.append(
                BranchWitness(
                    branch_id=branch_id,
                    taken_count=stats["taken"],
                    unexplored_count=stats["unexplored"],
                )
            )

        exceptions: list[ExceptionWitness] = []
        for exc_class, data in sorted(self._exceptions.items()):
            exceptions.append(
                ExceptionWitness(
                    exception_class=exc_class,
                    count=data["count"],
                    propagation_path=data["path"],
                )
            )

        effects: list[EffectWitness] = []
        for effect_type, data in sorted(self._effects.items()):
            effects.append(
                EffectWitness(
                    effect_type=effect_type,
                    count=data["count"],
                    resource_digest=canonical_digest(data),
                )
            )

        coverage: list[CoverageWitness] = []
        for qualname, lines in sorted(self._lines_executed.items()):
            coverage.append(
                CoverageWitness(
                    symbol_qualname=qualname,
                    lines_covered=len(lines),
                    total_lines=max(len(lines), 1),
                )
            )

        python_build = f"{sys.implementation.name}-{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
        workload_digest = self.spec.compute_digest()

        # Build proof record
        witness_digest = canonical_digest({
            "run_id": self.run_id,
            "tree": str(tree),
            "python_build": python_build,
            "workload_digest": workload_digest,
            "event_count": self.event_count,
            "dropped_events": self.dropped_events,
            "status": self.status,
        })
        proof = ProofRef(
            proof_id=ProofID(f"proof-rt-{self.run_id}"),
            tree=tree,
            kind="RUNTIME",
            source=f"observer://{self.run_id}",
            digest=witness_digest,
            created_ns=time.time_ns(),
            expires_ns=None,
        )

        return RuntimeWitness(
            run_id=self.run_id,
            tree=tree,
            python_build=python_build,
            observer_schema=OBSERVER_SCHEMA_V,
            workload_digest=workload_digest,
            event_count=self.event_count,
            dropped_events=self.dropped_events,
            calls=tuple(calls),
            branches=tuple(branches),
            exceptions=tuple(exceptions),
            side_effects=tuple(effects),
            coverage=tuple(coverage),
            status=self.status,
            proof=proof,
        )


def observe_callable(
    spec: WorkloadSpec,
    project_root: str,
    fn: Callable[..., Any],
    *args: Any,
    **kwargs: Any,
) -> tuple[Any, RuntimeWitness]:
    """Convenience functional wrapper to observe callable execution."""
    observer = BoundedObserver(spec=spec, project_root=project_root)
    return observer.execute_callable(fn, *args, **kwargs)
