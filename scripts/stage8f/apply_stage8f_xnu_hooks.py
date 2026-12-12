#!/usr/bin/env python3
import os
"""Idempotently install Stage-8F isolated xnu-work hooks (zero edits to source/UniXNU):
  1. Chains apply_stage8e_xnu_hooks.py (Stage-8A/8B/8C/9B/9C/8D/8E).
  2. bsd/vfs/kpi_vfs.c:
     - Fixes VNOP_GETATTR data-protection emulation on unencrypted writable APFS volumes:
       overrides va_dataprotect_class whenever (!VATTR_IS_SUPPORTED || va_dataprotect_class == 0)
       and returns PROTECTION_CLASS_D (4) when xattr is missing or 0 (unblocks PosterBoard!).
  3. bsd/miscfs/bindfs/bind_vfsops.c:
     - Sets MNTK_PATH_FROM_ID in bindfs_mount.
     - Preserves VOL_CAP_FMT_PERSISTENTOBJECTIDS | VOL_CAP_FMT_PATH_FROM_ID in bindfs_vfs_getattr.
     - Implements bindfs_vget and wires .vfs_vget = bindfs_vget so LaunchServices resolves
       bundles mounted through bindfs (SpringBoard.app, MobileInstallationHelperService.xpc, TrollStore.app).
  4. bsd/kern/appsync_trust.inc + kern_trustcache.c + sys/trust_caches.h + ubc_subr.c:
     - Moves trust_cache_rt_storage out of SECURITY_READ_ONLY_LATE so AMFI can link dynamic
       engineering trustcache modules at runtime.
     - Calls appsync_trust_user_code() from ubc_cs_blob_add() when appsync=1 for /private/var/*.app/*
       and /var/*.app/*.
     - Clears load_result.platform_binary = FALSE in exec_mach_imgact for ordinary user apps
       under /var (exempting /TrollStore.app/ so TrollStore retains platform entitlements).
  5. bsd/kern/kern_exec.c:
     - Upgrades native_gpu_addon_prepare() to mount 24A446 dual-layer PNG wallpapers
       (Background + Floating 1032w-1376h) and, when appsync=1, all 5 AppSync + TrollStore mounts
       (/usr/lib, /usr/libexec, MobileInstallationHelperService.xpc, /System/Library/CoreServices,
       /Applications for TrollStore.app), logging [VIOLIN_ADDON] and [VIOLIN_APPSYNC].
     - Upgrades native_ls_store_drop() to scan all 3 LaunchServices container parent directories
       once (guarded by /private/var/ngpu/.violin-stage8f-ls-rebuilt) so lsd discovers TrollStore.app
       and patched SpringBoard.app alongside existing 48 SHNGDATA apps.
     - Updates violin_boot_policy_apply() to ensure SBShowNonDefaultSystemApps=true in
       com.apple.springboard.plist and seed com.opa334.TrollStore.plist (installationMethod=0,
       uninstallationMethod=0) once via /private/var/ngpu/.violin-stage8f-prefs.
  6. bsd/kern/kern_exit.c & bsd/kern/kern_sig.c:
     - Adds CollectionsPoster, TrollStore, trollstorehelper, MobileInstallationHelperService
       to [VIOLIN_EXIT] and [VIOLIN_SIG] watchlists.
  7. bsd/kern/bsd_init.c:
     - Adds [VIOLIN_HB7] & [XNU_STAGE5_WATCHDOG8] (<= 11 varargs per PRJ-054) reporting
       addon/wallpaper/appsync/trollstore/ls-drop status.
"""
import importlib.util
from pathlib import Path
import re

XNU_WORK = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage7j-qemu-launchd/tree/.cache/xnu-work"
STAGE8E_HOOKS = Path(__file__).resolve().parent.parent / "stage8e" / "apply_stage8e_xnu_hooks.py"

APPSYNC_TRUST_INC = """/* User applications acquire boot-lifetime trust when XNU loads their signature.
 * Call only with the CDHash/hash type from cs_blob_init_validated, never user data.
 * The original AMFI and VM page-hash checks still run after this registration. */
static bool
appsync_user_code_path(const char *path)
{
\tif (path == NULL) {
\t\treturn false;
\t}
\tconst char *part;
\tif (strncmp(path, "/private/var/", 13) == 0) {
\t\tpart = path + 13;
\t} else if (strncmp(path, "/var/", 5) == 0) {
\t\tpart = path + 5;
\t} else {
\t\treturn false;
\t}
\tif (strnstr(part, "/../", strlen(part)) || strnstr(part, "/./", strlen(part))) {
\t\treturn false;
\t}
\tconst char *end;
\twhile ((end = strchr(part, '/')) != NULL) {
\t\tif (end - part > 4 && memcmp(end - 4, ".app", 4) == 0 && end[1]) {
\t\t\treturn true;
\t\t}
\t\tpart = end + 1;
\t}
\treturn false;
}

/* True when appsync is enabled and path is a user application .app under /var.
 * Used to keep such apps from being treated as platform binaries: they are
 * trust-cached only so their ad-hoc signature validates, exactly as a real
 * third-party app would run. TrollStore.app is exempted so it keeps platform
 * entitlements if ever relocated to a bundle container. */
bool
appsync_is_user_code(const char *path)
{
\tuint32_t enabled = 0;
\tPE_parse_boot_argn("appsync", &enabled, sizeof(enabled));
\tif (enabled != 1 || !appsync_user_code_path(path)) {
\t\treturn false;
\t}
\tif (strnstr(path, "/TrollStore.app/", strlen(path)) != NULL) {
\t\treturn false;
\t}
\treturn true;
}

kern_return_t
appsync_trust_user_code(const char *path, const uint8_t cdhash[20], uint8_t hash_type)
{
\tuint32_t enabled = 0;
\tPE_parse_boot_argn("appsync", &enabled, sizeof(enabled));
\tif (enabled != 1 || !appsync_user_code_path(path)) {
\t\treturn KERN_SUCCESS;
\t}
#if CONFIG_SPTM || PMAP_CS_PPL_MONITOR
\treturn KERN_NOT_SUPPORTED;
#else
\tif (!cdhash || hash_type < 1 || hash_type > 4 || !amfi || !trust_cache_rt) {
\t\treturn KERN_INVALID_ARGUMENT;
\t}
\t/* Query first to avoid allocating on repeated exec/mmap. Recheck under the
\t * exclusive lock below so racing first mappings cannot insert duplicates. */
\tTrustCacheQueryToken_t token = {0};
\tif (xnu_query_trust_cache(kTCQueryTypeAll, cdhash, &token) == KERN_SUCCESS) {
\t\treturn KERN_SUCCESS;
\t}
\tconst size_t size = sizeof(TrustCacheModule2_t) + sizeof(TrustCacheEntry2_t);
\tTrustCache_t *cache = kalloc_type(TrustCache_t, Z_WAITOK_ZERO);
\tuint8_t *bytes = kalloc_data(size, Z_WAITOK_ZERO);
\tif (!cache || !bytes) {
\t\tif (bytes) kfree_data(bytes, size);
\t\tif (cache) kfree_type(TrustCache_t, cache);
\t\treturn KERN_RESOURCE_SHORTAGE;
\t}
\tTrustCacheModule2_t *module = (TrustCacheModule2_t *)bytes;
\tmodule->version = 2;
\tmemcpy(module->uuid, cdhash, sizeof(module->uuid));
\tmodule->uuid[0] ^= 0xa5;
\tmodule->uuid[15] ^= hash_type;
\tmodule->numEntries = 1;
\tmemcpy(module->entries[0].CDHash, cdhash, 20);
\tmodule->entries[0].hashType = hash_type;

\tstatic uint32_t user_modules;
\tbool inserted = false;
\tkern_return_t result = KERN_FAILURE;
\tlck_rw_lock_exclusive(&trust_cache_rt_lock);
\tTCReturn_t status = amfi->TrustCache.query(trust_cache_rt, kTCQueryTypeAll, cdhash, &token);
\tif (status.error == kTCReturnSuccess) {
\t\tresult = KERN_SUCCESS;
\t} else if (status.error == kTCReturnNotFound && user_modules < 65536) {
\t\tstatus = amfi->TrustCache.loadModule(trust_cache_rt, kTCTypeEngineering,
\t\t    cache, (uintptr_t)bytes, size);
\t\tif (status.error == kTCReturnSuccess) {
\t\t\t++user_modules;
\t\t\tinserted = true;
\t\t\tresult = KERN_SUCCESS;
\t\t}
\t} else if (user_modules >= 65536) {
\t\tresult = KERN_RESOURCE_SHORTAGE;
\t}
\tlck_rw_unlock_exclusive(&trust_cache_rt_lock);
\t/* The runtime owns successfully linked storage for the rest of this boot. */
\tif (!inserted) {
\t\tkfree_data(bytes, size);
\t\tkfree_type(TrustCache_t, cache);
\t} else {
\t\tprintf("[appsync-trust] loaded user code %s\\n", path);
\t}
\tif (result != KERN_SUCCESS) {
\t\tprintf("[appsync-trust] registration failed %d for %s\\n", result, path);
\t}
\treturn result;
#endif
}
"""


def patch_kpi_vfs_stage8f(xnu_work: Path) -> bool:
    p = xnu_work / "bsd/vfs/kpi_vfs.c"
    txt = p.read_text()
    orig = txt

    # 1. Ensure violin_dp_xattr_get never returns 0 (always falls back to PROTECTION_CLASS_D = 4)
    txt = txt.replace(
        "sz == sizeof(got) && got <= 7U)",
        "sz == sizeof(got) && got >= 1U && got <= 7U)",
    )
    assert "sz == sizeof(got) && got >= 1U && got <= 7U)" in txt

    # 2. Override va_dataprotect_class when APFS returns 0 (unencrypted volume) even if VATTR_IS_SUPPORTED is set
    ga_new = """\t/* VIOLIN_DP_GA_START */
\t_err = (*vp->v_op[vnop_getattr_desc.vdesc_offset])(&a);
\tif (_err == 0 && vap && VATTR_IS_ACTIVE(vap, va_dataprotect_class) &&
\t    (!VATTR_IS_SUPPORTED(vap, va_dataprotect_class) || vap->va_dataprotect_class == 0U) &&
\t    (vp->v_type == VREG || vp->v_type == VDIR) &&
\t    violin_dp_enabled(vp->v_mount)) {
\t\tuint32_t cls = violin_dp_xattr_get(vp, ctx);
\t\tVATTR_RETURN(vap, va_dataprotect_class, cls);
\t\t__atomic_add_fetch(&violin_dp_compat_ops, 1ULL, __ATOMIC_RELAXED);
\t}
\t/* VIOLIN_DP_GA_END */"""
    assert "/* VIOLIN_DP_GA_START */" in txt, "Stage-8A VIOLIN_DP_GA block missing in kpi_vfs.c"
    txt = re.sub(
        r"\t/\* VIOLIN_DP_GA_START \*/.*?/\* VIOLIN_DP_GA_END \*/",
        lambda _m: ga_new,
        txt,
        count=1,
        flags=re.S,
    )

    changed = txt != orig
    if changed:
        p.write_text(txt)
    print(f"kpi_vfs.c (Stage-8F): {'UPDATED' if changed else 'UNCHANGED'}")
    return changed


def patch_bindfs_vget(xnu_work: Path) -> bool:
    p = xnu_work / "bsd/miscfs/bindfs/bind_vfsops.c"
    txt = p.read_text()
    orig = txt

    # 1. MNTK_PATH_FROM_ID in bindfs_mount
    if "MNTK_PATH_FROM_ID" not in txt:
        anchor = "\tvfs_setlocklocal(mp);\n"
        assert anchor in txt, "vfs_setlocklocal(mp) not found in bind_vfsops.c"
        txt = txt.replace(
            anchor,
            anchor
            + "\t/* VIOLIN_STAGE8F_BINDFS_ID: Paths from file IDs (fsgetpath, volfs). See bindfs_vget. */\n"
            + "\tmp->mnt_kern_flag |= MNTK_PATH_FROM_ID;\n",
            1,
        )

    # 2. Keep VOL_CAP_FMT_PERSISTENTOBJECTIDS | VOL_CAP_FMT_PATH_FROM_ID in bindfs_vfs_getattr
    txt = txt.replace(
        "\t\t\t/* don't support vget */\n"
        "\t\t\tcapabilities.capabilities[VOL_CAPABILITIES_FORMAT] &= ~(VOL_CAP_FMT_PERSISTENTOBJECTIDS | VOL_CAP_FMT_PATH_FROM_ID);\n",
        "\t\t\t/* VIOLIN_STAGE8F_BINDFS_CAP: bindfs_vget resolves lower file IDs so LaunchServices works. */\n",
    )
    txt = txt.replace(
        "\t\t\tcapabilities.valid[VOL_CAPABILITIES_FORMAT] &= ~(VOL_CAP_FMT_PERSISTENTOBJECTIDS | VOL_CAP_FMT_PATH_FROM_ID);\n",
        "",
    )
    assert "VOL_CAP_FMT_PERSISTENTOBJECTIDS" not in txt

    # 3. Add bindfs_vget and wire .vfs_vget = bindfs_vget
    vget_fn = """/* VIOLIN_STAGE8F_BINDFS_VGET_START */
static int
bindfs_vget(struct mount * mp, ino64_t ino, struct vnode ** vpp, vfs_context_t ctx)
{
\tstruct bind_mount * bindm = MOUNTTOBINDMOUNT(mp);
\tvnode_t lowervp = NULLVP;
\tchar * lowerpath = NULL;
\tchar * rootpath = NULL;
\tconst char * relative = NULL;
\tsize_t rootlen;
\tint len, error;

\t*vpp = NULLVP;
\tif (bindm == NULL || bindm->bindm_rootvp == NULLVP || bindm->bindm_lowerrootvp == NULLVP) {
\t\treturn ENOTSUP;
\t}
\terror = VFS_VGET(vnode_mount(bindm->bindm_lowerrootvp), ino, &lowervp, ctx);
\tif (error) {
\t\treturn error;
\t}
\tif (lowervp == bindm->bindm_lowerrootvp) {
\t\tvnode_put(lowervp);
\t\terror = vnode_get(bindm->bindm_rootvp);
\t\tif (error == 0) {
\t\t\t*vpp = bindm->bindm_rootvp;
\t\t}
\t\treturn error;
\t}
\tlowerpath = kalloc_data(MAXPATHLEN, Z_WAITOK | Z_NOFAIL);
\trootpath = kalloc_data(MAXPATHLEN, Z_WAITOK | Z_NOFAIL);
\tlen = MAXPATHLEN;
\terror = vn_getpath(lowervp, lowerpath, &len);
\tvnode_put(lowervp);
\tif (error == 0) {
\t\tlen = MAXPATHLEN;
\t\terror = vn_getpath(bindm->bindm_lowerrootvp, rootpath, &len);
\t}
\tif (error == 0) {
\t\trootlen = strlen(rootpath);
\t\tif (rootlen == 1 && rootpath[0] == '/') {
\t\t\trelative = lowerpath + 1;
\t\t} else if (strncmp(lowerpath, rootpath, rootlen) == 0 && lowerpath[rootlen] == '/') {
\t\t\trelative = lowerpath + rootlen + 1;
\t\t}
\t\terror = relative && *relative ? vnode_lookupat(relative, VNODE_LOOKUP_NOFOLLOW, vpp, ctx, bindm->bindm_rootvp) : ENOENT;
\t}
\tkfree_data(lowerpath, MAXPATHLEN);
\tkfree_data(rootpath, MAXPATHLEN);
\treturn error;
}
/* VIOLIN_STAGE8F_BINDFS_VGET_END */
"""
    if "/* VIOLIN_STAGE8F_BINDFS_VGET_START */" in txt:
        txt = re.sub(
            r"/\* VIOLIN_STAGE8F_BINDFS_VGET_START \*/.*?/\* VIOLIN_STAGE8F_BINDFS_VGET_END \*/\n",
            lambda _m: vget_fn,
            txt,
            count=1,
            flags=re.S,
        )
    else:
        anchor = "extern const struct vnodeopv_desc bindfs_vnodeop_opv_desc;\n"
        assert anchor in txt, "bindfs_vnodeop_opv_desc anchor not found"
        txt = txt.replace(anchor, vget_fn + "\n" + anchor, 1)

    if ".vfs_vget" not in txt:
        ops_anchor = "\t.vfs_sync               = bindfs_sync,\n"
        assert ops_anchor in txt, ".vfs_sync anchor not found in bindfs_vfsops"
        txt = txt.replace(ops_anchor, ops_anchor + "\t.vfs_vget               = bindfs_vget,\n", 1)

    changed = txt != orig
    if changed:
        p.write_text(txt)
    print(f"bind_vfsops.c (Stage-8F): {'UPDATED' if changed else 'UNCHANGED'}")
    return changed


def patch_appsync_trust_kernel(xnu_work: Path) -> bool:
    changed = False

    # 1. Write bsd/kern/appsync_trust.inc
    inc_p = xnu_work / "bsd/kern/appsync_trust.inc"
    if not inc_p.is_file() or inc_p.read_text() != APPSYNC_TRUST_INC:
        inc_p.write_text(APPSYNC_TRUST_INC)
        changed = True
        print("appsync_trust.inc: WRITTEN")
    else:
        print("appsync_trust.inc: UNCHANGED")

    # 2. bsd/sys/trust_caches.h
    hdr_p = xnu_work / "bsd/sys/trust_caches.h"
    hdr = hdr_p.read_text()
    hdr_orig = hdr
    if "appsync_trust_user_code" not in hdr:
        anchor = "kern_return_t\nload_legacy_trust_cache("
        assert anchor in hdr, "load_legacy_trust_cache not found in trust_caches.h"
        decl = (
            "/* UniXNU Stage-8F: validated user application CodeDirectories, enabled by appsync=1. */\n"
            "kern_return_t\n"
            "appsync_trust_user_code(const char *path, const uint8_t cdhash[20], uint8_t hash_type);\n\n"
            "bool\n"
            "appsync_is_user_code(const char *path);\n\n"
        )
        hdr = hdr.replace(anchor, decl + anchor, 1)
    if hdr != hdr_orig:
        hdr_p.write_text(hdr)
        changed = True
        print("trust_caches.h: UPDATED")
    else:
        print("trust_caches.h: UNCHANGED")

    # 3. bsd/kern/kern_trustcache.c
    tc_p = xnu_work / "bsd/kern/kern_trustcache.c"
    tc = tc_p.read_text()
    tc_orig = tc
    tc = tc.replace(
        "SECURITY_READ_ONLY_LATE(TrustCacheRuntime_t) trust_cache_rt_storage;",
        "/* Stage-8F: mutable so AMFI links post-lockdown appsync_trust_user_code modules. */\n"
        "TrustCacheRuntime_t trust_cache_rt_storage;",
    )
    assert "TrustCacheRuntime_t trust_cache_rt_storage;" in tc
    if '#include "appsync_trust.inc"' not in tc:
        anchor = "kern_return_t\ncheck_trust_cache_runtime_for_uuid("
        assert anchor in tc, "check_trust_cache_runtime_for_uuid not found in kern_trustcache.c"
        tc = tc.replace(anchor, '#include "appsync_trust.inc"\n\n' + anchor, 1)
    if tc != tc_orig:
        tc_p.write_text(tc)
        changed = True
        print("kern_trustcache.c: UPDATED")
    else:
        print("kern_trustcache.c: UNCHANGED")

    # 4. bsd/kern/ubc_subr.c
    ubc_p = xnu_work / "bsd/kern/ubc_subr.c"
    ubc = ubc_p.read_text()
    ubc_orig = ubc
    if "#include <sys/trust_caches.h>" not in ubc:
        inc_a = "#include <sys/ubc_internal.h>\n"
        assert inc_a in ubc, "#include <sys/ubc_internal.h> not found in ubc_subr.c"
        ubc = ubc.replace(
            inc_a,
            inc_a + "#include <sys/trust_caches.h>\n#include <pexpert/pexpert.h>\n",
            1,
        )
    ubc_hook = """\t/* VIOLIN_STAGE8F_APPSYNC_UBC_START */
\t/* Register installed or staged user code before AMFI queries the cache.
\t * cs_blob_init_validated has checked the signature structure and computed
\t * this CDHash. VM still verifies executable page hashes when they fault. */
\t{
\t\tuint32_t appsync_enabled = 0;
\t\tPE_parse_boot_argn("appsync", &appsync_enabled, sizeof(appsync_enabled));
\t\tif (appsync_enabled == 1) {
\t\t\tint path_length = MAXPATHLEN;
\t\t\tchar *path = kalloc_data(MAXPATHLEN, Z_WAITOK);
\t\t\tif (!path) { error = ENOMEM; goto out; }
\t\t\terrno_t path_error = vn_getpath(vp, path, &path_length);
\t\t\tkern_return_t trusted = path_error ? KERN_FAILURE :
\t\t\t    appsync_trust_user_code(path, tmp_blob.csb_cdhash, cs_hash_type(tmp_blob.csb_hashtype));
\t\t\tkfree_data(path, MAXPATHLEN);
\t\t\tif (!path_error && trusted != KERN_SUCCESS) { error = EACCES; goto out; }
\t\t}
\t}
\t/* VIOLIN_STAGE8F_APPSYNC_UBC_END */
"""
    if "/* VIOLIN_STAGE8F_APPSYNC_UBC_START */" in ubc:
        ubc = re.sub(
            r"\t/\* VIOLIN_STAGE8F_APPSYNC_UBC_START \*/.*?/\* VIOLIN_STAGE8F_APPSYNC_UBC_END \*/\n",
            lambda _m: ubc_hook,
            ubc,
            count=1,
            flags=re.S,
        )
    else:
        anchor = "\t/* AMFI needs to see the current blob state at the RO address */\n\tzalloc_ro_update_elem(ZONE_ID_CS_BLOB, blob_ro, &tmp_blob);\n"
        assert anchor in ubc, "AMFI blob update anchor not found in ubc_subr.c"
        ubc = ubc.replace(anchor, ubc_hook + "\n" + anchor, 1)

    if ubc != ubc_orig:
        ubc_p.write_text(ubc)
        changed = True
        print("ubc_subr.c: UPDATED")
    else:
        print("ubc_subr.c: UNCHANGED")

    return changed


def patch_kern_exec_stage8f(xnu_work: Path) -> bool:
    p = xnu_work / "bsd/kern/kern_exec.c"
    txt = p.read_text()
    orig = txt

    # 1. Include <sys/trust_caches.h>
    if "#include <sys/trust_caches.h>" not in txt:
        inc_a = "#include <sys/codesign.h>\n"
        assert inc_a in txt, "#include <sys/codesign.h> not found in kern_exec.c"
        txt = txt.replace(inc_a, inc_a + "#include <sys/trust_caches.h>\n", 1)

    # 2. Clear load_result.platform_binary for ordinary user apps under /var when appsync=1
    plat_hook = """\t/* VIOLIN_STAGE8F_APPSYNC_PLAT_START */
\tif (load_result.platform_binary) {
\t\tuint32_t appsync_enabled = 0;
\t\tPE_parse_boot_argn("appsync", &appsync_enabled, sizeof(appsync_enabled));
\t\tif (appsync_enabled == 1 && imgp->ip_vp != NULL) {
\t\t\tint as_path_len = MAXPATHLEN;
\t\t\tchar *as_path = kalloc_data(MAXPATHLEN, Z_WAITOK);
\t\t\tif (as_path != NULL) {
\t\t\t\tif (vn_getpath(imgp->ip_vp, as_path, &as_path_len) == 0 &&
\t\t\t\t    appsync_is_user_code(as_path)) {
\t\t\t\t\tload_result.platform_binary = FALSE;
\t\t\t\t}
\t\t\t\tkfree_data(as_path, MAXPATHLEN);
\t\t\t}
\t\t}
\t}
\t/* VIOLIN_STAGE8F_APPSYNC_PLAT_END */
"""
    if "/* VIOLIN_STAGE8F_APPSYNC_PLAT_START */" in txt:
        txt = re.sub(
            r"\t/\* VIOLIN_STAGE8F_APPSYNC_PLAT_START \*/.*?/\* VIOLIN_STAGE8F_APPSYNC_PLAT_END \*/\n",
            lambda _m: plat_hook,
            txt,
            count=1,
            flags=re.S,
        )
    else:
        anchor = "\tassert(imgp->ip_free_map == NULL);\n"
        assert anchor in txt, "assert(imgp->ip_free_map == NULL) not found in kern_exec.c"
        txt = txt.replace(anchor, plat_hook + "\n" + anchor, 1)

    # 3. Declare Stage-8F addon/appsync telemetry globals after native_gpu_addon3_status
    s8f_globals = """/* VIOLIN_STAGE8F_ADDON_GLOBALS_START */
volatile int native_gpu_addon5_stage = 0;
volatile int native_gpu_addon5_status = -1;
volatile int violin_as_lib_stage = 0;
volatile int violin_as_lib_status = -1;
volatile int violin_as_exec_stage = 0;
volatile int violin_as_exec_status = -1;
volatile int violin_as_helper_stage = 0;
volatile int violin_as_helper_status = -1;
volatile int violin_as_sb_stage = 0;
volatile int violin_as_sb_status = -1;
volatile int violin_as_ts_stage = 0;
volatile int violin_as_ts_status = -1;
/* VIOLIN_STAGE8F_ADDON_GLOBALS_END */
"""
    if "/* VIOLIN_STAGE8F_ADDON_GLOBALS_START */" in txt:
        txt = re.sub(
            r"/\* VIOLIN_STAGE8F_ADDON_GLOBALS_START \*/.*?/\* VIOLIN_STAGE8F_ADDON_GLOBALS_END \*/\n",
            lambda _m: s8f_globals,
            txt,
            count=1,
            flags=re.S,
        )
    else:
        anchor = "volatile int native_gpu_addon3_status = -1;\n"
        assert anchor in txt, "native_gpu_addon3_status anchor not found in kern_exec.c"
        txt = txt.replace(anchor, anchor + s8f_globals, 1)

    # 4. Upgrade native_ls_store_drop() + native_gpu_addon_prepare() cleanly
    ls_and_prep = """/* VIOLIN_STAGE8F_LS_AND_PREP_START */
static int
violin_ls_store_names(const char *path, const char *prefix, char (*names)[64], unsigned max, unsigned *found)
{
\tvfs_context_t ctx = vfs_context_current();
\tvnode_t vp = NULLVP;
\t*found = 0;
\tint error = vnode_lookup(path, 0, &vp, ctx);
\tif (error) {
\t\treturn error;
\t}
\tchar *buffer = kalloc_data(4096, Z_WAITOK);
\tuio_t uio = buffer ? uio_create(1, 0, UIO_SYSSPACE, UIO_READ) : NULL;
\tif (!uio) {
\t\terror = ENOMEM;
\t}
\tint eof = 0;
\tconst size_t prefix_length = strlen(prefix);
\twhile (uio && !eof && *found < max) {
\t\tuio_reset(uio, uio_offset(uio), UIO_SYSSPACE, UIO_READ);
\t\tuio_addiov(uio, CAST_USER_ADDR_T(buffer), 4096);
\t\tint entries = 0;
\t\tif ((error = VNOP_READDIR(vp, uio, 0, &eof, &entries, ctx))) {
\t\t\tbreak;
\t\t}
\t\tconst size_t used = 4096 - (size_t)uio_resid(uio);
\t\tif (!used) {
\t\t\tbreak;
\t\t}
\t\tfor (size_t at = 0; at + sizeof(struct dirent) - sizeof(((struct dirent *)0)->d_name) <= used && *found < max;) {
\t\t\tconst struct dirent *entry = (const struct dirent *)(buffer + at);
\t\t\tif (!entry->d_reclen) {
\t\t\t\tbreak;
\t\t\t}
\t\t\tconst int dot = entry->d_name[0] == '.' && (entry->d_namlen == 1 || (entry->d_namlen == 2 && entry->d_name[1] == '.'));
\t\t\tif (!dot && entry->d_namlen < 64 && !strncmp(entry->d_name, prefix, prefix_length)) {
\t\t\t\tmemcpy(names[*found], entry->d_name, entry->d_namlen);
\t\t\t\tnames[(*found)++][entry->d_namlen] = 0;
\t\t\t}
\t\t\tat += entry->d_reclen;
\t\t}
\t}
\tif (uio) {
\t\tuio_free(uio);
\t}
\tif (buffer) {
\t\tkfree_data(buffer, 4096);
\t}
\tvnode_put(vp);
\treturn error;
}

static void
native_ls_store_drop(proc_t p, user_addr_t scratch)
{
\t/* Stage-8F v3: scan all 3 LaunchServices container parent directories once so lsd
\t * rebuilds both com.apple.LaunchServices-* and SystemDataOnly-com.apple.LaunchServices-*
\t * cleanly with bundle-signed SpringBoard.app, Helper.xpc, and TrollStore.app.
\t * Guarded by marker -v3 so Boot #2..#7 validate persistence of the rebuilt LSDB! */
\tstatic const char marker[] = "/private/var/ngpu/.violin-stage8f-ls-rebuilt-v3";
\tstatic const char *const parents[] = {
\t\t"/private/var/mobile/Containers/Data/InternalDaemon",
\t\t"/private/var/containers/Data/InternalDaemon",
\t\t"/private/var/containers/Data/System",
\t};
\tstatic const char *const prefixes[] = {
\t\t"com.apple.LaunchServices-",
\t\t"SystemDataOnly-com.apple.LaunchServices-",
\t};
\tvfs_context_t ctx = vfs_context_current();
\tvnode_t mvp = NULLVP;
\tif (!vnode_lookup(marker, 0, &mvp, ctx)) {
\t\tvnode_put(mvp);
\t\tnative_ls_store_status = -2;
\t\treturn;
\t}
\tchar (*containers)[64] = kalloc_data(128 * 64, Z_WAITOK);
\tchar (*files)[64] = kalloc_data(8 * 64, Z_WAITOK);
\tchar *path = kalloc_data(256, Z_WAITOK);
\tint removed = 0, looked = 0;
\tif (!containers || !files || !path) {
\t\tnative_ls_store_status = -ENOMEM;
\t\tgoto done;
\t}
\tfor (size_t k = 0; k < sizeof(parents) / sizeof(parents[0]); ++k) {
\t\tunsigned count = 0;
\t\tif (violin_ls_store_names(parents[k], "", containers, 128, &count)) {
\t\t\tcontinue;
\t\t}
\t\tfor (unsigned i = 0; i < count; ++i) {
\t\t\tsnprintf(path, 256, "%s/%s/Library/Caches", parents[k], containers[i]);
\t\t\tint matched_any = 0;
\t\t\tfor (size_t pf = 0; pf < sizeof(prefixes) / sizeof(prefixes[0]); ++pf) {
\t\t\t\tunsigned n = 0;
\t\t\t\tif (violin_ls_store_names(path, prefixes[pf], files, 8, &n)) {
\t\t\t\t\tcontinue;
\t\t\t\t}
\t\t\t\tmatched_any = 1;
\t\t\t\tfor (unsigned j = 0; j < n; ++j) {
\t\t\t\t\tchar fpath[256];
\t\t\t\t\tsnprintf(fpath, sizeof(fpath), "%s/%s/Library/Caches/%s", parents[k], containers[i], files[j]);
\t\t\t\t\tstruct unlink_args request = {.path = scratch + 0xc00};
\t\t\t\t\tint32_t result = 0;
\t\t\t\t\tif (!copyout(fpath, request.path, strlen(fpath) + 1) && !unlink(p, &request, &result)) {
\t\t\t\t\t\tremoved++;
\t\t\t\t\t}
\t\t\t\t}
\t\t\t}
\t\t\tif (matched_any) {
\t\t\t\tlooked++;
\t\t\t}
\t\t}
\t}
\t(void)native_gpu_addon_write(marker, (const uint8_t *)"1\\n", 2, 0644, ctx);
\tnative_ls_store_status = removed * 1000 + looked;
done:
\tif (containers) kfree_data(containers, 128 * 64);
\tif (files) kfree_data(files, 8 * 64);
\tif (path) kfree_data(path, 256);
}

static void
native_gpu_addon_prepare(proc_t p, user_addr_t scratch)
{
\tuint32_t enabled = 0;
\tif (!PE_parse_boot_argn("gpu-addon", &enabled, sizeof(enabled)) || enabled != 1) {
\t\treturn;
\t}
\tnative_gpu_addon_install(p, scratch);

\t/* iPadOS 27 (24A446): dual-layer PNG wallpaper 7570 (1032w-1376h@2x~ipad) replacing HEIC assets. */
\tstatic const char wallpaper_source[] = "/private/var/ngpu/wallpaper",
\t    wallpaper_point[] = "/Library/Wallpaper/Collections/iPadOS_17~ipad.wallpaperCollection/Wallpapers/"
\t    "7570.iPadOS_17-1032w-1376h@2x~ipad.wallpaper/7570.iPadOS_17_Background-1032w-1376h@2x~ipad.ca";
\tnative_gpu_addon_mount(p, scratch, 0x400, wallpaper_source, sizeof(wallpaper_source), wallpaper_point, sizeof(wallpaper_point),
\t    "/Library/Wallpaper/Collections/iPadOS_17~ipad.wallpaperCollection/Wallpapers/7570.iPadOS_17-1032w-1376h@2x~ipad.wallpaper/"
\t    "7570.iPadOS_17_Background-1032w-1376h@2x~ipad.ca/assets/Background Light.HEIC",
\t    "/Library/Wallpaper/Collections/iPadOS_17~ipad.wallpaperCollection/Wallpapers/7570.iPadOS_17-1032w-1376h@2x~ipad.wallpaper/"
\t    "7570.iPadOS_17_Background-1032w-1376h@2x~ipad.ca/Background-Light.png",
\t    &native_gpu_addon3_stage, &native_gpu_addon3_status);

\tstatic const char floating_source[] = "/private/var/ngpu/wallpaper-floating",
\t    floating_point[] = "/Library/Wallpaper/Collections/iPadOS_17~ipad.wallpaperCollection/Wallpapers/"
\t    "7570.iPadOS_17-1032w-1376h@2x~ipad.wallpaper/7570.iPadOS_17_Floating-1032w-1376h@2x~ipad.ca";
\tnative_gpu_addon_mount(p, scratch, 0x400, floating_source, sizeof(floating_source), floating_point, sizeof(floating_point),
\t    "/Library/Wallpaper/Collections/iPadOS_17~ipad.wallpaperCollection/Wallpapers/7570.iPadOS_17-1032w-1376h@2x~ipad.wallpaper/"
\t    "7570.iPadOS_17_Floating-1032w-1376h@2x~ipad.ca/assets/Red Light.HEIC",
\t    "/Library/Wallpaper/Collections/iPadOS_17~ipad.wallpaperCollection/Wallpapers/7570.iPadOS_17-1032w-1376h@2x~ipad.wallpaper/"
\t    "7570.iPadOS_17_Floating-1032w-1376h@2x~ipad.ca/Red-Light.png",
\t    &native_gpu_addon5_stage, &native_gpu_addon5_status);

\t/* AppSync 24A446 + TrollStore 2.1.1 union mounts (mount /usr/lib first so UniXNUAppSync.dylib is present). */
\tuint32_t appsync_enabled = 0;
\tPE_parse_boot_argn("appsync", &appsync_enabled, sizeof(appsync_enabled));
\tif (appsync_enabled == 1) {
\t\tstatic const char as_lib_source[] = "/private/var/ngpu/appsync/lib", as_lib_point[] = "/usr/lib";
\t\tnative_gpu_addon_mount(p, scratch, 0x600, as_lib_source, sizeof(as_lib_source),
\t\t    as_lib_point, sizeof(as_lib_point), "/usr/lib/dyld", "/usr/lib/UniXNUAppSync.dylib",
\t\t    &violin_as_lib_stage, &violin_as_lib_status);
\t\tif (violin_as_lib_stage == 5 && !violin_as_lib_status) {
\t\t\tstatic const char as_exec_source[] = "/private/var/ngpu/appsync/libexec", as_exec_point[] = "/usr/libexec";
\t\t\tstatic const char as_helper_source[] = "/private/var/ngpu/appsync/helper";
\t\t\tstatic const char as_helper_point[] =
\t\t\t    "/System/Library/PrivateFrameworks/MobileInstallation.framework/XPCServices/"
\t\t\t    "com.apple.MobileInstallationHelperService.xpc";
\t\t\tstatic const char as_sb_source[] = "/private/var/ngpu/appsync/coreservices";
\t\t\tstatic const char as_sb_point[] = "/System/Library/CoreServices";
\t\t\tstatic const char as_ts_source[] = "/private/var/ngpu/appsync/applications";
\t\t\tstatic const char as_ts_point[] = "/Applications";

\t\t\tnative_gpu_addon_mount(p, scratch, 0x600, as_exec_source, sizeof(as_exec_source),
\t\t\t    as_exec_point, sizeof(as_exec_point),
\t\t\t    "/usr/libexec/launchd_cache_loader", "/usr/libexec/unixnu-appinst",
\t\t\t    &violin_as_exec_stage, &violin_as_exec_status);
\t\t\tnative_gpu_addon_mount(p, scratch, 0x600, as_helper_source, sizeof(as_helper_source),
\t\t\t    as_helper_point, sizeof(as_helper_point),
\t\t\t    "/System/Library/PrivateFrameworks/MobileInstallation.framework/XPCServices/"
\t\t\t    "com.apple.MobileInstallationHelperService.xpc/Info.plist",
\t\t\t    "/System/Library/PrivateFrameworks/MobileInstallation.framework/XPCServices/"
\t\t\t    "com.apple.MobileInstallationHelperService.xpc/UniXNUAppSync.runtime",
\t\t\t    &violin_as_helper_stage, &violin_as_helper_status);
\t\t\tnative_gpu_addon_mount(p, scratch, 0x600, as_sb_source, sizeof(as_sb_source),
\t\t\t    as_sb_point, sizeof(as_sb_point),
\t\t\t    "/System/Library/CoreServices/SystemVersion.plist",
\t\t\t    "/System/Library/CoreServices/SpringBoard.app/UniXNUAppSync.runtime",
\t\t\t    &violin_as_sb_stage, &violin_as_sb_status);
\t\t\tnative_gpu_addon_mount(p, scratch, 0x600, as_ts_source, sizeof(as_ts_source),
\t\t\t    as_ts_point, sizeof(as_ts_point),
\t\t\t    "/Applications/Preferences.app/Info.plist",
\t\t\t    "/Applications/TrollStore.app/Info.plist",
\t\t\t    &violin_as_ts_stage, &violin_as_ts_status);
\t\t}
\t\tkprintf("[VIOLIN_APPSYNC] lib=%d/%d exec=%d/%d helper=%d/%d sb=%d/%d ts=%d/%d\\n",
\t\t    violin_as_lib_stage, violin_as_lib_status,
\t\t    violin_as_exec_stage, violin_as_exec_status,
\t\t    violin_as_helper_stage, violin_as_helper_status,
\t\t    violin_as_sb_stage, violin_as_sb_status,
\t\t    violin_as_ts_stage, violin_as_ts_status);
\t}

\tnative_cryptex_os_view(p, scratch);
\tnative_gestalt_cache_drop(p, scratch);
\tnative_ls_store_drop(p, scratch);
\tkprintf("[VIOLIN_ADDON] files=%d wr=%d same=%d fail=%d err=%d wp_bg=%d/%d wp_fl=%d/%d ls=%d\\n",
\t    native_gpu_addon_files, native_gpu_addon_written, native_gpu_addon_same,
\t    native_gpu_addon_failed, native_gpu_addon_error,
\t    native_gpu_addon3_stage, native_gpu_addon3_status,
\t    native_gpu_addon5_stage, native_gpu_addon5_status,
\t    native_ls_store_status);
}
/* VIOLIN_STAGE8F_LS_AND_PREP_END */"""

    if "/* VIOLIN_STAGE8F_LS_AND_PREP_START */" in txt:
        txt = re.sub(
            r"/\* VIOLIN_STAGE8F_LS_AND_PREP_START \*/.*?/\* VIOLIN_STAGE8F_LS_AND_PREP_END \*/",
            lambda _m: ls_and_prep,
            txt,
            count=1,
            flags=re.S,
        )
    else:
        pat = (
            r"static void\nnative_ls_store_drop\(proc_t p, user_addr_t scratch\)\n\{.*?\n"
            r"static void\nnative_gpu_addon_prepare\(proc_t p, user_addr_t scratch\)\n\{.*?\n\tnative_ls_store_drop\(p, scratch\);\n\}"
        )
        m = re.search(pat, txt, flags=re.S)
        assert m is not None, "native_ls_store_drop + native_gpu_addon_prepare block not found in kern_exec.c"
        txt = txt[:m.start()] + ls_and_prep + txt[m.end():]

    # 5. Add SBShowNonDefaultSystemApps=true + com.opa334.TrollStore.plist in violin_boot_policy_apply()
    sb_anchor = '\t    "\\t<key>SBDisableIdleSleep</key><true/>\\n"\n\t    "</dict>\\n</plist>\\n";'
    sb_new = (
        '\t    "\\t<key>SBDisableIdleSleep</key><true/>\\n"\n'
        '\t    "\\t<key>SBShowNonDefaultSystemApps</key><true/>\\n"\n'
        '\t    "</dict>\\n</plist>\\n";'
    )
    if "SBShowNonDefaultSystemApps" not in txt:
        assert sb_anchor in txt, "sb_plist anchor not found in violin_boot_policy_apply"
        txt = txt.replace(sb_anchor, sb_new, 1)

    ts_prefs_block = """\t/* VIOLIN_STAGE8F_TS_PREFS_START */
\t{
\t\tstatic const char s8f_marker[] = "/private/var/ngpu/.violin-stage8f-prefs";
\t\tconst bool need_s8f_prefs = !violin_policy_file_exists(s8f_marker);
\t\tif (need_s8f_prefs) {
\t\t\t/* Ensure SBShowNonDefaultSystemApps=true is present even on warm SHNGDATA resume. */
\t\t\trc_sb = violin_policy_write_file("/private/var/mobile/Library/Preferences/com.apple.springboard.plist",
\t\t\t    sb_plist, sizeof(sb_plist) - 1, 0600, 501, 501);
\t\t\tstatic const char ts_plist[] =
\t\t\t    "<?xml version=\\"1.0\\" encoding=\\"UTF-8\\"?>\\n"
\t\t\t    "<!DOCTYPE plist PUBLIC \\"-//Apple//DTD PLIST 1.0//EN\\" "
\t\t\t    "\\"http://www.apple.com/DTDs/PropertyList-1.0.dtd\\">\\n"
\t\t\t    "<plist version=\\"1.0\\">\\n<dict>\\n"
\t\t\t    "\\t<key>installationMethod</key><integer>0</integer>\\n"
\t\t\t    "\\t<key>uninstallationMethod</key><integer>0</integer>\\n"
\t\t\t    "</dict>\\n</plist>\\n";
\t\t\tint rc_ts = violin_policy_write_file("/private/var/mobile/Library/Preferences/com.opa334.TrollStore.plist",
\t\t\t    ts_plist, sizeof(ts_plist) - 1, 0600, 501, 501);
\t\t\t(void)violin_policy_write_file(s8f_marker, "1\\n", 2, 0644, 0, 0);
\t\t\tkprintf("[VIOLIN_TS_PREFS] sb=%d ts=%d\\n", rc_sb, rc_ts);
\t\t}
\t}
\t/* VIOLIN_STAGE8F_TS_PREFS_END */
"""
    if "/* VIOLIN_STAGE8F_TS_PREFS_START */" in txt:
        txt = re.sub(
            r"\t/\* VIOLIN_STAGE8F_TS_PREFS_START \*/.*?/\* VIOLIN_STAGE8F_TS_PREFS_END \*/\n",
            lambda _m: ts_prefs_block,
            txt,
            count=1,
            flags=re.S,
        )
    else:
        anchor = "\t/* VIOLIN_STAGE8D_CRYPTEX_START */\n"
        assert anchor in txt, "VIOLIN_STAGE8D_CRYPTEX_START anchor not found"
        txt = txt.replace(anchor, ts_prefs_block + anchor, 1)

    changed = txt != orig
    if changed:
        p.write_text(txt)
    print(f"kern_exec.c (Stage-8F): {'UPDATED' if changed else 'UNCHANGED'}")
    return changed


def patch_watchlists_stage8f(xnu_work: Path) -> bool:
    changed = False
    extra = (
        '\t\t     strcmp(ename, "CollectionsPoster") == 0 ||\n'
        '\t\t     strcmp(ename, "TrollStore") == 0 ||\n'
        '\t\t     strcmp(ename, "trollstorehelper") == 0 ||\n'
        '\t\t     strncmp(ename, "MobileInstallation", 18) == 0 ||\n'
    )
    for rel, var in (("bsd/kern/kern_exit.c", "ename"), ("bsd/kern/kern_sig.c", "tname")):
        p = xnu_work / rel
        txt = p.read_text()
        if "CollectionsPoster" not in txt:
            target = f'strcmp({var}, "installd") == 0 ||\n'
            if target in txt:
                txt = txt.replace(target, target + extra.replace("ename", var), 1)
                p.write_text(txt)
                changed = True
                print(f"{rel} (Stage-8F watchlist): UPDATED")
            else:
                print(f"{rel} (Stage-8F watchlist): anchor skipped")
        else:
            print(f"{rel} (Stage-8F watchlist): UNCHANGED")
    return changed


def patch_bsd_init_stage8f(xnu_work: Path) -> bool:
    p = xnu_work / "bsd/kern/bsd_init.c"
    txt = p.read_text()
    orig = txt

    decl_anchor = "\textern volatile uint32_t xring_dwc3_stats[4];\n"
    s8f_decls = (
        "\t/* VIOLIN_STAGE8F_HB_DECLS_START */\n"
        "\textern volatile int native_gpu_addon_written;\n"
        "\textern volatile int native_gpu_addon_failed;\n"
        "\textern volatile int native_gpu_addon3_stage;\n"
        "\textern volatile int native_gpu_addon3_status;\n"
        "\textern volatile int native_gpu_addon5_stage;\n"
        "\textern volatile int native_gpu_addon5_status;\n"
        "\textern volatile int violin_as_lib_stage;\n"
        "\textern volatile int violin_as_exec_stage;\n"
        "\textern volatile int violin_as_helper_stage;\n"
        "\textern volatile int violin_as_sb_stage;\n"
        "\textern volatile int violin_as_ts_stage;\n"
        "\textern volatile int native_ls_store_status;\n"
        "\t/* VIOLIN_STAGE8F_HB_DECLS_END */\n"
    )
    if "/* VIOLIN_STAGE8F_HB_DECLS_START */" in txt:
        txt = re.sub(
            r"\t/\* VIOLIN_STAGE8F_HB_DECLS_START \*/.*?/\* VIOLIN_STAGE8F_HB_DECLS_END \*/\n",
            lambda _m: s8f_decls,
            txt,
            count=1,
            flags=re.S,
        )
    else:
        assert decl_anchor in txt, "Stage-8E xring_dwc3_stats decl missing in bsd_init.c"
        txt = txt.replace(decl_anchor, decl_anchor + s8f_decls, 1)

    hb7_block = (
        "\t\t/* VIOLIN_STAGE8F_HB7_START */\n"
        '\t\tkprintf("[VIOLIN_HB7] addon=(wr=%d,fail=%d) wp=(%d/%d,%d/%d) as=(%d,%d,%d,%d,%d) ls=%d\\n",\n'
        "\t\t    native_gpu_addon_written, native_gpu_addon_failed,\n"
        "\t\t    native_gpu_addon3_stage, native_gpu_addon3_status,\n"
        "\t\t    native_gpu_addon5_stage, native_gpu_addon5_status,\n"
        "\t\t    violin_as_lib_stage, violin_as_exec_stage, violin_as_helper_stage,\n"
        "\t\t    violin_as_sb_stage, violin_as_ts_stage, native_ls_store_status);\n"
        "\t\t/* VIOLIN_STAGE8F_HB7_END */\n"
    )
    if "/* VIOLIN_STAGE8F_HB7_START */" in txt:
        txt = re.sub(
            r"\t\t/\* VIOLIN_STAGE8F_HB7_START \*/.*?/\* VIOLIN_STAGE8F_HB7_END \*/\n",
            lambda _m: hb7_block,
            txt,
            count=1,
            flags=re.S,
        )
    else:
        hb6_anchor = "\t\t    xring_batt_ma, xring_batt_charging, xring_hall_lid, xring_hall_table);\n"
        assert hb6_anchor in txt, "VIOLIN_HB6 tail missing in bsd_init.c"
        txt = txt.replace(hb6_anchor, hb6_anchor + hb7_block, 1)

    wd8_block = (
        "\t/* VIOLIN_STAGE8F_WD8_START */\n"
        '\tkprintf("[XNU_STAGE5_WATCHDOG8] addon=(wr=%d,fail=%d) wp=(%d/%d,%d/%d) as=(%d,%d,%d,%d,%d) ls=%d\\n",\n'
        "\t    native_gpu_addon_written, native_gpu_addon_failed,\n"
        "\t    native_gpu_addon3_stage, native_gpu_addon3_status,\n"
        "\t    native_gpu_addon5_stage, native_gpu_addon5_status,\n"
        "\t    violin_as_lib_stage, violin_as_exec_stage, violin_as_helper_stage,\n"
        "\t    violin_as_sb_stage, violin_as_ts_stage, native_ls_store_status);\n"
        "\t/* VIOLIN_STAGE8F_WD8_END */\n"
    )
    if "/* VIOLIN_STAGE8F_WD8_START */" in txt:
        txt = re.sub(
            r"\t/\* VIOLIN_STAGE8F_WD8_START \*/.*?/\* VIOLIN_STAGE8F_WD8_END \*/\n",
            lambda _m: wd8_block,
            txt,
            count=1,
            flags=re.S,
        )
    else:
        wd7_anchor = "\t    xring_dwc3_stats[0], xring_dwc3_stats[3]);\n"
        assert wd7_anchor in txt, "WATCHDOG7 tail missing in bsd_init.c"
        txt = txt.replace(wd7_anchor, wd7_anchor + wd8_block, 1)

    changed = txt != orig
    if changed:
        p.write_text(txt)
    print(f"bsd_init.c (Stage-8F): {'UPDATED' if changed else 'UNCHANGED'}")
    return changed


def main():
    spec8e = importlib.util.spec_from_file_location("s8e", STAGE8E_HOOKS)
    s8e = importlib.util.module_from_spec(spec8e)
    spec8e.loader.exec_module(s8e)
    s8e.main()

    c_vfs = patch_kpi_vfs_stage8f(XNU_WORK)
    c_bind = patch_bindfs_vget(XNU_WORK)
    c_trust = patch_appsync_trust_kernel(XNU_WORK)
    c_exec = patch_kern_exec_stage8f(XNU_WORK)
    c_watch = patch_watchlists_stage8f(XNU_WORK)
    c_init = patch_bsd_init_stage8f(XNU_WORK)
    print(
        f"Stage-8F XNU hooks complete (kpi_vfs={c_vfs} bindfs={c_bind} "
        f"trust={c_trust} exec={c_exec} watch={c_watch} bsd_init={c_init})"
    )


if __name__ == "__main__":
    main()
