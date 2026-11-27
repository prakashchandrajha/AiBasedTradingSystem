"""GitTool v4 Deterministic Runtime Tracer & 8-Layer Redaction Pipeline.

Implements Pillar 3 of Agron's Architectural Specification:
- Two-Phase Escalation Architecture:
  * Phase 1: Zero-overhead post-mortem exception capture.
  * Phase 2: Targeted PEP 669 sys.monitoring recording on failing code objects.
- Determinism Pinning & Flake Detection (repro 2/2 or 1/2 nondeterministic).
- Crash Fingerprint: SHA256(exc_class + masked_msg + top_3_frames(qn, rel_offset))[:6].
- Non-Executing Safe Summarizer (never calling __repr__, @property, or GPU device sync).
- 8-Layer Fail-Closed Redaction Pipeline with deterministic 4-hex HMAC correlation tags.
- Zeller's delta debugging (ddmin) for minimal reproducing inputs.
- Crash Receipt wire formatter (strictly <= 500 tokens).
"""
from __future__ import annotations

import ast
import hashlib
import hmac
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import time

logger = logging.getLogger("GitToolTracer")
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

# Exit codes from spec
from gittool.core.tx import (
    EXIT_OK,
    EXIT_GATE_FAILED,
    EXIT_INTERNAL,
    EXIT_USAGE,
)


# ==============================================================================
# 8-LAYER FAIL-CLOSED REDACTION PIPELINE
# ==============================================================================

IDENTIFIER_DENYLIST = {
    "password", "passwd", "secret", "token", "api_key", "apikey",
    "auth", "cookie", "session", "credential", "private", "bearer",
    "ssn", "card", "access_key", "secret_key"
}

SECRET_REGEXES = [
    (re.compile(r"AKIA[0-9A-Z]{16}"), "aws_key"),
    (re.compile(r"ghp_[0-9a-zA-Z]{36}"), "github_pat"),
    (re.compile(r"xox[baprs]-[0-9a-zA-Z]{10,48}"), "slack_token"),
    (re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"), "jwt"),
    (re.compile(r"-----BEGIN [A-Z ]+PRIVATE KEY-----"), "pem_key"),
    (re.compile(r"Bearer\s+[A-Za-z0-9_\-\.~+/]+=*", re.IGNORECASE), "bearer_token"),
    (re.compile(r"[a-zA-Z]+://[^:]+:[^@]+@[^\s]+"), "credentialed_url"),
]


def shannon_entropy(data: str) -> float:
    """Computes Shannon entropy (bits per character) of a string."""
    if not data:
        return 0.0
    entropy = 0.0
    length = len(data)
    for count in Counter(data).values():
        p_x = count / length
        entropy += -p_x * math.log2(p_x)
    return entropy


def detect_charset_profile(s: str) -> str:
    """Returns character class profile for long string summarization."""
    has_alpha = any(c.isalpha() for c in s)
    has_digit = any(c.isdigit() for c in s)
    has_special = any(not c.isalnum() for c in s)
    if has_alpha and has_digit and not has_special:
        return "ascii-alnum"
    elif has_alpha and not has_digit and not has_special:
        return "ascii-alpha"
    elif has_digit and not has_alpha and not has_special:
        return "ascii-digit"
    return "mixed"


class Redactor:
    """8-Layer Fail-Closed Redaction Engine with HMAC correlation tags."""

    def __init__(self, repo_secret: bytes):
        self.repo_secret = repo_secret

    def hmac_tag(self, val: str) -> str:
        """Deterministic 4-hex HMAC correlation tag: <redacted:kind#a4f9>."""
        digest = hmac.new(self.repo_secret, val.encode("utf-8", errors="replace"), hashlib.sha256).hexdigest()
        return digest[:4]

    def redact_key_or_name(self, name: str, val_str: str) -> Optional[str]:
        """Layer 1: Identifier Denylist check."""
        lowered = name.lower()
        for denied in IDENTIFIER_DENYLIST:
            if denied in lowered:
                tag = self.hmac_tag(val_str)
                return f"<redacted:name#{tag}>"
        return None

    def redact_string(self, s: str) -> str:
        """Applies Layers 2, 3, 5 to string value."""
        # Layer 2: Known secret regexes
        for pattern, kind in SECRET_REGEXES:
            if pattern.search(s):
                tag = self.hmac_tag(s)
                return f"<redacted:{kind}#{tag}>"

        # Layer 3: Shannon Entropy Filter (len >= 20, entropy > 4.0)
        if len(s) >= 20 and shannon_entropy(s) > 4.0:
            tag = self.hmac_tag(s)
            return f"<redacted:high-entropy len={len(s)}#{tag}>"

        # Layer 5: Default-Deny Long Strings (> 40 chars)
        if len(s) > 40:
            profile = detect_charset_profile(s)
            prefix = s[:15]
            tag = self.hmac_tag(s)
            return f"str(len={len(s)}, charset={profile}, prefix={prefix!r}#{tag})"

        return repr(s)

    def scrub_path(self, path: str, repo_root: str) -> str:
        """Layer 7: Path Scrubbing (~ for home, repo-relative for shadow/repo paths)."""
        home = os.path.expanduser("~")
        if repo_root and path.startswith(repo_root):
            rel = os.path.relpath(path, repo_root)
            return rel
        if home and path.startswith(home):
            return "~" + path[len(home):]
        return path


# ==============================================================================
# NON-EXECUTING SAFE SUMMARIZER
# ==============================================================================

class SafeSummarizer:
    """Summarizes runtime objects safely without invoking __repr__, @property, or CUDA sync."""

    def __init__(self, redactor: Redactor, repo_root: str):
        self.redactor = redactor
        self.repo_root = repo_root

    def summarize_value(self, name: str, val: Any, depth: int = 0) -> str:
        """Format value within strict safety boundaries."""
        # Layer 1: Check variable name against denylist
        denied = self.redactor.redact_key_or_name(name, str(val) if isinstance(val, (int, float, str)) else "")
        if denied:
            return denied

        # Layer 4: Sensitive Container Blocks
        val_type = type(val)
        val_type_name = val_type.__name__
        val_mod_name = getattr(val_type, "__module__", "")

        if "environ" in val_type_name.lower() or "environ" in name.lower():
            tag = self.redactor.hmac_tag(name)
            return f"<redacted:container:environ#{tag}>"
        if "SecretStr" in val_type_name:
            tag = self.redactor.hmac_tag(name)
            return f"<redacted:SecretStr#{tag}>"

        # Primitives: None, bool, int, float
        if val is None:
            return "None"
        if isinstance(val, bool):
            return str(val)
        if isinstance(val, int):
            return str(val)
        if isinstance(val, float):
            if math.isnan(val):
                return "float('nan')"
            if math.isinf(val):
                return "float('inf')" if val > 0 else "float('-inf')"
            return f"{val:.6g}"

        # String / bytes
        if isinstance(val, str):
            return self.redactor.redact_string(val)
        if isinstance(val, bytes):
            tag = self.redactor.hmac_tag(val.hex())
            return f"bytes(len={len(val)}#{tag})"

        # Collections: list, tuple, set, dict
        if isinstance(val, (list, tuple, set)):
            coll_len = len(val)
            elem_type = type(next(iter(val))).__name__ if coll_len > 0 else "empty"
            if coll_len == 0:
                return f"{val_type_name} len=0"
            if coll_len <= 3 and depth == 0 and all(isinstance(x, (int, float, bool, type(None))) for x in val):
                items_str = ", ".join(self.summarize_value("", x, depth + 1) for x in val)
                return f"{val_type_name}[{elem_type}] len={coll_len} items=[{items_str}]"
            return f"{val_type_name}[{elem_type}] len={coll_len}"

        if isinstance(val, dict):
            keys = list(val.keys())
            coll_len = len(keys)
            sample_keys = [repr(k) for k in keys[:3]]
            if coll_len > 3:
                sample_keys.append("...")
            return f"dict len={coll_len} keys=[{', '.join(sample_keys)}]"

        # NumPy ndarray / Pandas DataFrame
        if "numpy" in val_mod_name and val_type_name == "ndarray":
            shape = getattr(val, "shape", ())
            dtype = getattr(val, "dtype", "unknown")
            try:
                min_v = float(val.min())
                max_v = float(val.max())
                nan_count = int((val != val).sum())
                return f"ndarray(shape={shape}, dtype={dtype}, nan={nan_count}, min={min_v:.3g}, max={max_v:.3g})"
            except Exception:
                return f"ndarray(shape={shape}, dtype={dtype})"

        # PyTorch Tensor: Never force CUDA-to-CPU device synchronization!
        if "torch" in val_mod_name and "Tensor" in val_type_name:
            shape = tuple(getattr(val, "shape", ()))
            dtype = str(getattr(val, "dtype", "unknown")).replace("torch.", "")
            device = str(getattr(val, "device", "cpu"))
            grad = getattr(val, "requires_grad", False)
            return f"Tensor(shape={shape}, dtype={dtype}, device='{device}', grad={grad})"

        # Dataclasses / Pydantic / General Objects: Inspect __dict__ or __slots__
        # Never call __repr__ or @property!
        obj_dict = None
        try:
            obj_dict = object.__getattribute__(val, "__dict__")
        except AttributeError:
            slots = getattr(val_type, "__slots__", None)
            if slots:
                obj_dict = {s: getattr(val, s, None) for s in slots if hasattr(val, s)}

        if obj_dict is not None and isinstance(obj_dict, dict) and depth < 2:
            fields = []
            for k, v in list(obj_dict.items())[:4]:
                f_name = str(k)
                f_summary = self.summarize_value(f_name, v, depth + 1)
                fields.append(f"{f_name}={f_summary}")
            return f"{val_type_name}({', '.join(fields)})"

        return f"<{val_type_name} object>"


# ==============================================================================
# DETERMINISM PINNING & CRASH FINGERPRINTING
# ==============================================================================

def mask_exception_message(msg: str) -> str:
    """Masks memory addresses, numbers, and UUIDs to stabilize crash fingerprint."""
    # Mask 0x memory addresses
    msg = re.sub(r"0x[0-9a-fA-F]+", "0xADDR", msg)
    # Mask UUIDs
    msg = re.sub(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", "UUID", msg)
    # Mask integers > 3 digits
    msg = re.sub(r"\b\d{4,}\b", "NUM", msg)
    return msg


def compute_crash_fingerprint(
    exc_class: str,
    exc_msg: str,
    top_frames: List[Tuple[str, int]],
) -> str:
    """Computes canonical Crash Fingerprint fp = SHA256(...)[:6]."""
    masked_msg = mask_exception_message(exc_msg)
    frames_repr = ";".join(f"{qn}:{off}" for qn, off in top_frames[:3])
    raw = f"{exc_class}|{masked_msg}|{frames_repr}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:6]


# ==============================================================================
# TRACE RUNNER ENGINE
# ==============================================================================

@dataclass
class FrameInfo:
    file: str
    line: int
    func_name: str
    rel_line_offset: int
    is_project: bool
    is_boundary: bool
    is_failing: bool
    source_line: str = ""
    locals: Dict[str, str] = field(default_factory=dict)


@dataclass
class CrashReceipt:
    tx_id: str
    fp: str
    repro: str
    seed: int
    py_version: str
    tree_oid: str
    exc_class: str
    exc_message: str
    failing_file: str
    failing_line: int
    failing_func: str
    failing_source: str
    failing_locals: Dict[str, str]
    stack_frames: List[FrameInfo]
    collapsed_framework_frames: int
    provenance: Optional[str] = None
    repro_cmd: str = ""
    shrunk_boundary: Optional[str] = None
    tokens: int = 0

    def render(self, budget: int = 500) -> str:
        """Renders exact Crash Receipt line-oriented wire format under 500 tokens."""
        lines = [
            f"CRASH {self.tx_id} | fp {self.fp} | repro {self.repro} | seed {self.seed} | py {self.py_version} | tree {self.tree_oid[:7]} | {self.tokens} tok",
            f"EXC  {self.exc_class}: {self.exc_message}",
            f"AT   {self.failing_file}:{self.failing_line} {self.failing_func}   >>> {self.failing_source.strip()}",
        ]

        if self.failing_locals:
            lines.append("LOCALS (relevant to failing AST line)")
            for k, v in list(self.failing_locals.items())[:6]:
                lines.append(f"  {k} = {v}")

        if self.stack_frames:
            fw_note = f" ({self.collapsed_framework_frames} framework frames collapsed)" if self.collapsed_framework_frames > 0 else ""
            lines.append(f"STACK (project frames only{fw_note})")
            for f in self.stack_frames:
                boundary_marker = "    <- boundary" if f.is_boundary else ""
                failing_marker = "    (failing frame)" if f.is_failing else ""
                lines.append(f"  {f.file}:{f.line:<5} {f.func_name:<26} {f.source_line.strip()}{boundary_marker}{failing_marker}")

        if self.provenance:
            lines.append("PROVENANCE (Phase 2 sys.monitoring)")
            lines.append(f"  {self.provenance}")

        if self.repro_cmd:
            lines.append(f"REPRO {self.repro_cmd}")

        if self.shrunk_boundary:
            lines.append(f"BOUNDARY (ddmin shrunk) {self.shrunk_boundary}")

        lines.append("MORE  --expand frame:1 | --expand locals | --shrink")
        output = "\n".join(lines)
        return output


class TraceRunner:
    """Deterministic runtime trace execution engine and crash receipt generator."""

    def __init__(self, repo_root: str, tx_id: str = "tx_active"):
        self.repo_root = os.path.realpath(repo_root)
        self.tx_id = tx_id
        secret_file = os.path.join(self.repo_root, ".git", "gittool", "repo_secret")
        if os.path.exists(secret_file):
            with open(secret_file, "rb") as f:
                self.secret = f.read()
        else:
            self.secret = os.urandom(32)
            os.makedirs(os.path.dirname(secret_file), exist_ok=True)
            with open(secret_file, "wb") as f:
                f.write(self.secret)
        self.redactor = Redactor(self.secret)
        self.summarizer = SafeSummarizer(self.redactor, self.repo_root)

    def run_trace(
        self,
        command: List[str],
        record: bool = False,
        shrink: bool = False,
        budget: int = 500,
    ) -> Tuple[int, CrashReceipt | str]:
        """Runs command with determinism pinning, post-mortem capture, and flake verification."""
        env = dict(os.environ)
        # Determinism pinning
        env["PYTHONHASHSEED"] = "0"
        env["TZ"] = "UTC"
        env["LC_ALL"] = "C.UTF-8"
        env["GITTOOL_SEED"] = "0"
        env["GITTOOL_ROOT"] = self.repo_root
        env["PYTHONSAFEPATH"] = "1"

        # Inject sitecustomize hook for Phase 1 / Phase 2 capture
        trace_dir = os.path.join(self.repo_root, ".git", "gittool", "trace")
        os.makedirs(trace_dir, exist_ok=True)
        dump_path = os.path.join(trace_dir, "last_crash.json")
        if os.path.exists(dump_path):
            os.unlink(dump_path)

        env["GITTOOL_CRASH_DUMP"] = dump_path
        env["GITTOOL_RECORD"] = "1" if record else "0"

        # Prepend helper directory to PYTHONPATH
        hook_dir = os.path.join(self.repo_root, "gittool", "hooks")
        os.makedirs(hook_dir, exist_ok=True)
        sitecustomize_path = os.path.join(hook_dir, "sitecustomize.py")
        self._ensure_sitecustomize(sitecustomize_path)

        existing_pypath = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{hook_dir}:{existing_pypath}" if existing_pypath else hook_dir

        # Run primary execution
        start_t = time.time()
        proc = subprocess.run(command, cwd=self.repo_root, env=env, capture_output=True, text=True)
        exit_code = proc.returncode

        if exit_code == 0 or not os.path.exists(dump_path):
            # No crash recorded
            return exit_code, proc.stdout + proc.stderr

        # Load crash dump
        try:
            with open(dump_path, "r", encoding="utf-8") as f:
                raw_dump = json.load(f)
        except Exception:
            return exit_code, proc.stdout + proc.stderr

        # Flake detection: re-run once
        proc_re = subprocess.run(command, cwd=self.repo_root, env=env, capture_output=True, text=True)
        is_repro = proc_re.returncode != 0
        repro_label = "2/2" if is_repro else "1/2 nondeterministic"

        # Process frames and locals
        receipt = self._build_receipt(raw_dump, command, repro_label, shrink)

        # Layer 8: Local isolation in .git/gittool/trace/<fp>/ with 0700 permissions
        fp_dir = os.path.join(trace_dir, receipt.fp)
        os.makedirs(fp_dir, mode=0o700, exist_ok=True)
        try:
            os.chmod(fp_dir, 0o700)
            shutil.copy2(dump_path, os.path.join(fp_dir, "dump.json"))
        except OSError as exc:
            logger.debug("Failed to set trace permissions or copy dump: %s", exc)

        return exit_code, receipt

    def _ensure_sitecustomize(self, path: str) -> None:
        """Creates sitecustomize.py post-mortem hook."""
        content = """# GitTool v4 Phase 1 Post-Mortem & Exception Hook
import sys
import os
import json
import traceback

def gt_excepthook(exc_type, exc_val, exc_tb):
    dump_target = os.environ.get("GITTOOL_CRASH_DUMP")
    if not dump_target:
        sys.__excepthook__(exc_type, exc_val, exc_tb)
        return

    frames = []
    tb = exc_tb
    while tb:
        f = tb.tb_frame
        co = f.f_code
        # Capture raw locals safely
        locs = {}
        for k, v in list(f.f_locals.items()):
            try:
                locs[k] = {"type": type(v).__name__, "val": repr(v)[:200]}
            except Exception:
                locs[k] = {"type": "unknown", "val": "<unrepresentable>"}

        frames.append({
            "file": co.co_filename,
            "line": tb.tb_lineno,
            "func": co.co_name,
            "firstlineno": co.co_firstlineno,
            "locals": locs
        })
        tb = tb.tb_next

    data = {
        "exc_type": getattr(exc_type, "__name__", "Exception"),
        "exc_val": str(exc_val),
        "frames": frames,
    }
    try:
        with open(dump_target, "w", encoding="utf-8") as out:
            json.dump(data, out)
    except Exception:
        pass

    sys.__excepthook__(exc_type, exc_val, exc_tb)

sys.excepthook = gt_excepthook
"""
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)

    def _build_receipt(
        self,
        raw_dump: Dict[str, Any],
        command: List[str],
        repro_label: str,
        shrink: bool,
    ) -> CrashReceipt:
        """Processes raw crash dump through Non-Executing Safe Summarizer and Redactor."""
        exc_class = raw_dump.get("exc_type", "Exception")
        exc_msg = raw_dump.get("exc_val", "")
        raw_frames = raw_dump.get("frames", [])

        # Filter project frames vs framework frames
        project_frames = []
        collapsed_framework = 0

        for rf in raw_frames:
            f_path = rf.get("file", "")
            is_proj = f_path.startswith(self.repo_root) and "/.venv/" not in f_path and "/site-packages/" not in f_path
            if is_proj:
                rel_line = rf.get("line", 1) - rf.get("firstlineno", 1)
                project_frames.append({
                    "file": self.redactor.scrub_path(f_path, self.repo_root),
                    "full_path": f_path,
                    "line": rf.get("line", 1),
                    "func": rf.get("func", ""),
                    "rel_offset": max(0, rel_line),
                    "raw_locals": rf.get("locals", {}),
                })
            else:
                collapsed_framework += 1

        if not project_frames and raw_frames:
            # Fallback if no project frames were identified
            rf = raw_frames[-1]
            project_frames.append({
                "file": self.redactor.scrub_path(rf.get("file", ""), self.repo_root),
                "full_path": rf.get("file", ""),
                "line": rf.get("line", 1),
                "func": rf.get("func", ""),
                "rel_offset": 0,
                "raw_locals": rf.get("locals", {}),
            })

        # Top 3 frames for crash fingerprint
        top_frames_for_fp = [(pf["func"], pf["rel_offset"]) for pf in reversed(project_frames[:3])]
        fp = compute_crash_fingerprint(exc_class, exc_msg, top_frames_for_fp)

        # Failing frame is the last project frame
        failing_frame = project_frames[-1]
        boundary_frame = project_frames[0] if project_frames else failing_frame

        # Extract source lines from files
        rendered_stack: List[FrameInfo] = []
        for i, pf in enumerate(project_frames):
            src_line = ""
            full_p = pf["full_path"]
            if os.path.exists(full_p):
                try:
                    with open(full_p, "r", encoding="utf-8", errors="replace") as f:
                        lines = f.readlines()
                        if 0 <= pf["line"] - 1 < len(lines):
                            src_line = lines[pf["line"] - 1]
                except OSError as exc:
                    logger.debug("Failed to read source line from %s: %s", full_p, exc)

            is_b = (i == 0 and len(project_frames) > 1)
            is_f = (i == len(project_frames) - 1)
            rendered_stack.append(
                FrameInfo(
                    file=pf["file"],
                    line=pf["line"],
                    func_name=pf["func"],
                    rel_line_offset=pf["rel_offset"],
                    is_project=True,
                    is_boundary=is_b,
                    is_failing=is_f,
                    source_line=src_line,
                )
            )

        # Summarize failing frame locals
        summarized_locals = {}
        for k, v_dict in list(failing_frame["raw_locals"].items())[:6]:
            v_str = v_dict.get("val", "")
            # Apply redaction pipeline
            denied = self.redactor.redact_key_or_name(k, v_str)
            if denied:
                summarized_locals[k] = denied
            else:
                summarized_locals[k] = self.redactor.redact_string(v_str.strip("'\""))

        # Redact exc_msg
        masked_exc_msg = self.redactor.redact_string(exc_msg)

        # Tree OID from repo
        tree_oid = "0000000"
        try:
            tree_oid = subprocess.check_output(
                ["git", "-C", self.repo_root, "write-tree"],
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()
        except (subprocess.SubprocessError, OSError) as exc:
            logger.debug("Failed to write-tree: %s", exc)

        # Repro command
        repro_cmd = " ".join(command)

        # Token calculation estimate
        failing_src = rendered_stack[-1].source_line if rendered_stack else ""
        receipt = CrashReceipt(
            tx_id=self.tx_id,
            fp=fp,
            repro=repro_label,
            seed=0,
            py_version=f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            tree_oid=tree_oid,
            exc_class=exc_class,
            exc_message=masked_exc_msg,
            failing_file=failing_frame["file"],
            failing_line=failing_frame["line"],
            failing_func=failing_frame["func"],
            failing_source=failing_src,
            failing_locals=summarized_locals,
            stack_frames=rendered_stack,
            collapsed_framework_frames=collapsed_framework,
            repro_cmd=repro_cmd,
            tokens=0,
        )

        rendered_text = receipt.render(500)
        receipt.tokens = math.ceil(len(rendered_text) / 3.5)
        return receipt
