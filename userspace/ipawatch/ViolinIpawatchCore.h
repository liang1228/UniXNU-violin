/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Pure freestanding C11 policy core for UniXNU unixnu-ipawatch v2 (iPadOS 27 / 24A446).
 *
 * Isolates domain resolution, trigger path trimming, and staging cleanup safety checks
 * so they can be verified under host GCC ASan/UBSan, Clang UBSan-trap, and -ffreestanding.
 */
#ifndef VIOLIN_IPAWATCH_CORE_H
#define VIOLIN_IPAWATCH_CORE_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#define VIOLIN_MI_DOMAIN_SYSTEM_SHARED_DEFAULT 2ULL
#define VIOLIN_MI_DOMAIN_SCAN_MIN              1ULL
#define VIOLIN_MI_DOMAIN_SCAN_MAX              8ULL

typedef const char *(*ViolinMiDomainNameFn)(uint64_t domain);

static inline bool violin_ipawatch_is_system_shared_domain(const char *name)
{
    static const char kSuffix[] = "SystemShared";
    const size_t suffix_len = sizeof(kSuffix) - 1U;
    if (name == NULL) {
        return false;
    }
    size_t len = strlen(name);
    if (len < suffix_len) {
        return false;
    }
    return memcmp(name + (len - suffix_len), kSuffix, suffix_len) == 0;
}

/* Resolve 24A446 MIInstallationDomainSystemShared (=2).
 * Never fails with "MobileInstallation user domain unavailable":
 *   - Scans domains 1..8 via `name_fn` when available, matching exact/suffix "SystemShared".
 *   - Falls back to VIOLIN_MI_DOMAIN_SYSTEM_SHARED_DEFAULT (2) when symbol/string is unavailable.
 * Returns true if matched dynamically via `name_fn`, false if fallback default was used.
 */
static inline bool violin_ipawatch_resolve_domain(
    ViolinMiDomainNameFn name_fn,
    uint64_t *out_domain)
{
    if (out_domain != NULL) {
        *out_domain = VIOLIN_MI_DOMAIN_SYSTEM_SHARED_DEFAULT;
    }
    if (name_fn == NULL) {
        return false;
    }
    for (uint64_t d = VIOLIN_MI_DOMAIN_SCAN_MIN; d <= VIOLIN_MI_DOMAIN_SCAN_MAX; ++d) {
        const char *val = name_fn(d);
        if (violin_ipawatch_is_system_shared_domain(val)) {
            if (out_domain != NULL) {
                *out_domain = d;
            }
            return true;
        }
    }
    return false;
}

static inline bool violin_ipawatch_is_ascii_ws(char c)
{
    return (c == ' ' || c == '\t' || c == '\r' || c == '\n');
}

/* Trim leading/trailing ASCII whitespace from trigger file content.
 * Rejects empty paths, non-absolute paths, embedded newlines/control bytes, or overflow.
 */
static inline bool violin_ipawatch_trim_trigger(
    const char *raw,
    char *out,
    size_t out_cap)
{
    if (raw == NULL || out == NULL || out_cap < 2U) {
        return false;
    }
    const char *start = raw;
    while (*start != '\0' && violin_ipawatch_is_ascii_ws(*start)) {
        ++start;
    }
    size_t len = strlen(start);
    while (len > 0U && violin_ipawatch_is_ascii_ws(start[len - 1U])) {
        --len;
    }
    if (len == 0U || len >= out_cap || start[0] != '/') {
        return false;
    }
    for (size_t i = 0U; i < len; ++i) {
        unsigned char uc = (unsigned char)start[i];
        if (uc < 0x20U || uc == 0x7FU) {
            return false;
        }
    }
    memcpy(out, start, len);
    out[len] = '\0';
    return true;
}

/* Decide whether source IPA may be auto-deleted after successful install.
 * Strictly requires path under "/private/var/tmp/" with no ".." traversal and != status_path.
 */
static inline bool violin_ipawatch_should_unlink_src(
    const char *ipa_path,
    const char *status_path)
{
    static const char kTmpPrefix[] = "/private/var/tmp/";
    const size_t pfx_len = sizeof(kTmpPrefix) - 1U;
    if (ipa_path == NULL) {
        return false;
    }
    size_t len = strlen(ipa_path);
    if (len <= pfx_len) {
        return false;
    }
    if (memcmp(ipa_path, kTmpPrefix, pfx_len) != 0) {
        return false;
    }
    if (status_path != NULL && strcmp(ipa_path, status_path) == 0) {
        return false;
    }
    /* Reject any "/../" or trailing "/.." path traversal component. */
    const char *p = ipa_path + pfx_len;
    while (*p != '\0') {
        if (p[0] == '.' && p[1] == '.' && (p[2] == '/' || p[2] == '\0')) {
            if (p == ipa_path + pfx_len || p[-1] == '/') {
                return false;
            }
        }
        ++p;
    }
    return true;
}

#endif /* VIOLIN_IPAWATCH_CORE_H */
