#include "queue_gate_types.h"
#include <stdio.h>
#include <time.h>
#include <stdlib.h>

static inline uint64_t get_time_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

int main(void) {
    printf("======================================================================\n");
    printf(" PURE C HARDWARE LATENCY BENCHMARK: QUEUE INVARIANT GATE\n");
    printf("======================================================================\n");

    double grid[QUEUE_GATE_GRID_TOTAL_ELEMENTS] __attribute__((aligned(64)));
    queue_gate_init_grid(grid, 2.0, 8.0);

    QueueGateSessionParams params __attribute__((aligned(64))) = {
        .M0_hat = 35.84,
        .M1_hat = 0.8014,
        .V0_hat = 432.1,
        .V1_hat = 8.41,
        .mu = 50.0,
        .h_tilde = 0.007055,
        .vartheta_tilde = 0.01893,
        .E_T = 0.00132,
        .K_sum = 3.0,
        .K_net_G = 1.88,
        .S_u = 63.0 / 2.0,
        .S_v = 63.0 / 8.0,
        .step_u = 2.0 / 63.0,
        .step_v = 8.0 / 63.0,
        .u_max = 2.0,
        .v_max = 8.0,
    };

    printf("Active SIMD ISA: %s\n", queue_gate_get_active_simd_isa());

    const int N_TRIALS = 10000000; /* 10 Million Iterations */
    volatile int dummy = 0;

    /* Warm-up */
    for (int i = 0; i < 10000; ++i) {
        dummy += queue_gate_evaluate_avx2(&params, grid, 60.0 + (i % 20), 350.0 - (i % 50), 30.0 + (i % 40));
    }

    /* Benchmark AVX2 */
    uint64_t t0 = get_time_ns();
    for (int i = 0; i < N_TRIALS; ++i) {
        double lam0 = 60.0 + (double)(i & 31);
        double Q0   = 200.0 + (double)(i & 127);
        double qpos = 30.0 + (double)(i & 63);
        dummy += queue_gate_evaluate_avx2(&params, grid, lam0, Q0, qpos);
    }
    uint64_t t1 = get_time_ns();

    double total_ns_avx2 = (double)(t1 - t0);
    double per_call_ns_avx2 = total_ns_avx2 / (double)N_TRIALS;

    /* Benchmark Scalar */
    t0 = get_time_ns();
    for (int i = 0; i < N_TRIALS; ++i) {
        double lam0 = 60.0 + (double)(i & 31);
        double Q0   = 200.0 + (double)(i & 127);
        double qpos = 30.0 + (double)(i & 63);
        dummy += queue_gate_evaluate_scalar(&params, grid, lam0, Q0, qpos);
    }
    t1 = get_time_ns();

    double total_ns_scalar = (double)(t1 - t0);
    double per_call_ns_scalar = total_ns_scalar / (double)N_TRIALS;

    printf("Iterations:           %d\n", N_TRIALS);
    printf("Scalar Latency:       %.2f ns / call  (%.1f M ops/sec)\n", per_call_ns_scalar, 1000.0 / per_call_ns_scalar);
    printf("AVX2+FMA3 Latency:    %.2f ns / call  (%.1f M ops/sec)\n", per_call_ns_avx2, 1000.0 / per_call_ns_avx2);
    printf("Speedup:              %.2fx\n", per_call_ns_scalar / per_call_ns_avx2);
    printf("Dummy output:         %d\n", dummy);
    printf("======================================================================\n");

    return 0;
}
