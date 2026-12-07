#include "queue_gate_types.h"
#include <math.h>

/**
 * Initializes the 32 KB 2D L1d cache-aligned grid: G[i_u, i_v] = exp(u_i - v_j)
 * Dimension: 64 x 64 = 4096 entries (32 KB), perfectly fitting in L1 data cache.
 */
void queue_gate_init_grid(double* grid, double u_max, double v_max) {
    if (!grid || u_max <= 0.0 || v_max <= 0.0) return;
    
    double step_u = u_max / (double)(QUEUE_GATE_GRID_NU - 1);
    double step_v = v_max / (double)(QUEUE_GATE_GRID_NV - 1);

    for (int iu = 0; iu < QUEUE_GATE_GRID_NU; ++iu) {
        double u_val = (double)iu * step_u;
        int row_offset = iu * QUEUE_GATE_GRID_NV;
        for (int iv = 0; iv < QUEUE_GATE_GRID_NV; ++iv) {
            double v_val = (double)iv * step_v;
            grid[row_offset + iv] = exp(u_val - v_val);
        }
    }
}

void argon_init_grid(double* grid, double u_max, double v_max) {
    queue_gate_init_grid(grid, u_max, v_max);
}
