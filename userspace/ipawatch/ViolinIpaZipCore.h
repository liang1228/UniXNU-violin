/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Pure freestanding C11 ZIP parser for extracting top-level Payload/<App>.app/Info.plist
 * from an IPA archive without external dependencies or mapping the whole IPA into RAM.
 *
 * Tested under host GCC C11 -Wall -Wextra -Werror -fsanitize=address,undefined.
 */
#ifndef VIOLIN_IPA_ZIP_CORE_H
#define VIOLIN_IPA_ZIP_CORE_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#define VIOLIN_ZIP_SIG_EOCD   0x06054B50U
#define VIOLIN_ZIP_SIG_CD     0x02014B50U
#define VIOLIN_ZIP_SIG_LFH    0x04034B50U
#define VIOLIN_ZIP_METHOD_STORE   0U
#define VIOLIN_ZIP_METHOD_DEFLATE 8U
#define VIOLIN_IPA_MAX_INFO_PLIST_BYTES (4U * 1024U * 1024U)

typedef struct {
    uint16_t method;
    uint32_t comp_size;
    uint32_t uncomp_size;
    uint32_t local_hdr_off;
    uint32_t data_off;
    char app_dir[256];
} ViolinIpaZipEntry;

static inline uint16_t violin_zip_rd16(const uint8_t *p)
{
    return (uint16_t)((uint16_t)p[0] | ((uint16_t)p[1] << 8));
}

static inline uint32_t violin_zip_rd32(const uint8_t *p)
{
    return (uint32_t)p[0]
         | ((uint32_t)p[1] << 8)
         | ((uint32_t)p[2] << 16)
         | ((uint32_t)p[3] << 24);
}

/* Accept ONLY exact 3-segment "Payload/<AppName>.app/Info.plist" with non-empty <AppName>
 * and no path traversal or extra slashes (ignores Frameworks/PlugIns nested Info.plist). */
static inline bool violin_ipa_is_top_info_plist(const char *name, size_t len,
                                                char *app_dir_out, size_t app_dir_cap)
{
    static const char kPrefix[] = "Payload/";
    static const char kSuffix[] = ".app/Info.plist";
    const size_t prefix_len = sizeof(kPrefix) - 1U;
    const size_t suffix_len = sizeof(kSuffix) - 1U;

    if (name == NULL || len <= prefix_len + suffix_len) {
        return false;
    }
    if (memcmp(name, kPrefix, prefix_len) != 0) {
        return false;
    }
    if (memcmp(name + (len - suffix_len), kSuffix, suffix_len) != 0) {
        return false;
    }
    const char *app_start = name + prefix_len;
    const size_t app_base_len = len - prefix_len - suffix_len;
    if (app_base_len == 0U) {
        return false;
    }
    for (size_t i = 0; i < app_base_len; ++i) {
        char c = app_start[i];
        if (c == '/' || c == '\\' || c == '\0') {
            return false;
        }
    }
    if (app_base_len == 1U && app_start[0] == '.') {
        return false;
    }
    if (app_base_len == 2U && app_start[0] == '.' && app_start[1] == '.') {
        return false;
    }
    if (app_dir_out != NULL && app_dir_cap > 0U) {
        size_t full_app_len = app_base_len + 4U; /* "<AppName>.app" */
        if (full_app_len >= app_dir_cap) {
            full_app_len = app_dir_cap - 1U;
        }
        memcpy(app_dir_out, app_start, full_app_len);
        app_dir_out[full_app_len] = '\0';
    }
    return true;
}

typedef struct {
    uint32_t cd_offset;
    uint32_t cd_size;
    uint16_t total_entries;
} ViolinZipEocd;

/* Locate EOCD in tail slice `tail` whose byte 0 sits at file offset `tail_file_off`
 * inside a file of total size `file_size`. */
static inline bool violin_zip_find_eocd(const uint8_t *tail, size_t tail_len,
                                        uint64_t tail_file_off, uint64_t file_size,
                                        ViolinZipEocd *out)
{
    if (tail == NULL || out == NULL || tail_len < 22U || tail_file_off + tail_len != file_size) {
        return false;
    }
    for (size_t i = tail_len - 22U + 1U; i-- > 0U;) {
        if (violin_zip_rd32(tail + i) != VIOLIN_ZIP_SIG_EOCD) {
            continue;
        }
        uint16_t comment_len = violin_zip_rd16(tail + i + 20U);
        if (i + 22U + (size_t)comment_len != tail_len) {
            continue;
        }
        uint16_t disk_num = violin_zip_rd16(tail + i + 4U);
        uint16_t cd_disk = violin_zip_rd16(tail + i + 6U);
        uint16_t entries = violin_zip_rd16(tail + i + 10U);
        uint32_t cd_size = violin_zip_rd32(tail + i + 12U);
        uint32_t cd_off = violin_zip_rd32(tail + i + 16U);
        if (disk_num != 0U || cd_disk != 0U) {
            continue;
        }
        if (cd_size == 0xFFFFFFFFU || cd_off == 0xFFFFFFFFU) {
            return false; /* ZIP64 not expected for standard IPA */
        }
        if ((uint64_t)cd_off + (uint64_t)cd_size > tail_file_off + i) {
            continue;
        }
        out->cd_offset = cd_off;
        out->cd_size = cd_size;
        out->total_entries = entries;
        return true;
    }
    return false;
}

/* Parse Central Directory buffer `cd` (length `cd_len`) to locate top-level
 * Payload/<App>.app/Info.plist metadata (before local file header verification). */
static inline bool violin_zip_find_info_plist_in_cd(const uint8_t *cd, size_t cd_len,
                                                    uint16_t max_entries,
                                                    uint64_t file_size,
                                                    ViolinIpaZipEntry *out)
{
    if (cd == NULL || out == NULL) {
        return false;
    }
    size_t pos = 0U;
    uint16_t seen = 0U;
    while (pos + 46U <= cd_len && seen < max_entries) {
        if (violin_zip_rd32(cd + pos) != VIOLIN_ZIP_SIG_CD) {
            return false;
        }
        uint16_t method = violin_zip_rd16(cd + pos + 10U);
        uint32_t comp_size = violin_zip_rd32(cd + pos + 20U);
        uint32_t uncomp_size = violin_zip_rd32(cd + pos + 24U);
        uint16_t name_len = violin_zip_rd16(cd + pos + 28U);
        uint16_t extra_len = violin_zip_rd16(cd + pos + 30U);
        uint16_t comment_len = violin_zip_rd16(cd + pos + 32U);
        uint32_t local_off = violin_zip_rd32(cd + pos + 42U);

        size_t rec_len = 46U + (size_t)name_len + (size_t)extra_len + (size_t)comment_len;
        if (rec_len > cd_len - pos) {
            return false;
        }
        const char *name = (const char *)(cd + pos + 46U);
        char app_dir[256];
        if (violin_ipa_is_top_info_plist(name, name_len, app_dir, sizeof(app_dir))) {
            if (method != VIOLIN_ZIP_METHOD_STORE && method != VIOLIN_ZIP_METHOD_DEFLATE) {
                return false;
            }
            if (comp_size == 0xFFFFFFFFU || uncomp_size == 0xFFFFFFFFU || local_off == 0xFFFFFFFFU) {
                return false;
            }
            if (uncomp_size == 0U || uncomp_size > VIOLIN_IPA_MAX_INFO_PLIST_BYTES) {
                return false;
            }
            if (method == VIOLIN_ZIP_METHOD_STORE && comp_size != uncomp_size) {
                return false;
            }
            if ((uint64_t)local_off + 30U > file_size) {
                return false;
            }
            memset(out, 0, sizeof(*out));
            out->method = method;
            out->comp_size = comp_size;
            out->uncomp_size = uncomp_size;
            out->local_hdr_off = local_off;
            memcpy(out->app_dir, app_dir, sizeof(out->app_dir));
            return true;
        }
        pos += rec_len;
        ++seen;
    }
    return false;
}

/* Validate 30-byte Local File Header at `entry->local_hdr_off` and compute `entry->data_off`. */
static inline bool violin_zip_resolve_local_data(const uint8_t lfh[30],
                                                 uint64_t file_size,
                                                 ViolinIpaZipEntry *entry)
{
    if (lfh == NULL || entry == NULL) {
        return false;
    }
    if (violin_zip_rd32(lfh) != VIOLIN_ZIP_SIG_LFH) {
        return false;
    }
    uint16_t lfh_method = violin_zip_rd16(lfh + 8U);
    uint16_t lfh_name_len = violin_zip_rd16(lfh + 26U);
    uint16_t lfh_extra_len = violin_zip_rd16(lfh + 28U);
    if (lfh_method != entry->method) {
        return false;
    }
    uint64_t data_off = (uint64_t)entry->local_hdr_off + 30U
                      + (uint64_t)lfh_name_len + (uint64_t)lfh_extra_len;
    if (data_off > 0xFFFFFFFFULL || data_off + (uint64_t)entry->comp_size > file_size) {
        return false;
    }
    entry->data_off = (uint32_t)data_off;
    return true;
}

/* Convenience in-memory helper for whole-buffer unit tests. */
static inline bool violin_ipa_find_info_plist_in_mem(const uint8_t *buf, size_t len,
                                                     ViolinIpaZipEntry *out)
{
    if (buf == NULL || out == NULL || len < 22U) {
        return false;
    }
    size_t tail_len = (len > 65557U) ? 65557U : len;
    uint64_t tail_off = (uint64_t)(len - tail_len);
    ViolinZipEocd eocd;
    if (!violin_zip_find_eocd(buf + tail_off, tail_len, tail_off, (uint64_t)len, &eocd)) {
        return false;
    }
    if (!violin_zip_find_info_plist_in_cd(buf + eocd.cd_offset, eocd.cd_size,
                                          eocd.total_entries, (uint64_t)len, out)) {
        return false;
    }
    return violin_zip_resolve_local_data(buf + out->local_hdr_off, (uint64_t)len, out);
}

#endif /* VIOLIN_IPA_ZIP_CORE_H */
