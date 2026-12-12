/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Host TDD suite for ViolinIpawatchCore.h + ViolinIpaZipCore.h */
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "ViolinIpawatchCore.h"
#include "ViolinIpaZipCore.h"

static int g_checks = 0;
#define CHECK(expr) do { assert(expr); ++g_checks; } while (0)

static const char *mock_domain_24a446(uint64_t d)
{
    switch (d) {
        case 1: return "MIInstallationDomainSystem";
        case 2: return "MIInstallationDomainSystemShared";
        case 3: return "MIInstallationDomainUserPrivate";
        default: return NULL;
    }
}

static const char *mock_domain_legacy(uint64_t d)
{
    switch (d) {
        case 1: return "System";
        case 2: return "SystemShared";
        case 3: return "UserPrivate";
        default: return NULL;
    }
}

static const char *mock_domain_shifted(uint64_t d)
{
    return (d == 4) ? "MIInstallationDomainSystemShared" : "Other";
}

static const char *mock_domain_unknown(uint64_t d)
{
    (void)d;
    return "UserPrivate";
}

static void wr16(uint8_t *p, uint16_t v)
{
    p[0] = (uint8_t)(v & 0xFFU);
    p[1] = (uint8_t)((v >> 8) & 0xFFU);
}

static void wr32(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)(v & 0xFFU);
    p[1] = (uint8_t)((v >> 8) & 0xFFU);
    p[2] = (uint8_t)((v >> 16) & 0xFFU);
    p[3] = (uint8_t)((v >> 24) & 0xFFU);
}

static size_t build_two_entry_zip(
    uint8_t *buf, size_t cap,
    const char *name1, const char *data1,
    const char *name2, const char *data2)
{
    size_t pos = 0;
    const char *names[2] = { name1, name2 };
    const char *datas[2] = { data1, data2 };
    uint32_t lfh_offs[2] = { 0, 0 };

    for (int i = 0; i < 2; ++i) {
        size_t nlen = strlen(names[i]);
        size_t dlen = strlen(datas[i]);
        assert(pos + 30 + nlen + dlen < cap);
        lfh_offs[i] = (uint32_t)pos;
        memset(buf + pos, 0, 30);
        wr32(buf + pos + 0, VIOLIN_ZIP_SIG_LFH);
        wr16(buf + pos + 8, VIOLIN_ZIP_METHOD_STORE);
        wr32(buf + pos + 18, (uint32_t)dlen);
        wr32(buf + pos + 22, (uint32_t)dlen);
        wr16(buf + pos + 26, (uint16_t)nlen);
        memcpy(buf + pos + 30, names[i], nlen);
        memcpy(buf + pos + 30 + nlen, datas[i], dlen);
        pos += 30 + nlen + dlen;
    }

    uint32_t cd_off = (uint32_t)pos;
    for (int i = 0; i < 2; ++i) {
        size_t nlen = strlen(names[i]);
        size_t dlen = strlen(datas[i]);
        assert(pos + 46 + nlen < cap);
        memset(buf + pos, 0, 46);
        wr32(buf + pos + 0, VIOLIN_ZIP_SIG_CD);
        wr16(buf + pos + 10, VIOLIN_ZIP_METHOD_STORE);
        wr32(buf + pos + 20, (uint32_t)dlen);
        wr32(buf + pos + 24, (uint32_t)dlen);
        wr16(buf + pos + 28, (uint16_t)nlen);
        wr32(buf + pos + 42, lfh_offs[i]);
        memcpy(buf + pos + 46, names[i], nlen);
        pos += 46 + nlen;
    }
    uint32_t cd_size = (uint32_t)pos - cd_off;
    assert(pos + 22 <= cap);
    memset(buf + pos, 0, 22);
    wr32(buf + pos + 0, VIOLIN_ZIP_SIG_EOCD);
    wr16(buf + pos + 8, 2);
    wr16(buf + pos + 10, 2);
    wr32(buf + pos + 12, cd_size);
    wr32(buf + pos + 16, cd_off);
    pos += 22;
    return pos;
}

static void test_domain_resolution(void)
{
    CHECK(violin_ipawatch_is_system_shared_domain("MIInstallationDomainSystemShared"));
    CHECK(violin_ipawatch_is_system_shared_domain("SystemShared"));
    CHECK(!violin_ipawatch_is_system_shared_domain(NULL));
    CHECK(!violin_ipawatch_is_system_shared_domain(""));
    CHECK(!violin_ipawatch_is_system_shared_domain("UserPrivate"));
    CHECK(!violin_ipawatch_is_system_shared_domain("MIInstallationDomainUserPrivate"));
    CHECK(!violin_ipawatch_is_system_shared_domain("MIInstallationDomainSystem"));

    uint64_t dom = 99;
    CHECK(violin_ipawatch_resolve_domain(mock_domain_24a446, &dom) == true);
    CHECK(dom == 2ULL);

    dom = 99;
    CHECK(violin_ipawatch_resolve_domain(mock_domain_legacy, &dom) == true);
    CHECK(dom == 2ULL);

    dom = 99;
    CHECK(violin_ipawatch_resolve_domain(mock_domain_shifted, &dom) == true);
    CHECK(dom == 4ULL);

    /* Never fails with unavailable; falls back cleanly to 2 */
    dom = 99;
    CHECK(violin_ipawatch_resolve_domain(NULL, &dom) == false);
    CHECK(dom == VIOLIN_MI_DOMAIN_SYSTEM_SHARED_DEFAULT);

    dom = 99;
    CHECK(violin_ipawatch_resolve_domain(mock_domain_unknown, &dom) == false);
    CHECK(dom == VIOLIN_MI_DOMAIN_SYSTEM_SHARED_DEFAULT);
}

static void test_trigger_trim(void)
{
    char out[256];
    CHECK(violin_ipawatch_trim_trigger("  /private/var/tmp/test.ipa \r\n", out, sizeof(out)));
    CHECK(strcmp(out, "/private/var/tmp/test.ipa") == 0);

    CHECK(violin_ipawatch_trim_trigger("/private/var/mobile/My App.ipa\n", out, sizeof(out)));
    CHECK(strcmp(out, "/private/var/mobile/My App.ipa") == 0);

    CHECK(!violin_ipawatch_trim_trigger("", out, sizeof(out)));
    CHECK(!violin_ipawatch_trim_trigger("   \r\n\t ", out, sizeof(out)));
    CHECK(!violin_ipawatch_trim_trigger("relative/app.ipa", out, sizeof(out)));
    CHECK(!violin_ipawatch_trim_trigger("/private/var/tmp/a.ipa\n/private/var/tmp/b.ipa", out, sizeof(out)));
    CHECK(!violin_ipawatch_trim_trigger("/private/var/tmp/a.ipa", out, 10));
    CHECK(!violin_ipawatch_trim_trigger(NULL, out, sizeof(out)));
}

static void test_unlink_fence(void)
{
    const char *st = "/private/var/db/violin_ipa_status";
    CHECK(violin_ipawatch_should_unlink_src("/private/var/tmp/app.ipa", st));
    CHECK(violin_ipawatch_should_unlink_src("/private/var/tmp/sub/app.ipa", st));
    CHECK(violin_ipawatch_should_unlink_src("/private/var/tmp/app..v2.ipa", st));
    CHECK(!violin_ipawatch_should_unlink_src("/private/var/tmp/", st));
    CHECK(!violin_ipawatch_should_unlink_src("/private/var/mobile/Documents/app.ipa", st));
    CHECK(!violin_ipawatch_should_unlink_src("/private/var/tmp/../db/violin_ipa_status", st));
    CHECK(!violin_ipawatch_should_unlink_src("/private/var/tmp/foo/..", st));
    CHECK(!violin_ipawatch_should_unlink_src("/private/var/tmp/st", "/private/var/tmp/st"));
    CHECK(!violin_ipawatch_should_unlink_src(NULL, st));
}

static void test_ipa_zip_core(void)
{
    uint8_t zipbuf[4096];
    const char *nested_plist = "<plist>nested</plist>";
    const char *top_plist = "<plist>top</plist>";
    size_t zlen = build_two_entry_zip(
        zipbuf, sizeof(zipbuf),
        "Payload/Demo.app/Frameworks/Sub.framework/Info.plist", nested_plist,
        "Payload/Demo.app/Info.plist", top_plist);

    ViolinIpaZipEntry ent;
    CHECK(violin_ipa_find_info_plist_in_mem(zipbuf, zlen, &ent));
    CHECK(strcmp(ent.app_dir, "Demo.app") == 0);
    CHECK(ent.method == VIOLIN_ZIP_METHOD_STORE);
    CHECK(ent.uncomp_size == strlen(top_plist));
    CHECK(memcmp(zipbuf + ent.data_off, top_plist, ent.uncomp_size) == 0);

    /* Reject traversal */
    char app_dir[64];
    CHECK(!violin_ipa_is_top_info_plist("Payload/../Demo.app/Info.plist", 30, app_dir, sizeof(app_dir)));
    CHECK(!violin_ipa_is_top_info_plist("Payload/..app/Info.plist", 24, app_dir, sizeof(app_dir)) ||
          strcmp(app_dir, "..app") == 0);
    CHECK(!violin_ipa_is_top_info_plist("Payload/.. .app/Info.plist", 0, app_dir, sizeof(app_dir)));
    CHECK(!violin_ipa_is_top_info_plist("Payload/.app/Info.plist", 23, app_dir, sizeof(app_dir)));
}

int main(void)
{
    test_domain_resolution();
    test_trigger_trim();
    test_unlink_fence();
    test_ipa_zip_core();
    printf("PASS test_ipawatch_v2 (%d/%d checks)\n", g_checks, g_checks);
    return 0;
}
