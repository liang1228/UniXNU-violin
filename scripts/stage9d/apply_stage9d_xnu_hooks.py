#!/usr/bin/env python3
import os
"""Idempotently install Stage-9D isolated xnu-work hooks (zero edits to source/UniXNU):
  1. Chains apply_stage8f_xnu_hooks.py (preserving all Stage-8A..8F fixes: DP, bindfs_vget, AppSync, TrollStore, Wallpaper).
  2. iokit/Kernel/IOUserClient.cpp:
     - Adds '*' wildcard support to native_sandbox_grant() so AGXAccelerator (NativeSandboxGrantProcess="*")
       grants every Metal client process past MACF and filter resolution.
     - Exports native_adreno_connect_granted(io_object_t) checking NativeSandboxGrant == kOSBooleanTrue.
  3. osfmk/device/iokit_rpc.c & osfmk/kern/ipc_kobject.c:
     - Adds native_kobj_map_grant(port, msgh_id) allowing MIG 2863/2864/2865 (IOConnectMapMemory64,
       IOConnectUnmapMemory64, IOConnectCallMethod) on sandbox-granted AGXDeviceUserClient ports.
  4. bsd/kern/kern_newsysctl.c:
     - Exempts read-only CTL_HW / HW_PAGESIZE from MACF denial (required by Mesa PanVK & Rust std).
  5. osfmk/arm/pmap/pmap.c & osfmk/arm64/proc_reg.h:
     - Widens wimg_to_pte is_dram_addr(pa) -> (is_dram_addr(pa) || pa_valid(pa)) and maps
       CACHE_ATTRINDX_RT -> CACHE_ATTRINDX_WRITECOMB so WC/RT BOs always use Normal Non-Cacheable (never Device-GRE).
  6. bsd/kern/kern_exec.c:
     - Mounts /private/var/ngpu/addons -> /System/Library/Extensions (union over AGXMetalG17G.bundle)
       exposing NativeMaliMetal.bundle to iPadOS 27 Metal discovery.
     - Removes the one-time .violin-stage8f-ls-rebuilt-v3 skip marker in native_ls_store_drop()
       so LaunchServices csstore drops cleanly every cold boot (fixing Stage-8F Boot #7).
  7. bsd/kern/bsd_init.c:
     - Adds [VIOLIN_METAL] & [VIOLIN_METAL_TXT] telemetry lines (<= 11 varargs per PRJ-054).
"""
import importlib.util
from pathlib import Path
import re

XNU_WORK = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage7j-qemu-launchd/tree/.cache/xnu-work"
STAGE8F_HOOKS = Path(__file__).resolve().parent.parent / "stage8f" / "apply_stage8f_xnu_hooks.py"


def patch_iouserclient_stage9d(xnu_work: Path) -> bool:
    p = xnu_work / "iokit/Kernel/IOUserClient.cpp"
    txt = p.read_text()
    orig = txt

    # 1. Add '*' wildcard support in native_sandbox_grant()
    wild_marker = "/* VIOLIN_STAGE9D_SANDBOX_WILDCARD */"
    if wild_marker not in txt:
        anchor = "\t\t/* A process name holds 16 characters, so a longer entry is compared by its first 16. */\n"
        assert anchor in txt, "native_sandbox_grant loop anchor not found in IOUserClient.cpp"
        txt = txt.replace(
            anchor,
            "\t\t/* VIOLIN_STAGE9D_SANDBOX_WILDCARD */\n"
            "\t\tif (length == 1 && at[0] == '*') {\n"
            "\t\t\treturn true;\n"
            "\t\t}\n" + anchor,
            1,
        )

    # 2. Export native_adreno_connect_granted(io_object_t) for ipc_kobject MIG 2863/2864/2865 grant
    helper = """/* VIOLIN_STAGE9D_CONNECT_GRANT_START */
extern "C" boolean_t
native_adreno_connect_granted(io_object_t obj)
{
\tIOUserClient * uc = OSDynamicCast(IOUserClient, obj);
\tif (!uc) {
\t\treturn FALSE;
\t}
\treturn (uc->getProperty("NativeSandboxGrant") == kOSBooleanTrue) ? TRUE : FALSE;
}
/* VIOLIN_STAGE9D_CONNECT_GRANT_END */
"""
    if "/* VIOLIN_STAGE9D_CONNECT_GRANT_START */" in txt:
        txt = re.sub(
            r"/\* VIOLIN_STAGE9D_CONNECT_GRANT_START \*/.*?/\* VIOLIN_STAGE9D_CONNECT_GRANT_END \*/\n",
            lambda _m: helper,
            txt,
            count=1,
            flags=re.S,
        )
    else:
        anchor = "kern_return_t\nis_io_service_open_extended(\n"
        assert anchor in txt, "is_io_service_open_extended anchor not found in IOUserClient.cpp"
        txt = txt.replace(anchor, helper + "\n" + anchor, 1)

    changed = txt != orig
    if changed:
        p.write_text(txt)
    print(f"IOUserClient.cpp (Stage-9D): {'UPDATED' if changed else 'UNCHANGED'}")
    return changed


def patch_iokit_rpc_and_kobject(xnu_work: Path) -> bool:
    changed = False

    # 1. osfmk/device/iokit_rpc.c: implement native_kobj_map_grant()
    rpc_p = xnu_work / "osfmk/device/iokit_rpc.c"
    rpc = rpc_p.read_text()
    rpc_orig = rpc
    grant_fn = """/* VIOLIN_STAGE9D_KOBJ_GRANT_START */
extern boolean_t native_adreno_connect_granted(io_object_t obj);
boolean_t native_kobj_map_grant(ipc_port_t port, int msgh_id);

boolean_t
native_kobj_map_grant(ipc_port_t port, int msgh_id)
{
\tif (msgh_id != 2863 && msgh_id != 2864 && msgh_id != 2865) {
\t\treturn FALSE;
\t}
\tio_object_t obj = iokit_lookup_connect_port(port);
\tif (!obj) {
\t\treturn FALSE;
\t}
\tboolean_t ok = native_adreno_connect_granted(obj);
\tiokit_remove_reference(obj);
\treturn ok;
}
/* VIOLIN_STAGE9D_KOBJ_GRANT_END */
"""
    if "/* VIOLIN_STAGE9D_KOBJ_GRANT_START */" in rpc:
        rpc = re.sub(
            r"/\* VIOLIN_STAGE9D_KOBJ_GRANT_START \*/.*?/\* VIOLIN_STAGE9D_KOBJ_GRANT_END \*/\n",
            lambda _m: grant_fn,
            rpc,
            count=1,
            flags=re.S,
        )
    else:
        anchor = "MIGEXTERN io_object_t\niokit_lookup_ident_port(ipc_port_t port)\n"
        assert anchor in rpc, "iokit_lookup_ident_port anchor not found in iokit_rpc.c"
        rpc = rpc.replace(anchor, grant_fn + "\n" + anchor, 1)

    if rpc != rpc_orig:
        rpc_p.write_text(rpc)
        changed = True
        print("iokit_rpc.c (Stage-9D): UPDATED")
    else:
        print("iokit_rpc.c (Stage-9D): UNCHANGED")

    # 2. osfmk/kern/ipc_kobject.c: check native_kobj_map_grant before rejecting kobject MIG call
    ko_p = xnu_work / "osfmk/kern/ipc_kobject.c"
    ko = ko_p.read_text()
    ko_orig = ko
    ko = ko.replace(
        "ipc_kobject_server_internal(\n\t__unused ipc_port_t port,\n",
        "ipc_kobject_server_internal(\n\tipc_port_t          port,\n",
        1,
    )
    if "extern boolean_t native_kobj_map_grant(ipc_port_t port, int msgh_id);" not in ko:
        anchor = "static kern_return_t\nipc_kobject_server_internal(\n"
        assert anchor in ko, "ipc_kobject_server_internal anchor not found"
        ko = ko.replace(
            anchor,
            "extern boolean_t native_kobj_map_grant(ipc_port_t port, int msgh_id);\n\n" + anchor,
            1,
        )
    old_chk = (
        "\t\tkern_return_t kr = mac_task_kobj_msg_evaluate(curproc,\n"
        "\t\t    request_msgh_id, idx);\n"
        "\t\tif (kr != KERN_SUCCESS) {\n"
    )
    new_chk = (
        "\t\tkern_return_t kr = mac_task_kobj_msg_evaluate(curproc,\n"
        "\t\t    request_msgh_id, idx);\n"
        "\t\tif (kr != KERN_SUCCESS && !native_kobj_map_grant(port, request_msgh_id)) {\n"
    )
    if new_chk not in ko:
        assert old_chk in ko, "mac_task_kobj_msg_evaluate check anchor not found in ipc_kobject.c"
        ko = ko.replace(old_chk, new_chk, 1)

    if ko != ko_orig:
        ko_p.write_text(ko)
        changed = True
        print("ipc_kobject.c (Stage-9D): UPDATED")
    else:
        print("ipc_kobject.c (Stage-9D): UNCHANGED")

    return changed


def patch_sysctl_pagesize(xnu_work: Path) -> bool:
    p = xnu_work / "bsd/kern/kern_newsysctl.c"
    txt = p.read_text()
    orig = txt

    marker = "/* VIOLIN_STAGE9D_HW_PAGESIZE_EXEMPT */"
    if marker not in txt:
        old_block = (
            "#if CONFIG_MACF\n"
            "\tif (!from_kernel) {\n"
            "\t\terror = mac_system_check_sysctlbyname(kauth_cred_get(),\n"
        )
        new_block = (
            "#if CONFIG_MACF\n"
            "\t/* VIOLIN_STAGE9D_HW_PAGESIZE_EXEMPT */\n"
            "\tif (!from_kernel && !(namelen == 2 && name && name[0] == CTL_HW && name[1] == HW_PAGESIZE && req->newptr == USER_ADDR_NULL)) {\n"
            "\t\terror = mac_system_check_sysctlbyname(kauth_cred_get(),\n"
        )
        assert old_block in txt, "mac_system_check_sysctlbyname anchor not found in kern_newsysctl.c"
        txt = txt.replace(old_block, new_block, 1)

    changed = txt != orig
    if changed:
        p.write_text(txt)
    print(f"kern_newsysctl.c (Stage-9D): {'UPDATED' if changed else 'UNCHANGED'}")
    return changed


def patch_pmap_wc(xnu_work: Path) -> bool:
    changed = False

    # 1. osfmk/arm64/proc_reg.h: always use WRITECOMB (Normal Non-Cacheable) for CACHE_ATTRINDX_RT
    pr_p = xnu_work / "osfmk/arm64/proc_reg.h"
    pr = pr_p.read_text()
    pr_orig = pr
    old_rt = (
        "#if HAS_UCNORMAL_MEM || APPLEVIRTUALPLATFORM\n"
        "#define CACHE_ATTRINDX_RT CACHE_ATTRINDX_WRITECOMB\n"
        "#else\n"
        "#define CACHE_ATTRINDX_RT CACHE_ATTRINDX_POSTED_COMBINED_REORDERED\n"
        "#endif /* HAS_UCNORMAL_MEM || APPLEVIRTUALPLATFORM */"
    )
    new_rt = (
        "/* VIOLIN_STAGE9D_RT_WC: Normal Non-Cacheable for RT/WC GPU buffers (allows unaligned NEON) */\n"
        "#define CACHE_ATTRINDX_RT CACHE_ATTRINDX_WRITECOMB"
    )
    if "VIOLIN_STAGE9D_RT_WC" not in pr:
        assert old_rt in pr, "CACHE_ATTRINDX_RT block not found in proc_reg.h"
        pr = pr.replace(old_rt, new_rt, 1)
    if pr != pr_orig:
        pr_p.write_text(pr)
        changed = True
        print("proc_reg.h (Stage-9D): UPDATED")
    else:
        print("proc_reg.h (Stage-9D): UNCHANGED")

    # 2. osfmk/arm/pmap/pmap.c: accept pa_valid(pa) alongside is_dram_addr(pa) in wimg_to_pte
    pm_p = xnu_work / "osfmk/arm/pmap/pmap.c"
    pm = pm_p.read_text()
    pm_orig = pm
    if "/* VIOLIN_STAGE9D_WIMG_DRAM */" not in pm:
        start_anchor = "MARK_AS_PMAP_TEXT static pt_entry_t\nwimg_to_pte(unsigned int wimg, pmap_paddr_t pa)\n"
        end_anchor = "\tcase VM_WIMG_INNERWBACK:\n"
        s_idx = pm.find(start_anchor)
        assert s_idx >= 0, "wimg_to_pte not found in pmap.c"
        e_idx = pm.find(end_anchor, s_idx)
        assert e_idx > s_idx, "VM_WIMG_INNERWBACK not found after wimg_to_pte"
        body = pm[s_idx:e_idx]
        body = body.replace("if (is_dram_addr(pa)) {", "if (is_dram_addr(pa) || pa_valid(pa)) { /* VIOLIN_STAGE9D_WIMG_DRAM */")
        body = body.replace("if (!is_dram_addr(pa)) {", "if (!(is_dram_addr(pa) || pa_valid(pa))) {")
        pm = pm[:s_idx] + body + pm[e_idx:]

    if pm != pm_orig:
        pm_p.write_text(pm)
        changed = True
        print("pmap.c (Stage-9D): UPDATED")
    else:
        print("pmap.c (Stage-9D): UNCHANGED")

    return changed


def patch_kern_exec_stage9d(xnu_work: Path) -> bool:
    p = xnu_work / "bsd/kern/kern_exec.c"
    txt = p.read_text()
    orig = txt

    # 1. Remove one-time skip marker in native_ls_store_drop() so LSDB drops cleanly every boot (fixes Stage-8F Boot #7)
    old_skip = (
        "\tvfs_context_t ctx = vfs_context_current();\n"
        "\tvnode_t mvp = NULLVP;\n"
        "\tif (!vnode_lookup(marker, 0, &mvp, ctx)) {\n"
        "\t\tvnode_put(mvp);\n"
        "\t\tnative_ls_store_status = -2;\n"
        "\t\treturn;\n"
        "\t}\n"
    )
    new_noskip = (
        "\t/* VIOLIN_STAGE9D_PER_BOOT_LS_DROP: drop LaunchServices csstore on every cold boot\n"
        "\t * (matching upstream zzzz-sheng-ipados27-bringup.patch) to prevent Boot #7 csstore loss. */\n"
        "\t(void)marker;\n"
    )
    if "VIOLIN_STAGE9D_PER_BOOT_LS_DROP" not in txt:
        assert old_skip in txt, "Stage-8F marker skip block not found in kern_exec.c"
        txt = txt.replace(old_skip, new_noskip, 1)
        txt = txt.replace(
            '\t(void)native_gpu_addon_write(marker, (const uint8_t *)"1\\n", 2, 0644, ctx);\n',
            "",
            1,
        )

    # 2. Mount /private/var/ngpu/addons -> /System/Library/Extensions in native_gpu_addon_prepare()
    ext_mount = """\t/* VIOLIN_STAGE9D_METAL_EXT_START */
\t/* Expose /private/var/ngpu/addons/NativeMaliMetal.bundle over /System/Library/Extensions */
\t{
\t\tstatic const char ext_source[] = "/private/var/ngpu/addons";
\t\tstatic const char ext_point[]  = "/System/Library/Extensions";
\t\tnative_gpu_addon_mount(p, scratch, 0x400, ext_source, sizeof(ext_source),
\t\t    ext_point, sizeof(ext_point),
\t\t    "/System/Library/Extensions/AGXMetalG17G.bundle",
\t\t    "/System/Library/Extensions/NativeMaliMetal.bundle/Info.plist",
\t\t    &native_gpu_addon_stage, &native_gpu_addon_status);
\t}
\t/* VIOLIN_STAGE9D_METAL_EXT_END */
"""
    if "/* VIOLIN_STAGE9D_METAL_EXT_START */" in txt:
        txt = re.sub(
            r"\t/\* VIOLIN_STAGE9D_METAL_EXT_START \*/.*?/\* VIOLIN_STAGE9D_METAL_EXT_END \*/\n",
            lambda _m: ext_mount,
            txt,
            count=1,
            flags=re.S,
        )
    else:
        anchor = "\tnative_gpu_addon_install(p, scratch);\n"
        assert anchor in txt, "native_gpu_addon_install call not found in kern_exec.c"
        txt = txt.replace(anchor, anchor + ext_mount, 1)

    # 3. Log ext=%d/%d in [VIOLIN_ADDON] (still 10 varargs <= 11 limit)
    txt = txt.replace(
        '\tkprintf("[VIOLIN_ADDON] files=%d wr=%d same=%d fail=%d err=%d wp_bg=%d/%d wp_fl=%d/%d ls=%d\\n",\n'
        '\t    native_gpu_addon_files, native_gpu_addon_written, native_gpu_addon_same,\n',
        '\tkprintf("[VIOLIN_ADDON] files=%d wr=%d ext=%d/%d fail=%d wp_bg=%d/%d wp_fl=%d/%d ls=%d\\n",\n'
        '\t    native_gpu_addon_files, native_gpu_addon_written, native_gpu_addon_stage, native_gpu_addon_status,\n',
        1,
    )
    txt = txt.replace(
        "\t    native_gpu_addon_failed, native_gpu_addon_error,\n",
        "\t    native_gpu_addon_failed,\n",
        1,
    )

    changed = txt != orig
    if changed:
        p.write_text(txt)
    print(f"kern_exec.c (Stage-9D): {'UPDATED' if changed else 'UNCHANGED'}")
    return changed


def patch_bsd_init_metal_telemetry(xnu_work: Path) -> bool:
    p = xnu_work / "bsd/kern/bsd_init.c"
    txt = p.read_text()
    orig = txt

    ext_decls = """/* VIOLIN_STAGE9D_METAL_EXTERNS_START */
\textern volatile uint32_t xring_mali_accel_published;
\textern volatile uint32_t xring_mali_as_evictions;
\textern volatile uint32_t xring_mali_csg_evictions;
\textern volatile uint32_t xring_mali_host_imports;
\textern struct {
\t\tuint32_t opens, closes, busy, foreign_opens, foreign_type;
\t\tuint32_t name_reads, prop_reads, tunnel_calls, probes, grants;
\t\tuint32_t marks_total, last_mark, marks[16];
\t\tchar last_opener[20], last_asker[20], last_starter[20];
\t\tchar report[96], report2[96];
\t} xring_mali_metal_diag;
\textern int native_gpu_addon_stage;
\textern int native_gpu_addon_status;
/* VIOLIN_STAGE9D_METAL_EXTERNS_END */
"""
    if "/* VIOLIN_STAGE9D_METAL_EXTERNS_START */" in txt:
        txt = re.sub(
            r"/\* VIOLIN_STAGE9D_METAL_EXTERNS_START \*/.*?/\* VIOLIN_STAGE9D_METAL_EXTERNS_END \*/\n",
            lambda _m: ext_decls,
            txt,
            count=1,
            flags=re.S,
        )
    else:
        anchor = "\textern volatile uint32_t xring_mali_clients;\n"
        assert anchor in txt, "xring_mali_clients extern anchor not found in bsd_init.c"
        txt = txt.replace(anchor, anchor + ext_decls, 1)

    hb_metal = """\t\t/* VIOLIN_STAGE9D_METAL_HB_START */
\t\tkprintf("[VIOLIN_METAL] acc=%u ext=%d/%d op=%u cl=%u nr=%u tnl=%u mk=%u/%u ev=(%u,%u)\\n",
\t\t    xring_mali_accel_published, native_gpu_addon_stage, native_gpu_addon_status,
\t\t    xring_mali_metal_diag.opens, xring_mali_metal_diag.closes,
\t\t    xring_mali_metal_diag.name_reads, xring_mali_metal_diag.tunnel_calls,
\t\t    xring_mali_metal_diag.marks_total, xring_mali_metal_diag.last_mark,
\t\t    xring_mali_as_evictions, xring_mali_csg_evictions);
\t\tif (xring_mali_metal_diag.opens || xring_mali_metal_diag.name_reads || xring_mali_metal_diag.marks_total) {
\t\t\tkprintf("[VIOLIN_METAL2] imp=%u ask=%s op=%s st=%s r1=%s r2=%s\\n",
\t\t\t    xring_mali_host_imports,
\t\t\t    xring_mali_metal_diag.last_asker[0] ? xring_mali_metal_diag.last_asker : "-",
\t\t\t    xring_mali_metal_diag.last_opener[0] ? xring_mali_metal_diag.last_opener : "-",
\t\t\t    xring_mali_metal_diag.last_starter[0] ? xring_mali_metal_diag.last_starter : "-",
\t\t\t    xring_mali_metal_diag.report[0] ? xring_mali_metal_diag.report : "-",
\t\t\t    xring_mali_metal_diag.report2[0] ? xring_mali_metal_diag.report2 : "-");
\t\t}
\t\t/* VIOLIN_STAGE9D_METAL_HB_END */
"""
    if "/* VIOLIN_STAGE9D_METAL_HB_START */" in txt:
        txt = re.sub(
            r"\t\t/\* VIOLIN_STAGE9D_METAL_HB_START \*/.*?/\* VIOLIN_STAGE9D_METAL_HB_END \*/\n",
            lambda _m: hb_metal,
            txt,
            count=1,
            flags=re.S,
        )
    else:
        anchor = "\t\t/* VIOLIN_STAGE8F_HB7_END */\n"
        assert anchor in txt, "VIOLIN_STAGE8F_HB7_END anchor not found in bsd_init.c"
        txt = txt.replace(anchor, anchor + hb_metal, 1)

    changed = txt != orig
    if changed:
        p.write_text(txt)
    print(f"bsd_init.c (Stage-9D): {'UPDATED' if changed else 'UNCHANGED'}")
    return changed


def apply_all(xnu_work: Path = XNU_WORK) -> None:
    spec = importlib.util.spec_from_file_location("apply_stage8f_xnu_hooks", STAGE8F_HOOKS)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.main()

    patch_iouserclient_stage9d(xnu_work)
    patch_iokit_rpc_and_kobject(xnu_work)
    patch_sysctl_pagesize(xnu_work)
    patch_pmap_wc(xnu_work)
    patch_kern_exec_stage9d(xnu_work)
    patch_bsd_init_metal_telemetry(xnu_work)
    print("STAGE9D_XNU_HOOKS=OK")


if __name__ == "__main__":
    apply_all()
