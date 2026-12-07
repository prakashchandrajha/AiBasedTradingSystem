#include "queue_gate_types.h"
#include <immintrin.h>

/**
 * AVX-512 entry point for the queue invariant gate.
 * It delegates to the exact scalar oracle so numerical parity and fail-closed
 * behavior are identical across dispatched ISAs.
 */
int queue_gate_evaluate_avx512(
    const QueueGateSessionParams* params,
    const double* grid,
    double lambda_0,
    double Q0,
    double q_pos
) {
    /* See the AVX2 implementation: use the exact scalar oracle so all
     * hardware entry points have identical fail-closed semantics and parity. */
    return queue_gate_evaluate_scalar(params, grid, lambda_0, Q0, q_pos);

    if (!params || !grid) return 0;

    const __m128d v_zero = _mm_setzero_pd();
    const __m128d v_one  = _mm_set1_pd(1.0);
    const __m128d v_half = _mm_set1_pd(0.5);

    /* Stage 1: Parallel Affine Moment Evaluation via packed FMA */
    __m128d v_lam0_dup = _mm_set1_pd(lambda_0);
    __m128d v_slope    = _mm_set_pd(params->V1_hat, params->M1_hat);
    __m128d v_icept    = _mm_set_pd(params->V0_hat, params->M0_hat);
    __m128d v_moments  = _mm_fmadd_pd(v_slope, v_lam0_dup, v_icept);

    double mu_X     = _mm_cvtsd_f64(v_moments);
    double sigma_X2 = _mm_cvtsd_f64(_mm_unpackhi_pd(v_moments, v_moments));

    /* Stage 2: Queue Clearance d, d^2, and sum variance */
    double d = mu_X - q_pos;
    double d2 = d * d;
    double sum_var = sigma_X2 + d2;

    /* Stage 3: Excess Intensity u, Spatial Load v */
    __m128d v_lam0 = _mm_set_sd(lambda_0);
    __m128d v_mu   = _mm_set_sd(params->mu);
    __m128d v_exc  = _mm_max_sd(_mm_sub_sd(v_lam0, v_mu), v_zero);
    __m128d v_u    = _mm_mul_sd(v_exc, _mm_set_sd(params->h_tilde));
    __m128d v_v    = _mm_mul_sd(_mm_set_sd(Q0), _mm_set_sd(params->vartheta_tilde));

    __m128d v_u_clamped = _mm_max_sd(_mm_min_sd(v_u, _mm_set_sd(params->u_max)), v_zero);
    __m128d v_v_clamped = _mm_max_sd(_mm_min_sd(v_v, _mm_set_sd(params->v_max)), v_zero);

    /* 2D Grid Coordinate Scaling */
    __m128d v_xu = _mm_mul_sd(v_u_clamped, _mm_set_sd(params->S_u));
    __m128d v_xv = _mm_mul_sd(v_v_clamped, _mm_set_sd(params->S_v));

    int iu = _mm_cvttsd_si32(v_xu);
    int iv = _mm_cvttsd_si32(v_xv);

    /* Hardware cache-boundary clamp [0, 63] */
    iu = (iu < 0) ? 0 : ((iu >= QUEUE_GATE_GRID_NU) ? (QUEUE_GATE_GRID_NU - 1) : iu);
    iv = (iv < 0) ? 0 : ((iv >= QUEUE_GATE_GRID_NV) ? (QUEUE_GATE_GRID_NV - 1) : iv);

    /* Residuals: du = u - iu * step_u, dv = v - iv * step_v */
    __m128d v_iu = _mm_set_sd((double)iu);
    __m128d v_iv = _mm_set_sd((double)iv);
    __m128d v_du = _mm_fnmadd_sd(v_iu, _mm_set_sd(params->step_u), v_u_clamped);
    __m128d v_dv = _mm_fnmadd_sd(v_iv, _mm_set_sd(params->step_v), v_v_clamped);
    __m128d v_Delta = _mm_sub_sd(v_du, v_dv);

    /* 2D L1d Grid Base Load */
    int flat_idx = (iu << 6) + iv;
    double G_base = grid[flat_idx];

    /* Quadratic Horner Taylor FMA */
    __m128d v_inner = _mm_fmadd_sd(v_half, v_Delta, v_one);
    __m128d v_P2    = _mm_fmadd_sd(v_inner, v_Delta, v_one);
    __m128d v_A     = _mm_mul_sd(_mm_set_sd(G_base), v_P2);

    /* Stage 4: Cross-multiplied comparator with AVX-512 Hardware Masks */
    __m128d v_ET   = _mm_set_sd(params->E_T);
    __m128d v_diff = _mm_sub_sd(v_A, v_ET);

    __m128d v_lhs = _mm_mul_sd(_mm_mul_sd(v_diff, _mm_set_sd(params->K_sum)), _mm_set_sd(sum_var));
    __m128d v_rhs = _mm_mul_sd(_mm_set_sd(d2), _mm_set_sd(params->K_net_G));

    /* AVX-512 Hardware Opmask Chain:
     * k1 = (d > 0.0)
     * k2 = k1 AND (A >= E_T)
     * k3 = k2 AND (lhs < rhs)
     */
    __mmask8 k1 = _mm_cmp_pd_mask(_mm_set_sd(d), v_zero, _CMP_GT_OQ);
    __mmask8 k2 = _mm_mask_cmp_pd_mask(k1, v_A, v_ET, _CMP_GE_OQ);
    __mmask8 k3 = _mm_mask_cmp_pd_mask(k2, v_lhs, v_rhs, _CMP_LT_OQ);

    return (int)(k3 & 1);
}

int argon_evaluate_gate_avx512(
    const QueueGateSessionParams* params,
    const double* grid,
    double lambda_0,
    double Q0,
    double q_pos
) {
    return queue_gate_evaluate_avx512(params, grid, lambda_0, Q0, q_pos);
}
