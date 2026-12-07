#ifndef QUEUE_GATE_TYPES_H
#define QUEUE_GATE_TYPES_H

#include <stdint.h>
#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

#define QUEUE_GATE_GRID_NU 64
#define QUEUE_GATE_GRID_NV 64
#define QUEUE_GATE_GRID_TOTAL_ELEMENTS (QUEUE_GATE_GRID_NU * QUEUE_GATE_GRID_NV)
#define QUEUE_GATE_GRID_SIZE_BYTES (QUEUE_GATE_GRID_TOTAL_ELEMENTS * sizeof(double)) /* 32768 bytes = exactly 32 KB */

/* Backward compatibility macros */
#define ARGON_GRID_NU QUEUE_GATE_GRID_NU
#define ARGON_GRID_NV QUEUE_GATE_GRID_NV
#define ARGON_GRID_TOTAL_ELEMENTS QUEUE_GATE_GRID_TOTAL_ELEMENTS
#define ARGON_GRID_SIZE_BYTES QUEUE_GATE_GRID_SIZE_BYTES

/**
 * Pre-computed Session Constants aligned to 64-byte cache boundary.
 * Pinned permanently in registers / L1 data cache during live execution.
 */
typedef struct __attribute__((aligned(64))) {
    double M0_hat;          /* s_bar * M0 (baseline expected arrivals) */
    double M1_hat;          /* s_bar * M1 (slope expected arrivals) */
    double V0_hat;          /* s_bar^2 * (M0 + C0) (baseline arrival variance) */
    double V1_hat;          /* s_bar^2 * (M1 + C1) (slope arrival variance) */
    double mu;              /* baseline exogenous arrival rate */
    double h_tilde;         /* h_circ / beta (scaled temporal ruin exponent) */
    double vartheta_tilde;  /* vartheta_circ / s_bar (scaled spatial ruin exponent) */
    double E_T;             /* exp(-vartheta_circ * N_target) (upper barrier discount) */
    double K_sum;           /* k + J_bar (gross break loss multiplier) */
    double K_net_G;         /* (k - kappa) * G (premultiplied net hurdle * G) */
    double S_u;             /* 1.0 / step_u (grid coordinate scaling u) */
    double S_v;             /* 1.0 / step_v (grid coordinate scaling v) */
    double step_u;          /* grid spacing along u */
    double step_v;          /* grid spacing along v */
    double u_max;           /* maximum domain bound for u */
    double v_max;           /* maximum domain bound for v */
} QueueGateSessionParams;

/* Backward compatibility typedef */
typedef QueueGateSessionParams ArgonSessionParams;

/**
 * Function pointer type for execution gate evaluators.
 */
typedef int (*queue_gate_eval_fn)(
    const QueueGateSessionParams* params,
    const double* grid,
    double lambda_0,
    double Q0,
    double q_pos
);

/* Initializer for the 32 KB 2D L1d cache-aligned grid: exp(u - v) */
void queue_gate_init_grid(double* grid, double u_max, double v_max);
void argon_init_grid(double* grid, double u_max, double v_max);

/* Evaluation kernels */
int queue_gate_evaluate_scalar(
    const QueueGateSessionParams* params,
    const double* grid,
    double lambda_0,
    double Q0,
    double q_pos
);
int argon_evaluate_gate_scalar(
    const QueueGateSessionParams* params,
    const double* grid,
    double lambda_0,
    double Q0,
    double q_pos
);

int queue_gate_evaluate_avx2(
    const QueueGateSessionParams* params,
    const double* grid,
    double lambda_0,
    double Q0,
    double q_pos
);
int argon_evaluate_gate_avx2(
    const QueueGateSessionParams* params,
    const double* grid,
    double lambda_0,
    double Q0,
    double q_pos
);

int queue_gate_evaluate_avx512(
    const QueueGateSessionParams* params,
    const double* grid,
    double lambda_0,
    double Q0,
    double q_pos
);
int argon_evaluate_gate_avx512(
    const QueueGateSessionParams* params,
    const double* grid,
    double lambda_0,
    double Q0,
    double q_pos
);

/* Dynamic CPUID dispatch wrapper */
int queue_gate_evaluate_auto(
    const QueueGateSessionParams* params,
    const double* grid,
    double lambda_0,
    double Q0,
    double q_pos
);
int argon_evaluate_gate_auto(
    const QueueGateSessionParams* params,
    const double* grid,
    double lambda_0,
    double Q0,
    double q_pos
);

/* High-throughput batch evaluation */
void queue_gate_evaluate_batch(
    const QueueGateSessionParams* params,
    const double* grid,
    const double* lambda_0,
    const double* Q0,
    const double* q_pos,
    int* out,
    int n
);
void argon_evaluate_gate_batch(
    const QueueGateSessionParams* params,
    const double* grid,
    const double* lambda_0,
    const double* Q0,
    const double* q_pos,
    int* out,
    int n
);

/* Returns active SIMD ISA name ("AVX-512F", "AVX2+FMA3", or "SCALAR") */
const char* queue_gate_get_active_simd_isa(void);
const char* argon_get_active_simd_isa(void);

#ifdef __cplusplus
}
#endif

#endif /* QUEUE_GATE_TYPES_H */
