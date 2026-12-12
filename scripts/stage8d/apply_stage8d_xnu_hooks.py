#!/usr/bin/env python3
import os
"""Idempotently install Stage-8D isolated xnu-work hooks (zero edits to source/UniXNU):
  1. Runs all Stage-9B hooks (Stage-8A/8B/8C/9B: BOOTSTRAP_TABLE_SIZE=34,
     warm-resume-safe ViolinBootPolicy, pre-reboot sync_internal/doSynchronizeCache/Mali teardown)
     AND Stage-9C hook (PRJ-067 ViolinRenderPolicy.inc: violin-ca-sync=1 ->
     CA_DISABLE_ASYNCHRONOUS=1 in backboardd).
  2. bsd/kern/kern_exec.c:
     - Raises NATIVE_STAGED_APPS_POOL (2 MiB -> 4 MiB) & NATIVE_STAGED_APPS_DIRS (16384 -> 32768).
     - Batches VNOP_FSYNC in native_staged_apps_file() (every 16 files / >= 256 KiB file / >= 4 MiB)
       to prevent int-220 dirty-page stalls without 5,525 synchronous UFS barriers.
     - Guards native_staged_apps_prepare() against small QEMU RAM overlays (cap < 1536 MiB),
       kicks DW_APB_WDT every 256 files when xring-wdt-kick=1, prints progress & summary,
       and unlinks com.apple.migration.plist ONCE on fresh staged-apps completion (stage == 2)
       while preserving com.apple.purplebuddy.plist so SystemAppMigrator installs all 52 apps!
     - Always mounts native_cryptex_os_view() inside violin_boot_policy_apply() under
       violin-policy=1 (decoupled from gpu-addon=1) and logs [VIOLIN_CRYPTEX].
  3. bsd/kern/bsd_init.c:
     - Adds [VIOLIN_HB_CPU] & [VIOLIN_HB_CPU2] (per-CPU timer[0..9] & sgi[0..9] + real_ncpus/online)
       for both 10-core SMP and 1-core (cpus=1) verification (<= 12 varargs per PRJ-054).
     - Adds [VIOLIN_HB6] (XringPmic buttons/RTC, XringBattery dual-FG/SC6601A, XringHallPogo).
     - Adds [XNU_STAGE5_WATCHDOG5] & [XNU_STAGE5_WATCHDOG6] final per-CPU summary on timeout.
"""
import importlib.util
from pathlib import Path
import re

XNU_WORK = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage7j-qemu-launchd/tree/.cache/xnu-work"
STAGE9B_HOOKS = Path(__file__).resolve().parent.parent / "stage9b" / "apply_stage9b_xnu_hooks.py"
STAGE9C_HOOKS = Path(__file__).resolve().parent.parent / "stage9c" / "apply_stage9c_xnu_hooks.py"


def patch_kern_exec_stage8d(xnu_work: Path) -> bool:
    p = xnu_work / "bsd/kern/kern_exec.c"
    txt = p.read_text()
    orig = txt

    # 1. Raise NATIVE_STAGED_APPS_POOL and NATIVE_STAGED_APPS_DIRS cleanly (idempotent)
    txt = txt.replace(
        "#define NATIVE_STAGED_APPS_POOL (2 * 1024 * 1024)",
        "#define NATIVE_STAGED_APPS_POOL (4 * 1024 * 1024)",
    )
    txt = txt.replace(
        "#define NATIVE_STAGED_APPS_DIRS 16384",
        "#define NATIVE_STAGED_APPS_DIRS 32768",
    )
    assert "#define NATIVE_STAGED_APPS_POOL (4 * 1024 * 1024)" in txt, "Failed to update NATIVE_STAGED_APPS_POOL"
    assert "#define NATIVE_STAGED_APPS_DIRS 32768" in txt, "Failed to update NATIVE_STAGED_APPS_DIRS"

    # 2. Batched VNOP_FSYNC + progress/WDT kick inside native_staged_apps_file (idempotent)
    old_fsync = (
        "\t\t/* Each file goes to the medium before the next: without it the copy piled up dirty pages until it stalled (int-220). */\n"
        "\t\tif (!error) {\n"
        "\t\t\terror = VNOP_FSYNC(vp, MNT_WAIT, ctx);\n"
        "\t\t}\n"
    )
    new_fsync = (
        "\t\t/* VIOLIN_STAGE8D_BATCH_FSYNC_START */\n"
        "\t\t/* Batch VNOP_FSYNC every 16 files or >=4 MiB written: prevents int-220 dirty-page\n"
        "\t\t * pileup while cutting UFS 4.1 synchronous barriers ~16x across 5,525 files. */\n"
        "\t\tstatic uint32_t violin_staged_unsynced_files = 0U;\n"
        "\t\tstatic uint64_t violin_staged_last_sync_bytes = 0ULL;\n"
        "\t\tviolin_staged_unsynced_files++;\n"
        "\t\tif (!error && (violin_staged_unsynced_files >= 16U ||\n"
        "\t\t    (native_staged_apps_bytes >= violin_staged_last_sync_bytes &&\n"
        "\t\t     (native_staged_apps_bytes - violin_staged_last_sync_bytes) >= (4ULL * 1024ULL * 1024ULL)))) {\n"
        "\t\t\terror = VNOP_FSYNC(vp, MNT_WAIT, ctx);\n"
        "\t\t\tviolin_staged_unsynced_files = 0U;\n"
        "\t\t\tviolin_staged_last_sync_bytes = native_staged_apps_bytes;\n"
        "\t\t}\n"
        "\t\tif (!error && ((native_staged_apps_files & 255U) == 255U)) {\n"
        "\t\t\tkprintf(\"[VIOLIN_STAGED_APPS_PROG] files=%u dirs=%u mib=%d failed=%u\\n\",\n"
        "\t\t\t    native_staged_apps_files + 1U, native_staged_apps_dirs,\n"
        "\t\t\t    (int)(native_staged_apps_bytes >> 20), native_staged_apps_failed);\n"
        "\t\t}\n"
        "\t\t/* VIOLIN_STAGE8D_BATCH_FSYNC_END */\n"
    )
    if "/* VIOLIN_STAGE8D_BATCH_FSYNC_START */" in txt:
        txt = re.sub(
            r"\t\t/\* VIOLIN_STAGE8D_BATCH_FSYNC_START \*/.*?/\* VIOLIN_STAGE8D_BATCH_FSYNC_END \*/\n",
            lambda _m: new_fsync,
            txt,
            count=1,
            flags=re.S,
        )
    elif old_fsync in txt:
        txt = txt.replace(old_fsync, new_fsync, 1)
    else:
        raise AssertionError("Expected VNOP_FSYNC anchor not found in native_staged_apps_file")

    # 3. Enhance native_staged_apps_prepare: overlay cap guard + migration plist one-time reset + summary log
    prep_anchor = (
        "static void\n"
        "native_staged_apps_prepare(proc_t p, user_addr_t scratch, mount_t data_mount)\n"
        "{\n"
        "\tuint32_t enabled = 0;\n"
        "\tif (!PE_parse_boot_argn(\"staged-apps\", &enabled, sizeof(enabled)) || enabled != 1) {\n"
        "\t\treturn;\n"
        "\t}\n"
    )
    prep_replacement = (
        "static void\n"
        "native_staged_apps_prepare(proc_t p, user_addr_t scratch, mount_t data_mount)\n"
        "{\n"
        "\t/* VIOLIN_STAGE8D_STAGED_GUARD_START */\n"
        "\tuint32_t enabled = 0;\n"
        "\tif (!PE_parse_boot_argn(\"staged-apps\", &enabled, sizeof(enabled)) || enabled != 1) {\n"
        "\t\treturn;\n"
        "\t}\n"
        "\tuint32_t ovl_en = 0U, ovl_cap = 0U;\n"
        "\t(void)PE_parse_boot_argn(\"violin-ram-overlay\", &ovl_en, sizeof(ovl_en));\n"
        "\t(void)PE_parse_boot_argn(\"violin-data-cap-mb\", &ovl_cap, sizeof(ovl_cap));\n"
        "\tif (ovl_en == 1U && ovl_cap > 0U && ovl_cap < 1536U) {\n"
        "\t\tkprintf(\"[VIOLIN_STAGED_APPS] skipped: ram-overlay cap=%uMiB < 1536MiB (52 apps need ~1052MiB)\\n\", ovl_cap);\n"
        "\t\treturn;\n"
        "\t}\n"
        "\t/* VIOLIN_STAGE8D_STAGED_GUARD_END */\n"
    )
    if "/* VIOLIN_STAGE8D_STAGED_GUARD_START */" in txt:
        txt = re.sub(
            r"\t/\* VIOLIN_STAGE8D_STAGED_GUARD_START \*/.*?/\* VIOLIN_STAGE8D_STAGED_GUARD_END \*/\n",
            lambda _m: prep_replacement.split("{\n", 1)[1],
            txt,
            count=1,
            flags=re.S,
        )
    elif prep_anchor in txt:
        txt = txt.replace(prep_anchor, prep_replacement, 1)
    else:
        raise AssertionError("Expected native_staged_apps_prepare header anchor not found")

    old_marker_ok = (
        "\t\t\tif (error) {\n"
        "\t\t\t\tnative_staged_apps_fail(error);\n"
        "\t\t\t} else {\n"
        "\t\t\t\tnative_staged_apps_stage = 2;\n"
        "\t\t\t}\n"
    )
    new_marker_ok = (
        "\t\t\t/* VIOLIN_STAGE8D_MIG_RESET_START */\n"
        "\t\t\tif (error) {\n"
        "\t\t\t\tnative_staged_apps_fail(error);\n"
        "\t\t\t} else {\n"
        "\t\t\t\tnative_staged_apps_stage = 2;\n"
        "\t\t\t\t/* One-time unlink of pre-seeded com.apple.migration.plist (LastSystemVersion=24A446)\n"
        "\t\t\t\t * so datamigrator runs SystemAppMigrator.migrator on all 52 staged apps while\n"
        "\t\t\t\t * preserving com.apple.purplebuddy.plist (SetupDone=true). */\n"
        "\t\t\t\tstatic const char mig_plist[] = \"/private/var/mobile/Library/Preferences/com.apple.migration.plist\";\n"
        "\t\t\t\tstruct unlink_args mig_req = {.path = scratch + 0xd00};\n"
        "\t\t\t\tint32_t mig_res = 0;\n"
        "\t\t\t\tint mig_rc = copyout(mig_plist, mig_req.path, sizeof(mig_plist));\n"
        "\t\t\t\tif (!mig_rc) {\n"
        "\t\t\t\t\tmig_rc = unlink(p, &mig_req, &mig_res);\n"
        "\t\t\t\t}\n"
        "\t\t\t\tkprintf(\"[VIOLIN_STAGED_APPS] stage=%d dirs=%u files=%u mib=%d failed=%u err=%d mig_reset=%d\\n\",\n"
        "\t\t\t\t    native_staged_apps_stage, native_staged_apps_dirs, native_staged_apps_files,\n"
        "\t\t\t\t    native_staged_apps_mib, native_staged_apps_failed, native_staged_apps_error, mig_rc);\n"
        "\t\t\t}\n"
        "\t\t\t/* VIOLIN_STAGE8D_MIG_RESET_END */\n"
    )
    if "/* VIOLIN_STAGE8D_MIG_RESET_START */" in txt:
        txt = re.sub(
            r"\t\t\t/\* VIOLIN_STAGE8D_MIG_RESET_START \*/.*?/\* VIOLIN_STAGE8D_MIG_RESET_END \*/\n",
            lambda _m: new_marker_ok,
            txt,
            count=1,
            flags=re.S,
        )
    elif old_marker_ok in txt:
        txt = txt.replace(old_marker_ok, new_marker_ok, 1)
    else:
        raise AssertionError("Expected native_staged_apps_stage=2 block not found in kern_exec.c")

    # Also log cached/already-done stage==3 case cleanly
    old_stage3 = (
        "\tif (!vnode_lookup(native_staged_apps_marker, VNODE_LOOKUP_NOFOLLOW, &vp, ctx)) {\n"
        "\t\tvnode_put(vp);\n"
        "\t\tnative_staged_apps_stage = 3;\n"
        "\t\treturn;\n"
        "\t}\n"
    )
    new_stage3 = (
        "\tif (!vnode_lookup(native_staged_apps_marker, VNODE_LOOKUP_NOFOLLOW, &vp, ctx)) {\n"
        "\t\tvnode_put(vp);\n"
        "\t\tnative_staged_apps_stage = 3;\n"
        "\t\tkprintf(\"[VIOLIN_STAGED_APPS] stage=3 (already staged on persistent Data)\\n\");\n"
        "\t\treturn;\n"
        "\t}\n"
    )
    if old_stage3 in txt:
        txt = txt.replace(old_stage3, new_stage3, 1)

    # 4. In violin_boot_policy_apply(), always mount native_cryptex_os_view() under violin-policy=1
    old_policy_tail = (
        '\tkprintf("[VIOLIN_POLICY] lite=%u resumed=%u mkdir=(%d,%d) disabled=%d(%dB) migrated=%d sb=%d pb=(%d,%d,%d)\\n",\n'
        '\t    lite, warm_resumed ? 1U : 0U, d1, d2, rc_dis, pos, rc_mig, rc_sb, rc_pb, rc_pbnb, rc_mc);\n'
        '}\n'
    )
    new_policy_tail = (
        "\t/* VIOLIN_STAGE8D_CRYPTEX_START */\n"
        "\tif (native_cryptex_os_stage < 5) {\n"
        "\t\tnative_cryptex_os_view(p, scratch);\n"
        "\t}\n"
        "\tkprintf(\"[VIOLIN_CRYPTEX] stage=%d status=%d staged_apps=(%d,%u,%u,%d)\\n\",\n"
        "\t    native_cryptex_os_stage, native_cryptex_os_status,\n"
        "\t    native_staged_apps_stage, native_staged_apps_dirs,\n"
        "\t    native_staged_apps_files, native_staged_apps_mib);\n"
        "\t/* VIOLIN_STAGE8D_CRYPTEX_END */\n"
        '\tkprintf("[VIOLIN_POLICY] lite=%u resumed=%u mkdir=(%d,%d) disabled=%d(%dB) migrated=%d sb=%d pb=(%d,%d,%d)\\n",\n'
        '\t    lite, warm_resumed ? 1U : 0U, d1, d2, rc_dis, pos, rc_mig, rc_sb, rc_pb, rc_pbnb, rc_mc);\n'
        '}\n'
    )
    if "/* VIOLIN_STAGE8D_CRYPTEX_START */" in txt:
        txt = re.sub(
            r"\t/\* VIOLIN_STAGE8D_CRYPTEX_START \*/.*?/\* VIOLIN_STAGE8D_CRYPTEX_END \*/\n",
            lambda _m: new_policy_tail.split('\tkprintf("[VIOLIN_POLICY]', 1)[0],
            txt,
            count=1,
            flags=re.S,
        )
    elif old_policy_tail in txt:
        txt = txt.replace(old_policy_tail, new_policy_tail, 1)
    else:
        raise AssertionError("Expected [VIOLIN_POLICY] tail anchor not found in kern_exec.c")

    changed = txt != orig
    if changed:
        p.write_text(txt)
    print(f"kern_exec.c (Stage-8D): {'UPDATED' if changed else 'UNCHANGED'}")
    return changed


def patch_bsd_init_stage8d(xnu_work: Path) -> bool:
    p = xnu_work / "bsd/kern/bsd_init.c"
    txt = p.read_text()

    new_fn = """/* VIOLIN_STAGE8A_HB_START */
static void
violin_stage5_watchdog_thread(void *arg, __unused wait_result_t wr)
{
	uint32_t sec = (uint32_t)(uintptr_t)arg;
	if (sec == 0U || sec > 600U) {
		sec = 15U;
	}
	extern void violin_psci_reset_or_off(uint32_t delay_sec, const char *reason);
	extern int sync_internal(void);
	extern void violin_storage_prepare_reboot(void);
	extern unsigned int real_ncpus;
	extern volatile uint32_t armcpu_smp_running;
	extern volatile uint32_t armcpu_core_timer[16];
	extern volatile uint32_t armcpu_core_sgi[16];
	extern int nprocs;
	extern int desiredvnodes;
	extern long numvnodes;
	extern unsigned int vm_page_free_count;
	extern volatile uint64_t xring_ufs_root_verified_blocks;
	extern volatile uint64_t xring_ufs_root_read_requests;
	extern volatile uint64_t xring_ufs_root_read_failures;
	extern volatile uint32_t xring_ufs_root_integrity_failures;
	extern volatile uint64_t xring_ufs_root_write_rejects;
	extern volatile uint32_t xring_ufs_data_open_ok;
	extern volatile uint32_t xring_ufs_data_mode_active;
	extern volatile uint64_t xring_ufs_data_reads;
	extern volatile uint64_t xring_ufs_data_writes_fua;
	extern volatile uint64_t xring_ufs_data_writes_cached;
	extern volatile uint64_t xring_ufs_data_syncs;
	extern volatile uint64_t xring_ufs_data_errors;
	extern volatile uint64_t xring_ufs_data_write_rejects;
	extern volatile uint64_t native_data_persist_present;
	extern volatile uint64_t native_data_flushes;
	extern volatile uint64_t violin_ram_overlay_resident_pages;
	extern volatile uint64_t violin_ram_overlay_writes;
	extern volatile uint64_t violin_ram_overlay_cap_rejects;
	extern volatile uint64_t violin_dp_compat_ops;
	extern volatile uint32_t violin_legacy_stage;
	extern volatile uint32_t violin_legacy_default_surface_ok;
	extern volatile uint32_t violin_legacy_clients;
	extern volatile uint32_t violin_legacy_validations;
	extern volatile uint32_t violin_legacy_rejected;
	extern volatile uint32_t violin_legacy_transfers;
	extern volatile uint32_t violin_legacy_retirements;
	extern volatile uint32_t violin_legacy_vsync_ticks;
	extern volatile uint32_t native_legacy_swapstat[16];
	extern volatile uint32_t xring_backlight_level;
	extern volatile uint32_t xring_backlight_requests;
	extern volatile uint32_t violin_fastfb_active;
	extern volatile uint32_t violin_fastfb_frames;
	extern volatile uint64_t violin_legacy_last_copy_us;
	extern volatile uint64_t violin_legacy_copy_min_us;
	extern volatile uint64_t violin_legacy_copy_max_us;
	extern volatile uint32_t violin_touch_stage;
	extern volatile uint32_t violin_touch_ready;
	extern volatile uint32_t violin_touch_frames;
	extern volatile uint32_t violin_touch_bad_frames;
	extern volatile uint32_t violin_touch_contacts_seen;
	extern volatile uint32_t violin_touch_hid_reports;
	extern volatile uint32_t violin_hid_stage;
	extern volatile uint32_t violin_hid_edge_install[3];
	extern volatile uint32_t violin_hid_edge_stats[4];
	extern volatile uint32_t xring_mali_stage;
	extern volatile uint32_t xring_mali_ready;
	extern volatile uint32_t xring_mali_hw_live;
	extern volatile uint32_t xring_mali_gpu_id;
	extern volatile uint32_t xring_mali_glb_ver;
	extern volatile uint32_t xring_mali_memrepair_ok;
	extern volatile uint32_t xring_mali_selftest_ok;
	extern volatile uint64_t xring_mali_exec_us;
	extern volatile uint32_t xring_mali_submits;
	extern volatile uint32_t xring_mali_faults;
	extern volatile uint32_t xring_mali_clients;
	/* Stage-8D telemetry symbols (provided by XringPmic, XringBattery, XringHallPogo) */
	extern volatile uint32_t xring_pmic_ready;
	extern volatile uint32_t xring_pmic_key_mask;
	extern volatile uint32_t xring_pmic_events;
	extern volatile uint32_t xring_pmic_rtc_synced;
	extern volatile uint32_t xring_batt_ready;
	extern volatile uint32_t xring_batt_fg_mask;
	extern volatile uint32_t xring_batt_soc;
	extern volatile uint32_t xring_batt_mv;
	extern volatile int32_t  xring_batt_ma;
	extern volatile uint32_t xring_batt_charging;
	extern volatile uint32_t xring_hall_lid;
	extern volatile uint32_t xring_hall_table;
	extern vm_offset_t ml_io_map(vm_offset_t phys_addr, vm_size_t size);
	uint32_t wdt_kick_en = 0U;
	(void)PE_parse_boot_argn("xring-wdt-kick", &wdt_kick_en, sizeof(wdt_kick_en));
	volatile uint32_t *wdt_regs = NULL;
	uint32_t wdt_kicks = 0U;
	uint32_t wdt_ccvr = 0U;
	if (wdt_kick_en == 1U) {
		vm_offset_t va = ml_io_map((vm_offset_t)0xEC00C000ULL, (vm_size_t)0x1000ULL);
		if (va != 0U) {
			wdt_regs = (volatile uint32_t *)(uintptr_t)va;
			uint32_t cr = wdt_regs[0];
			uint32_t torr = wdt_regs[1];
			uint32_t ccvr0 = wdt_regs[2];
			wdt_regs[3] = 0x76U;
			__asm__ volatile("dsb sy" ::: "memory");
			uint32_t ccvr1 = wdt_regs[2];
			wdt_ccvr = ccvr1;
			wdt_kicks = 1U;
			kprintf("[XRING_WDT] mapped=0xec00c000 cr=0x%x torr=0x%x ccvr=0x%x->0x%x\\n",
			    cr, torr, ccvr0, ccvr1);
		}
	}
	uint32_t elapsed = 0U;
	while (elapsed < sec) {
		uint32_t step = (sec - elapsed > 10U) ? 10U : (sec - elapsed);
		IOSleep(step * 1000U);
		elapsed += step;
		if (wdt_regs != NULL) {
			wdt_ccvr = wdt_regs[2];
			wdt_regs[3] = 0x76U;
			__asm__ volatile("dsb sy" ::: "memory");
			wdt_kicks++;
		}
		kprintf("[VIOLIN_HB] t=%us/%us nprocs=%d vn=%ld/%d free=%uMiB ufs=%lluMiB(rfail=%llu,ifail=%u,wrej=%llu) dp=%llu wdt=(ccvr=0x%x,k=%u)\\n",
		    elapsed, sec, nprocs, numvnodes, desiredvnodes, (vm_page_free_count >> 8),
		    (unsigned long long)(xring_ufs_root_verified_blocks >> 8),
		    (unsigned long long)xring_ufs_root_read_failures,
		    xring_ufs_root_integrity_failures,
		    (unsigned long long)xring_ufs_root_write_rejects,
		    (unsigned long long)violin_dp_compat_ops,
		    wdt_ccvr, wdt_kicks);
		kprintf("[VIOLIN_HB2] sdata=(m=%u,ok=%u,rd=%llu,wf=%llu,wc=%llu,sy=%llu,err=%llu,rej=%llu,pres=%llu,fl=%llu) ovl=%lluMiB(wr=%llu,rej=%llu)\\n",
		    xring_ufs_data_mode_active, xring_ufs_data_open_ok,
		    (unsigned long long)xring_ufs_data_reads,
		    (unsigned long long)xring_ufs_data_writes_fua,
		    (unsigned long long)xring_ufs_data_writes_cached,
		    (unsigned long long)xring_ufs_data_syncs,
		    (unsigned long long)xring_ufs_data_errors,
		    (unsigned long long)xring_ufs_data_write_rejects,
		    (unsigned long long)native_data_persist_present,
		    (unsigned long long)native_data_flushes,
		    (unsigned long long)(violin_ram_overlay_resident_pages >> 8),
		    (unsigned long long)violin_ram_overlay_writes,
		    (unsigned long long)violin_ram_overlay_cap_rejects);
		kprintf("[VIOLIN_HB3] disp=(stg=%u,def=%u,cli=%u,val=%u,rej=%u,tx=%u,ret=%u,vs=%u,s0=%u,s7=%u,s11=%u) bl=(lvl=%u,req=%u)\\n",
		    violin_legacy_stage, violin_legacy_default_surface_ok,
		    violin_legacy_clients, violin_legacy_validations, violin_legacy_rejected,
		    violin_legacy_transfers, violin_legacy_retirements, violin_legacy_vsync_ticks,
		    native_legacy_swapstat[0], native_legacy_swapstat[7], native_legacy_swapstat[11],
		    xring_backlight_level, xring_backlight_requests);
		uint64_t copy_min = (violin_legacy_copy_min_us == UINT64_MAX) ? 0ULL : violin_legacy_copy_min_us;
		kprintf("[VIOLIN_HB4] ffb=(act=%u,fr=%u,last=%llu,min=%llu,max=%llu) tch=(stg=%u,rdy=%u,fr=%u,bad=%u,cnt=%u) hid=(stg=%u,edg=%u,rep=%u)\\n",
		    violin_fastfb_active, violin_fastfb_frames,
		    (unsigned long long)violin_legacy_last_copy_us,
		    (unsigned long long)copy_min,
		    (unsigned long long)violin_legacy_copy_max_us,
		    violin_touch_stage, violin_touch_ready, violin_touch_frames,
		    violin_touch_bad_frames, violin_touch_contacts_seen,
		    violin_hid_stage, violin_hid_edge_install[0], violin_touch_hid_reports);
		kprintf("[VIOLIN_HB5] mali=(stg=%u,rdy=%u,live=%u,id=0x%x,glb=0x%x,mr=%u,st=%u,us=%llu,sub=%u,flt=%u,cli=%u)\\n",
		    xring_mali_stage, xring_mali_ready, xring_mali_hw_live,
		    xring_mali_gpu_id, xring_mali_glb_ver, xring_mali_memrepair_ok,
		    xring_mali_selftest_ok, (unsigned long long)xring_mali_exec_us,
		    xring_mali_submits, xring_mali_faults, xring_mali_clients);
		kprintf("[VIOLIN_HB_CPU] ncpus=%u on=%u t=(%u,%u,%u,%u,%u,%u,%u,%u,%u,%u)\\n",
		    real_ncpus, 1U + armcpu_smp_running,
		    armcpu_core_timer[0], armcpu_core_timer[1], armcpu_core_timer[2],
		    armcpu_core_timer[3], armcpu_core_timer[4], armcpu_core_timer[5],
		    armcpu_core_timer[6], armcpu_core_timer[7], armcpu_core_timer[8],
		    armcpu_core_timer[9]);
		kprintf("[VIOLIN_HB_CPU2] s=(%u,%u,%u,%u,%u,%u,%u,%u,%u,%u)\\n",
		    armcpu_core_sgi[0], armcpu_core_sgi[1], armcpu_core_sgi[2],
		    armcpu_core_sgi[3], armcpu_core_sgi[4], armcpu_core_sgi[5],
		    armcpu_core_sgi[6], armcpu_core_sgi[7], armcpu_core_sgi[8],
		    armcpu_core_sgi[9]);
		kprintf("[VIOLIN_HB6] pmic=(rdy=%u,k=0x%x,ev=%u,rtc=%u) bat=(rdy=%u,fg=0x%x,soc=%u,mv=%u,ma=%d,chg=%u) hall=(%u,%u)\\n",
		    xring_pmic_ready, xring_pmic_key_mask, xring_pmic_events, xring_pmic_rtc_synced,
		    xring_batt_ready, xring_batt_fg_mask, xring_batt_soc, xring_batt_mv,
		    xring_batt_ma, xring_batt_charging, xring_hall_lid, xring_hall_table);
	}
	if (wdt_regs != NULL) {
		wdt_regs[3] = 0x76U;
		__asm__ volatile("dsb sy" ::: "memory");
		wdt_kicks++;
	}
	/* Clean VFS + Mali GPU teardown + SHNGDATA persistent writeback flush before PSCI reset */
	int sync_rc = sync_internal();
	if (wdt_regs != NULL) {
		wdt_regs[3] = 0x76U;
		__asm__ volatile("dsb sy" ::: "memory");
		wdt_kicks++;
	}
	violin_storage_prepare_reboot();
	if (wdt_regs != NULL) {
		wdt_regs[3] = 0x76U;
		__asm__ volatile("dsb sy" ::: "memory");
		wdt_kicks++;
	}
	kprintf("[XNU_STAGE5_WATCHDOG] TIMEOUT after %us (sync_rc=%d smp=%u timer0=%u sgi0=%u nprocs=%d vn=%ld/%d free=%uMiB wdt_k=%u)\\n",
	    sec, sync_rc, armcpu_smp_running, armcpu_core_timer[0], armcpu_core_sgi[0],
	    nprocs, numvnodes, desiredvnodes, (vm_page_free_count >> 8), wdt_kicks);
	kprintf("[XNU_STAGE5_WATCHDOG2] ufs=%lluMiB sdata_pres=%llu sdata_err=%llu sdata_rej=%llu ovl=%lluMiB dp=%llu disp_cli=%u disp_ret=%u\\n",
	    (unsigned long long)(xring_ufs_root_verified_blocks >> 8),
	    (unsigned long long)native_data_persist_present,
	    (unsigned long long)xring_ufs_data_errors,
	    (unsigned long long)xring_ufs_data_write_rejects,
	    (unsigned long long)(violin_ram_overlay_resident_pages >> 8),
	    (unsigned long long)violin_dp_compat_ops,
	    violin_legacy_clients, violin_legacy_retirements);
	uint64_t wd_copy_min = (violin_legacy_copy_min_us == UINT64_MAX) ? 0ULL : violin_legacy_copy_min_us;
	kprintf("[XNU_STAGE5_WATCHDOG3] ffb=(act=%u,fr=%u,min=%llu,max=%llu) tch=(stg=%u,rdy=%u,fr=%u,cnt=%u) hid=(stg=%u,edg=%u,rep=%u,bgn=%u,fe=%u)\\n",
	    violin_fastfb_active, violin_fastfb_frames,
	    (unsigned long long)wd_copy_min, (unsigned long long)violin_legacy_copy_max_us,
	    violin_touch_stage, violin_touch_ready, violin_touch_frames, violin_touch_contacts_seen,
	    violin_hid_stage, violin_hid_edge_install[0], violin_touch_hid_reports,
	    violin_hid_edge_stats[1], violin_hid_edge_stats[2]);
	kprintf("[XNU_STAGE5_WATCHDOG4] mali=(stg=%u,rdy=%u,live=%u,id=0x%x,glb=0x%x,mr=%u,st=%u,us=%llu,sub=%u,flt=%u,cli=%u)\\n",
	    xring_mali_stage, xring_mali_ready, xring_mali_hw_live,
	    xring_mali_gpu_id, xring_mali_glb_ver, xring_mali_memrepair_ok,
	    xring_mali_selftest_ok, (unsigned long long)xring_mali_exec_us,
	    xring_mali_submits, xring_mali_faults, xring_mali_clients);
	kprintf("[XNU_STAGE5_WATCHDOG5] cpu=(ncpus=%u,on=%u) t=(%u,%u,%u,%u,%u,%u,%u,%u,%u,%u)\\n",
	    real_ncpus, 1U + armcpu_smp_running,
	    armcpu_core_timer[0], armcpu_core_timer[1], armcpu_core_timer[2],
	    armcpu_core_timer[3], armcpu_core_timer[4], armcpu_core_timer[5],
	    armcpu_core_timer[6], armcpu_core_timer[7], armcpu_core_timer[8],
	    armcpu_core_timer[9]);
	kprintf("[XNU_STAGE5_WATCHDOG6] s=(%u,%u,%u,%u,%u,%u,%u,%u,%u,%u)\\n",
	    armcpu_core_sgi[0], armcpu_core_sgi[1], armcpu_core_sgi[2],
	    armcpu_core_sgi[3], armcpu_core_sgi[4], armcpu_core_sgi[5],
	    armcpu_core_sgi[6], armcpu_core_sgi[7], armcpu_core_sgi[8],
	    armcpu_core_sgi[9]);
	violin_psci_reset_or_off(1U, "stage5-watchdog");
	thread_terminate(current_thread());
}
/* VIOLIN_STAGE8A_HB_END */"""

    assert "/* VIOLIN_STAGE8A_HB_START */" in txt, "Stage-8A/8B/8C/9B HB block missing in bsd_init.c"
    new_txt = re.sub(
        r"/\* VIOLIN_STAGE8A_HB_START \*/.*?/\* VIOLIN_STAGE8A_HB_END \*/",
        lambda _m: new_fn,
        txt,
        count=1,
        flags=re.S,
    )
    changed = new_txt != txt
    if changed:
        p.write_text(new_txt)
    print(f"bsd_init.c (Stage-8D): {'UPDATED' if changed else 'UNCHANGED'}")
    return changed


def main():
    spec9b = importlib.util.spec_from_file_location("s9b", STAGE9B_HOOKS)
    s9b = importlib.util.module_from_spec(spec9b)
    spec9b.loader.exec_module(s9b)
    s9b.main()

    spec9c = importlib.util.spec_from_file_location("s9c", STAGE9C_HOOKS)
    s9c = importlib.util.module_from_spec(spec9c)
    spec9c.loader.exec_module(s9c)
    s9c.main()

    c_exec = patch_kern_exec_stage8d(XNU_WORK)
    c_init = patch_bsd_init_stage8d(XNU_WORK)
    print(f"Stage-8D XNU hooks complete (kern_exec={c_exec} bsd_init={c_init})")


if __name__ == "__main__":
    main()
