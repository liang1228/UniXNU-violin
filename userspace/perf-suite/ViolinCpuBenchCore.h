/* SPDX-License-Identifier: MIT */
/* ViolinCpuBenchCore.h — Host-testable pure C11 CPU memory bandwidth, pointer-chase
 * latency, SSBS store-bypass / zlib-histogram microbenchmark kernels, and stats helpers.
 *
 * Zero Apple/Darwin-only headers: builds cleanly under Linux GCC/Clang (ASan+UBSan)
 * and arm64e-apple-ios27.0 Clang.
 */
#ifndef VIOLIN_CPU_BENCH_CORE_H
#define VIOLIN_CPU_BENCH_CORE_H

#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#if defined(__aarch64__) && !defined(__clang__)
#include <arm_neon.h>
#endif

#ifdef __cplusplus
extern "C" {
#endif

#define VCB_CHASE_STRIDE_BYTES 64u
#define VCB_ZLIB_HASH_BITS     15u
#define VCB_ZLIB_HASH_SIZE     (1u << VCB_ZLIB_HASH_BITS)
#define VCB_ZLIB_HASH_MASK     (VCB_ZLIB_HASH_SIZE - 1u)
#define VCB_ZLIB_WIN_SIZE      32768u
#define VCB_ZLIB_WIN_MASK      (VCB_ZLIB_WIN_SIZE - 1u)

static inline int vcb_cmp_double_asc(const void *a, const void *b) {
    const double da = *(const double *)a;
    const double db = *(const double *)b;
    return (da > db) - (da < db);
}

static inline double vcb_median_double(const double *vals, size_t n) {
    if (vals == NULL || n == 0u) {
        return 0.0;
    }
    double stack_buf[64];
    double *tmp = stack_buf;
    if (n > 64u) {
        tmp = (double *)malloc(n * sizeof(double));
        if (tmp == NULL) {
            return vals[0];
        }
    }
    memcpy(tmp, vals, n * sizeof(double));
    qsort(tmp, n, sizeof(double), vcb_cmp_double_asc);
    double med = (n & 1u) ? tmp[n / 2u] : 0.5 * (tmp[n / 2u - 1u] + tmp[n / 2u]);
    if (tmp != stack_buf) {
        free(tmp);
    }
    return med;
}

static inline double vcb_bw_gbps(double total_bytes, double elapsed_sec) {
    if (elapsed_sec <= 0.0 || total_bytes <= 0.0) {
        return 0.0;
    }
    return (total_bytes / elapsed_sec) / 1e9;
}

static inline double vcb_mbps(double total_bytes, double elapsed_sec) {
    if (elapsed_sec <= 0.0 || total_bytes <= 0.0) {
        return 0.0;
    }
    return (total_bytes / elapsed_sec) / 1e6;
}

static inline double vcb_latency_ns(double elapsed_sec, uint64_t steps) {
    if (elapsed_sec <= 0.0 || steps == 0ULL) {
        return 0.0;
    }
    return (elapsed_sec * 1e9) / (double)steps;
}

static inline int vcb_recommended_iters(size_t buf_bytes, int quick) {
    /* Aim for ~512 MiB total traffic per sample (128 MiB in --quick mode) */
    const size_t target_bytes = quick ? (128u * 1024u * 1024u) : (512u * 1024u * 1024u);
    if (buf_bytes == 0u) {
        return 1;
    }
    size_t iters = target_bytes / buf_bytes;
    if (iters < 2u) {
        iters = quick ? 2u : 4u;
    }
    if (iters > 8192u) {
        iters = 8192u;
    }
    return (int)iters;
}

static inline uint64_t vcb_splitmix64(uint64_t *state) {
    uint64_t z = (*state += 0x9E3779B97F4A7C15ULL);
    z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9ULL;
    z = (z ^ (z >> 27)) * 0x94D049BB133111EBULL;
    return z ^ (z >> 31);
}

static inline void vcb_fill_deterministic_bytes(uint8_t *dst, size_t len, uint64_t seed) {
    uint64_t st = seed;
    size_t i = 0u;
    while (i + 8u <= len) {
        uint64_t v = vcb_splitmix64(&st);
        /* Mix realistic semi-compressible byte entropy (zlib-like distribution) */
        for (size_t b = 0u; b < 8u; ++b) {
            uint8_t raw = (uint8_t)((v >> (b * 8u)) & 0xFFu);
            dst[i + b] = ((i + b) & 3u) == 0u ? (uint8_t)(raw & 0x3Fu) : raw;
        }
        i += 8u;
    }
    while (i < len) {
        dst[i] = (uint8_t)(vcb_splitmix64(&st) & 0xFFu);
        i++;
    }
}

/* Sequential 8x-unrolled memory kernels (matching Snapdragon-Hackintosh cpu_mem_bw accounting) */
static inline uint64_t vcb_kernel_seq_read(const uint64_t *a, size_t start_idx, size_t end_idx, int iters) {
    const size_t e = end_idx & ~(size_t)7u;
#if defined(__aarch64__) && !defined(__clang__)
    /* GCC does not SLP-vectorize 4 scalar accumulators into 128-bit NEON loads; match Clang's ldp q,q. */
    uint64x2_t v0 = vdupq_n_u64(0), v1 = vdupq_n_u64(0);
    uint64x2_t v2 = vdupq_n_u64(0), v3 = vdupq_n_u64(0);
    for (int it = 0; it < iters; ++it) {
        for (size_t i = start_idx; i < e; i += 8u) {
            v0 = vaddq_u64(v0, vld1q_u64(&a[i + 0u]));
            v1 = vaddq_u64(v1, vld1q_u64(&a[i + 2u]));
            v2 = vaddq_u64(v2, vld1q_u64(&a[i + 4u]));
            v3 = vaddq_u64(v3, vld1q_u64(&a[i + 6u]));
        }
    }
    uint64x2_t sum = vaddq_u64(vaddq_u64(v0, v1), vaddq_u64(v2, v3));
    return vgetq_lane_u64(sum, 0) + vgetq_lane_u64(sum, 1);
#else
    uint64_t acc0 = 0ULL, acc1 = 0ULL, acc2 = 0ULL, acc3 = 0ULL;
    for (int it = 0; it < iters; ++it) {
        for (size_t i = start_idx; i < e; i += 8u) {
            acc0 += a[i + 0u] + a[i + 4u];
            acc1 += a[i + 1u] + a[i + 5u];
            acc2 += a[i + 2u] + a[i + 6u];
            acc3 += a[i + 3u] + a[i + 7u];
        }
    }
    return acc0 + acc1 + acc2 + acc3;
#endif
}

static inline uint64_t vcb_kernel_seq_write(uint64_t *a, size_t start_idx, size_t end_idx, int iters, uint64_t base_val) {
    const size_t e = end_idx & ~(size_t)7u;
    for (int it = 0; it < iters; ++it) {
        const uint64_t v = base_val + (uint64_t)it;
        for (size_t i = start_idx; i < e; i += 8u) {
            a[i + 0u] = v;
            a[i + 1u] = v;
            a[i + 2u] = v;
            a[i + 3u] = v;
            a[i + 4u] = v;
            a[i + 5u] = v;
            a[i + 6u] = v;
            a[i + 7u] = v;
        }
    }
    return (start_idx < e) ? a[start_idx] : 0ULL;
}

static inline uint64_t vcb_kernel_seq_copy(uint64_t *a, const uint64_t *b, size_t start_idx, size_t end_idx, int iters) {
    const size_t e = end_idx & ~(size_t)7u;
    for (int it = 0; it < iters; ++it) {
        for (size_t i = start_idx; i < e; i += 8u) {
            a[i + 0u] = b[i + 0u];
            a[i + 1u] = b[i + 1u];
            a[i + 2u] = b[i + 2u];
            a[i + 3u] = b[i + 3u];
            a[i + 4u] = b[i + 4u];
            a[i + 5u] = b[i + 5u];
            a[i + 6u] = b[i + 6u];
            a[i + 7u] = b[i + 7u];
        }
    }
    return (start_idx < e) ? a[start_idx] : 0ULL;
}

static inline uint64_t vcb_kernel_seq_triad(uint64_t *a, const uint64_t *b, const uint64_t *c,
                                            size_t start_idx, size_t end_idx, int iters) {
    const size_t e = end_idx & ~(size_t)7u;
    const uint64_t k = 3ULL;
    for (int it = 0; it < iters; ++it) {
        for (size_t i = start_idx; i < e; i += 8u) {
            a[i + 0u] = b[i + 0u] + k * c[i + 0u];
            a[i + 1u] = b[i + 1u] + k * c[i + 1u];
            a[i + 2u] = b[i + 2u] + k * c[i + 2u];
            a[i + 3u] = b[i + 3u] + k * c[i + 3u];
            a[i + 4u] = b[i + 4u] + k * c[i + 4u];
            a[i + 5u] = b[i + 5u] + k * c[i + 5u];
            a[i + 6u] = b[i + 6u] + k * c[i + 6u];
            a[i + 7u] = b[i + 7u] + k * c[i + 7u];
        }
    }
    return (start_idx < e) ? a[start_idx] : 0ULL;
}

/* Build a single-cycle Hamiltonian pointer-chase ring at 64-byte cache-line stride
 * using Sattolo's algorithm (guaranteed single cycle of exact length `nodes`).
 */
static inline size_t vcb_build_chase_ring(uint64_t *ring_u64, size_t bytes, uint64_t seed) {
    const size_t stride_words = VCB_CHASE_STRIDE_BYTES / sizeof(uint64_t);
    const size_t nodes = bytes / VCB_CHASE_STRIDE_BYTES;
    if (ring_u64 == NULL || nodes == 0u) {
        return 0u;
    }
    if (nodes == 1u) {
        ring_u64[0] = 0ULL;
        return 1u;
    }
    size_t *perm = (size_t *)malloc(nodes * sizeof(size_t));
    if (perm == NULL) {
        return 0u;
    }
    for (size_t i = 0u; i < nodes; ++i) {
        perm[i] = i;
    }
    uint64_t st = seed;
    /* Sattolo shuffle over perm[1..nodes-1] guarantees every index visited once */
    for (size_t i = nodes - 1u; i > 0u; --i) {
        size_t j = (size_t)(vcb_splitmix64(&st) % i);
        size_t tmp = perm[i];
        perm[i] = perm[j];
        perm[j] = tmp;
    }
    /* Link perm[0] -> perm[1] -> ... -> perm[nodes-1] -> perm[0] */
    for (size_t k = 0u; k < nodes; ++k) {
        size_t cur = perm[k];
        size_t nxt = perm[(k + 1u) % nodes];
        ring_u64[cur * stride_words] = (uint64_t)(nxt * stride_words);
    }
    free(perm);
    return nodes;
}

/* 16x unrolled dependent pointer chase (strict serial dependency defeats OoO overlap) */
static inline uint64_t vcb_run_chase_steps(const uint64_t *ring_u64, uint64_t start_idx, uint64_t steps) {
    uint64_t idx = start_idx;
    uint64_t n16 = steps / 16ULL;
    uint64_t rem = steps % 16ULL;
    for (uint64_t i = 0ULL; i < n16; ++i) {
        idx = ring_u64[idx]; idx = ring_u64[idx]; idx = ring_u64[idx]; idx = ring_u64[idx];
        idx = ring_u64[idx]; idx = ring_u64[idx]; idx = ring_u64[idx]; idx = ring_u64[idx];
        idx = ring_u64[idx]; idx = ring_u64[idx]; idx = ring_u64[idx]; idx = ring_u64[idx];
        idx = ring_u64[idx]; idx = ring_u64[idx]; idx = ring_u64[idx]; idx = ring_u64[idx];
    }
    for (uint64_t i = 0ULL; i < rem; ++i) {
        idx = ring_u64[idx];
    }
    return idx;
}

/* SSBS-sensitive store-bypass microbenchmark:
 * Computes a short latency-bound store index (`s_idx`) and writes `store_buf[s_idx]`
 * immediately before loading `load_buf[l_idx]` whose address is independent and ready
 * earlier. Because `store_buf` and `load_buf` are non-restrict pointers (and can alias),
 * hardware with PSTATE.SSBS=1 speculatively executes the younger load ahead of the
 * unresolved older store address, whereas PSTATE.SSBS=0 serializes every load behind
 * the store address calculation.
 */
static __attribute__((noinline)) uint64_t vcb_kernel_ssbs_store_bypass(
    uint32_t *store_buf,
    uint32_t *load_buf,
    size_t len,
    uint32_t iters
) {
    if (store_buf == NULL || load_buf == NULL || len < 16u || iters == 0u) {
        return 0ULL;
    }
    /* Power-of-two mask (round down to highest power of two <= len) */
    size_t mask = 1u;
    while ((mask << 1u) <= len) {
        mask <<= 1u;
    }
    mask -= 1u;

    uint32_t s_chain = 0x13579BDFu;
    uint32_t l_idx = 7u;
    uint64_t acc = 0ULL;

    for (uint32_t it = 0u; it < iters; ++it) {
        /* 4-step dependent address chain delays store address generation */
        s_chain = (s_chain * 1664525u + 1013904223u);
        s_chain ^= (s_chain >> 13);
        uint32_t s0 = (s_chain & (uint32_t)mask);
        uint32_t l0 = ((l_idx + 19u) & (uint32_t)mask);
        store_buf[s0] = s_chain ^ it;
        uint32_t v0 = load_buf[l0];

        s_chain = (s_chain * 1664525u + 1013904223u);
        s_chain ^= (s_chain >> 11);
        uint32_t s1 = (s_chain & (uint32_t)mask);
        uint32_t l1 = ((l_idx + 53u) & (uint32_t)mask);
        store_buf[s1] = s_chain + v0;
        uint32_t v1 = load_buf[l1];

        s_chain = (s_chain * 1664525u + 1013904223u);
        s_chain ^= (s_chain >> 7);
        uint32_t s2 = (s_chain & (uint32_t)mask);
        uint32_t l2 = ((l_idx + 97u) & (uint32_t)mask);
        store_buf[s2] = s_chain ^ v1;
        uint32_t v2 = load_buf[l2];

        s_chain = (s_chain * 1664525u + 1013904223u);
        s_chain ^= (s_chain >> 15);
        uint32_t s3 = (s_chain & (uint32_t)mask);
        uint32_t l3 = ((l_idx + 131u) & (uint32_t)mask);
        store_buf[s3] = s_chain + v2;
        uint32_t v3 = load_buf[l3];

        acc += (uint64_t)v0 + (uint64_t)v1 + (uint64_t)v2 + (uint64_t)v3;
        l_idx = (l_idx + 29u) & (uint32_t)mask;
    }
    return acc ^ (uint64_t)s_chain;
}

/* Byte-histogram microbenchmark (4-way split counters -> store-load forwarding stress) */
static __attribute__((noinline)) uint64_t vcb_kernel_byte_histogram(
    const uint8_t *data,
    size_t len,
    uint32_t hist_out[256]
) {
    uint32_t h0[256], h1[256], h2[256], h3[256];
    memset(h0, 0, sizeof(h0));
    memset(h1, 0, sizeof(h1));
    memset(h2, 0, sizeof(h2));
    memset(h3, 0, sizeof(h3));

    size_t i = 0u;
    for (; i + 4u <= len; i += 4u) {
        h0[data[i + 0u]]++;
        h1[data[i + 1u]]++;
        h2[data[i + 2u]]++;
        h3[data[i + 3u]]++;
    }
    for (; i < len; ++i) {
        h0[data[i]]++;
    }

    uint64_t chk = 0ULL;
    for (size_t b = 0u; b < 256u; ++b) {
        uint32_t sum = h0[b] + h1[b] + h2[b] + h3[b];
        if (hist_out != NULL) {
            hist_out[b] = sum;
        }
        chk += (uint64_t)sum * (uint64_t)(b + 1u);
    }
    return chk;
}

/* Zlib-style sliding-window hash-chain update (classic store-bypass + forwarding hotspot) */
static __attribute__((noinline)) uint64_t vcb_kernel_zlib_hash_chain(
    const uint8_t *data,
    size_t len,
    uint32_t head[VCB_ZLIB_HASH_SIZE],
    uint16_t prev[VCB_ZLIB_WIN_SIZE]
) {
    if (data == NULL || len < 4u || head == NULL || prev == NULL) {
        return 0ULL;
    }
    memset(head, 0, VCB_ZLIB_HASH_SIZE * sizeof(uint32_t));
    memset(prev, 0, VCB_ZLIB_WIN_SIZE * sizeof(uint16_t));

    uint32_t h = ((uint32_t)data[0] << 5) ^ (uint32_t)data[1];
    uint64_t match_acc = 0ULL;
    for (size_t pos = 0u; pos + 3u < len; ++pos) {
        h = ((h << 5) ^ (uint32_t)data[pos + 2u]) & VCB_ZLIB_HASH_MASK;
        uint32_t prev_pos = head[h];
        prev[pos & VCB_ZLIB_WIN_MASK] = (uint16_t)(prev_pos & VCB_ZLIB_WIN_MASK);
        head[h] = (uint32_t)(pos + 1u);
        if (prev_pos > 0u) {
            size_t ref = (size_t)(prev_pos - 1u);
            if (ref < pos && data[ref] == data[pos] && data[ref + 1u] == data[pos + 1u]) {
                match_acc += (uint64_t)(pos - ref) ^ (uint64_t)data[pos + 2u];
            }
        }
    }
    return match_acc + (uint64_t)h + 1ULL;
}

#ifdef __cplusplus
}
#endif

#endif /* VIOLIN_CPU_BENCH_CORE_H */
