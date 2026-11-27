"""9-State Witness Protocol state machine for REGRESSED_COUNT >= 2 anti-evasion enforcement."""

from __future__ import annotations

from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Tuple


class WitnessState(str, Enum):
    LOCKED = "LOCKED"
    WITNESS = "WITNESS"
    LOCALIZE = "LOCALIZE"
    STATIC = "STATIC"
    PROPERTY = "PROPERTY"
    REPLAY = "REPLAY"
    EXHAUSTIVE = "EXHAUSTIVE"
    ATTEST = "ATTEST"
    PROBATION = "PROBATION"


class WitnessMachine:
    """Manages sequential traversal across all 9 verification states for symbols with REGRESSED_COUNT >= 2."""

    def __init__(self, symbol_lineage_id: str, regressed_count: int = 2) -> None:
        self.symbol_lineage_id = symbol_lineage_id
        self.regressed_count = regressed_count
        self.current_state = WitnessState.LOCKED if regressed_count >= 2 else WitnessState.PROBATION
        self.history: List[Tuple[WitnessState, bool, Optional[str]]] = []

    def execute_state(
        self,
        target_state: WitnessState,
        verification_fn: Callable[[], Tuple[bool, Optional[str]]],
    ) -> bool:
        """Executes a single mechanical gate and advances state upon success."""
        passed, error = verification_fn()
        self.history.append((target_state, passed, error))

        if not passed:
            # Revert to LOCKED on any failure
            self.current_state = WitnessState.LOCKED
            return False

        # Advance to next state
        states = list(WitnessState)
        curr_idx = states.index(target_state)
        if curr_idx + 1 < len(states):
            self.current_state = states[curr_idx + 1]
        else:
            self.current_state = WitnessState.PROBATION
        return True

    def run_full_witness_protocol(
        self,
        witness_reproducer_fn: Callable[[], Tuple[bool, Optional[str]]],
        localize_fn: Callable[[], Tuple[bool, Optional[str]]],
        static_ast_fn: Callable[[], Tuple[bool, Optional[str]]],
        property_fuzz_fn: Callable[[], Tuple[bool, Optional[str]]],
        replay_ticks_fn: Callable[[], Tuple[bool, Optional[str]]],
        exhaustive_sobol_fn: Callable[[], Tuple[bool, Optional[str]]],
        attest_sign_fn: Callable[[], Tuple[bool, Optional[str]]],
    ) -> Tuple[bool, List[str]]:
        """Sequentially executes all 9 gates of the Witness Protocol."""
        failures: List[str] = []

        # 1. State 1: LOCKED -> 2. WITNESS
        if not self.execute_state(WitnessState.WITNESS, witness_reproducer_fn):
            failures.append("Witness State 2 (WITNESS) Failed: Reproducer did not prove bug on parent tree")
            return False, failures

        # 3. State 3: LOCALIZE
        if not self.execute_state(WitnessState.LOCALIZE, localize_fn):
            failures.append("Witness State 3 (LOCALIZE) Failed: Patch does not dominate first numerical divergence")
            return False, failures

        # 4. State 4: STATIC
        if not self.execute_state(WitnessState.STATIC, static_ast_fn):
            failures.append("Witness State 4 (STATIC) Failed: AST clamp or illegal broad/swallowed exceptions found")
            return False, failures

        # 5. State 5: PROPERTY
        if not self.execute_state(WitnessState.PROPERTY, property_fuzz_fn):
            failures.append("Witness State 5 (PROPERTY) Failed: Property fuzzing or boundary gradient probe failed")
            return False, failures

        # 6. State 6: REPLAY
        if not self.execute_state(WitnessState.REPLAY, replay_ticks_fn):
            failures.append("Witness State 6 (REPLAY) Failed: Perturbation replay escaped Safe-Box polytope bounds")
            return False, failures

        # 7. State 7: EXHAUSTIVE
        if not self.execute_state(WitnessState.EXHAUSTIVE, exhaustive_sobol_fn):
            failures.append("Witness State 7 (EXHAUSTIVE) Failed: 50-digit mpmath ULP parity or SIMD latency breached")
            return False, failures

        # 8. State 8: ATTEST
        if not self.execute_state(WitnessState.ATTEST, attest_sign_fn):
            failures.append("Witness State 8 (ATTEST) Failed: Ed25519 commit tree signing failed")
            return False, failures

        # 9. State 9: PROBATION
        self.current_state = WitnessState.PROBATION
        return True, []
