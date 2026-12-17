/* SPDX-License-Identifier: MIT */
/* Host TDD suite for ViolinCpuBenchCore.h, ViolinGpuBenchCore.h, ViolinPixelRegCore.h.
 * Compiled on Linux host with:
 *   gcc   -std=c11 -O2 -g -Wall -Wextra -Werror -fsanitize=address,undefined
 *   clang -std=c11 -O2    -Wall -Wextra -Werror -fsanitize=undefined -fsanitize-trap=undefined
 */
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "ViolinCpuBenchCore.h"
#include "ViolinGpuBenchCore.h"
#include "ViolinPixelRegCore.h"
#include "android/AndroidCryptoCeCore.h"

static int g_checks = 0;
static int g_fails = 0;

#define CHECK(cond, msg)                                                          \
    do {                                                                          \
        g_checks++;                                                               \
        if (!(cond)) {                                                            \
            g_fails++;                                                            \
            fprintf(stderr, "FAIL [%s:%d]: %s\n", __FILE__, __LINE__, (msg));     \
        }                                                                         \
    } while (0)

#define CHECK_NEAR(a, b, eps, msg)                                                \
    do {                                                                          \
        double _va = (double)(a);                                                 \
        double _vb = (double)(b);                                                 \
        CHECK(fabs(_va - _vb) <= (eps), msg);                                     \
    } while (0)

static void test_cpu_core(void) {
    /* 1. Median math */
    double odd_arr[5] = { 9.0, 1.0, 5.0, 3.0, 7.0 };
    CHECK_NEAR(vcb_median_double(odd_arr, 5), 5.0, 1e-12, "median odd");
    double even_arr[4] = { 10.0, 2.0, 8.0, 4.0 };
    CHECK_NEAR(vcb_median_double(even_arr, 4), 6.0, 1e-12, "median even");
    double one_arr[1] = { 42.5 };
    CHECK_NEAR(vcb_median_double(one_arr, 1), 42.5, 1e-12, "median single");
    CHECK_NEAR(vcb_median_double(NULL, 0), 0.0, 1e-12, "median empty");

    /* 2. Bandwidth & latency formulas */
    CHECK_NEAR(vcb_bw_gbps(1000000000.0, 0.5), 2.0, 1e-9, "bw 2 GB/s");
    CHECK_NEAR(vcb_bw_gbps(1000.0, 0.0), 0.0, 1e-12, "bw zero sec guard");
    CHECK_NEAR(vcb_bw_gbps(1000.0, -1.0), 0.0, 1e-12, "bw neg sec guard");
    CHECK_NEAR(vcb_latency_ns(0.001, 100000ULL), 10.0, 1e-9, "latency 10ns");
    CHECK_NEAR(vcb_latency_ns(0.001, 0ULL), 0.0, 1e-12, "latency zero steps guard");

    /* 3. Sequential memory kernels (read / write / copy / triad) */
    enum { N_U64 = 128 };
    uint64_t a[N_U64], b[N_U64], c[N_U64];
    for (size_t i = 0; i < N_U64; ++i) {
        a[i] = 0;
        b[i] = (uint64_t)(i + 10);
        c[i] = (uint64_t)(i * 2 + 1);
    }

    uint64_t w_sink = vcb_kernel_seq_write(a, 0, N_U64, 2, 0x100ULL);
    CHECK(w_sink == 0x101ULL, "write sink matches last iter fill");
    for (size_t i = 0; i < N_U64; ++i) {
        CHECK(a[i] == 0x101ULL, "write filled every u64");
    }

    uint64_t r_sink = vcb_kernel_seq_read(b, 0, N_U64, 1);
    uint64_t expected_sum = 0;
    for (size_t i = 0; i < N_U64; ++i) expected_sum += b[i];
    CHECK(r_sink == expected_sum, "read accumulator matches exact sum");

    (void)vcb_kernel_seq_copy(a, b, 0, N_U64, 1);
    for (size_t i = 0; i < N_U64; ++i) {
        CHECK(a[i] == b[i], "copy exact match");
    }

    (void)vcb_kernel_seq_triad(a, b, c, 0, N_U64, 1);
    for (size_t i = 0; i < N_U64; ++i) {
        CHECK(a[i] == b[i] + 3ULL * c[i], "triad exact match");
    }

    /* 4. Pointer-chase Hamiltonian single-cycle permutation at 64B stride */
    const size_t ring_sizes[] = { 16384u, 65536u };
    for (size_t s = 0; s < 2; ++s) {
        size_t sz = ring_sizes[s];
        size_t nodes = sz / VCB_CHASE_STRIDE_BYTES;
        size_t words = sz / sizeof(uint64_t);
        uint64_t *ring = (uint64_t *)calloc(words, sizeof(uint64_t));
        uint8_t *seen = (uint8_t *)calloc(nodes, 1);
        CHECK(ring != NULL && seen != NULL, "chase alloc");

        size_t built = vcb_build_chase_ring(ring, sz, 0x20261215ULL);
        CHECK(built == nodes, "chase node count");

        uint64_t cur = 0;
        size_t visited = 0;
        for (size_t step = 0; step < nodes; ++step) {
            size_t node_id = (size_t)(cur / (VCB_CHASE_STRIDE_BYTES / sizeof(uint64_t)));
            CHECK(node_id < nodes, "chase node in bounds");
            CHECK(seen[node_id] == 0, "chase node visited once");
            seen[node_id] = 1;
            uint64_t next = ring[cur];
            if (nodes > 1) {
                CHECK(next != cur, "chase no self loop");
            }
            cur = next;
            visited++;
        }
        CHECK(visited == nodes && cur == 0, "chase Hamiltonian single cycle returns to 0");

        /* Run unrolled chase steps (multiple of 16) */
        uint64_t end_idx = vcb_run_chase_steps(ring, 0, (uint64_t)nodes * 2ULL);
        CHECK(end_idx == 0, "chase 2 full cycles returns to 0");

        free(ring);
        free(seen);
    }

    /* 5. Store-bypass (SSBS-sensitive) kernel determinism & non-zero work */
    uint32_t sb_a[256], sb_b[256];
    for (size_t i = 0; i < 256; ++i) {
        sb_a[i] = (uint32_t)(i * 2654435761u);
        sb_b[i] = (uint32_t)((i + 17u) * 2246822519u);
    }
    uint64_t sb1 = vcb_kernel_ssbs_store_bypass(sb_a, sb_b, 256u, 4096u);
    for (size_t i = 0; i < 256; ++i) {
        sb_a[i] = (uint32_t)(i * 2654435761u);
        sb_b[i] = (uint32_t)((i + 17u) * 2246822519u);
    }
    uint64_t sb2 = vcb_kernel_ssbs_store_bypass(sb_a, sb_b, 256u, 4096u);
    CHECK(sb1 != 0 && sb1 == sb2, "ssbs store-bypass deterministic non-zero");

    /* 6. Byte histogram + zlib sliding hash-chain kernel */
    const size_t pay_len = 16384u;
    uint8_t *payload = (uint8_t *)malloc(pay_len);
    CHECK(payload != NULL, "payload alloc");
    vcb_fill_deterministic_bytes(payload, pay_len, 0xCAFEBABEULL);

    uint32_t hist[256];
    uint64_t h_sink = vcb_kernel_byte_histogram(payload, pay_len, hist);
    uint64_t h_total = 0;
    for (int i = 0; i < 256; ++i) h_total += hist[i];
    CHECK(h_total == pay_len, "histogram total equals payload length");
    CHECK(h_sink != 0, "histogram sink non-zero");

    uint32_t head_tbl[VCB_ZLIB_HASH_SIZE];
    uint16_t prev_tbl[VCB_ZLIB_WIN_SIZE];
    uint64_t z1 = vcb_kernel_zlib_hash_chain(payload, pay_len, head_tbl, prev_tbl);
    uint64_t z2 = vcb_kernel_zlib_hash_chain(payload, pay_len, head_tbl, prev_tbl);
    CHECK(z1 != 0 && z1 == z2, "zlib hash chain deterministic non-zero");
    free(payload);

    /* 7. Recommended iteration scaling */
    int it_64k = vcb_recommended_iters(64u * 1024u, 0);
    int it_64m = vcb_recommended_iters(64u * 1024u * 1024u, 0);
    int it_64k_q = vcb_recommended_iters(64u * 1024u, 1);
    CHECK(it_64k > it_64m && it_64m >= 1, "smaller buffer gets more iters");
    CHECK(it_64k_q >= 1 && it_64k_q <= it_64k, "quick mode reduces iters");
}

static void test_gpu_core(void) {
    /* 1. BW / ALU / SGEMM / Dispatch formulas */
    CHECK_NEAR(vgb_bw_gbps(64ULL * 1024ULL * 1024ULL, 16, 20.0),
               (64.0 * 1024.0 * 1024.0 * 2.0 * 16.0 / 1e9) / 0.020, 1e-6, "gpu bw_gbps");
    CHECK_NEAR(vgb_bw_gbps(1024ULL, 1, 0.0), 0.0, 1e-12, "gpu bw zero ms guard");

    /* 262144 threads * 1024 iters * 32 flops * 8 reps = 68.719476736 GFLOP */
    double gflops = vgb_alu_gflops(262144u, 1024u, 32u, 8u, 100.0);
    CHECK_NEAR(gflops, 687.19476736, 1e-4, "gpu alu_gflops");
    CHECK_NEAR(vgb_alu_gflops(262144u, 1024u, 32u, 8u, 0.0), 0.0, 1e-12, "gpu alu zero ms guard");

    /* SGEMM 1024x1024 x 10 reps in 100ms = 2*1024^3*10 / 1e9 / 0.1 = 214.7483648 GFLOPS */
    CHECK_NEAR(vgb_sgemm_gflops(1024u, 10u, 100.0), 214.7483648, 1e-4, "gpu sgemm_gflops");
    CHECK_NEAR(vgb_dispatch_us_per_op(12.5, 100u), 125.0, 1e-9, "gpu dispatch us/op");
    CHECK_NEAR(vgb_dispatch_us_per_op(12.5, 0u), 0.0, 1e-12, "gpu dispatch zero count guard");

    /* 2. SGEMM reference element vs direct matmul */
    const uint32_t N = 32u;
    float A[32 * 32], B[32 * 32];
    for (uint32_t i = 0; i < N * N; ++i) {
        A[i] = (float)(i & 7u) * 0.1f;
        B[i] = (float)((i + 3u) & 7u) * 0.1f;
    }
    double direct0 = 0.0, direct_last = 0.0;
    for (uint32_t k = 0; k < N; ++k) {
        direct0 += (double)A[0 * N + k] * (double)B[k * N + 0];
        direct_last += (double)A[(N - 1u) * N + k] * (double)B[k * N + (N - 1u)];
    }
    CHECK_NEAR(vgb_sgemm_ref_element(N, 0u, 0u), direct0, 1e-4, "sgemm ref (0,0)");
    CHECK_NEAR(vgb_sgemm_ref_element(N, N - 1u, N - 1u), direct_last, 1e-4, "sgemm ref (N-1,N-1)");

    /* 3. Frame time stats & FPS */
    double times[5] = { 12.0, 8.0, 10.0, 9.0, 11.0 };
    vgb_timing_stats_t st;
    vgb_compute_stats(times, 5u, &st);
    CHECK_NEAR(st.avg_ms, 10.0, 1e-9, "stats avg");
    CHECK_NEAR(st.p50_ms, 10.0, 1e-9, "stats p50");
    CHECK_NEAR(st.min_ms, 8.0, 1e-9, "stats min");
    CHECK_NEAR(st.max_ms, 12.0, 1e-9, "stats max");
    CHECK_NEAR(st.fps, 100.0, 1e-9, "stats fps");

    /* 4. Blur pyramid dimensions for violin 3200x2136 */
    vgb_blur_dims_t bd;
    vgb_blur_stage_dims(3200u, 2136u, &bd);
    CHECK(bd.full_w == 3200u && bd.full_h == 2136u, "blur full 3200x2136");
    CHECK(bd.half_w == 1600u && bd.half_h == 1068u, "blur half 1600x1068");
    CHECK(bd.quar_w == 800u && bd.quar_h == 534u, "blur quarter 800x534");

    /* Clamp tiny/invalid dimensions safely */
    vgb_blur_stage_dims(4u, 4u, &bd);
    CHECK(bd.full_w >= 64u && bd.quar_w >= 16u, "blur tiny dims clamped");

    /* 5. CLI arg parser */
    vgb_config_t cfg;
    const char *argv_ok[] = { "violin_gpu_microbench", "--iters", "8", "--quick", "--json", "--blur-width", "1920", "--blur-height", "1080" };
    int rc = vgb_parse_cli_args(9, argv_ok, &cfg);
    CHECK(rc == 0, "gpu cli parse ok");
    CHECK(cfg.bw_iters == 8 && cfg.quick == 1 && cfg.json == 1, "gpu cli flags");
    CHECK(cfg.blur_w == 1920u && cfg.blur_h == 1080u, "gpu cli blur dims");

    const char *argv_bad[] = { "violin_gpu_microbench", "--unknown-flag" };
    CHECK(vgb_parse_cli_args(2, argv_bad, &cfg) != 0, "gpu cli rejects unknown flag");
}

static void test_pixel_reg_core(void) {
    /* 1. IEEE 802.3 CRC32 */
    const uint8_t check_vec[] = "123456789";
    CHECK(vpr_crc32(check_vec, 9u) == 0xCBF43926u, "crc32 123456789 == 0xCBF43926");
    CHECK(vpr_crc32(check_vec, 0u) == 0x00000000u, "crc32 empty == 0");

    /* 2. FIPS 180-4 SHA-256 standard vectors */
    uint8_t digest[32];
    char hex[65];
    vpr_sha256((const uint8_t *)"", 0u, digest);
    vpr_hex_encode(digest, 32u, hex);
    CHECK(strcmp(hex, "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855") == 0,
          "sha256 empty vector");

    vpr_sha256((const uint8_t *)"abc", 3u, digest);
    vpr_hex_encode(digest, 32u, hex);
    CHECK(strcmp(hex, "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad") == 0,
          "sha256 'abc' vector");

    /* Multi-block SHA-256 vector (64-byte boundary crossing: 112 bytes) */
    const char *msg2 = "abcdefghbcdefghicdefghijdefghijkefghijklfghijklmghijklmnhijklmnoijklmnopjklmnopqklmnopqrlmnopqrsmnopqrstnopqrstu";
    vpr_sha256((const uint8_t *)msg2, strlen(msg2), digest);
    vpr_hex_encode(digest, 32u, hex);
    CHECK(strcmp(hex, "cf5b16a778af8380036ce59e7b0492370b249b11e8f07a51afac45037afee9d1") == 0,
          "sha256 112-byte multi-block vector");

    /* 3. IEEE-754 float32 -> float16 */
    CHECK(vpr_f32_to_f16(0.0f) == 0x0000u, "f16 +0.0");
    CHECK(vpr_f32_to_f16(-0.0f) == 0x8000u, "f16 -0.0");
    CHECK(vpr_f32_to_f16(1.0f) == 0x3C00u, "f16 1.0");
    CHECK(vpr_f32_to_f16(-2.0f) == 0xC000u, "f16 -2.0");
    CHECK(vpr_f32_to_f16(0.5f) == 0x3800u, "f16 0.5");
    CHECK(vpr_f32_to_f16(65504.0f) == 0x7BFFu, "f16 max finite");
    CHECK(vpr_f32_to_f16(100000.0f) == 0x7C00u, "f16 overflow -> +inf");

    /* 4. BGRA8 -> RGBA8 swizzle (out-of-place and in-place) */
    uint8_t bgra[8] = { 10, 20, 30, 255, 100, 150, 200, 128 };
    uint8_t rgba[8];
    vpr_bgra8_to_rgba8(bgra, rgba, 2u);
    CHECK(rgba[0] == 30 && rgba[1] == 20 && rgba[2] == 10 && rgba[3] == 255, "swizzle px0");
    CHECK(rgba[4] == 200 && rgba[5] == 150 && rgba[6] == 100 && rgba[7] == 128, "swizzle px1");
    vpr_bgra8_to_rgba8(bgra, bgra, 2u);
    CHECK(memcmp(bgra, rgba, 8) == 0, "swizzle in-place matches out-of-place");

    /* 5. Pixel stats + golden diff comparator */
    uint8_t img_a[4 * 4 * 4];
    uint8_t img_b[4 * 4 * 4];
    for (int i = 0; i < 16; ++i) {
        img_a[i * 4 + 0] = (uint8_t)(i * 10);
        img_a[i * 4 + 1] = (uint8_t)(50 + i * 5);
        img_a[i * 4 + 2] = (uint8_t)(200 - i * 4);
        img_a[i * 4 + 3] = 255u;
    }
    memcpy(img_b, img_a, sizeof(img_a));

    vpr_pixel_stats_t ps;
    vpr_compute_pixel_stats(img_a, 4u, 4u, &ps);
    CHECK(ps.min_rgba[0] == 0 && ps.max_rgba[0] == 150, "stats R min/max");
    CHECK(ps.min_rgba[3] == 255 && ps.max_rgba[3] == 255, "stats A min/max");
    CHECK_NEAR(ps.mean_rgba[0], 75.0, 1e-6, "stats R mean");
    CHECK(ps.non_zero_rgb_pixels == 16u, "stats non-zero rgb count");
    CHECK(ps.crc32 != 0u && strlen(ps.sha256_hex) == 64u, "stats hashes populated");

    vpr_diff_result_t dr;
    vpr_compare_rgba_buffers(img_a, img_b, 4u, 4u, 2u, &dr);
    CHECK(dr.passed == 1 && dr.max_channel_delta == 0u && dr.diff_pixels == 0u, "identical compare pass");

    /* Perturb within threshold (delta=2 <= 2) */
    img_b[(2 * 4 + 3) * 4 + 1] = (uint8_t)(img_a[(2 * 4 + 3) * 4 + 1] + 2u);
    vpr_compare_rgba_buffers(img_a, img_b, 4u, 4u, 2u, &dr);
    CHECK(dr.passed == 1 && dr.max_channel_delta == 2u && dr.diff_pixels == 1u, "delta==2 within threshold");

    /* Perturb beyond threshold (delta=5 > 2) */
    img_b[(1 * 4 + 2) * 4 + 0] = (uint8_t)(img_a[(1 * 4 + 2) * 4 + 0] + 5u);
    vpr_compare_rgba_buffers(img_a, img_b, 4u, 4u, 2u, &dr);
    CHECK(dr.passed == 0 && dr.max_channel_delta == 5u && dr.first_fail_x == 2u && dr.first_fail_y == 1u,
          "delta==5 exceeds threshold and reports first fail coord");

    /* 6. Stats-only golden fallback */
    vpr_pixel_stats_t ps_gold = ps;
    CHECK(vpr_compare_stats_only(&ps_gold, &ps, 2u) == 1, "stats-only identical pass");
    ps_gold.mean_rgba[1] += 4.0;
    CHECK(vpr_compare_stats_only(&ps_gold, &ps, 2u) == 0, "stats-only mean drift fail");

    /* 7. PPM serializer */
    uint8_t ppm_out[128];
    size_t ppm_n = vpr_encode_ppm(img_a, 2u, 2u, ppm_out, sizeof(ppm_out));
    CHECK(ppm_n == strlen("P6\n2 2\n255\n") + 12u, "ppm exact length");
    CHECK(memcmp(ppm_out, "P6\n2 2\n255\n", 11) == 0, "ppm header");
    CHECK(ppm_out[11] == img_a[0] && ppm_out[12] == img_a[1] && ppm_out[13] == img_a[2], "ppm px0 rgb");
}

static void test_android_crypto_core(void) {
    /* 1. NIST FIPS 197 Appendix C.3 AES-256 single-block KAT */
    const uint8_t fips_key[32] = {
        0x00,0x01,0x02,0x03,0x04,0x05,0x06,0x07,0x08,0x09,0x0a,0x0b,0x0c,0x0d,0x0e,0x0f,
        0x10,0x11,0x12,0x13,0x14,0x15,0x16,0x17,0x18,0x19,0x1a,0x1b,0x1c,0x1d,0x1e,0x1f
    };
    const uint8_t fips_pt[16] = {
        0x00,0x11,0x22,0x33,0x44,0x55,0x66,0x77,0x88,0x99,0xaa,0xbb,0xcc,0xdd,0xee,0xff
    };
    const uint8_t fips_ct[16] = {
        0x8e,0xa2,0xb7,0xca,0x51,0x67,0x45,0xbf,0xea,0xfc,0x49,0x90,0x4b,0x49,0x60,0x89
    };
    acce_aes256_key_t ks;
    acce_aes256_expand_key(fips_key, &ks);
    uint8_t out16[16];
    acce_aes256_encrypt_block_sw(&ks, fips_pt, out16);
    CHECK(memcmp(out16, fips_ct, 16u) == 0, "FIPS 197 C.3 AES-256 block KAT");

    /* 2. NIST SP 800-38A F.2.5 AES-256-CBC 4-block KAT */
    const uint8_t sp_key[32] = {
        0x60,0x3d,0xeb,0x10,0x15,0xca,0x71,0xbe,0x2b,0x73,0xae,0xf0,0x85,0x7d,0x77,0x81,
        0x1f,0x35,0x2c,0x07,0x3b,0x61,0x08,0xd7,0x2d,0x98,0x10,0xa3,0x09,0x14,0xdf,0xf4
    };
    const uint8_t sp_cbc_iv[16] = {
        0x00,0x01,0x02,0x03,0x04,0x05,0x06,0x07,0x08,0x09,0x0a,0x0b,0x0c,0x0d,0x0e,0x0f
    };
    const uint8_t sp_pt[64] = {
        0x6b,0xc1,0xbe,0xe2,0x2e,0x40,0x9f,0x96,0xe9,0x3d,0x7e,0x11,0x73,0x93,0x17,0x2a,
        0xae,0x2d,0x8a,0x57,0x1e,0x03,0xac,0x9c,0x9e,0xb7,0x6f,0xac,0x45,0xaf,0x8e,0x51,
        0x30,0xc8,0x1c,0x46,0xa3,0x5c,0xe4,0x11,0xe5,0xfb,0xc1,0x19,0x1a,0x0a,0x52,0xef,
        0xf6,0x9f,0x24,0x45,0xdf,0x4f,0x9b,0x17,0xad,0x2b,0x41,0x7b,0xe6,0x6c,0x37,0x10
    };
    const uint8_t sp_cbc_ct[64] = {
        0xf5,0x8c,0x4c,0x04,0xd6,0xe5,0xf1,0xba,0x77,0x9e,0xab,0xfb,0x5f,0x7b,0xfb,0xd6,
        0x9c,0xfc,0x4e,0x96,0x7e,0xdb,0x80,0x8d,0x67,0x9f,0x77,0x7b,0xc6,0x70,0x2c,0x7d,
        0x39,0xf2,0x33,0x69,0xa9,0xd9,0xba,0xcf,0xa5,0x30,0xe2,0x63,0x04,0x23,0x14,0x61,
        0xb2,0xeb,0x05,0xe2,0xc3,0x9b,0xe9,0xfc,0xda,0x6c,0x19,0x07,0x8c,0x6a,0x9d,0x1b
    };
    acce_aes256_expand_key(sp_key, &ks);
    uint8_t out64[64];
    acce_aes256_cbc_encrypt(&ks, sp_cbc_iv, sp_pt, out64, 64u, 0);
    CHECK(memcmp(out64, sp_cbc_ct, 64u) == 0, "NIST SP 800-38A F.2.5 AES-256-CBC KAT");

    /* 3. NIST SP 800-38A F.5.5 AES-256-CTR 4-block KAT (BE 128-bit counter) */
    const uint8_t sp_ctr_iv[16] = {
        0xf0,0xf1,0xf2,0xf3,0xf4,0xf5,0xf6,0xf7,0xf8,0xf9,0xfa,0xfb,0xfc,0xfd,0xfe,0xff
    };
    const uint8_t sp_ctr_ct[64] = {
        0x60,0x1e,0xc3,0x13,0x77,0x57,0x89,0xa5,0xb7,0xa7,0xf5,0x04,0xbb,0xf3,0xd2,0x28,
        0xf4,0x43,0xe3,0xca,0x4d,0x62,0xb5,0x9a,0xca,0x84,0xe9,0x90,0xca,0xca,0xf5,0xc5,
        0x2b,0x09,0x30,0xda,0xa2,0x3d,0xe9,0x4c,0xe8,0x70,0x17,0xba,0x2d,0x84,0x98,0x8d,
        0xdf,0xc9,0xc5,0x8d,0xb6,0x7a,0xad,0xa6,0x13,0xc2,0xdd,0x08,0x45,0x79,0x41,0xa6
    };
    acce_aes256_ctr_encrypt(&ks, sp_ctr_iv, sp_pt, out64, 64u, 0);
    CHECK(memcmp(out64, sp_ctr_ct, 64u) == 0, "NIST SP 800-38A F.5.5 AES-256-CTR KAT");

    /* 4. FIPS 180-4 SHA-256 KAT + exact 32 MiB wave3.0g-live CommonCrypto parity check */
    uint8_t digest[32];
    char hex[65];
    acce_sha256((const uint8_t *)"abc", 3u, digest, 0);
    vpr_hex_encode(digest, 32u, hex);
    CHECK(strcmp(hex, "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad") == 0,
          "acce_sha256 'abc' KAT");

    const size_t sha_32m = 32u * 1024u * 1024u;
    uint8_t *big = (uint8_t *)malloc(sha_32m);
    CHECK(big != NULL, "32MiB sha256 parity alloc");
    if (big != NULL) {
        vcb_fill_deterministic_bytes(big, sha_32m, 0xA3525654A2560001ULL);
        acce_sha256(big, sha_32m, digest, 0);
        vpr_hex_encode(digest, 32u, hex);
        CHECK(strncmp(hex, "58a3e3a5a606db49", 16u) == 0,
              "acce_sha256 32MiB matches live iPadOS CommonCrypto 58a3e3a5a606db49");
        free(big);
    }
}

int main(void) {
    test_cpu_core();
    test_gpu_core();
    test_pixel_reg_core();
    test_android_crypto_core();
    if (g_fails != 0) {
        fprintf(stderr, "FAIL test_perf_suite_core: %d/%d checks failed\n", g_fails, g_checks);
        return 1;
    }
    printf("PASS test_perf_suite_core (%d/%d checks)\n", g_checks, g_checks);
    return 0;
}
