/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Pure freestanding C11 Mach-O / Fat LC_CODE_SIGNATURE entitlement inspector.
 * Checks whether a Mach-O executable already carries an XML `application-identifier`
 * entitlement in its CSMAGIC_EMBEDDED_SIGNATURE (0xFADE0CC0) slot 0x5 (0xFADE7171).
 */
#ifndef VIOLIN_MACHO_ENT_CORE_H
#define VIOLIN_MACHO_ENT_CORE_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#define VIOLIN_MH_MAGIC         0xFEEDFACEU
#define VIOLIN_MH_MAGIC_64      0xFEEDFACFU
#define VIOLIN_FAT_CIGAM        0xBEBAFECAU
#define VIOLIN_FAT_CIGAM_64     0xBFBAFECAU
#define VIOLIN_LC_CODE_SIG      0x1DU
#define VIOLIN_CS_SUPERBLOB     0xFADE0CC0U
#define VIOLIN_CS_SLOT_ENT_XML  0x5U
#define VIOLIN_CS_MAGIC_ENT_XML 0xFADE7171U

static inline uint32_t violin_me_rd32le(const uint8_t *p)
{
    return (uint32_t)p[0]
         | ((uint32_t)p[1] << 8)
         | ((uint32_t)p[2] << 16)
         | ((uint32_t)p[3] << 24);
}

static inline uint32_t violin_me_rd32be(const uint8_t *p)
{
    return ((uint32_t)p[0] << 24)
         | ((uint32_t)p[1] << 16)
         | ((uint32_t)p[2] << 8)
         | (uint32_t)p[3];
}

static inline uint64_t violin_me_rd64be(const uint8_t *p)
{
    return ((uint64_t)violin_me_rd32be(p) << 32) | (uint64_t)violin_me_rd32be(p + 4U);
}

static inline bool violin_me_mem_contains(const uint8_t *hay, size_t hlen,
                                          const char *needle, size_t nlen)
{
    if (hay == NULL || needle == NULL || nlen == 0U || hlen < nlen) {
        return false;
    }
    for (size_t i = 0U; i + nlen <= hlen; ++i) {
        if (hay[i] == (uint8_t)needle[0] && memcmp(hay + i, needle, nlen) == 0) {
            return true;
        }
    }
    return false;
}

static inline bool violin_macho_thin_has_app_id_ent(const uint8_t *buf, size_t len)
{
    if (buf == NULL || len < 32U) {
        return false;
    }
    uint32_t magic = violin_me_rd32le(buf);
    size_t hdr_sz = 0U;
    if (magic == VIOLIN_MH_MAGIC_64) {
        hdr_sz = 32U;
    } else if (magic == VIOLIN_MH_MAGIC) {
        hdr_sz = 28U;
    } else {
        return false;
    }
    uint32_t ncmds = violin_me_rd32le(buf + 16U);
    uint32_t sizeofcmds = violin_me_rd32le(buf + 20U);
    if (ncmds > 16384U || sizeofcmds > len - hdr_sz) {
        return false;
    }
    size_t pos = hdr_sz;
    size_t end = hdr_sz + sizeofcmds;
    uint32_t cs_off = 0U;
    uint32_t cs_sz = 0U;
    for (uint32_t i = 0U; i < ncmds; ++i) {
        if (pos + 8U > end) {
            return false;
        }
        uint32_t cmd = violin_me_rd32le(buf + pos);
        uint32_t cmdsz = violin_me_rd32le(buf + pos + 4U);
        if (cmdsz < 8U || cmdsz > end - pos) {
            return false;
        }
        if (cmd == VIOLIN_LC_CODE_SIG) {
            if (cmdsz < 16U) {
                return false;
            }
            cs_off = violin_me_rd32le(buf + pos + 8U);
            cs_sz = violin_me_rd32le(buf + pos + 12U);
            break;
        }
        pos += cmdsz;
    }
    if (cs_sz < 12U || (size_t)cs_off > len || (size_t)cs_sz > len - (size_t)cs_off) {
        return false;
    }
    const uint8_t *cs = buf + cs_off;
    uint32_t sb_magic = violin_me_rd32be(cs);
    uint32_t sb_len = violin_me_rd32be(cs + 4U);
    uint32_t count = violin_me_rd32be(cs + 8U);
    if (sb_magic != VIOLIN_CS_SUPERBLOB || sb_len < 12U || sb_len > cs_sz || count > 64U) {
        return false;
    }
    if (12U + (size_t)count * 8U > sb_len) {
        return false;
    }
    static const char kKey[] = "<key>application-identifier</key>";
    for (uint32_t i = 0U; i < count; ++i) {
        uint32_t slot = violin_me_rd32be(cs + 12U + (size_t)i * 8U);
        uint32_t boff = violin_me_rd32be(cs + 12U + (size_t)i * 8U + 4U);
        if (slot != VIOLIN_CS_SLOT_ENT_XML) {
            continue;
        }
        if (boff > sb_len || sb_len - boff < 8U) {
            return false;
        }
        uint32_t bmagic = violin_me_rd32be(cs + boff);
        uint32_t blen = violin_me_rd32be(cs + boff + 4U);
        if (bmagic != VIOLIN_CS_MAGIC_ENT_XML || blen < 8U || blen > sb_len - boff) {
            return false;
        }
        return violin_me_mem_contains(cs + boff + 8U, (size_t)(blen - 8U), kKey, sizeof(kKey) - 1U);
    }
    return false;
}

static inline bool violin_macho_has_app_id_entitlement(const uint8_t *buf, size_t len)
{
    if (buf == NULL || len < 16U) {
        return false;
    }
    uint32_t magic = violin_me_rd32le(buf);
    if (magic == VIOLIN_MH_MAGIC_64 || magic == VIOLIN_MH_MAGIC) {
        return violin_macho_thin_has_app_id_ent(buf, len);
    }
    if (magic == VIOLIN_FAT_CIGAM || magic == VIOLIN_FAT_CIGAM_64) {
        uint32_t nfat = violin_me_rd32be(buf + 4U);
        size_t stride = (magic == VIOLIN_FAT_CIGAM_64) ? 32U : 20U;
        if (nfat == 0U || nfat > 32U || 8U + (size_t)nfat * stride > len) {
            return false;
        }
        for (uint32_t i = 0U; i < nfat; ++i) {
            const uint8_t *arch = buf + 8U + (size_t)i * stride;
            uint64_t off = (magic == VIOLIN_FAT_CIGAM_64)
                ? violin_me_rd64be(arch + 8U) : (uint64_t)violin_me_rd32be(arch + 8U);
            uint64_t sz = (magic == VIOLIN_FAT_CIGAM_64)
                ? violin_me_rd64be(arch + 16U) : (uint64_t)violin_me_rd32be(arch + 12U);
            if (off > (uint64_t)len || sz > (uint64_t)len - off) {
                return false;
            }
            if (violin_macho_thin_has_app_id_ent(buf + (size_t)off, (size_t)sz)) {
                return true;
            }
        }
    }
    return false;
}

#endif /* VIOLIN_MACHO_ENT_CORE_H */
