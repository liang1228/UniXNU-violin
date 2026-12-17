/* SPDX-License-Identifier: MIT */
/* violin_cpu_mem_bw.c — iPadOS 27.0.1 arm64e CPU memory bandwidth, pointer-chase latency,
 * SSBS store-bypass / histogram microbench, and ARMv8 Crypto / CommonCrypto probe.
 *
 * Links ONLY libSystem (zero Foundation / UIKit / PrivateFrameworks).
 */
#include <CommonCrypto/CommonCryptor.h>
#include <CommonCrypto/CommonDigest.h>
#include <mach/mach_time.h>
#include <pthread.h>
#include <setjmp.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/sysctl.h>
#include <unistd.h>

#include "ViolinCpuBenchCore.h"

static double now_sec(void) {
    static mach_timebase_info_data_t tb = { 0u, 0u };
    if (tb.denom == 0u) {
        mach_timebase_info(&tb);
    }
    uint64_t ticks = mach_absolute_time();
    return ((double)ticks * (double)tb.numer / (double)tb.denom) * 1e-9;
}

static void *alloc_aligned_page(size_t bytes) {
    void *p = NULL;
    if (posix_memalign(&p, 16384u, bytes) != 0) {
        return NULL;
    }
    return p;
}

/* ---------- Sysctl / Feature / EL0 SSBS Probing ---------- */

static int query_sysctl_i64(const char *name, int64_t *out) {
    size_t sz = sizeof(*out);
    int64_t v = 0;
    if (sysctlbyname(name, &v, &sz, NULL, 0) == 0) {
        if (sz == sizeof(int32_t)) {
            int32_t v32 = 0;
            memcpy(&v32, &v, sizeof(v32));
            *out = (int64_t)v32;
        } else {
            *out = v;
        }
        return 0;
    }
    int32_t v32 = 0;
    sz = sizeof(v32);
    if (sysctlbyname(name, &v32, &sz, NULL, 0) == 0) {
        *out = (int64_t)v32;
        return 0;
    }
    *out = -1;
    return -1;
}

static int query_sysctl_str(const char *name, char *buf, size_t cap) {
    size_t sz = cap;
    if (sysctlbyname(name, buf, &sz, NULL, 0) == 0) {
        buf[cap - 1u] = '\0';
        return 0;
    }
    snprintf(buf, cap, "unknown");
    return -1;
}

static sigjmp_buf g_ssbs_jmp;
static void ssbs_sigill_handler(int sig) {
    (void)sig;
    siglongjmp(g_ssbs_jmp, 1);
}

static int probe_pstate_ssbs_el0(int64_t feat_ssbs) {
#if defined(__aarch64__)
    if (feat_ssbs <= 0) {
        return -1;
    }
    struct sigaction sa, old_sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = ssbs_sigill_handler;
    sigemptyset(&sa.sa_mask);
    if (sigaction(SIGILL, &sa, &old_sa) != 0) {
        return -1;
    }
    int result = -1;
    if (sigsetjmp(g_ssbs_jmp, 1) == 0) {
        uint64_t val = 0ULL;
        /* Architectural SSBS system register: S3_3_C4_C2_6, bit 12 = SSBS */
        __asm__ volatile("mrs %0, S3_3_C4_C2_6" : "=r"(val));
        result = (int)((val >> 12) & 1ULL);
    }
    sigaction(SIGILL, &old_sa, NULL);
    return result;
#else
    (void)feat_ssbs;
    return -1;
#endif
}

/* ---------- Result Collector for Structured Output & JSON ---------- */

typedef struct {
    char key[64];
    double value;
    char unit[24];
    char detail[128];
} bench_entry_t;

#define MAX_BENCH_ENTRIES 64

typedef struct {
    bench_entry_t entries[MAX_BENCH_ENTRIES];
    size_t count;
    int json_mode;
} result_set_t;

static void record_bench(result_set_t *rs, const char *key, double val, const char *unit, const char *detail) {
    if (rs->count < MAX_BENCH_ENTRIES) {
        bench_entry_t *e = &rs->entries[rs->count++];
        snprintf(e->key, sizeof(e->key), "%s", key);
        e->value = val;
        snprintf(e->unit, sizeof(e->unit), "%s", unit);
        snprintf(e->detail, sizeof(e->detail), "%s", detail ? detail : "");
    }
    if (!rs->json_mode) {
        if (detail && detail[0] != '\0') {
            printf("%s: %.2f %s (%s)\n", key, val, unit, detail);
        } else {
            printf("%s: %.2f %s\n", key, val, unit);
        }
        fflush(stdout);
    }
}

/* ---------- Multi-Threaded Sequential Memory Bandwidth ---------- */

typedef enum {
    OP_READ = 0,
    OP_WRITE = 1,
    OP_COPY = 2,
    OP_TRIAD = 3
} mem_op_t;

typedef struct {
    uint64_t *a;
    uint64_t *b;
    uint64_t *c;
    size_t start_idx;
    size_t end_idx;
    int iters;
    mem_op_t op;
    uint64_t sink;
    pthread_mutex_t *mtx;
    pthread_cond_t *cv;
    int *arrived;
    int *gen;
    int nthreads;
} bw_worker_t;

static void sync_barrier(bw_worker_t *w) {
    if (w->nthreads <= 1) {
        return;
    }
    pthread_mutex_lock(w->mtx);
    int g = *w->gen;
    if (++(*w->arrived) == w->nthreads) {
        *w->arrived = 0;
        (*w->gen)++;
        pthread_cond_broadcast(w->cv);
    } else {
        while (*w->gen == g) {
            pthread_cond_wait(w->cv, w->mtx);
        }
    }
    pthread_mutex_unlock(w->mtx);
}

static void run_bw_worker_kernel(bw_worker_t *w) {
    if (w->op == OP_READ) {
        w->sink = vcb_kernel_seq_read(w->a, w->start_idx, w->end_idx, w->iters);
    } else if (w->op == OP_WRITE) {
        w->sink = vcb_kernel_seq_write(w->a, w->start_idx, w->end_idx, w->iters, 0x123456789ABCDEF0ULL);
    } else if (w->op == OP_COPY) {
        w->sink = vcb_kernel_seq_copy(w->a, w->b, w->start_idx, w->end_idx, w->iters);
    } else {
        w->sink = vcb_kernel_seq_triad(w->a, w->b, w->c, w->start_idx, w->end_idx, w->iters);
    }
}

static void *bw_thread_entry(void *arg) {
    bw_worker_t *w = (bw_worker_t *)arg;
    sync_barrier(w);
    run_bw_worker_kernel(w);
    sync_barrier(w);
    return NULL;
}

static void bench_mem_op(result_set_t *rs, mem_op_t op, const char *op_tag, const char *sz_tag,
                         uint64_t *a, uint64_t *b, uint64_t *c, size_t n_u64,
                         int nthreads, int iters, int reps) {
    if (nthreads < 1) nthreads = 1;
    if (nthreads > 32) nthreads = 32;
    if (reps < 1) reps = 1;
    if (reps > 32) reps = 32;

    const double bytes_factor = (op == OP_READ || op == OP_WRITE) ? 1.0 : (op == OP_COPY ? 2.0 : 3.0);
    const double total_bytes = bytes_factor * (double)(n_u64 * sizeof(uint64_t)) * (double)iters;

    double samples[32];
    bw_worker_t args[32];
    pthread_t th[32];
    pthread_mutex_t mtx = PTHREAD_MUTEX_INITIALIZER;
    pthread_cond_t cv = PTHREAD_COND_INITIALIZER;
    int arrived = 0, gen = 0;

    size_t chunk = (n_u64 / (size_t)nthreads) & ~(size_t)7u;
    volatile uint64_t anti_opt = 0ULL;

    for (int r = -1; r < reps; ++r) {
        for (int t = 0; t < nthreads; ++t) {
            args[t].a = a;
            args[t].b = b;
            args[t].c = c;
            args[t].start_idx = (size_t)t * chunk;
            args[t].end_idx = (t == nthreads - 1) ? (n_u64 & ~(size_t)7u) : ((size_t)(t + 1) * chunk);
            args[t].iters = (r < 0) ? 1 : iters;
            args[t].op = op;
            args[t].sink = 0ULL;
            args[t].mtx = &mtx;
            args[t].cv = &cv;
            args[t].arrived = &arrived;
            args[t].gen = &gen;
            args[t].nthreads = nthreads;
            if (t > 0) {
                pthread_create(&th[t], NULL, bw_thread_entry, &args[t]);
            }
        }
        sync_barrier(&args[0]);
        double t0 = now_sec();
        run_bw_worker_kernel(&args[0]);
        sync_barrier(&args[0]);
        double dt = now_sec() - t0;

        anti_opt ^= args[0].sink;
        for (int t = 1; t < nthreads; ++t) {
            pthread_join(th[t], NULL);
            anti_opt ^= args[t].sink;
        }
        if (r >= 0) {
            samples[r] = vcb_bw_gbps(total_bytes, dt);
        }
    }

    double med = vcb_median_double(samples, (size_t)reps);
    double best = samples[0], worst = samples[0];
    for (int r = 1; r < reps; ++r) {
        if (samples[r] > best) best = samples[r];
        if (samples[r] < worst) worst = samples[r];
    }

    char key[64], detail[128];
    snprintf(key, sizeof(key), "BENCH_MEM_%s_%s_%dT", op_tag, sz_tag, nthreads);
    snprintf(detail, sizeof(detail), "best=%.2f min=%.2f iters=%d reps=%d", best, worst, iters, reps);
    record_bench(rs, key, med, "GB/s", detail);
    if (anti_opt == 0xDEADBEEFCAFEBABEULL) {
        fprintf(stderr, ".");
    }
}

/* ---------- Pointer-Chase Random Latency ---------- */

static void bench_pointer_chase(result_set_t *rs, const char *label, size_t bytes,
                                uint64_t steps, int reps) {
    uint64_t *ring = (uint64_t *)alloc_aligned_page(bytes);
    if (ring == NULL) {
        fprintf(stderr, "WARN: chase alloc failed for %s (%zu B)\n", label, bytes);
        return;
    }
    memset(ring, 0, bytes);
    size_t nodes = vcb_build_chase_ring(ring, bytes, 0x51A09E667F3BCC90ULL ^ (uint64_t)bytes);
    if (nodes == 0u) {
        free(ring);
        return;
    }
    /* Warmup */
    volatile uint64_t sink = vcb_run_chase_steps(ring, 0ULL, (uint64_t)nodes);
    double samples[16];
    if (reps > 16) reps = 16;
    for (int r = 0; r < reps; ++r) {
        double t0 = now_sec();
        uint64_t idx = vcb_run_chase_steps(ring, sink % (uint64_t)(bytes / sizeof(uint64_t)), steps);
        double dt = now_sec() - t0;
        sink ^= idx;
        samples[r] = vcb_latency_ns(dt, steps);
    }
    double med_ns = vcb_median_double(samples, (size_t)reps);
    char key[64], detail[128];
    snprintf(key, sizeof(key), "BENCH_LAT_%s", label);
    snprintf(detail, sizeof(detail), "nodes=%zu steps=%llu reps=%d",
             nodes, (unsigned long long)steps, reps);
    record_bench(rs, key, med_ns, "ns", detail);
    if (sink == 0xDEADBEEFCAFEBABEULL) {
        fprintf(stderr, ".");
    }
    free(ring);
}

/* ---------- SSBS Store-Bypass & Zlib/Histogram Microbench ---------- */

static void bench_ssbs_and_histogram(result_set_t *rs, int quick, int reps) {
    if (reps > 16) reps = 16;

    /* 1. Store-bypass microbench (same array passed to store_buf & load_buf) */
    const size_t sb_len = 4096u;
    uint32_t *sb_buf = (uint32_t *)alloc_aligned_page(sb_len * sizeof(uint32_t));
    if (sb_buf != NULL) {
        for (size_t i = 0u; i < sb_len; ++i) {
            sb_buf[i] = (uint32_t)(i * 2654435761u + 17u);
        }
        const uint32_t sb_iters = quick ? 2000000u : 8000000u;
        volatile uint64_t sink = vcb_kernel_ssbs_store_bypass(sb_buf, sb_buf, sb_len, sb_iters / 4u);
        double mops_samples[16];
        double ns_samples[16];
        for (int r = 0; r < reps; ++r) {
            double t0 = now_sec();
            uint64_t v = vcb_kernel_ssbs_store_bypass(sb_buf, sb_buf, sb_len, sb_iters);
            double dt = now_sec() - t0;
            sink ^= v;
            const double ops = (double)sb_iters * 4.0;
            mops_samples[r] = (dt > 0.0) ? (ops / dt / 1e6) : 0.0;
            ns_samples[r] = vcb_latency_ns(dt, (uint64_t)sb_iters * 4ULL);
        }
        double med_mops = vcb_median_double(mops_samples, (size_t)reps);
        double med_ns = vcb_median_double(ns_samples, (size_t)reps);
        char detail[128];
        snprintf(detail, sizeof(detail), "%.2f ns/op pairs=%u reps=%d",
                 med_ns, sb_iters * 4u, reps);
        record_bench(rs, "BENCH_SSBS_STORE_BYPASS", med_mops, "Mops/s", detail);
        if (sink == 0xDEADBEEFCAFEBABEULL) fprintf(stderr, ".");
        free(sb_buf);
    }

    /* 2. Byte histogram & zlib sliding hash-chain stress */
    const size_t pay_len = quick ? (2u * 1024u * 1024u) : (8u * 1024u * 1024u);
    uint8_t *payload = (uint8_t *)alloc_aligned_page(pay_len);
    uint32_t *head_tbl = (uint32_t *)alloc_aligned_page(VCB_ZLIB_HASH_SIZE * sizeof(uint32_t));
    uint16_t *prev_tbl = (uint16_t *)alloc_aligned_page(VCB_ZLIB_WIN_SIZE * sizeof(uint16_t));
    if (payload != NULL && head_tbl != NULL && prev_tbl != NULL) {
        vcb_fill_deterministic_bytes(payload, pay_len, 0x20261215CAFEBABEULL);
        uint32_t hist[256];
        volatile uint64_t sink = vcb_kernel_byte_histogram(payload, pay_len, hist);
        double hist_samples[16];
        for (int r = 0; r < reps; ++r) {
            double t0 = now_sec();
            uint64_t v = vcb_kernel_byte_histogram(payload, pay_len, hist);
            double dt = now_sec() - t0;
            sink ^= v;
            hist_samples[r] = vcb_mbps((double)pay_len, dt);
        }
        char detail[128];
        snprintf(detail, sizeof(detail), "buf=%zuMiB reps=%d", pay_len / (1024u * 1024u), reps);
        record_bench(rs, "BENCH_SSBS_HISTOGRAM", vcb_median_double(hist_samples, (size_t)reps), "MB/s", detail);

        sink ^= vcb_kernel_zlib_hash_chain(payload, pay_len / 4u, head_tbl, prev_tbl);
        double z_samples[16];
        for (int r = 0; r < reps; ++r) {
            double t0 = now_sec();
            uint64_t v = vcb_kernel_zlib_hash_chain(payload, pay_len, head_tbl, prev_tbl);
            double dt = now_sec() - t0;
            sink ^= v;
            z_samples[r] = vcb_mbps((double)pay_len, dt);
        }
        record_bench(rs, "BENCH_SSBS_ZLIB_CHAIN", vcb_median_double(z_samples, (size_t)reps), "MB/s", detail);
        if (sink == 0xDEADBEEFCAFEBABEULL) fprintf(stderr, ".");
    }
    free(payload);
    free(head_tbl);
    free(prev_tbl);
}

/* ---------- CommonCrypto AES-256 & SHA-256 Benchmarks ---------- */

static void bench_commoncrypto(result_set_t *rs, int quick, int reps) {
    if (reps > 16) reps = 16;
    const size_t aes_len = quick ? (4u * 1024u * 1024u) : (16u * 1024u * 1024u);
    const size_t sha_len = quick ? (8u * 1024u * 1024u) : (32u * 1024u * 1024u);
    const size_t alloc_len = (sha_len > aes_len) ? sha_len : aes_len;

    uint8_t *src = (uint8_t *)alloc_aligned_page(alloc_len);
    uint8_t *dst = (uint8_t *)alloc_aligned_page(aes_len + 64u);
    if (src == NULL || dst == NULL) {
        free(src);
        free(dst);
        return;
    }
    vcb_fill_deterministic_bytes(src, alloc_len, 0xA3525654A2560001ULL);

    uint8_t key[32], iv[16];
    for (int i = 0; i < 32; ++i) key[i] = (uint8_t)(i * 7 + 3);
    for (int i = 0; i < 16; ++i) iv[i] = (uint8_t)(i * 11 + 5);

    /* 1. AES-256-CBC */
    {
        double samples[16];
        int ok_reps = 0;
        uint8_t tag_byte = 0u;
        for (int r = -1; r < reps; ++r) {
            CCCryptorRef cr = NULL;
            CCCryptorStatus st = CCCryptorCreate(
                kCCEncrypt, kCCAlgorithmAES, 0, key, kCCKeySizeAES256, iv, &cr
            );
            if (st != kCCSuccess || cr == NULL) {
                break;
            }
            size_t moved = 0u;
            double t0 = now_sec();
            st = CCCryptorUpdate(cr, src, aes_len, dst, aes_len + 64u, &moved);
            double dt = now_sec() - t0;
            CCCryptorRelease(cr);
            if (st != kCCSuccess || moved != aes_len) {
                break;
            }
            tag_byte ^= dst[aes_len - 1u];
            if (r >= 0) {
                samples[ok_reps++] = vcb_mbps((double)aes_len, dt);
            }
        }
        if (ok_reps > 0) {
            char detail[128];
            snprintf(detail, sizeof(detail), "buf=%zuMiB reps=%d chk=0x%02x",
                     aes_len / (1024u * 1024u), ok_reps, (unsigned)tag_byte);
            record_bench(rs, "BENCH_CRYPTO_AES256_CBC", vcb_median_double(samples, (size_t)ok_reps), "MB/s", detail);
        }
    }

    /* 2. AES-256-CTR */
    {
        double samples[16];
        int ok_reps = 0;
        uint8_t tag_byte = 0u;
        for (int r = -1; r < reps; ++r) {
            CCCryptorRef cr = NULL;
            CCCryptorStatus st = CCCryptorCreateWithMode(
                kCCEncrypt, kCCModeCTR, kCCAlgorithmAES, ccNoPadding,
                iv, key, kCCKeySizeAES256, NULL, 0, 0, kCCModeOptionCTR_BE, &cr
            );
            if (st != kCCSuccess || cr == NULL) {
                break;
            }
            size_t moved = 0u;
            double t0 = now_sec();
            st = CCCryptorUpdate(cr, src, aes_len, dst, aes_len + 64u, &moved);
            double dt = now_sec() - t0;
            CCCryptorRelease(cr);
            if (st != kCCSuccess || moved != aes_len) {
                break;
            }
            tag_byte ^= dst[aes_len - 1u];
            if (r >= 0) {
                samples[ok_reps++] = vcb_mbps((double)aes_len, dt);
            }
        }
        if (ok_reps > 0) {
            char detail[128];
            snprintf(detail, sizeof(detail), "buf=%zuMiB reps=%d chk=0x%02x",
                     aes_len / (1024u * 1024u), ok_reps, (unsigned)tag_byte);
            record_bench(rs, "BENCH_CRYPTO_AES256_CTR", vcb_median_double(samples, (size_t)ok_reps), "MB/s", detail);
        }
    }

    /* 3. SHA-256 */
    {
        double samples[16];
        uint8_t digest[CC_SHA256_DIGEST_LENGTH];
        memset(digest, 0, sizeof(digest));
        for (int r = -1; r < reps; ++r) {
            CC_SHA256_CTX ctx;
            double t0 = now_sec();
            CC_SHA256_Init(&ctx);
            size_t off = 0u;
            while (off < sha_len) {
                size_t chunk = sha_len - off;
                if (chunk > (1u << 24)) chunk = (1u << 24);
                CC_SHA256_Update(&ctx, src + off, (CC_LONG)chunk);
                off += chunk;
            }
            CC_SHA256_Final(digest, &ctx);
            double dt = now_sec() - t0;
            if (r >= 0) {
                samples[r] = vcb_mbps((double)sha_len, dt);
            }
        }
        char dhex[17];
        for (int i = 0; i < 8; ++i) {
            snprintf(dhex + i * 2, 3, "%02x", (unsigned)digest[i]);
        }
        char detail[128];
        snprintf(detail, sizeof(detail), "buf=%zuMiB reps=%d sha256=%.16s",
                 sha_len / (1024u * 1024u), reps, dhex);
        record_bench(rs, "BENCH_CRYPTO_SHA256", vcb_median_double(samples, (size_t)reps), "MB/s", detail);
    }

    free(src);
    free(dst);
}

static void print_usage(void) {
    printf("Usage: violin_cpu_mem_bw [--quick] [--reps N] [--threads N] [--json]\n");
}

int main(int argc, char **argv) {
    int quick = 0;
    int reps = 5;
    int json_mode = 0;
    int multi_threads = 0;

    for (int i = 1; i < argc; ++i) {
        if (strcmp(argv[i], "--help") == 0 || strcmp(argv[i], "-h") == 0) {
            print_usage();
            return 0;
        } else if (strcmp(argv[i], "--quick") == 0) {
            quick = 1;
            reps = 3;
        } else if (strcmp(argv[i], "--json") == 0) {
            json_mode = 1;
        } else if (strcmp(argv[i], "--reps") == 0 && i + 1 < argc) {
            reps = atoi(argv[++i]);
            if (reps < 1) reps = 1;
            if (reps > 16) reps = 16;
        } else if (strncmp(argv[i], "--reps=", 7) == 0) {
            reps = atoi(argv[i] + 7);
            if (reps < 1) reps = 1;
            if (reps > 16) reps = 16;
        } else if (strcmp(argv[i], "--threads") == 0 && i + 1 < argc) {
            multi_threads = atoi(argv[++i]);
        } else if (strncmp(argv[i], "--threads=", 10) == 0) {
            multi_threads = atoi(argv[i] + 10);
        } else {
            fprintf(stderr, "Unknown argument: %s\n", argv[i]);
            print_usage();
            return 2;
        }
    }

    /* Probe sysctl features & cache topology */
    int64_t feat_aes = -1, feat_pmull = -1, feat_sha1 = -1, feat_sha256 = -1;
    int64_t feat_sha512 = -1, feat_sha3 = -1, feat_ssbs = -1, feat_crc32 = -1;
    int64_t feat_lse = -1, feat_fp16 = -1, feat_dotprod = -1;
    int64_t l1i = -1, l1d = -1, l2 = -1, cacheline = -1, pagesize = -1;
    int64_t ncpu = -1, phys_cpu = -1, memsize = -1;
    char osver[64], machine[64];

    query_sysctl_i64("hw.optional.arm.FEAT_AES", &feat_aes);
    query_sysctl_i64("hw.optional.arm.FEAT_PMULL", &feat_pmull);
    query_sysctl_i64("hw.optional.arm.FEAT_SHA1", &feat_sha1);
    query_sysctl_i64("hw.optional.arm.FEAT_SHA256", &feat_sha256);
    query_sysctl_i64("hw.optional.arm.FEAT_SHA512", &feat_sha512);
    query_sysctl_i64("hw.optional.arm.FEAT_SHA3", &feat_sha3);
    query_sysctl_i64("hw.optional.arm.FEAT_SSBS", &feat_ssbs);
    query_sysctl_i64("hw.optional.arm.FEAT_CRC32", &feat_crc32);
    if (query_sysctl_i64("hw.optional.arm.FEAT_LSE", &feat_lse) != 0) {
        query_sysctl_i64("hw.optional.armv8_1_atomics", &feat_lse);
    }
    query_sysctl_i64("hw.optional.arm.FEAT_FP16", &feat_fp16);
    query_sysctl_i64("hw.optional.arm.FEAT_DotProd", &feat_dotprod);
    query_sysctl_i64("hw.l1icachesize", &l1i);
    query_sysctl_i64("hw.l1dcachesize", &l1d);
    query_sysctl_i64("hw.l2cachesize", &l2);
    query_sysctl_i64("hw.cachelinesize", &cacheline);
    query_sysctl_i64("hw.pagesize", &pagesize);
    query_sysctl_i64("hw.ncpu", &ncpu);
    query_sysctl_i64("hw.physicalcpu", &phys_cpu);
    query_sysctl_i64("hw.memsize", &memsize);
    query_sysctl_str("kern.osversion", osver, sizeof(osver));
    query_sysctl_str("hw.machine", machine, sizeof(machine));

    int ssbs_el0 = probe_pstate_ssbs_el0(feat_ssbs);
    if (multi_threads <= 0) {
        multi_threads = (ncpu > 1 && ncpu <= 32) ? (int)ncpu : 10;
    }

    result_set_t rs;
    memset(&rs, 0, sizeof(rs));
    rs.json_mode = json_mode;

    if (!json_mode) {
        printf("SYSINFO_CPU: machine=%s osversion=%s ncpu=%lld phys=%lld mem_mib=%lld pagesize=%lld\n",
               machine, osver, (long long)ncpu, (long long)phys_cpu,
               (long long)(memsize > 0 ? memsize / (1024LL * 1024LL) : -1LL),
               (long long)pagesize);
        printf("SYSINFO_CACHE: l1i=%lld l1d=%lld l2=%lld cacheline=%lld\n",
               (long long)l1i, (long long)l1d, (long long)l2, (long long)cacheline);
        printf("SYSINFO_FEATURES: AES=%lld PMULL=%lld SHA1=%lld SHA256=%lld SHA512=%lld SHA3=%lld SSBS=%lld(el0=%d) CRC32=%lld LSE=%lld FP16=%lld DotProd=%lld\n",
               (long long)feat_aes, (long long)feat_pmull, (long long)feat_sha1,
               (long long)feat_sha256, (long long)feat_sha512, (long long)feat_sha3,
               (long long)feat_ssbs, ssbs_el0, (long long)feat_crc32,
               (long long)feat_lse, (long long)feat_fp16, (long long)feat_dotprod);
        fflush(stdout);
    }

    /* 1. Sequential Memory Bandwidth Sweep (64 KiB, 1 MiB, 8 MiB, 64 MiB) */
    const size_t max_bytes = 64u * 1024u * 1024u;
    uint64_t *buf_a = (uint64_t *)alloc_aligned_page(max_bytes);
    uint64_t *buf_b = (uint64_t *)alloc_aligned_page(max_bytes);
    uint64_t *buf_c = (uint64_t *)alloc_aligned_page(max_bytes);
    if (buf_a == NULL || buf_b == NULL || buf_c == NULL) {
        fprintf(stderr, "ERROR: failed to allocate 3 x 64 MiB buffers\n");
        free(buf_a); free(buf_b); free(buf_c);
        return 1;
    }
    const size_t max_u64 = max_bytes / sizeof(uint64_t);
    for (size_t i = 0u; i < max_u64; i += 2048u) {
        buf_a[i] = i + 1ULL;
        buf_b[i] = i + 2ULL;
        buf_c[i] = i + 3ULL;
    }

    const struct { const char *tag; size_t bytes; } bw_sizes[] = {
        { "64K", 64u * 1024u },
        { "1M",  1u * 1024u * 1024u },
        { "8M",  8u * 1024u * 1024u },
        { "64M", 64u * 1024u * 1024u },
    };
    for (size_t s = 0u; s < 4u; ++s) {
        size_t n_u64 = bw_sizes[s].bytes / sizeof(uint64_t);
        int iters = vcb_recommended_iters(bw_sizes[s].bytes, quick);
        bench_mem_op(&rs, OP_READ,  "READ",  bw_sizes[s].tag, buf_a, buf_b, buf_c, n_u64, 1, iters, reps);
        bench_mem_op(&rs, OP_WRITE, "WRITE", bw_sizes[s].tag, buf_a, buf_b, buf_c, n_u64, 1, iters, reps);
        bench_mem_op(&rs, OP_COPY,  "COPY",  bw_sizes[s].tag, buf_a, buf_b, buf_c, n_u64, 1, iters, reps);
    }
    if (multi_threads > 1) {
        int mt_iters = vcb_recommended_iters(max_bytes, quick);
        bench_mem_op(&rs, OP_READ,  "READ",  "64M", buf_a, buf_b, buf_c, max_u64, multi_threads, mt_iters, reps);
        bench_mem_op(&rs, OP_WRITE, "WRITE", "64M", buf_a, buf_b, buf_c, max_u64, multi_threads, mt_iters, reps);
        bench_mem_op(&rs, OP_COPY,  "COPY",  "64M", buf_a, buf_b, buf_c, max_u64, multi_threads, mt_iters, reps);
        bench_mem_op(&rs, OP_TRIAD, "TRIAD", "64M", buf_a, buf_b, buf_c, max_u64, multi_threads, mt_iters, reps);
    }
    free(buf_a);
    free(buf_b);
    free(buf_c);

    /* 2. Pointer-Chase Random Latency (L1 16K, L2 512K, L3 4M, DRAM 64M) */
    bench_pointer_chase(&rs, "L1_16K",   16u * 1024u,          quick ? 4000000ULL : 16000000ULL, reps);
    bench_pointer_chase(&rs, "L2_512K",  512u * 1024u,         quick ? 2000000ULL : 8000000ULL,  reps);
    bench_pointer_chase(&rs, "L3_4M",    4u * 1024u * 1024u,   quick ? 1000000ULL : 4000000ULL,  reps);
    bench_pointer_chase(&rs, "DRAM_64M", 64u * 1024u * 1024u,  quick ? 500000ULL  : 2000000ULL,  reps);

    /* 3. SSBS Store-Bypass & Byte Histogram / Zlib Hash-Chain */
    bench_ssbs_and_histogram(&rs, quick, reps);

    /* 4. CommonCrypto AES-256 & SHA-256 */
    bench_commoncrypto(&rs, quick, reps);

    if (json_mode) {
        printf("{\n");
        printf("  \"tool\": \"violin_cpu_mem_bw\",\n");
        printf("  \"sysinfo\": {\n");
        printf("    \"machine\": \"%s\",\n", machine);
        printf("    \"osversion\": \"%s\",\n", osver);
        printf("    \"ncpu\": %lld,\n", (long long)ncpu);
        printf("    \"physicalcpu\": %lld,\n", (long long)phys_cpu);
        printf("    \"memsize\": %lld,\n", (long long)memsize);
        printf("    \"pagesize\": %lld,\n", (long long)pagesize);
        printf("    \"l1icachesize\": %lld,\n", (long long)l1i);
        printf("    \"l1dcachesize\": %lld,\n", (long long)l1d);
        printf("    \"l2cachesize\": %lld,\n", (long long)l2);
        printf("    \"cachelinesize\": %lld,\n", (long long)cacheline);
        printf("    \"features\": {\n");
        printf("      \"FEAT_AES\": %lld,\n", (long long)feat_aes);
        printf("      \"FEAT_PMULL\": %lld,\n", (long long)feat_pmull);
        printf("      \"FEAT_SHA1\": %lld,\n", (long long)feat_sha1);
        printf("      \"FEAT_SHA256\": %lld,\n", (long long)feat_sha256);
        printf("      \"FEAT_SHA512\": %lld,\n", (long long)feat_sha512);
        printf("      \"FEAT_SHA3\": %lld,\n", (long long)feat_sha3);
        printf("      \"FEAT_SSBS\": %lld,\n", (long long)feat_ssbs);
        printf("      \"pstate_ssbs_el0\": %d,\n", ssbs_el0);
        printf("      \"FEAT_CRC32\": %lld,\n", (long long)feat_crc32);
        printf("      \"FEAT_LSE\": %lld,\n", (long long)feat_lse);
        printf("      \"FEAT_FP16\": %lld,\n", (long long)feat_fp16);
        printf("      \"FEAT_DotProd\": %lld\n", (long long)feat_dotprod);
        printf("    }\n");
        printf("  },\n");
        printf("  \"benchmarks\": {\n");
        for (size_t i = 0u; i < rs.count; ++i) {
            const bench_entry_t *e = &rs.entries[i];
            printf("    \"%s\": { \"value\": %.4f, \"unit\": \"%s\", \"detail\": \"%s\" }%s\n",
                   e->key, e->value, e->unit, e->detail, (i + 1u < rs.count) ? "," : "");
        }
        printf("  }\n");
        printf("}\n");
    }

    return 0;
}
