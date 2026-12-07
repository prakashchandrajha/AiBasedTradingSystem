#include "queue_gate_types.h"
#include <math.h>

/**
 * Pure scalar IEEE-754 fail-closed execution gate reference.
 * Uses one exact exponential for parity with the Python reference; callers
 * should benchmark this correctness path rather than assume a libm-free hot
 * path.
 */
int queue_gate_evaluate_scalar(
    const QueueGateSessionParams* params,
    const double* grid,
    double lambda_0,
    double Q0,
    double q_pos
) {
    if (!params || !grid) return 0;

    /* IEEE-754 NaN / non-finite and physical-domain fail-closed checks. */
    if (!isfinite(lambda_0) || !isfinite(Q0) || !isfinite(q_pos)
        || lambda_0 < 0.0 || Q0 <= 0.0 || q_pos < 0.0) {
        return 0;
    }
    if (!isfinite(params->M0_hat) || !isfinite(params->M1_hat)
        || !isfinite(params->V0_hat) || !isfinite(params->V1_hat)
        || !isfinite(params->mu) || !isfinite(params->h_tilde)
        || !isfinite(params->vartheta_tilde) || !isfinite(params->E_T)
        || !isfinite(params->K_sum) || !isfinite(params->K_net_G)
        || params->mu <= 0.0 || params->h_tilde < 0.0
        || params->vartheta_tilde <= 0.0 || params->E_T < 0.0
        || params->K_sum <= 0.0 || params->K_net_G <= 0.0) {
        return 0;
    }

    /* Stage 1: Parallel Affine Hawkes Moments */
    double mu_X = params->M1_hat * lambda_0 + params->M0_hat;
    double sigma_X2 = params->V1_hat * lambda_0 + params->V0_hat;
    if (!isfinite(mu_X) || !isfinite(sigma_X2) || mu_X < 0.0 || sigma_X2 <= 0.0) {
        return 0;
    }

    /* Stage 2: Queue Clearance & Guard 1 (d > 0) */
    double d = mu_X - q_pos;
    if (d <= 0.0) {
        return 0; /* Guard 1: strictly positive clearance required */
    }

    double d2 = d * d;
    double sum_var = sigma_X2 + d2;
    if (!isfinite(d2) || !isfinite(sum_var)) {
        return 0;
    }

    /* Stage 3: Exact ruin-boundary exponent.  The original implementation
     * looked up exp(u-v) in a clamped 64x64 grid.  Clamping changed the
     * decision for valid high-intensity/large-queue states and broke parity
     * with the Python reference.  The grid remains part of the ABI for
     * callers, but correctness uses the same scalar exponent as Python. */
    double excess = lambda_0 - params->mu;
    if (excess < 0.0) excess = 0.0;
    double exponent = params->h_tilde * excess - params->vartheta_tilde * Q0;
    /* log(DBL_MAX), rounded down as a constant, avoids a second libm call. */
    if (!isfinite(exponent) || exponent > 709.782712893384) {
        return 0;
    }
    double A = exp(exponent);
    if (!isfinite(A)) {
        return 0;
    }

    /* Guard 2: Boundary check A >= E_T */
    if (A < params->E_T) {
        return 0;
    }

    /* Stage 4: Cross-multiplied comparator (lhs < rhs) */
    double lhs = params->K_sum * (A - params->E_T) * sum_var;
    double rhs = params->K_net_G * d2;
    if (!isfinite(lhs) || !isfinite(rhs)) {
        return 0;
    }

    return (lhs < rhs) ? 1 : 0;
}

int argon_evaluate_gate_scalar(
    const QueueGateSessionParams* params,
    const double* grid,
    double lambda_0,
    double Q0,
    double q_pos
) {
    return queue_gate_evaluate_scalar(params, grid, lambda_0, Q0, q_pos);
}
