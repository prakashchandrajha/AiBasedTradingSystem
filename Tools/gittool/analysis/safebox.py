"""Second-order Taylor Safe-Box Polytope generator and surgical context envelope synthesis."""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional


def compute_safebox_bounds(
    jacobian_YX: List[List[float]],
    hessian_diagonal: Optional[List[List[float]]] = None,
    tau_q: float = 1.823,  # 10.103 - 8.280 contracts (+5% variance budget)
    tau_omega: float = 0.4182,  # 1.4182 - 1.0 margin
) -> List[float]:
    """Computes component-wise Safe-Box half-widths Delta_{max, j} across p coupled parameters."""
    if not jacobian_YX or not jacobian_YX[0]:
        return []

    p = len(jacobian_YX[0])
    tolerances = [tau_q, tau_omega]
    delta_max: List[float] = []

    for j in range(p):
        min_delta = float("inf")
        for i in range(min(len(jacobian_YX), len(tolerances))):
            j_val = abs(jacobian_YX[i][j])
            tau_i = tolerances[i]
            h_val = (
                abs(hessian_diagonal[i][j])
                if hessian_diagonal and i < len(hessian_diagonal) and j < len(hessian_diagonal[i])
                else 0.0
            )

            if h_val > 1e-9:
                # 2nd-order quadratic formula
                disc = j_val**2 + (2.0 * tau_i / p) * h_val
                delta_candidate = (-j_val + math.sqrt(disc)) / h_val
            else:
                # 1st-order linear budget allocation
                delta_candidate = (tau_i / p) / j_val if j_val > 1e-9 else 1.0

            min_delta = min(min_delta, delta_candidate)

        delta_max.append(min_delta)

    return delta_max


def generate_surgical_context_envelope(
    symbol_qualname: str,
    module_path: str,
    coupled_modules: List[str],
    safebox_parameters: Dict[str, Tuple[float, float]],
    active_nonce: str,
    operational_invariants: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Assembles a compact, sub-600 token Surgical Context Envelope for an AI coding agent."""
    envelope: Dict[str, Any] = {
        "context_envelope_version": "4.2",
        "session_nonce": active_nonce,
        "target_symbol": symbol_qualname,
        "target_module": module_path,
        "coupled_blast_radius": coupled_modules[:8],
        "safe_box_polytope": {
            param: {
                "admissible_range": [round(bounds[0], 4), round(bounds[1], 4)],
            }
            for param, bounds in safebox_parameters.items()
        },
        "operational_invariants": operational_invariants if operational_invariants is not None else {
            "q_crit_min": 8.28,
            "omega_star_min": 1.0,
            "max_variance_inflation": "+5.0%",
        },
        "guidance": (
            "Mutate ONLY within safe_box_polytope intervals. Any drift beyond halts commit."
            if coupled_modules or safebox_parameters
            else "No grounded coupled context or safe-box bounds were supplied; do not infer them."
        ),
    }
    return envelope


def format_context_envelope_yaml(envelope: Dict[str, Any]) -> str:
    """Formats surgical context envelope as compact YAML."""
    lines: List[str] = [
        f'context_envelope_version: "{envelope["context_envelope_version"]}"',
        f'session_nonce: "{envelope["session_nonce"]}"',
        f'target_symbol: "{envelope["target_symbol"]}"',
        f'target_module: "{envelope["target_module"]}"',
        "coupled_blast_radius:",
    ]
    for mod in envelope["coupled_blast_radius"]:
        lines.append(f'  - "{mod}"')

    lines.append("safe_box_polytope:")
    for param, data in envelope["safe_box_polytope"].items():
        rng = data["admissible_range"]
        lines.append(f"  {param}: [{rng[0]}, {rng[1]}]")

    lines.append("operational_invariants:")
    for k, v in envelope["operational_invariants"].items():
        lines.append(f"  {k}: {v}")

    lines.append(f'guidance: "{envelope["guidance"]}"')
    return "\n".join(lines)
