/* SPDX-License-Identifier: MIT */
/* ViolinPixelRegCore.h — Host-testable pure C11 deterministic image hashing
 * (IEEE 802.3 CRC32 + FIPS 180-4 SHA-256), BGRA8->RGBA8 swizzle, IEEE-754 f32->f16,
 * per-channel pixel stats, golden threshold comparator, and lossless PPM encoder.
 */
#ifndef VIOLIN_PIXEL_REG_CORE_H
#define VIOLIN_PIXEL_REG_CORE_H

#include <math.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    uint32_t width;
    uint32_t height;
    uint32_t crc32;
    char sha256_hex[65];
    uint8_t min_rgba[4];
    uint8_t max_rgba[4];
    double mean_rgba[4];
    uint32_t non_zero_rgb_pixels;
} vpr_pixel_stats_t;

typedef struct {
    int passed;
    uint32_t max_channel_delta;
    uint32_t diff_pixels;
    uint32_t fail_pixels;
    uint32_t first_fail_x;
    uint32_t first_fail_y;
    double mean_abs_delta;
} vpr_diff_result_t;

/* IEEE 802.3 CRC32 (standard Ethernet/PNG/zlib polynomial 0xEDB88320) */
static inline uint32_t vpr_crc32(const uint8_t *data, size_t len) {
    uint32_t crc = 0xFFFFFFFFu;
    if (data == NULL || len == 0u) {
        return 0u;
    }
    for (size_t i = 0u; i < len; ++i) {
        crc ^= (uint32_t)data[i];
        for (int b = 0; b < 8; ++b) {
            uint32_t mask = (uint32_t)(-(int32_t)(crc & 1u));
            crc = (crc >> 1) ^ (0xEDB88320u & mask);
        }
    }
    return ~crc;
}

/* FIPS 180-4 SHA-256 (self-contained, zero external crypto dependencies) */
static inline uint32_t vpr_rotr32(uint32_t x, uint32_t n) {
    return (x >> n) | (x << (32u - n));
}

static inline void vpr_sha256_compress(uint32_t state[8], const uint8_t block[64]) {
    static const uint32_t K[64] = {
        0x428a2f98u, 0x71374491u, 0xb5c0fbcfu, 0xe9b5dba5u,
        0x3956c25bu, 0x59f111f1u, 0x923f82a4u, 0xab1c5ed5u,
        0xd807aa98u, 0x12835b01u, 0x243185beu, 0x550c7dc3u,
        0x72be5d74u, 0x80deb1feu, 0x9bdc06a7u, 0xc19bf174u,
        0xe49b69c1u, 0xefbe4786u, 0x0fc19dc6u, 0x240ca1ccu,
        0x2de92c6fu, 0x4a7484aau, 0x5cb0a9dcu, 0x76f988dau,
        0x983e5152u, 0xa831c66du, 0xb00327c8u, 0xbf597fc7u,
        0xc6e00bf3u, 0xd5a79147u, 0x06ca6351u, 0x14292967u,
        0x27b70a85u, 0x2e1b2138u, 0x4d2c6dfcu, 0x53380d13u,
        0x650a7354u, 0x766a0abbu, 0x81c2c92eu, 0x92722c85u,
        0xa2bfe8a1u, 0xa81a664bu, 0xc24b8b70u, 0xc76c51a3u,
        0xd192e819u, 0xd6990624u, 0xf40e3585u, 0x106aa070u,
        0x19a4c116u, 0x1e376c08u, 0x2748774cu, 0x34b0bcb5u,
        0x391c0cb3u, 0x4ed8aa4au, 0x5b9cca4fu, 0x682e6ff3u,
        0x748f82eeu, 0x78a5636fu, 0x84c87814u, 0x8cc70208u,
        0x90befffau, 0xa4506cebu, 0xbef9a3f7u, 0xc67178f2u
    };
    uint32_t w[64];
    for (int i = 0; i < 16; ++i) {
        w[i] = ((uint32_t)block[i * 4 + 0] << 24) |
               ((uint32_t)block[i * 4 + 1] << 16) |
               ((uint32_t)block[i * 4 + 2] << 8) |
               ((uint32_t)block[i * 4 + 3]);
    }
    for (int i = 16; i < 64; ++i) {
        uint32_t s0 = vpr_rotr32(w[i - 15], 7u) ^ vpr_rotr32(w[i - 15], 18u) ^ (w[i - 15] >> 3);
        uint32_t s1 = vpr_rotr32(w[i - 2], 17u) ^ vpr_rotr32(w[i - 2], 19u) ^ (w[i - 2] >> 10);
        w[i] = w[i - 16] + s0 + w[i - 7] + s1;
    }
    uint32_t a = state[0], b = state[1], c = state[2], d = state[3];
    uint32_t e = state[4], f = state[5], g = state[6], h = state[7];
    for (int i = 0; i < 64; ++i) {
        uint32_t S1 = vpr_rotr32(e, 6u) ^ vpr_rotr32(e, 11u) ^ vpr_rotr32(e, 25u);
        uint32_t ch = (e & f) ^ ((~e) & g);
        uint32_t temp1 = h + S1 + ch + K[i] + w[i];
        uint32_t S0 = vpr_rotr32(a, 2u) ^ vpr_rotr32(a, 13u) ^ vpr_rotr32(a, 22u);
        uint32_t maj = (a & b) ^ (a & c) ^ (b & c);
        uint32_t temp2 = S0 + maj;
        h = g; g = f; f = e; e = d + temp1;
        d = c; c = b; b = a; a = temp1 + temp2;
    }
    state[0] += a; state[1] += b; state[2] += c; state[3] += d;
    state[4] += e; state[5] += f; state[6] += g; state[7] += h;
}

static inline void vpr_sha256(const uint8_t *data, size_t len, uint8_t out32[32]) {
    uint32_t state[8] = {
        0x6a09e667u, 0xbb67ae85u, 0x3c6ef372u, 0xa54ff53au,
        0x510e527fu, 0x9b05688cu, 0x1f83d9abu, 0x5be0cd19u
    };
    size_t pos = 0u;
    while (pos + 64u <= len) {
        vpr_sha256_compress(state, data + pos);
        pos += 64u;
    }
    uint8_t tail[128];
    memset(tail, 0, sizeof(tail));
    size_t rem = len - pos;
    if (rem > 0u && data != NULL) {
        memcpy(tail, data + pos, rem);
    }
    tail[rem] = 0x80u;
    size_t pad_blocks = (rem + 9u <= 64u) ? 1u : 2u;
    size_t bit_len_off = pad_blocks * 64u - 8u;
    uint64_t bit_len = (uint64_t)len * 8ULL;
    for (int i = 0; i < 8; ++i) {
        tail[bit_len_off + (size_t)i] = (uint8_t)((bit_len >> (56 - i * 8)) & 0xFFu);
    }
    vpr_sha256_compress(state, tail);
    if (pad_blocks == 2u) {
        vpr_sha256_compress(state, tail + 64u);
    }
    for (int i = 0; i < 8; ++i) {
        out32[i * 4 + 0] = (uint8_t)((state[i] >> 24) & 0xFFu);
        out32[i * 4 + 1] = (uint8_t)((state[i] >> 16) & 0xFFu);
        out32[i * 4 + 2] = (uint8_t)((state[i] >> 8) & 0xFFu);
        out32[i * 4 + 3] = (uint8_t)(state[i] & 0xFFu);
    }
}

static inline void vpr_hex_encode(const uint8_t *bytes, size_t len, char *out_hex) {
    static const char lut[17] = "0123456789abcdef";
    for (size_t i = 0u; i < len; ++i) {
        out_hex[i * 2u + 0u] = lut[(bytes[i] >> 4) & 0x0Fu];
        out_hex[i * 2u + 1u] = lut[bytes[i] & 0x0Fu];
    }
    out_hex[len * 2u] = '\0';
}

/* IEEE-754 float32 -> binary16 (half) conversion without type-punning UB */
static inline uint16_t vpr_f32_to_f16(float f) {
    uint32_t x = 0u;
    memcpy(&x, &f, sizeof(x));
    uint32_t sign = (x >> 16) & 0x8000u;
    int exp = (int)((x >> 23) & 0xFFu) - 127 + 15;
    uint32_t mant = x & 0x7FFFFFu;
    if (exp <= 0) {
        if (exp < -10) {
            return (uint16_t)sign;
        }
        mant |= 0x800000u;
        uint32_t shift = (uint32_t)(14 - exp);
        return (uint16_t)(sign | (mant >> shift));
    }
    if (exp >= 31) {
        if (((x >> 23) & 0xFFu) == 0xFFu && mant != 0u) {
            return (uint16_t)(sign | 0x7E00u | (mant >> 13));
        }
        return (uint16_t)(sign | 0x7C00u);
    }
    return (uint16_t)(sign | ((uint32_t)exp << 10) | (mant >> 13));
}

/* Convert BGRA8 buffer to canonical RGBA8 (safe when src == dst) */
static inline void vpr_bgra8_to_rgba8(const uint8_t *bgra, uint8_t *rgba, size_t pixel_count) {
    for (size_t i = 0u; i < pixel_count; ++i) {
        uint8_t b = bgra[i * 4u + 0u];
        uint8_t g = bgra[i * 4u + 1u];
        uint8_t r = bgra[i * 4u + 2u];
        uint8_t a = bgra[i * 4u + 3u];
        rgba[i * 4u + 0u] = r;
        rgba[i * 4u + 1u] = g;
        rgba[i * 4u + 2u] = b;
        rgba[i * 4u + 3u] = a;
    }
}

static inline void vpr_compute_pixel_stats(const uint8_t *rgba, uint32_t w, uint32_t h, vpr_pixel_stats_t *out) {
    if (out == NULL) {
        return;
    }
    memset(out, 0, sizeof(*out));
    out->width = w;
    out->height = h;
    const size_t px_count = (size_t)w * (size_t)h;
    const size_t n_bytes = px_count * 4u;
    if (rgba == NULL || px_count == 0u) {
        return;
    }
    out->crc32 = vpr_crc32(rgba, n_bytes);
    uint8_t digest[32];
    vpr_sha256(rgba, n_bytes, digest);
    vpr_hex_encode(digest, 32u, out->sha256_hex);

    uint64_t sums[4] = { 0ULL, 0ULL, 0ULL, 0ULL };
    for (int c = 0; c < 4; ++c) {
        out->min_rgba[c] = 255u;
        out->max_rgba[c] = 0u;
    }
    uint32_t nz = 0u;
    for (size_t i = 0u; i < px_count; ++i) {
        const uint8_t *p = rgba + i * 4u;
        if (p[0] != 0u || p[1] != 0u || p[2] != 0u) {
            nz++;
        }
        for (int c = 0; c < 4; ++c) {
            if (p[c] < out->min_rgba[c]) out->min_rgba[c] = p[c];
            if (p[c] > out->max_rgba[c]) out->max_rgba[c] = p[c];
            sums[c] += (uint64_t)p[c];
        }
    }
    out->non_zero_rgb_pixels = nz;
    for (int c = 0; c < 4; ++c) {
        out->mean_rgba[c] = (double)sums[c] / (double)px_count;
    }
}

static inline void vpr_compare_rgba_buffers(const uint8_t *golden_rgba, const uint8_t *actual_rgba,
                                            uint32_t w, uint32_t h, uint32_t max_delta_threshold,
                                            vpr_diff_result_t *out) {
    if (out == NULL) {
        return;
    }
    memset(out, 0, sizeof(*out));
    if (golden_rgba == NULL || actual_rgba == NULL || w == 0u || h == 0u) {
        out->passed = 0;
        return;
    }
    uint32_t max_d = 0u;
    uint32_t diff_px = 0u;
    uint32_t fail_px = 0u;
    uint64_t sum_d = 0ULL;
    int have_first_fail = 0;

    for (uint32_t y = 0u; y < h; ++y) {
        for (uint32_t x = 0u; x < w; ++x) {
            size_t off = ((size_t)y * (size_t)w + (size_t)x) * 4u;
            uint32_t px_max = 0u;
            for (int c = 0; c < 4; ++c) {
                int d = (int)actual_rgba[off + (size_t)c] - (int)golden_rgba[off + (size_t)c];
                uint32_t ad = (uint32_t)(d < 0 ? -d : d);
                if (ad > px_max) px_max = ad;
                sum_d += (uint64_t)ad;
            }
            if (px_max > 0u) diff_px++;
            if (px_max > max_d) max_d = px_max;
            if (px_max > max_delta_threshold) {
                fail_px++;
                if (!have_first_fail) {
                    out->first_fail_x = x;
                    out->first_fail_y = y;
                    have_first_fail = 1;
                }
            }
        }
    }
    out->max_channel_delta = max_d;
    out->diff_pixels = diff_px;
    out->fail_pixels = fail_px;
    out->mean_abs_delta = (double)sum_d / ((double)w * (double)h * 4.0);
    out->passed = (fail_px == 0u) ? 1 : 0;
}

static inline int vpr_compare_stats_only(const vpr_pixel_stats_t *golden,
                                         const vpr_pixel_stats_t *actual,
                                         uint32_t max_delta_threshold) {
    if (golden == NULL || actual == NULL) {
        return 0;
    }
    if (golden->width != actual->width || golden->height != actual->height) {
        return 0;
    }
    if (max_delta_threshold == 0u) {
        return (golden->crc32 == actual->crc32 && strcmp(golden->sha256_hex, actual->sha256_hex) == 0) ? 1 : 0;
    }
    const double thr = (double)max_delta_threshold;
    for (int c = 0; c < 4; ++c) {
        int dmin = (int)actual->min_rgba[c] - (int)golden->min_rgba[c];
        int dmax = (int)actual->max_rgba[c] - (int)golden->max_rgba[c];
        if ((dmin < 0 ? -dmin : dmin) > (int)max_delta_threshold) return 0;
        if ((dmax < 0 ? -dmax : dmax) > (int)max_delta_threshold) return 0;
        if (fabs(actual->mean_rgba[c] - golden->mean_rgba[c]) > thr) return 0;
    }
    return 1;
}

/* Encode RGBA8 image into lossless binary PPM (P6) for zero-dep visual inspection */
static inline size_t vpr_encode_ppm(const uint8_t *rgba, uint32_t w, uint32_t h,
                                    uint8_t *out_buf, size_t out_cap) {
    if (rgba == NULL || out_buf == NULL || w == 0u || h == 0u) {
        return 0u;
    }
    char hdr[64];
    int hlen = snprintf(hdr, sizeof(hdr), "P6\n%u %u\n255\n", w, h);
    if (hlen <= 0) {
        return 0u;
    }
    const size_t px_count = (size_t)w * (size_t)h;
    const size_t total = (size_t)hlen + px_count * 3u;
    if (total > out_cap) {
        return 0u;
    }
    memcpy(out_buf, hdr, (size_t)hlen);
    uint8_t *dst = out_buf + (size_t)hlen;
    for (size_t i = 0u; i < px_count; ++i) {
        dst[i * 3u + 0u] = rgba[i * 4u + 0u];
        dst[i * 3u + 1u] = rgba[i * 4u + 1u];
        dst[i * 3u + 2u] = rgba[i * 4u + 2u];
    }
    return total;
}

#ifdef __cplusplus
}
#endif

#endif /* VIOLIN_PIXEL_REG_CORE_H */
