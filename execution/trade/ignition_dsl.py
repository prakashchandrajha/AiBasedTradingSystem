#!/usr/bin/env python3
"""Pre-authorized bounded Ignition Script DSL (Step 3 foundation, DEFAULT shadow_only=True).

Solves the HH:MM:SS bottom-entry challenge without putting an LLM in the hot loop and
WITHOUT allowing unsolicited auto-entries: the AI trader explicitly authors a bounded
JSON script beforehand, and this deterministic state machine advances:

    IDLE -> COIL -> ABSORB -> IGNITE -> FIRE (or ABORTED / EXPIRED)

Guards enforced structurally:
- Strict schema validation (`dwell_polls >= 2`, `ttl_s <= 3600`, `cooldown_s >= 60`, valid stops).
- One-sided CUSUM tick confirmation inside IGNITE (`S_t = max(0, S_{t-1} + x_t - drift) >= threshold`).
- Abort level kills the script immediately on invalidation.
- Idempotent fire key (`fired_once=True`) guarantees a script can NEVER double-fire.
- `shadow_only=True` default: returns `SHADOW_FIRE` (never places orders unless explicitly wired).
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
import time
from typing import Any, Dict, Optional, Sequence, Tuple


TERMINAL_STATES = {"FIRE", "SHADOW_FIRE", "ABORTED", "EXPIRED"}


@dataclass
class IgnitionScript:
    """Bounded pre-authorized trigger contract authored by the AI trader."""
    script_id: str
    symbol: str
    direction: str                # "CE" | "PE"
    contract: str
    lots: int
    max_ask_price: float
    stop_loss_option: float
    spot_stop_loss: float
    target_option: float
    coil_range_max_pts: float     # Max recent spot range to confirm compression
    absorb_min_ofi_norm: float    # Min directional normalized OFI in [-1, 1] during absorption
    ignite_condition: str         # "GTE" | "LTE"
    ignite_trigger: float         # Breakout spot barrier
    abort_spot: float             # Structure break invalidates script immediately
    dwell_polls: int = 2
    cusum_drift: float = 0.05
    cusum_threshold: float = 0.35
    ttl_s: float = 900.0
    cooldown_s: float = 180.0
    shadow_only: bool = True
    thesis: str = ""
    created_ts: float = field(default_factory=time.time)

    # Runtime state (never mutated by caller)
    state: str = "IDLE"
    dwell_count: int = 0
    cusum_s: float = 0.0
    fired_once: bool = False
    last_reason: str = ""

    def validate(self) -> Tuple[bool, str]:
        d = str(self.direction or "").upper().strip()
        cond = str(self.ignite_condition or "").upper().strip()
        if not self.script_id or not self.symbol or not self.contract:
            return False, "MISSING_SCRIPT_IDENTITY"
        if d not in ("CE", "PE"):
            return False, f"INVALID_DIRECTION:{d}"
        if cond not in ("GTE", "LTE"):
            return False, f"INVALID_SPOT_CONDITION:{cond}"
        if int(self.lots) <= 0:
            return False, "INVALID_LOTS"
        if self.max_ask_price <= 0 or self.stop_loss_option <= 0 or self.stop_loss_option >= self.max_ask_price:
            return False, "INVALID_OPTION_SL"
        if self.target_option <= self.max_ask_price:
            return False, "INVALID_TARGET"
        if self.coil_range_max_pts <= 0 or self.ignite_trigger <= 0 or self.abort_spot <= 0:
            return False, "INVALID_PRICE_LEVEL"
        if d == "CE" and self.abort_spot >= self.ignite_trigger:
            return False, "INVALID_CE_ABORT_LEVEL"
        if d == "PE" and self.abort_spot <= self.ignite_trigger:
            return False, "INVALID_PE_ABORT_LEVEL"
        if int(self.dwell_polls) < 2:
            return False, "DWELL_POLLS_MIN_2"
        if not (10.0 <= float(self.ttl_s) <= 3600.0):
            return False, "TTL_OUT_OF_BOUNDS"
        if float(self.cooldown_s) < 60.0:
            return False, "COOLDOWN_MIN_60S"
        if float(self.cusum_threshold) <= 0.0:
            return False, "INVALID_CUSUM_THRESHOLD"
        if len(str(self.thesis or "").strip()) < 20:
            return False, "THESIS_TOO_SHORT"
        return True, ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class IgnitionStateMachine:
    """Evaluates bounded IgnitionScripts deterministically with cooldown & idempotency."""

    def __init__(self) -> None:
        self._cooldown_until: Dict[str, float] = {}

    def step(
        self,
        script: IgnitionScript,
        *,
        spot: float,
        recent_range_pts: float,
        ofi_norm: float,
        option_ask: float,
        now_ts: Optional[float] = None,
        spot_history: Optional[Sequence[float]] = None,
        atr_5m: float = 0.0,
    ) -> Dict[str, Any]:
        """Advances `script` by one tick/poll and returns an explicit event dictionary."""
        ts = float(now_ts if now_ts is not None else time.time())
        if script.state in TERMINAL_STATES or script.fired_once:
            return {"script_id": script.script_id, "state": script.state, "event": "NO_OP_TERMINAL", "reason": script.last_reason}

        ok, err = script.validate()
        if not ok:
            script.state = "ABORTED"
            script.last_reason = err
            return {"script_id": script.script_id, "state": script.state, "event": "ABORTED", "reason": err}

        if ts >= float(script.created_ts) + float(script.ttl_s):
            script.state = "EXPIRED"
            script.last_reason = "TTL_EXPIRED"
            return {"script_id": script.script_id, "state": script.state, "event": "EXPIRED", "reason": "TTL_EXPIRED"}

        sym = script.symbol.upper().strip()
        is_ce = script.direction.upper() == "CE"
        dir_ofi = float(ofi_norm) if is_ce else -float(ofi_norm)

        # Hard abort always checked first (even mid-COIL or mid-IGNITE).
        if (is_ce and spot <= script.abort_spot) or ((not is_ce) and spot >= script.abort_spot):
            script.state = "ABORTED"
            script.last_reason = f"ABORT_SPOT_BREACHED:{spot:.2f}"
            self._cooldown_until[sym] = ts + float(script.cooldown_s)
            return {"script_id": script.script_id, "state": script.state, "event": "ABORTED", "reason": script.last_reason}

        # State transitions: IDLE -> COIL -> ABSORB -> IGNITE -> FIRE/SHADOW_FIRE
        if script.state == "IDLE":
            if 0.0 <= float(recent_range_pts) <= float(script.coil_range_max_pts):
                script.state = "COIL"
                script.last_reason = f"COMPRESSED:{recent_range_pts:.2f}<={script.coil_range_max_pts:.2f}"
            return {"script_id": script.script_id, "state": script.state, "event": "TICK", "reason": script.last_reason}

        if script.state == "COIL":
            if float(recent_range_pts) > float(script.coil_range_max_pts) * 1.5:
                script.state = "IDLE"
                script.last_reason = "COIL_BROKEN_RANGE_EXPANDED"
            elif dir_ofi >= float(script.absorb_min_ofi_norm):
                script.state = "ABSORB"
                script.last_reason = f"ABSORB_OFI:{dir_ofi:+.3f}"
            return {"script_id": script.script_id, "state": script.state, "event": "TICK", "reason": script.last_reason}

        if script.state == "ABSORB":
            cond_met = (spot >= script.ignite_trigger) if script.ignite_condition.upper() == "GTE" else (spot <= script.ignite_trigger)
            if cond_met:
                script.state = "IGNITE"
                script.dwell_count = 1
                script.cusum_s = max(0.0, dir_ofi - float(script.cusum_drift))
                script.last_reason = f"IGNITE_BARRIER:{spot:.2f}"
            elif dir_ofi < (float(script.absorb_min_ofi_norm) * 0.25):
                script.state = "COIL"
                script.cusum_s = 0.0
                script.last_reason = "ABSORB_FADED"
            return {"script_id": script.script_id, "state": script.state, "event": "TICK", "reason": script.last_reason}

        if script.state == "IGNITE":
            cond_met = (spot >= script.ignite_trigger) if script.ignite_condition.upper() == "GTE" else (spot <= script.ignite_trigger)
            if not cond_met:
                script.state = "ABSORB"
                script.dwell_count = 0
                script.cusum_s = 0.0
                script.last_reason = "IGNITE_RETEST_SLIP"
                return {"script_id": script.script_id, "state": script.state, "event": "TICK", "reason": script.last_reason}

            script.dwell_count += 1
            script.cusum_s = max(0.0, script.cusum_s + dir_ofi - float(script.cusum_drift))
            if script.dwell_count >= int(script.dwell_polls) and script.cusum_s >= float(script.cusum_threshold):
                if ts < self._cooldown_until.get(sym, 0.0):
                    script.last_reason = "SYMBOL_COOLDOWN_ACTIVE"
                    return {"script_id": script.script_id, "state": script.state, "event": "BLOCKED_COOLDOWN", "reason": script.last_reason}
                if option_ask <= 0.0 or option_ask > float(script.max_ask_price):
                    script.last_reason = f"ASK_SLIPPAGE:{option_ask:.2f}>{script.max_ask_price:.2f}"
                    return {"script_id": script.script_id, "state": script.state, "event": "WAIT_ASK", "reason": script.last_reason}

                timing_shadow: Optional[Dict[str, Any]] = None
                try:
                    from execution.analytics.entry_timing import evaluate_entry_timing_shadow

                    timing_shadow = evaluate_entry_timing_shadow(
                        spot=float(spot),
                        prices_midquote=spot_history,
                        atr_5m=float(atr_5m or 0.0) or max(1.0, float(recent_range_pts or 0.0)),
                        expected_move_pts=max(0.0, abs(float(spot) - float(script.spot_stop_loss))),
                    )
                except Exception:
                    timing_shadow = None

                script.fired_once = True
                script.state = "SHADOW_FIRE" if script.shadow_only else "FIRE"
                script.last_reason = f"FIRED:dwell={script.dwell_count},cusum={script.cusum_s:.3f},ask={option_ask:.2f}"
                self._cooldown_until[sym] = ts + float(script.cooldown_s)
                out: Dict[str, Any] = {
                    "script_id": script.script_id,
                    "state": script.state,
                    "event": script.state,
                    "idempotency_key": f"{script.script_id}:FIRE:1",
                    "shadow_only": bool(script.shadow_only),
                    "order_payload": {
                        "symbol": sym,
                        "direction": script.direction.upper(),
                        "contract": script.contract.upper(),
                        "lots": int(script.lots),
                        "stop_loss_option": script.stop_loss_option,
                        "spot_stop_loss": script.spot_stop_loss,
                        "target_option": script.target_option,
                        "thesis": script.thesis,
                    },
                    "reason": script.last_reason,
                }
                if timing_shadow is not None:
                    out["entry_timing_shadow"] = timing_shadow
                return out
            return {"script_id": script.script_id, "state": script.state, "event": "WAITING_CONFIRM", "reason": f"dwell={script.dwell_count}/{script.dwell_polls},cusum={script.cusum_s:.3f}"}

        return {"script_id": script.script_id, "state": script.state, "event": "NO_OP", "reason": ""}
