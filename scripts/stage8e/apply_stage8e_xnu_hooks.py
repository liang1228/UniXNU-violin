#!/usr/bin/env python3
"""Idempotently install Stage-8E isolated xnu-work hooks (zero edits to source/UniXNU):
  1. Runs all Stage-8D hooks (which include Stage-8A/8B/8C/9B/9C: BOOTSTRAP_TABLE_SIZE=34,
     warm-resume-safe ViolinBootPolicy, PRJ-067 CA_DISABLE_ASYNCHRONOUS=1 in backboardd,
     batched VNOP_FSYNC staged-apps, Cryptex OS view, pre-reboot sync_internal/Mali teardown).
  2. Extends bsd/kern/bsd_init.c heartbeat and watchdog summary with:
     - [VIOLIN_HB_CPU3] (10 varargs <= 13 per PRJ-054): live XringCpuProfile 5-domain MHz
       (refreshed via read-only BL31 SMC FID_BL31_CPU_PROFILE_GET) + XringDwc3 stage/PTN/err.
     - [XNU_STAGE5_WATCHDOG7] (12 varargs <= 13): final 5-domain MHz, logic mV, and DWC3 state.
"""
import importlib.util
from pathlib import Path
import re

XNU_WORK = Path("/opt/unixnu-out/stage7j-qemu-launchd/tree/.cache/xnu-work")
STAGE8D_HOOKS = Path(__file__).resolve().parent.parent / "stage8d" / "apply_stage8d_xnu_hooks.py"


def patch_bsd_init_stage8e(xnu_work: Path) -> bool:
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
	extern void xring_cpu_profile_refresh(void);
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
	/* Stage-8D telemetry symbols */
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
	/* Stage-8E telemetry symbols (XringCpuProfile + XringDwc3) */
	extern volatile uint32_t xring_cpu_prof_ready;
	extern volatile uint32_t xring_cpu_prof_mask;
	extern volatile uint32_t xring_cpu_freq_mhz[5];
	extern volatile uint32_t xring_cpu_volt_mv[5];
	extern volatile uint32_t xring_dwc3_stats[4];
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
		xring_cpu_profile_refresh();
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
		kprintf("[VIOLIN_HB_CPU3] prof=(rdy=%u,m=0x%x) mhz=(%u,%u,%u,%u,%u) dwc3=(stg=%u,ptn=0x%x,err=%u)\\n",
		    xring_cpu_prof_ready, xring_cpu_prof_mask,
		    xring_cpu_freq_mhz[0], xring_cpu_freq_mhz[1], xring_cpu_freq_mhz[2],
		    xring_cpu_freq_mhz[3], xring_cpu_freq_mhz[4],
		    xring_dwc3_stats[0], xring_dwc3_stats[2], xring_dwc3_stats[3]);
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
	xring_cpu_profile_refresh();
	/* Clean VFS + DWC3 quiesce + Mali GPU teardown + SHNGDATA persistent writeback flush before PSCI reset */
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
	kprintf("[XNU_STAGE5_WATCHDOG7] mhz=(%u,%u,%u,%u,%u) mv=(%u,%u,%u,%u,%u) dwc3=(%u,%u)\\n",
	    xring_cpu_freq_mhz[0], xring_cpu_freq_mhz[1], xring_cpu_freq_mhz[2],
	    xring_cpu_freq_mhz[3], xring_cpu_freq_mhz[4],
	    xring_cpu_volt_mv[0], xring_cpu_volt_mv[1], xring_cpu_volt_mv[2],
	    xring_cpu_volt_mv[3], xring_cpu_volt_mv[4],
	    xring_dwc3_stats[0], xring_dwc3_stats[3]);
	violin_psci_reset_or_off(1U, "stage5-watchdog");
	thread_terminate(current_thread());
}
/* VIOLIN_STAGE8A_HB_END */"""

    assert "/* VIOLIN_STAGE8A_HB_START */" in txt, "Stage-8A..8D HB block missing in bsd_init.c"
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
    print(f"bsd_init.c (Stage-8E): {'UPDATED' if changed else 'UNCHANGED'}")
    return changed


def main():
    spec8d = importlib.util.spec_from_file_location("s8d", STAGE8D_HOOKS)
    s8d = importlib.util.module_from_spec(spec8d)
    spec8d.loader.exec_module(s8d)
    s8d.main()

    c_init = patch_bsd_init_stage8e(XNU_WORK)
    print(f"Stage-8E XNU hooks complete (bsd_init={c_init})")


if __name__ == "__main__":
    main()
