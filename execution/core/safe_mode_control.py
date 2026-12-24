#!/usr/bin/env python3
"""SAFE MODE control — clearing a latch is an explicit, logged, human action.

HARD RULES
- Only `clear` here removes `execution/runtime/safe_mode.json`. No timer, no cycle and no
  startup path ever clears it.
- A reason is mandatory and the operator is recorded, so "who re-armed the system, and why"
  is answerable afterwards.
- The reconciler runs FIRST. An unreconciled book must not be cleared to trade again; a
  MISMATCH needs `--force`, and the mismatch is still written into the record.
- Clearing starts the account-wide entry cooldown (`safe_mode_exit_cooldown_minutes`,
  default 30). Exits and risk reduction are unaffected.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:  # pragma: no cover
    IST = timezone.utc

EXECUTION_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = EXECUTION_DIR.parent
REPO_ROOT = PROJECT_ROOT.parent
for _p in (str(REPO_ROOT), str(PROJECT_ROOT), str(EXECUTION_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import execution.core.reconciler as reconciler  # noqa: E402
import execution.cockpit.trader_cockpit as trader_cockpit  # noqa: E402

MIN_REASON_CHARS = 10


def _write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    import os
    import uuid
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False, default=str)
        tmp.replace(path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def clear_safe_mode(
    reason: str,
    operator: Optional[str] = None,
    force: bool = False,
    cockpit: Any = None,
    safe_mode_path: Optional[Path] = None,
    cleared_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Clears a latched SAFE MODE once, recording who did it, why and what reconcile said."""
    text = str(reason or "").strip()
    if len(text) < MIN_REASON_CHARS:
        raise ValueError(
            f"clear-safe-mode needs a reason of at least {MIN_REASON_CHARS} characters"
        )
    who = str(
        operator
        or os.environ.get("USER")
        or os.environ.get("USERNAME")
        or "unknown"
    )
    co = cockpit or trader_cockpit.get_cockpit()
    sm_path = safe_mode_path or trader_cockpit.SAFE_MODE_PATH
    cl_path = cleared_path or trader_cockpit.SAFE_MODE_CLEARED_PATH

    latched = trader_cockpit.read_safe_mode(path=sm_path)
    rec = reconciler.reconcile_positions(co)
    if rec.get("status") == "MISMATCH" and not force:
        return {
            "status": "REFUSED",
            "reason": (
                "RECONCILE_MISMATCH: fix the book, or rerun with --force and say why "
                "in the reason"
            ),
            "reconcile": rec,
            "safe_mode": latched,
        }

    # Stamp with the cockpit clock so a replayed session and a live session agree.
    clock_fn = getattr(co, "_current_ist", None)
    stamp = clock_fn() if callable(clock_fn) else None
    stamp = stamp or datetime.now(timezone.utc).astimezone(IST)

    record: Dict[str, Any] = {
        "cleared_at": time.time(),
        "cleared_at_ist": stamp.isoformat(),
        "operator": who,
        "reason": text,
        "forced": bool(force),
        "reconcile_status": rec.get("status"),
        "reconcile_source": rec.get("source"),
        "reconcile_mismatches": rec.get("mismatches") or [],
        "latched": latched,
    }
    _write_json(cl_path, record)

    try:
        sm_path.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        return {
            "status": "FAILED",
            "reason": f"CANNOT_REMOVE_SAFE_MODE_LATCH:{exc}",
            "record": record,
        }

    try:
        co.ledger.log_cio_decision(
            action="SAFE_MODE_CLEARED",
            reasoning=f"{who}: {text}",
            context={"reconcile": rec, "forced": bool(force)},
        )
    except Exception:
        pass
    try:
        trader_cockpit.append_alert(
            "INFO", "SAFE_MODE_CLEARED", f"SAFE MODE cleared by {who}: {text}", record
        )
    except Exception:
        pass

    return {
        "status": "CLEARED",
        "record": record,
        "reconcile": rec,
        "cooldown": trader_cockpit.entry_cooldown_remaining_minutes(
            co.policy, now_ist=stamp, path=cl_path
        ),
    }


def main(argv: Optional[list] = None) -> int:  # pragma: no cover
    parser = argparse.ArgumentParser(description="SAFE MODE latch control")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_clear = sub.add_parser(
        "clear", help="Clear a latched SAFE MODE (the only way it is ever cleared)"
    )
    p_clear.add_argument("reason", help="Why the system is being re-armed (required)")
    p_clear.add_argument("--operator", default=None, help="Who is clearing it")
    p_clear.add_argument(
        "--force",
        action="store_true",
        help="Clear even if the reconciler reports a MISMATCH (recorded in the log)",
    )
    args = parser.parse_args(argv)

    if args.cmd == "clear":
        try:
            res = clear_safe_mode(
                reason=args.reason, operator=args.operator, force=args.force
            )
        except ValueError as exc:
            print(f"REFUSED: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(res, indent=2, ensure_ascii=False, default=str))
        return 0 if res.get("status") == "CLEARED" else 1
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
