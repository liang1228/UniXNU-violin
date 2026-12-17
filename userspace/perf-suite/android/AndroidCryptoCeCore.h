/* SPDX-License-Identifier: MIT */
/* AndroidCryptoCeCore.h — Self-contained AES-256-CBC, AES-256-CTR (BE 128-bit),
 * and FIPS 180-4 SHA-256 with ARMv8.2-A Cryptography Extensions (ARMv8-CE)
 * acceleration and bit-exact portable C11 fallback for host TDD verification.
 *
 * Matches Apple CommonCrypto (kCCAlgorithmAES kCCKeySizeAES256 CBC/CTR_BE + CC_SHA256)
 * so android_cpu_mem_bw and violin_cpu_mem_bw execute apples-to-apples hardware CE crypto.
 */
#ifndef ANDROID_CRYPTO_CE_CORE_H
#define ANDROID_CRYPTO_CE_CORE_H

#include <stddef.h>
#include <stdint.h>
#include <string.h>

#if defined(__aarch64__) && (defined(__ARM_FEATURE_CRYPTO) || defined(__ARM_FEATURE_AES) || defined(__ARM_FEATURE_SHA2))
#include <arm_neon.h>
#endif

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    uint8_t rk[15][16];
} acce_aes256_key_t;

static const uint8_t ACCE_AES_SBOX[256] = {
    0x63,0x7c,0x77,0x7b,0xf2,0x6b,0x6f,0xc5,0x30,0x01,0x67,0x2b,0xfe,0xd7,0xab,0x76,
    0xca,0x82,0xc9,0x7d,0xfa,0x59,0x47,0xf0,0xad,0xd4,0xa2,0xaf,0x9c,0xa4,0x72,0xc0,
    0xb7,0xfd,0x93,0x26,0x36,0x3f,0xf7,0xcc,0x34,0xa5,0xe5,0xf1,0x71,0xd8,0x31,0x15,
    0x04,0xc7,0x23,0xc3,0x18,0x96,0x05,0x9a,0x07,0x12,0x80,0xe2,0xeb,0x27,0xb2,0x75,
    0x09,0x83,0x2c,0x1a,0x1b,0x6e,0x5a,0xa0,0x52,0x3b,0xd6,0xb3,0x29,0xe3,0x2f,0x84,
    0x53,0xd1,0x00,0xed,0x20,0xfc,0xb1,0x5b,0x6a,0xcb,0xbe,0x39,0x4a,0x4c,0x58,0xcf,
    0xd0,0xef,0xaa,0xfb,0x43,0x4d,0x33,0x85,0x45,0xf9,0x02,0x7f,0x50,0x3c,0x9f,0xa8,
    0x51,0xa3,0x40,0x8f,0x92,0x9d,0x38,0xf5,0xbc,0xb6,0xda,0x21,0x10,0xff,0xf3,0xd2,
    0xcd,0x0c,0x13,0xec,0x5f,0x97,0x44,0x17,0xc4,0xa7,0x7e,0x3d,0x64,0x5d,0x19,0x73,
    0x60,0x81,0x4f,0xdc,0x22,0x2a,0x90,0x88,0x46,0xee,0xb8,0x14,0xde,0x5e,0x0b,0xdb,
    0xe0,0x32,0x3a,0x0a,0x49,0x06,0x24,0x5c,0xc2,0xd3,0xac,0x62,0x91,0x95,0xe4,0x79,
    0xe7,0xc8,0x37,0x6d,0x8d,0xd5,0x4e,0xa9,0x6c,0x56,0xf4,0xea,0x65,0x7a,0xae,0x08,
    0xba,0x78,0x25,0x2e,0x1c,0xa6,0xb4,0xc6,0xe8,0xdd,0x74,0x1f,0x4b,0xbd,0x8b,0x8a,
    0x70,0x3e,0xb5,0x66,0x48,0x03,0xf6,0x0e,0x61,0x35,0x57,0xb9,0x86,0xc1,0x1d,0x9e,
    0xe1,0xf8,0x98,0x11,0x69,0xd9,0x8e,0x94,0x9b,0x1e,0x87,0xe9,0xce,0x55,0x28,0xdf,
    0x8c,0xa1,0x89,0x0d,0xbf,0xe6,0x42,0x68,0x41,0x99,0x2d,0x0f,0xb0,0x54,0xbb,0x16
};

static inline void acce_aes256_expand_key(const uint8_t key[32], acce_aes256_key_t *out) {
    static const uint8_t rcon[7] = { 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40 };
    uint8_t w[240];
    memcpy(w, key, 32u);
    size_t pos = 32u;
    size_t rcon_i = 0u;
    while (pos < 240u) {
        uint8_t t[4] = { w[pos - 4u], w[pos - 3u], w[pos - 2u], w[pos - 1u] };
        if ((pos % 32u) == 0u) {
            uint8_t tmp = t[0];
            t[0] = (uint8_t)(ACCE_AES_SBOX[t[1]] ^ rcon[rcon_i++]);
            t[1] = ACCE_AES_SBOX[t[2]];
            t[2] = ACCE_AES_SBOX[t[3]];
            t[3] = ACCE_AES_SBOX[tmp];
        } else if ((pos % 32u) == 16u) {
            t[0] = ACCE_AES_SBOX[t[0]];
            t[1] = ACCE_AES_SBOX[t[1]];
            t[2] = ACCE_AES_SBOX[t[2]];
            t[3] = ACCE_AES_SBOX[t[3]];
        }
        for (size_t j = 0u; j < 4u; ++j) {
            w[pos + j] = (uint8_t)(w[pos - 32u + j] ^ t[j]);
        }
        pos += 4u;
    }
    for (size_t r = 0u; r < 15u; ++r) {
        memcpy(out->rk[r], w + r * 16u, 16u);
    }
}

static inline uint8_t acce_gf_mul2(uint8_t x) {
    return (uint8_t)((uint32_t)(x << 1) ^ ((x & 0x80u) ? 0x1bu : 0x00u));
}

static inline void acce_aes256_encrypt_block_sw(const acce_aes256_key_t *ks,
                                                const uint8_t in[16],
                                                uint8_t out[16]) {
    uint8_t s[16];
    for (int i = 0; i < 16; ++i) {
        s[i] = (uint8_t)(in[i] ^ ks->rk[0][i]);
    }
    for (int r = 1; r <= 14; ++r) {
        uint8_t t[16];
        /* SubBytes + ShiftRows */
        t[0]  = ACCE_AES_SBOX[s[0]];
        t[1]  = ACCE_AES_SBOX[s[5]];
        t[2]  = ACCE_AES_SBOX[s[10]];
        t[3]  = ACCE_AES_SBOX[s[15]];
        t[4]  = ACCE_AES_SBOX[s[4]];
        t[5]  = ACCE_AES_SBOX[s[9]];
        t[6]  = ACCE_AES_SBOX[s[14]];
        t[7]  = ACCE_AES_SBOX[s[3]];
        t[8]  = ACCE_AES_SBOX[s[8]];
        t[9]  = ACCE_AES_SBOX[s[13]];
        t[10] = ACCE_AES_SBOX[s[2]];
        t[11] = ACCE_AES_SBOX[s[7]];
        t[12] = ACCE_AES_SBOX[s[12]];
        t[13] = ACCE_AES_SBOX[s[1]];
        t[14] = ACCE_AES_SBOX[s[6]];
        t[15] = ACCE_AES_SBOX[s[11]];

        if (r < 14) {
            /* MixColumns + AddRoundKey */
            for (int c = 0; c < 4; ++c) {
                uint8_t a0 = t[c * 4 + 0];
                uint8_t a1 = t[c * 4 + 1];
                uint8_t a2 = t[c * 4 + 2];
                uint8_t a3 = t[c * 4 + 3];
                uint8_t xr = (uint8_t)(a0 ^ a1 ^ a2 ^ a3);
                s[c * 4 + 0] = (uint8_t)(a0 ^ xr ^ acce_gf_mul2((uint8_t)(a0 ^ a1)) ^ ks->rk[r][c * 4 + 0]);
                s[c * 4 + 1] = (uint8_t)(a1 ^ xr ^ acce_gf_mul2((uint8_t)(a1 ^ a2)) ^ ks->rk[r][c * 4 + 1]);
                s[c * 4 + 2] = (uint8_t)(a2 ^ xr ^ acce_gf_mul2((uint8_t)(a2 ^ a3)) ^ ks->rk[r][c * 4 + 2]);
                s[c * 4 + 3] = (uint8_t)(a3 ^ xr ^ acce_gf_mul2((uint8_t)(a3 ^ a0)) ^ ks->rk[r][c * 4 + 3]);
            }
        } else {
            for (int i = 0; i < 16; ++i) {
                out[i] = (uint8_t)(t[i] ^ ks->rk[14][i]);
            }
        }
    }
}

static inline uint64_t acce_load_be64(const uint8_t p[8]) {
    return ((uint64_t)p[0] << 56) | ((uint64_t)p[1] << 48) |
           ((uint64_t)p[2] << 40) | ((uint64_t)p[3] << 32) |
           ((uint64_t)p[4] << 24) | ((uint64_t)p[5] << 16) |
           ((uint64_t)p[6] << 8)  | ((uint64_t)p[7]);
}

static inline void acce_store_be64(uint8_t p[8], uint64_t v) {
    p[0] = (uint8_t)(v >> 56); p[1] = (uint8_t)(v >> 48);
    p[2] = (uint8_t)(v >> 40); p[3] = (uint8_t)(v >> 32);
    p[4] = (uint8_t)(v >> 24); p[5] = (uint8_t)(v >> 16);
    p[6] = (uint8_t)(v >> 8);  p[7] = (uint8_t)(v);
}

static inline void acce_aes256_cbc_encrypt_sw(const acce_aes256_key_t *ks,
                                              const uint8_t iv[16],
                                              const uint8_t *src,
                                              uint8_t *dst,
                                              size_t len) {
    uint8_t chain[16];
    memcpy(chain, iv, 16u);
    for (size_t off = 0u; off + 16u <= len; off += 16u) {
        uint8_t blk[16];
        for (int i = 0; i < 16; ++i) {
            blk[i] = (uint8_t)(src[off + (size_t)i] ^ chain[i]);
        }
        acce_aes256_encrypt_block_sw(ks, blk, dst + off);
        memcpy(chain, dst + off, 16u);
    }
}

static inline void acce_aes256_ctr_encrypt_sw(const acce_aes256_key_t *ks,
                                              const uint8_t iv[16],
                                              const uint8_t *src,
                                              uint8_t *dst,
                                              size_t len) {
    uint64_t hi = acce_load_be64(iv);
    uint64_t lo = acce_load_be64(iv + 8);
    uint8_t ctr[16], ks_blk[16];
    for (size_t off = 0u; off < len; off += 16u) {
        acce_store_be64(ctr, hi);
        acce_store_be64(ctr + 8, lo);
        lo += 1ULL;
        if (lo == 0ULL) hi += 1ULL;
        acce_aes256_encrypt_block_sw(ks, ctr, ks_blk);
        size_t take = (len - off >= 16u) ? 16u : (len - off);
        for (size_t i = 0u; i < take; ++i) {
            dst[off + i] = (uint8_t)(src[off + i] ^ ks_blk[i]);
        }
    }
}

#if defined(__aarch64__) && (defined(__ARM_FEATURE_CRYPTO) || defined(__ARM_FEATURE_AES))
static __attribute__((noinline)) void acce_aes256_cbc_encrypt_ce(const acce_aes256_key_t *ks,
                                                                 const uint8_t iv[16],
                                                                 const uint8_t *src,
                                                                 uint8_t *dst,
                                                                 size_t len) {
    uint8x16_t rk0  = vld1q_u8(ks->rk[0]);
    uint8x16_t rk1  = vld1q_u8(ks->rk[1]);
    uint8x16_t rk2  = vld1q_u8(ks->rk[2]);
    uint8x16_t rk3  = vld1q_u8(ks->rk[3]);
    uint8x16_t rk4  = vld1q_u8(ks->rk[4]);
    uint8x16_t rk5  = vld1q_u8(ks->rk[5]);
    uint8x16_t rk6  = vld1q_u8(ks->rk[6]);
    uint8x16_t rk7  = vld1q_u8(ks->rk[7]);
    uint8x16_t rk8  = vld1q_u8(ks->rk[8]);
    uint8x16_t rk9  = vld1q_u8(ks->rk[9]);
    uint8x16_t rk10 = vld1q_u8(ks->rk[10]);
    uint8x16_t rk11 = vld1q_u8(ks->rk[11]);
    uint8x16_t rk12 = vld1q_u8(ks->rk[12]);
    uint8x16_t rk13 = vld1q_u8(ks->rk[13]);
    uint8x16_t rk14 = vld1q_u8(ks->rk[14]);

    uint8x16_t chain = vld1q_u8(iv);
    for (size_t off = 0u; off + 16u <= len; off += 16u) {
        uint8x16_t s = veorq_u8(vld1q_u8(src + off), chain);
        s = vaesmcq_u8(vaeseq_u8(s, rk0));
        s = vaesmcq_u8(vaeseq_u8(s, rk1));
        s = vaesmcq_u8(vaeseq_u8(s, rk2));
        s = vaesmcq_u8(vaeseq_u8(s, rk3));
        s = vaesmcq_u8(vaeseq_u8(s, rk4));
        s = vaesmcq_u8(vaeseq_u8(s, rk5));
        s = vaesmcq_u8(vaeseq_u8(s, rk6));
        s = vaesmcq_u8(vaeseq_u8(s, rk7));
        s = vaesmcq_u8(vaeseq_u8(s, rk8));
        s = vaesmcq_u8(vaeseq_u8(s, rk9));
        s = vaesmcq_u8(vaeseq_u8(s, rk10));
        s = vaesmcq_u8(vaeseq_u8(s, rk11));
        s = vaesmcq_u8(vaeseq_u8(s, rk12));
        s = veorq_u8(vaeseq_u8(s, rk13), rk14);
        vst1q_u8(dst + off, s);
        chain = s;
    }
}

/* 4-way interleaved ARMv8-CE AES-256-CTR (BE 128-bit counter) hiding AES pipeline latency */
static __attribute__((noinline)) void acce_aes256_ctr_encrypt_ce(const acce_aes256_key_t *ks,
                                                                 const uint8_t iv[16],
                                                                 const uint8_t *src,
                                                                 uint8_t *dst,
                                                                 size_t len) {
    uint8x16_t rk0  = vld1q_u8(ks->rk[0]);
    uint8x16_t rk1  = vld1q_u8(ks->rk[1]);
    uint8x16_t rk2  = vld1q_u8(ks->rk[2]);
    uint8x16_t rk3  = vld1q_u8(ks->rk[3]);
    uint8x16_t rk4  = vld1q_u8(ks->rk[4]);
    uint8x16_t rk5  = vld1q_u8(ks->rk[5]);
    uint8x16_t rk6  = vld1q_u8(ks->rk[6]);
    uint8x16_t rk7  = vld1q_u8(ks->rk[7]);
    uint8x16_t rk8  = vld1q_u8(ks->rk[8]);
    uint8x16_t rk9  = vld1q_u8(ks->rk[9]);
    uint8x16_t rk10 = vld1q_u8(ks->rk[10]);
    uint8x16_t rk11 = vld1q_u8(ks->rk[11]);
    uint8x16_t rk12 = vld1q_u8(ks->rk[12]);
    uint8x16_t rk13 = vld1q_u8(ks->rk[13]);
    uint8x16_t rk14 = vld1q_u8(ks->rk[14]);

    uint64_t hi = acce_load_be64(iv);
    uint64_t lo = acce_load_be64(iv + 8);
    size_t off = 0u;

    while (off + 64u <= len) {
        uint8_t cbuf[64];
        for (int k = 0; k < 4; ++k) {
            acce_store_be64(cbuf + k * 16, hi);
            acce_store_be64(cbuf + k * 16 + 8, lo);
            lo += 1ULL;
            if (lo == 0ULL) hi += 1ULL;
        }
        uint8x16_t s0 = vld1q_u8(cbuf + 0);
        uint8x16_t s1 = vld1q_u8(cbuf + 16);
        uint8x16_t s2 = vld1q_u8(cbuf + 32);
        uint8x16_t s3 = vld1q_u8(cbuf + 48);

#define ACCE_AES_4X_ROUND(RK)                       \
    do {                                            \
        s0 = vaesmcq_u8(vaeseq_u8(s0, (RK)));       \
        s1 = vaesmcq_u8(vaeseq_u8(s1, (RK)));       \
        s2 = vaesmcq_u8(vaeseq_u8(s2, (RK)));       \
        s3 = vaesmcq_u8(vaeseq_u8(s3, (RK)));       \
    } while (0)

        ACCE_AES_4X_ROUND(rk0);
        ACCE_AES_4X_ROUND(rk1);
        ACCE_AES_4X_ROUND(rk2);
        ACCE_AES_4X_ROUND(rk3);
        ACCE_AES_4X_ROUND(rk4);
        ACCE_AES_4X_ROUND(rk5);
        ACCE_AES_4X_ROUND(rk6);
        ACCE_AES_4X_ROUND(rk7);
        ACCE_AES_4X_ROUND(rk8);
        ACCE_AES_4X_ROUND(rk9);
        ACCE_AES_4X_ROUND(rk10);
        ACCE_AES_4X_ROUND(rk11);
        ACCE_AES_4X_ROUND(rk12);
#undef ACCE_AES_4X_ROUND

        s0 = veorq_u8(vaeseq_u8(s0, rk13), rk14);
        s1 = veorq_u8(vaeseq_u8(s1, rk13), rk14);
        s2 = veorq_u8(vaeseq_u8(s2, rk13), rk14);
        s3 = veorq_u8(vaeseq_u8(s3, rk13), rk14);

        vst1q_u8(dst + off + 0,  veorq_u8(s0, vld1q_u8(src + off + 0)));
        vst1q_u8(dst + off + 16, veorq_u8(s1, vld1q_u8(src + off + 16)));
        vst1q_u8(dst + off + 32, veorq_u8(s2, vld1q_u8(src + off + 32)));
        vst1q_u8(dst + off + 48, veorq_u8(s3, vld1q_u8(src + off + 48)));
        off += 64u;
    }

    if (off < len) {
        uint8_t tail_iv[16];
        acce_store_be64(tail_iv, hi);
        acce_store_be64(tail_iv + 8, lo);
        acce_aes256_ctr_encrypt_sw(ks, tail_iv, src + off, dst + off, len - off);
    }
}
#endif

static inline void acce_aes256_cbc_encrypt(const acce_aes256_key_t *ks,
                                           const uint8_t iv[16],
                                           const uint8_t *src,
                                           uint8_t *dst,
                                           size_t len,
                                           int use_hw_ce) {
#if defined(__aarch64__) && (defined(__ARM_FEATURE_CRYPTO) || defined(__ARM_FEATURE_AES))
    if (use_hw_ce) {
        acce_aes256_cbc_encrypt_ce(ks, iv, src, dst, len);
        return;
    }
#else
    (void)use_hw_ce;
#endif
    acce_aes256_cbc_encrypt_sw(ks, iv, src, dst, len);
}

static inline void acce_aes256_ctr_encrypt(const acce_aes256_key_t *ks,
                                           const uint8_t iv[16],
                                           const uint8_t *src,
                                           uint8_t *dst,
                                           size_t len,
                                           int use_hw_ce) {
#if defined(__aarch64__) && (defined(__ARM_FEATURE_CRYPTO) || defined(__ARM_FEATURE_AES))
    if (use_hw_ce) {
        acce_aes256_ctr_encrypt_ce(ks, iv, src, dst, len);
        return;
    }
#else
    (void)use_hw_ce;
#endif
    acce_aes256_ctr_encrypt_sw(ks, iv, src, dst, len);
}

/* ---------- FIPS 180-4 SHA-256 (ARMv8-CE + portable fallback) ---------- */

static const uint32_t ACCE_SHA256_K[64] = {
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

static inline uint32_t acce_rotr32(uint32_t x, uint32_t n) {
    return (x >> n) | (x << (32u - n));
}

static inline void acce_sha256_blocks_sw(uint32_t state[8], const uint8_t *data, size_t blocks) {
    for (size_t blk = 0u; blk < blocks; ++blk) {
        const uint8_t *block = data + blk * 64u;
        uint32_t w[64];
        for (int i = 0; i < 16; ++i) {
            w[i] = ((uint32_t)block[i * 4 + 0] << 24) |
                   ((uint32_t)block[i * 4 + 1] << 16) |
                   ((uint32_t)block[i * 4 + 2] << 8)  |
                   ((uint32_t)block[i * 4 + 3]);
        }
        for (int i = 16; i < 64; ++i) {
            uint32_t s0 = acce_rotr32(w[i - 15], 7u) ^ acce_rotr32(w[i - 15], 18u) ^ (w[i - 15] >> 3);
            uint32_t s1 = acce_rotr32(w[i - 2], 17u) ^ acce_rotr32(w[i - 2], 19u) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16] + s0 + w[i - 7] + s1;
        }
        uint32_t a = state[0], b = state[1], c = state[2], d = state[3];
        uint32_t e = state[4], f = state[5], g = state[6], h = state[7];
        for (int i = 0; i < 64; ++i) {
            uint32_t S1 = acce_rotr32(e, 6u) ^ acce_rotr32(e, 11u) ^ acce_rotr32(e, 25u);
            uint32_t ch = (e & f) ^ ((~e) & g);
            uint32_t t1 = h + S1 + ch + ACCE_SHA256_K[i] + w[i];
            uint32_t S0 = acce_rotr32(a, 2u) ^ acce_rotr32(a, 13u) ^ acce_rotr32(a, 22u);
            uint32_t maj = (a & b) ^ (a & c) ^ (b & c);
            uint32_t t2 = S0 + maj;
            h = g; g = f; f = e; e = d + t1;
            d = c; c = b; b = a; a = t1 + t2;
        }
        state[0] += a; state[1] += b; state[2] += c; state[3] += d;
        state[4] += e; state[5] += f; state[6] += g; state[7] += h;
    }
}

#if defined(__aarch64__) && (defined(__ARM_FEATURE_CRYPTO) || defined(__ARM_FEATURE_SHA2))
static __attribute__((noinline)) void acce_sha256_blocks_ce(uint32_t state[8], const uint8_t *data, size_t blocks) {
    uint32x4_t abcd = vld1q_u32(state);
    uint32x4_t efgh = vld1q_u32(state + 4);

    for (size_t blk = 0u; blk < blocks; ++blk) {
        const uint8_t *p = data + blk * 64u;
        uint32x4_t abcd_orig = abcd;
        uint32x4_t efgh_orig = efgh;

        uint32x4_t m0 = vreinterpretq_u32_u8(vrev32q_u8(vld1q_u8(p + 0)));
        uint32x4_t m1 = vreinterpretq_u32_u8(vrev32q_u8(vld1q_u8(p + 16)));
        uint32x4_t m2 = vreinterpretq_u32_u8(vrev32q_u8(vld1q_u8(p + 32)));
        uint32x4_t m3 = vreinterpretq_u32_u8(vrev32q_u8(vld1q_u8(p + 48)));
        uint32x4_t tmp, abcd_save;

#define ACCE_SHA256_4R(M, KOFF)                           \
    do {                                                  \
        tmp = vaddq_u32((M), vld1q_u32(ACCE_SHA256_K + (KOFF))); \
        abcd_save = abcd;                                 \
        abcd = vsha256hq_u32(abcd, efgh, tmp);            \
        efgh = vsha256h2q_u32(efgh, abcd_save, tmp);      \
    } while (0)

        ACCE_SHA256_4R(m0, 0);
        m0 = vsha256su1q_u32(vsha256su0q_u32(m0, m1), m2, m3);
        ACCE_SHA256_4R(m1, 4);
        m1 = vsha256su1q_u32(vsha256su0q_u32(m1, m2), m3, m0);
        ACCE_SHA256_4R(m2, 8);
        m2 = vsha256su1q_u32(vsha256su0q_u32(m2, m3), m0, m1);
        ACCE_SHA256_4R(m3, 12);
        m3 = vsha256su1q_u32(vsha256su0q_u32(m3, m0), m1, m2);

        ACCE_SHA256_4R(m0, 16);
        m0 = vsha256su1q_u32(vsha256su0q_u32(m0, m1), m2, m3);
        ACCE_SHA256_4R(m1, 20);
        m1 = vsha256su1q_u32(vsha256su0q_u32(m1, m2), m3, m0);
        ACCE_SHA256_4R(m2, 24);
        m2 = vsha256su1q_u32(vsha256su0q_u32(m2, m3), m0, m1);
        ACCE_SHA256_4R(m3, 28);
        m3 = vsha256su1q_u32(vsha256su0q_u32(m3, m0), m1, m2);

        ACCE_SHA256_4R(m0, 32);
        m0 = vsha256su1q_u32(vsha256su0q_u32(m0, m1), m2, m3);
        ACCE_SHA256_4R(m1, 36);
        m1 = vsha256su1q_u32(vsha256su0q_u32(m1, m2), m3, m0);
        ACCE_SHA256_4R(m2, 40);
        m2 = vsha256su1q_u32(vsha256su0q_u32(m2, m3), m0, m1);
        ACCE_SHA256_4R(m3, 44);
        m3 = vsha256su1q_u32(vsha256su0q_u32(m3, m0), m1, m2);

        ACCE_SHA256_4R(m0, 48);
        ACCE_SHA256_4R(m1, 52);
        ACCE_SHA256_4R(m2, 56);
        ACCE_SHA256_4R(m3, 60);
#undef ACCE_SHA256_4R

        abcd = vaddq_u32(abcd, abcd_orig);
        efgh = vaddq_u32(efgh, efgh_orig);
    }

    vst1q_u32(state, abcd);
    vst1q_u32(state + 4, efgh);
}
#endif

static inline void acce_sha256(const uint8_t *data, size_t len, uint8_t out32[32], int use_hw_ce) {
    uint32_t state[8] = {
        0x6a09e667u, 0xbb67ae85u, 0x3c6ef372u, 0xa54ff53au,
        0x510e527fu, 0x9b05688cu, 0x1f83d9abu, 0x5be0cd19u
    };
    size_t full_blocks = len / 64u;
    if (full_blocks > 0u) {
#if defined(__aarch64__) && (defined(__ARM_FEATURE_CRYPTO) || defined(__ARM_FEATURE_SHA2))
        if (use_hw_ce) {
            acce_sha256_blocks_ce(state, data, full_blocks);
        } else {
            acce_sha256_blocks_sw(state, data, full_blocks);
        }
#else
        (void)use_hw_ce;
        acce_sha256_blocks_sw(state, data, full_blocks);
#endif
    }
    uint8_t tail[128];
    memset(tail, 0, sizeof(tail));
    size_t rem = len - full_blocks * 64u;
    if (rem > 0u && data != NULL) {
        memcpy(tail, data + full_blocks * 64u, rem);
    }
    tail[rem] = 0x80u;
    size_t pad_blocks = (rem + 9u <= 64u) ? 1u : 2u;
    size_t bit_len_off = pad_blocks * 64u - 8u;
    acce_store_be64(tail + bit_len_off, (uint64_t)len * 8ULL);
#if defined(__aarch64__) && (defined(__ARM_FEATURE_CRYPTO) || defined(__ARM_FEATURE_SHA2))
    if (use_hw_ce) {
        acce_sha256_blocks_ce(state, tail, pad_blocks);
    } else {
        acce_sha256_blocks_sw(state, tail, pad_blocks);
    }
#else
    acce_sha256_blocks_sw(state, tail, pad_blocks);
#endif
    for (int i = 0; i < 8; ++i) {
        out32[i * 4 + 0] = (uint8_t)((state[i] >> 24) & 0xFFu);
        out32[i * 4 + 1] = (uint8_t)((state[i] >> 16) & 0xFFu);
        out32[i * 4 + 2] = (uint8_t)((state[i] >> 8) & 0xFFu);
        out32[i * 4 + 3] = (uint8_t)(state[i] & 0xFFu);
    }
}

#ifdef __cplusplus
}
#endif

#endif /* ANDROID_CRYPTO_CE_CORE_H */
