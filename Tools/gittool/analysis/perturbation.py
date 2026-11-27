"""Dynamic execution perturbation tracer using Python 3.12 sys.monitoring (PEP 669)."""

from __future__ import annotations

import math
import os
import sys
from types import CodeType
from typing import Any, Dict, List, Optional, Set, Tuple

# sys.monitoring is a namespace inside sys in Python 3.12+, not a standalone
# module.  Importing gittool must remain possible on Python 3.11, where the
# optional low-overhead backend is unavailable.
mon = getattr(sys, "monitoring", None)
TOOL_ID = mon.PROFILER_ID if mon is not None else None


class DynamicPerturbationTracer:
    """Low-overhead execution tracer using PEP 669 sys.monitoring with inline bytecode patching."""

    def __init__(self, target_repo_prefix: str) -> None:
        self.repo_prefix = os.path.realpath(target_repo_prefix)
        self.touched_modules: Set[str] = set()
        self.swallowed_exceptions: List[Tuple[str, int, str]] = []
        self.module_outputs: Dict[str, List[float]] = {}
        self._last_raised: Optional[BaseException] = None
        self._pending_trace_exceptions: Dict[int, Tuple[str, BaseException]] = {}
        self._previous_trace = None
        self._using_trace_fallback = False

    def _in_repo(self, filename: str) -> bool:
        """Check a path boundary without matching sibling directories."""
        try:
            return os.path.commonpath((self.repo_prefix, os.path.realpath(filename))) == self.repo_prefix
        except (OSError, ValueError) as exc:
            _ = exc
            return False

    def _on_py_start(self, code: CodeType, instruction_offset: int) -> Any:
        filename = code.co_filename
        if not self._in_repo(filename):
            # Zero-overhead inline bytecode disable for stdlib / site-packages
            return mon.DISABLE
        return None

    def _on_py_return(self, code: CodeType, instruction_offset: int, retval: object) -> Any:
        filename = code.co_filename
        if not self._in_repo(filename):
            return mon.DISABLE
        if isinstance(retval, (int, float)):
            key = f"{filename}:{code.co_qualname}"
            self.module_outputs.setdefault(key, []).append(float(retval))
            self.touched_modules.add(filename)
        return None

    def _on_raise(self, code: CodeType, instruction_offset: int, exception: BaseException) -> Any:
        if self._in_repo(code.co_filename):
            self._last_raised = exception
        return None

    def _on_exception_handled(
        self, code: CodeType, instruction_offset: int, exception: BaseException
    ) -> Any:
        if self._in_repo(code.co_filename):
            # Exposes silent exception masking in real time
            self.swallowed_exceptions.append(
                (code.co_filename, instruction_offset, repr(exception))
            )
        return None

    def _trace_fallback(self, frame: Any, event: str, arg: Any) -> Any:
        """Small ``sys.settrace`` fallback for Python versions before 3.12.

        It is intentionally scoped to the repository and only records an
        exception as swallowed once execution continues on another line in
        the same frame.  An exception that leaves the frame is not reported.
        """
        if not self._in_repo(frame.f_code.co_filename):
            return self._trace_fallback

        frame_id = id(frame)
        if event == "exception":
            exc = arg[1] if isinstance(arg, tuple) and len(arg) > 1 else arg
            if isinstance(exc, BaseException):
                self._pending_trace_exceptions[frame_id] = (frame.f_code.co_filename, exc)
                self._last_raised = exc
        elif event == "line":
            pending = self._pending_trace_exceptions.pop(frame_id, None)
            if pending is not None:
                filename, exc = pending
                self.swallowed_exceptions.append((filename, frame.f_lasti, repr(exc)))
        elif event == "return":
            self._pending_trace_exceptions.pop(frame_id, None)
            if isinstance(arg, (int, float)):
                key = f"{frame.f_code.co_filename}:{frame.f_code.co_qualname}"
                self.module_outputs.setdefault(key, []).append(float(arg))
                self.touched_modules.add(frame.f_code.co_filename)
        return self._trace_fallback

    def __enter__(self) -> "DynamicPerturbationTracer":
        if mon is None:
            self._using_trace_fallback = True
            self._previous_trace = sys.gettrace()
            sys.settrace(self._trace_fallback)
            return self

        mon.use_tool_id(TOOL_ID, "gittool_perturbation_engine")
        event_mask = (
            mon.events.PY_START
            | mon.events.PY_RETURN
            | mon.events.RAISE
            | mon.events.EXCEPTION_HANDLED
        )
        mon.register_callback(TOOL_ID, mon.events.PY_START, self._on_py_start)
        mon.register_callback(TOOL_ID, mon.events.PY_RETURN, self._on_py_return)
        mon.register_callback(TOOL_ID, mon.events.RAISE, self._on_raise)
        mon.register_callback(TOOL_ID, mon.events.EXCEPTION_HANDLED, self._on_exception_handled)
        mon.set_events(TOOL_ID, event_mask)
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if self._using_trace_fallback:
            sys.settrace(self._previous_trace)
            self._previous_trace = None
            self._using_trace_fallback = False
            self._pending_trace_exceptions.clear()
            return

        mon.set_events(TOOL_ID, mon.events.NO_EVENTS)
        mon.register_callback(TOOL_ID, mon.events.PY_START, None)
        mon.register_callback(TOOL_ID, mon.events.PY_RETURN, None)
        mon.register_callback(TOOL_ID, mon.events.RAISE, None)
        mon.register_callback(TOOL_ID, mon.events.EXCEPTION_HANDLED, None)
        mon.free_tool_id(TOOL_ID)
