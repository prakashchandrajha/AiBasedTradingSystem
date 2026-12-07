"""
src/math/queue_gate_c_binding.py
Python ctypes bindings for the ultra-low-latency Queue Invariant C/SIMD execution gate.

Loads libqueue_gate.so and binds:
- queue_gate_init_grid
- queue_gate_evaluate_scalar
- queue_gate_evaluate_avx2
- queue_gate_evaluate_avx512
- queue_gate_evaluate_auto
- queue_gate_evaluate_batch
- queue_gate_get_active_simd_isa
"""

from __future__ import annotations

import ctypes
import os
import math
from numbers import Real
from pathlib import Path
from typing import Optional, Tuple
import numpy as np

from src.math.queue_invariant_gate import (
    solve_pade_conjugate_root,
    compute_finite_window_hawkes_moments,
)

# Constants
GRID_NU = 64
GRID_NV = 64
GRID_TOTAL_ELEMENTS = GRID_NU * GRID_NV


class QueueGateSessionParams(ctypes.Structure):
    _fields_ = [
        ("M0_hat", ctypes.c_double),
        ("M1_hat", ctypes.c_double),
        ("V0_hat", ctypes.c_double),
        ("V1_hat", ctypes.c_double),
        ("mu", ctypes.c_double),
        ("h_tilde", ctypes.c_double),
        ("vartheta_tilde", ctypes.c_double),
        ("E_T", ctypes.c_double),
        ("K_sum", ctypes.c_double),
        ("K_net_G", ctypes.c_double),
        ("S_u", ctypes.c_double),
        ("S_v", ctypes.c_double),
        ("step_u", ctypes.c_double),
        ("step_v", ctypes.c_double),
        ("u_max", ctypes.c_double),
        ("v_max", ctypes.c_double),
    ]


# Backward compatibility alias
ArgonSessionParams = QueueGateSessionParams


def _load_libqueue_gate() -> ctypes.CDLL:
    lib_path = Path(__file__).parent / "c_kernel" / "libqueue_gate.so"
    if not lib_path.exists():
        legacy_path = Path(__file__).parent / "c_kernel" / "libargon_gate.so"
        if legacy_path.exists():
            lib_path = legacy_path
        else:
            raise FileNotFoundError(f"Shared library not found at {lib_path}. Run 'make -C src/math/c_kernel' first.")
    
    lib = ctypes.CDLL(str(lib_path))
    
    # Signatures
    lib.queue_gate_init_grid.argtypes = [ctypes.POINTER(ctypes.c_double), ctypes.c_double, ctypes.c_double]
    lib.queue_gate_init_grid.restype = None

    eval_argtypes = [
        ctypes.POINTER(QueueGateSessionParams),
        ctypes.POINTER(ctypes.c_double),
        ctypes.c_double,
        ctypes.c_double,
        ctypes.c_double,
    ]

    lib.queue_gate_evaluate_scalar.argtypes = eval_argtypes
    lib.queue_gate_evaluate_scalar.restype = ctypes.c_int

    lib.queue_gate_evaluate_avx2.argtypes = eval_argtypes
    lib.queue_gate_evaluate_avx2.restype = ctypes.c_int

    lib.queue_gate_evaluate_avx512.argtypes = eval_argtypes
    lib.queue_gate_evaluate_avx512.restype = ctypes.c_int

    lib.queue_gate_evaluate_auto.argtypes = eval_argtypes
    lib.queue_gate_evaluate_auto.restype = ctypes.c_int

    batch_argtypes = [
        ctypes.POINTER(QueueGateSessionParams),
        ctypes.POINTER(ctypes.c_double),
        ctypes.POINTER(ctypes.c_double),
        ctypes.POINTER(ctypes.c_double),
        ctypes.POINTER(ctypes.c_double),
        ctypes.POINTER(ctypes.c_int),
        ctypes.c_int,
    ]
    lib.queue_gate_evaluate_batch.argtypes = batch_argtypes
    lib.queue_gate_evaluate_batch.restype = None

    lib.queue_gate_get_active_simd_isa.argtypes = []
    lib.queue_gate_get_active_simd_isa.restype = ctypes.c_char_p

    return lib


_LIB: Optional[ctypes.CDLL] = None


def _finite_real(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, Real):
        return None
    try:
        converted = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        _ = exc
        return None
    return converted if math.isfinite(converted) else None

def get_libqueue_gate() -> ctypes.CDLL:
    global _LIB
    if _LIB is None:
        _LIB = _load_libqueue_gate()
    return _LIB


class QueueInvariantFastGate:
    """
    High-performance wrapper around the C/SIMD Queue Invariant Gate.
    Maintains a 32 KB L1d cache-aligned grid and pinned session constants.
    """

    def __init__(
        self,
        mu: float,
        beta: float,
        alpha: float,
        c_replenish: float,
        T_blind: float = 0.5,
        s_bar: float = 1.0,
        k_ticks: float = 2.0,
        kappa_ticks: float = 0.35,
        J_bar_ticks: float = 1.0,
        N_target_lots: float = 350.0,
        u_max: float = 2.0,
        v_max: float = 8.0,
    ) -> None:
        self.lib = get_libqueue_gate()

        static_values = {
            "mu": mu,
            "beta": beta,
            "alpha": alpha,
            "c_replenish": c_replenish,
            "T_blind": T_blind,
            "s_bar": s_bar,
            "k_ticks": k_ticks,
            "kappa_ticks": kappa_ticks,
            "J_bar_ticks": J_bar_ticks,
            "N_target_lots": N_target_lots,
            "u_max": u_max,
            "v_max": v_max,
        }
        converted = {name: _finite_real(value) for name, value in static_values.items()}
        if any(value is None for value in converted.values()):
            raise ValueError("Queue gate parameters must be finite real scalars")
        mu = converted["mu"]
        beta = converted["beta"]
        alpha = converted["alpha"]
        c_replenish = converted["c_replenish"]
        T_blind = converted["T_blind"]
        s_bar = converted["s_bar"]
        k_ticks = converted["k_ticks"]
        kappa_ticks = converted["kappa_ticks"]
        J_bar_ticks = converted["J_bar_ticks"]
        N_target_lots = converted["N_target_lots"]
        u_max = converted["u_max"]
        v_max = converted["v_max"]
        if (
            mu <= 0.0
            or beta <= 0.0
            or alpha < 0.0
            or c_replenish < 0.0
            or T_blind <= 0.0
            or s_bar <= 0.0
            or k_ticks <= 0.0
            or kappa_ticks < 0.0
            or k_ticks <= kappa_ticks
            or J_bar_ticks < 0.0
            or N_target_lots <= 0.0
            or u_max <= 0.0
            or v_max <= 0.0
        ):
            raise ValueError("Queue gate parameters are outside their physical domains")
        
        self.mu = mu
        self.beta = beta
        self.alpha = alpha
        self.c_replenish = c_replenish
        self.T_blind = T_blind
        self.s_bar = s_bar
        self.k_ticks = k_ticks
        self.kappa_ticks = kappa_ticks
        self.J_bar_ticks = J_bar_ticks
        self.N_target_lots = N_target_lots
        self.u_max = u_max
        self.v_max = v_max

        # Branching and replenishment
        self.n = alpha / beta if beta > 0.0 else 0.0
        phi_deplete = (mu * s_bar) / (1.0 - self.n) if (1.0 - self.n) > 0.0 else 1e9
        self.rho = c_replenish / phi_deplete if phi_deplete > 0.0 else 0.0

        # Mathematical roots
        self.h_circ, self.vartheta_circ, self.rho_sat = solve_pade_conjugate_root(self.n, self.rho)
        self.E_T = math.exp(-self.vartheta_circ * self.N_target_lots) if self.vartheta_circ > 0.0 else 0.0
        self.G = (1.0 + self.h_circ) - self.E_T

        # Moment slopes & intercepts
        moments = compute_finite_window_hawkes_moments(mu, beta, self.n, 0.0, T_blind, s_bar)
        
        self.step_u = u_max / float(GRID_NU - 1)
        self.step_v = v_max / float(GRID_NV - 1)

        # Guard invalid regimes: if thermodynamic collapse, supercritical, or negative margin
        if self.rho <= 1.0 or self.n >= 1.0 or self.k_ticks <= self.kappa_ticks:
            k_net_g = -1.0
        else:
            k_net_g = (k_ticks - kappa_ticks) * self.G

        self.params = QueueGateSessionParams(
            M0_hat=s_bar * moments.M0,
            M1_hat=s_bar * moments.M1,
            V0_hat=(s_bar ** 2) * (moments.M0 + moments.C0),
            V1_hat=(s_bar ** 2) * (moments.M1 + moments.C1),
            mu=mu,
            h_tilde=self.h_circ / beta if beta > 0.0 else 0.0,
            vartheta_tilde=self.vartheta_circ / s_bar if s_bar > 0.0 else 0.0,
            E_T=self.E_T,
            K_sum=k_ticks + J_bar_ticks,
            K_net_G=k_net_g,
            S_u=1.0 / self.step_u,
            S_v=1.0 / self.step_v,
            step_u=self.step_u,
            step_v=self.step_v,
            u_max=u_max,
            v_max=v_max,
        )

        # Allocate 32 KB contiguous memory for the 2D grid
        self._grid_array = (ctypes.c_double * GRID_TOTAL_ELEMENTS)()
        self.lib.queue_gate_init_grid(self._grid_array, ctypes.c_double(u_max), ctypes.c_double(v_max))

    @property
    def active_simd_isa(self) -> str:
        raw = self.lib.queue_gate_get_active_simd_isa()
        return raw.decode("utf-8") if raw else "UNKNOWN"

    def evaluate(
        self,
        lambda_0: float,
        Q0_shares: float = 0.0,
        q_pos_shares: float = 0.0,
        *,
        Q0_contracts: Optional[float] = None,
        q_pos_contracts: Optional[float] = None,
    ) -> int:
        """Evaluates gate using automatically dispatched fastest SIMD ISA."""
        if Q0_contracts is not None:
            Q0_shares = Q0_contracts
        if q_pos_contracts is not None:
            q_pos_shares = q_pos_contracts
        lambda_value = _finite_real(lambda_0)
        q0_value = _finite_real(Q0_shares)
        qpos_value = _finite_real(q_pos_shares)
        if lambda_value is None or q0_value is None or qpos_value is None:
            return 0
        if lambda_value < 0.0 or q0_value <= 0.0 or qpos_value < 0.0:
            return 0
        return self.lib.queue_gate_evaluate_auto(
            ctypes.byref(self.params),
            self._grid_array,
            ctypes.c_double(lambda_value),
            ctypes.c_double(q0_value),
            ctypes.c_double(qpos_value),
        )

    def evaluate_scalar(
        self,
        lambda_0: float,
        Q0_shares: float = 0.0,
        q_pos_shares: float = 0.0,
        *,
        Q0_contracts: Optional[float] = None,
        q_pos_contracts: Optional[float] = None,
    ) -> int:
        """Evaluates gate using scalar reference kernel."""
        if Q0_contracts is not None:
            Q0_shares = Q0_contracts
        if q_pos_contracts is not None:
            q_pos_shares = q_pos_contracts
        lambda_value = _finite_real(lambda_0)
        q0_value = _finite_real(Q0_shares)
        qpos_value = _finite_real(q_pos_shares)
        if lambda_value is None or q0_value is None or qpos_value is None:
            return 0
        if lambda_value < 0.0 or q0_value <= 0.0 or qpos_value < 0.0:
            return 0
        return self.lib.queue_gate_evaluate_scalar(
            ctypes.byref(self.params),
            self._grid_array,
            ctypes.c_double(lambda_value),
            ctypes.c_double(q0_value),
            ctypes.c_double(qpos_value),
        )

    def evaluate_avx2(
        self,
        lambda_0: float,
        Q0_shares: float = 0.0,
        q_pos_shares: float = 0.0,
        *,
        Q0_contracts: Optional[float] = None,
        q_pos_contracts: Optional[float] = None,
    ) -> int:
        """Evaluates gate using native AVX2 + FMA3 kernel."""
        if Q0_contracts is not None:
            Q0_shares = Q0_contracts
        if q_pos_contracts is not None:
            q_pos_shares = q_pos_contracts
        lambda_value = _finite_real(lambda_0)
        q0_value = _finite_real(Q0_shares)
        qpos_value = _finite_real(q_pos_shares)
        if lambda_value is None or q0_value is None or qpos_value is None:
            return 0
        if lambda_value < 0.0 or q0_value <= 0.0 or qpos_value < 0.0:
            return 0
        return self.lib.queue_gate_evaluate_avx2(
            ctypes.byref(self.params),
            self._grid_array,
            ctypes.c_double(lambda_value),
            ctypes.c_double(q0_value),
            ctypes.c_double(qpos_value),
        )

    def evaluate_batch(
        self,
        lambda_0_arr: np.ndarray,
        Q0_shares_arr: np.ndarray,
        q_pos_shares_arr: np.ndarray,
    ) -> np.ndarray:
        """
        High-throughput SIMD batch evaluation across arrays of market states.
        Avoids per-call Python-to-C ctypes invocation overhead.
        """
        lam_c = np.ascontiguousarray(lambda_0_arr, dtype=np.float64)
        q0_c = np.ascontiguousarray(Q0_shares_arr, dtype=np.float64)
        qpos_c = np.ascontiguousarray(q_pos_shares_arr, dtype=np.float64)

        if not (len(lam_c) == len(q0_c) == len(qpos_c)):
            raise ValueError(
                f"Array length mismatch: lambda_0 ({len(lam_c)}), "
                f"Q0 ({len(q0_c)}), q_pos ({len(qpos_c)})"
            )

        n = len(lam_c)
        out = np.zeros(n, dtype=np.int32)

        p_lam = lam_c.ctypes.data_as(ctypes.POINTER(ctypes.c_double))
        p_q0 = q0_c.ctypes.data_as(ctypes.POINTER(ctypes.c_double))
        p_qpos = qpos_c.ctypes.data_as(ctypes.POINTER(ctypes.c_double))
        p_out = out.ctypes.data_as(ctypes.POINTER(ctypes.c_int))

        self.lib.queue_gate_evaluate_batch(
            ctypes.byref(self.params),
            self._grid_array,
            p_lam,
            p_q0,
            p_qpos,
            p_out,
            ctypes.c_int(n),
        )
        return out


# Backward compatibility alias
ArgonFastGate = QueueInvariantFastGate
