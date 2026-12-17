/* SPDX-License-Identifier: MIT */
/* ViolinGpuBenchCore.h — Host-testable pure C/C++ math, CLI argument parsing,
 * blur pyramid dimensioning, and SGEMM numerical verifier for violin_gpu_microbench.
 */
#ifndef VIOLIN_GPU_BENCH_CORE_H
#define VIOLIN_GPU_BENCH_CORE_H

#include <stddef.h>
#include <stdint.h>
#ifndef VIOLIN_ANDROID_BIONIC
#include <stdlib.h>
#include <string.h>
#endif

#ifdef __cplusplus
extern "C" {
#endif

#define VGB_DEFAULT_BLUR_W 3200u
#define VGB_DEFAULT_BLUR_H 2136u

typedef struct {
    int bw_iters;
    int alu_reps;
    int sgemm_reps;
    int blur_frames;
    int dispatch_n;
    int submit_m;
    int quick;
    int json;
    int show_help;
    uint32_t blur_w;
    uint32_t blur_h;
} vgb_config_t;

typedef struct {
    uint32_t full_w;
    uint32_t full_h;
    uint32_t half_w;
    uint32_t half_h;
    uint32_t quar_w;
    uint32_t quar_h;
} vgb_blur_dims_t;

typedef struct {
    double avg_ms;
    double p50_ms;
    double p95_ms;
    double min_ms;
    double max_ms;
    double fps;
} vgb_timing_stats_t;

static inline int vgb_cmp_double_asc(const void *a, const void *b) {
    const double da = *(const double *)a;
    const double db = *(const double *)b;
    return (da > db) - (da < db);
}

static inline double vgb_bw_gbps(uint64_t bytes_per_buf, int passes, double elapsed_ms) {
    if (elapsed_ms <= 0.0 || bytes_per_buf == 0ULL || passes <= 0) {
        return 0.0;
    }
    const double total_gb = ((double)bytes_per_buf * 2.0 * (double)passes) / 1e9;
    return total_gb / (elapsed_ms / 1000.0);
}

static inline double vgb_alu_gflops(uint32_t threads, uint32_t inner_iters, uint32_t flops_per_iter,
                                    uint32_t reps, double elapsed_ms) {
    if (elapsed_ms <= 0.0 || threads == 0u || inner_iters == 0u || flops_per_iter == 0u || reps == 0u) {
        return 0.0;
    }
    const double total_flops =
        (double)threads * (double)inner_iters * (double)flops_per_iter * (double)reps;
    return (total_flops / 1e9) / (elapsed_ms / 1000.0);
}

static inline double vgb_sgemm_gflops(uint32_t n, uint32_t reps, double elapsed_ms) {
    if (elapsed_ms <= 0.0 || n == 0u || reps == 0u) {
        return 0.0;
    }
    const double total_flops = 2.0 * (double)n * (double)n * (double)n * (double)reps;
    return (total_flops / 1e9) / (elapsed_ms / 1000.0);
}

static inline double vgb_dispatch_us_per_op(double elapsed_ms, uint32_t count) {
    if (elapsed_ms <= 0.0 || count == 0u) {
        return 0.0;
    }
    return (elapsed_ms * 1000.0) / (double)count;
}

/* Exact CPU reference for the deterministic SGEMM matrices:
 *   A[i] = (float)(i & 7) * 0.1f
 *   B[i] = (float)((i + 3) & 7) * 0.1f
 */
static inline double vgb_sgemm_ref_element(uint32_t n, uint32_t row, uint32_t col) {
    double acc = 0.0;
    for (uint32_t k = 0u; k < n; ++k) {
        const uint32_t ia = row * n + k;
        const uint32_t ib = k * n + col;
        const float a = (float)(ia & 7u) * 0.1f;
        const float b = (float)((ib + 3u) & 7u) * 0.1f;
        acc += (double)a * (double)b;
    }
    return acc;
}

static inline void vgb_compute_stats(const double *samples, size_t n, vgb_timing_stats_t *out) {
    if (out == NULL) {
        return;
    }
    memset(out, 0, sizeof(*out));
    if (samples == NULL || n == 0u) {
        return;
    }
    double stack_buf[128];
    double *sorted = stack_buf;
    if (n > 128u) {
        sorted = (double *)malloc(n * sizeof(double));
        if (sorted == NULL) {
            return;
        }
    }
    double sum = 0.0;
    for (size_t i = 0u; i < n; ++i) {
        sorted[i] = samples[i];
        sum += samples[i];
    }
    qsort(sorted, n, sizeof(double), vgb_cmp_double_asc);
    out->avg_ms = sum / (double)n;
    out->min_ms = sorted[0];
    out->max_ms = sorted[n - 1u];
    out->p50_ms = (n & 1u) ? sorted[n / 2u] : 0.5 * (sorted[n / 2u - 1u] + sorted[n / 2u]);
    size_t idx95 = (size_t)((double)(n - 1u) * 0.95);
    if (idx95 >= n) {
        idx95 = n - 1u;
    }
    out->p95_ms = sorted[idx95];
    out->fps = (out->avg_ms > 0.0) ? (1000.0 / out->avg_ms) : 0.0;
    if (sorted != stack_buf) {
        free(sorted);
    }
}

static inline void vgb_blur_stage_dims(uint32_t full_w, uint32_t full_h, vgb_blur_dims_t *out) {
    if (out == NULL) {
        return;
    }
    uint32_t fw = full_w;
    uint32_t fh = full_h;
    if (fw < 64u) fw = 64u;
    if (fh < 64u) fh = 64u;
    if (fw > 8192u) fw = 8192u;
    if (fh > 8192u) fh = 8192u;
    /* Align down to multiple of 4 so half and quarter levels stay exact integers */
    fw &= ~3u;
    fh &= ~3u;
    out->full_w = fw;
    out->full_h = fh;
    out->half_w = fw / 2u;
    out->half_h = fh / 2u;
    out->quar_w = fw / 4u;
    out->quar_h = fh / 4u;
}

static inline void vgb_default_config(vgb_config_t *cfg) {
    cfg->bw_iters = 16;
    cfg->alu_reps = 8;
    cfg->sgemm_reps = 10;
    cfg->blur_frames = 30;
    cfg->dispatch_n = 500;
    cfg->submit_m = 100;
    cfg->quick = 0;
    cfg->json = 0;
    cfg->show_help = 0;
    cfg->blur_w = VGB_DEFAULT_BLUR_W;
    cfg->blur_h = VGB_DEFAULT_BLUR_H;
}

static inline int vgb_parse_pos_int(const char *s, int min_v, int max_v, int *out) {
    if (s == NULL || *s == '\0' || out == NULL) {
        return -1;
    }
    char *end = NULL;
    long v = strtol(s, &end, 10);
    if (end == s || *end != '\0' || v < (long)min_v || v > (long)max_v) {
        return -1;
    }
    *out = (int)v;
    return 0;
}

static inline int vgb_parse_cli_args(int argc, const char *const *argv, vgb_config_t *cfg) {
    if (cfg == NULL) {
        return -1;
    }
    vgb_default_config(cfg);
    int explicit_iters = 0;
    for (int i = 1; i < argc; ++i) {
        const char *a = argv[i];
        if (strcmp(a, "--help") == 0 || strcmp(a, "-h") == 0) {
            cfg->show_help = 1;
        } else if (strcmp(a, "--json") == 0) {
            cfg->json = 1;
        } else if (strcmp(a, "--quick") == 0) {
            cfg->quick = 1;
            if (!explicit_iters) {
                cfg->bw_iters = 4;
            }
            cfg->alu_reps = 2;
            cfg->sgemm_reps = 3;
            cfg->blur_frames = 8;
            cfg->dispatch_n = 100;
            cfg->submit_m = 25;
        } else if (strcmp(a, "--iters") == 0 && i + 1 < argc) {
            int val = 0;
            if (vgb_parse_pos_int(argv[++i], 1, 256, &val) != 0) {
                return -1;
            }
            cfg->bw_iters = val;
            explicit_iters = 1;
        } else if (strncmp(a, "--iters=", 8) == 0) {
            int val = 0;
            if (vgb_parse_pos_int(a + 8, 1, 256, &val) != 0) {
                return -1;
            }
            cfg->bw_iters = val;
            explicit_iters = 1;
        } else if (strcmp(a, "--blur-width") == 0 && i + 1 < argc) {
            int val = 0;
            if (vgb_parse_pos_int(argv[++i], 64, 8192, &val) != 0) {
                return -1;
            }
            cfg->blur_w = (uint32_t)val;
        } else if (strcmp(a, "--blur-height") == 0 && i + 1 < argc) {
            int val = 0;
            if (vgb_parse_pos_int(argv[++i], 64, 8192, &val) != 0) {
                return -1;
            }
            cfg->blur_h = (uint32_t)val;
        } else {
            return -1;
        }
    }
    return 0;
}

#ifdef __cplusplus
}
#endif

#endif /* VIOLIN_GPU_BENCH_CORE_H */
