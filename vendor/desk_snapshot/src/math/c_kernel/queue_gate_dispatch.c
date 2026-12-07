#include "queue_gate_types.h"
#include <stddef.h>

static queue_gate_eval_fn g_active_gate_fn = NULL;
static const char* g_active_isa_name = "UNINITIALIZED";

__attribute__((constructor))
static void queue_gate_detect_simd_capabilities(void) {
#if defined(__x86_64__) || defined(_M_X64)
    if (__builtin_cpu_supports("avx512f") && __builtin_cpu_supports("avx512vl") && __builtin_cpu_supports("avx512dq")) {
        g_active_gate_fn = queue_gate_evaluate_avx512;
        g_active_isa_name = "AVX-512F";
        return;
    }
    if (__builtin_cpu_supports("avx2") && __builtin_cpu_supports("fma")) {
        g_active_gate_fn = queue_gate_evaluate_avx2;
        g_active_isa_name = "AVX2+FMA3";
        return;
    }
#endif
    g_active_gate_fn = queue_gate_evaluate_scalar;
    g_active_isa_name = "SCALAR";
}

int queue_gate_evaluate_auto(
    const QueueGateSessionParams* params,
    const double* grid,
    double lambda_0,
    double Q0,
    double q_pos
) {
    if (__builtin_expect(!g_active_gate_fn, 0)) {
        queue_gate_detect_simd_capabilities();
    }
    return g_active_gate_fn(params, grid, lambda_0, Q0, q_pos);
}

void queue_gate_evaluate_batch(
    const QueueGateSessionParams* params,
    const double* grid,
    const double* lambda_0,
    const double* Q0,
    const double* q_pos,
    int* out,
    int n
) {
    if (!params || !grid || !lambda_0 || !Q0 || !q_pos || !out || n <= 0) return;
    if (__builtin_expect(!g_active_gate_fn, 0)) {
        queue_gate_detect_simd_capabilities();
    }
    if (g_active_gate_fn == queue_gate_evaluate_avx512) {
        for (int i = 0; i < n; ++i) {
            out[i] = queue_gate_evaluate_avx512(params, grid, lambda_0[i], Q0[i], q_pos[i]);
        }
    } else if (g_active_gate_fn == queue_gate_evaluate_avx2) {
        for (int i = 0; i < n; ++i) {
            out[i] = queue_gate_evaluate_avx2(params, grid, lambda_0[i], Q0[i], q_pos[i]);
        }
    } else {
        for (int i = 0; i < n; ++i) {
            out[i] = queue_gate_evaluate_scalar(params, grid, lambda_0[i], Q0[i], q_pos[i]);
        }
    }
}

const char* queue_gate_get_active_simd_isa(void) {
    if (!g_active_gate_fn) {
        queue_gate_detect_simd_capabilities();
    }
    return g_active_isa_name;
}

/* Backward compatibility wrappers */
int argon_evaluate_gate_auto(
    const QueueGateSessionParams* params,
    const double* grid,
    double lambda_0,
    double Q0,
    double q_pos
) {
    return queue_gate_evaluate_auto(params, grid, lambda_0, Q0, q_pos);
}

void argon_evaluate_gate_batch(
    const QueueGateSessionParams* params,
    const double* grid,
    const double* lambda_0,
    const double* Q0,
    const double* q_pos,
    int* out,
    int n
) {
    queue_gate_evaluate_batch(params, grid, lambda_0, Q0, q_pos, out, n);
}

const char* argon_get_active_simd_isa(void) {
    return queue_gate_get_active_simd_isa();
}
