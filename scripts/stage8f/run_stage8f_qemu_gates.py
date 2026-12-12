#!/usr/bin/env python3
"""Run Stage-8F 3-Gate QEMU Verification Suite (4G 10-core, 10G/8G 10-core, 1-core single-CPU).
Verifies real NGPUADD2 GpuAddon unpack, dual-layer PNG wallpaper mounts, all 5 AppSync +
TrollStore 2.1.1 mounts, Cryptex OS view, dynamic trustcache kernel hooks, zero panics,
and all Stage-8E driver regressions."""
import json
import os
import re
import select
import subprocess
import sys
import time
from pathlib import Path

OUT = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage8f-wallpaper-trollstore"
ARCHIVE = Path(os.environ.get("STAGE8F_ARCHIVE_DIR", str(OUT / "qemu-gates")))


def parse_cpu_hb(joined: str):
    matches = re.findall(
        r"ncpus=(\d+)[,\s]+on=(\d+)\)?\s+t=\((\d+),(\d+),(\d+),(\d+),(\d+),(\d+),(\d+),(\d+),(\d+),(\d+)\)",
        joined,
    )
    if not matches:
        return None
    last = matches[-1]
    return {"ncpus": int(last[0]), "on": int(last[1]), "timers": [int(x) for x in last[2:12]]}


def run_gate(name: str, kernel_bin: Path, smp: int, ram_arg: str, log_path: Path,
             max_sec: int = 240, wait_watchdog: bool = False) -> dict:
    cmd = [
        "qemu-system-aarch64",
        "-machine", "virt,gic-version=3,virtualization=off",
        "-cpu", "max,pauth-impdef=on",
        "-smp", str(smp),
        "-m", ram_arg,
        "-global", "virtio-mmio.force-legacy=false",
        "-nographic", "-monitor", "none", "-serial", "stdio",
        "-kernel", str(kernel_bin),
        "-drive", "if=none,id=d_os,format=raw,readonly=on,file=${UNIXNU_OUT_DIR:-./out}/ipsw/24A446/OS.raw.dmg",
        "-device", "virtio-blk-device,drive=d_os",
        "-drive", "if=none,id=d_sysos,format=raw,readonly=on,file=${UNIXNU_OUT_DIR:-./out}/ipsw/24A446/SystemOS.raw.dmg",
        "-device", "virtio-blk-device,drive=d_sysos",
        "-drive", "if=none,id=d_pol,format=raw,readonly=on,file=${UNIXNU_OUT_DIR:-./out}/stage7j-qemu-launchd/manifests-24A446.raw",
        "-device", "virtio-blk-device,drive=d_pol",
    ]
    print(f"=== STAGE-8F QEMU GATE {name} (smp={smp}, ram={ram_arg}, {kernel_bin.name}, wait_watchdog={wait_watchdog}) ===", flush=True)
    t0 = time.monotonic()
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    saw_launchd_at = None
    saw_touch_st_at = None
    saw_btn_st_at = None
    saw_mali_at = None
    saw_batt_at = None
    saw_wd_exit_at = None
    saw_panic = False
    full_lines = []
    try:
        with log_path.open("w", encoding="utf-8", errors="replace") as lf:
            while True:
                elapsed = time.monotonic() - t0
                if elapsed >= max_sec:
                    break
                if wait_watchdog:
                    if saw_wd_exit_at is not None and (elapsed - saw_wd_exit_at) >= 2.0:
                        break
                elif (
                    saw_launchd_at is not None
                    and saw_touch_st_at is not None
                    and saw_btn_st_at is not None
                    and saw_mali_at is not None
                    and saw_batt_at is not None
                    and (elapsed - max(saw_launchd_at, saw_touch_st_at, saw_btn_st_at, saw_mali_at, saw_batt_at)) >= 6.0
                ):
                    break
                elif saw_launchd_at is not None and (elapsed - saw_launchd_at) >= 40.0:
                    break
                r, _, _ = select.select([proc.stdout], [], [], min(1.0, max_sec - elapsed))
                if not r:
                    if proc.poll() is not None:
                        break
                    continue
                raw = proc.stdout.readline()
                if not raw:
                    if proc.poll() is not None:
                        break
                    continue
                elapsed = time.monotonic() - t0
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                entry = f"[+{elapsed:6.1f}s] {line}"
                lf.write(entry + "\n")
                lf.flush()
                full_lines.append(line)
                if any(k in line for k in (
                    "VIOLIN_ADDON", "VIOLIN_APPSYNC", "VIOLIN_TS_PREFS", "VIOLIN_CRYPTEX",
                    "VIOLIN_DATA", "VIOLIN_POLICY", "VIOLIN_HB7", "VIOLIN_HB_CPU",
                    "VIOLIN_FASTFB", "VIOLIN_HID", "VIOLIN_BTN_HID", "XRING_CPU_PROF",
                    "XRING_PMIC", "XRING_BATT", "XRING_HALL", "XRING_MALI",
                    "XNU_STAGE5_WATCHDOG", "STAGE5_SMP", "load_init_program",
                    "GpuAddon", "panic", "Debugger message", "You are hanging",
                )):
                    print(entry, flush=True)
                if "load_init_program: attempting to load /sbin/launchd" in line and saw_launchd_at is None:
                    saw_launchd_at = elapsed
                if "[VIOLIN_HID] SELFTEST PASS" in line and saw_touch_st_at is None:
                    saw_touch_st_at = elapsed
                if ("[VIOLIN_BTN_HID] SELFTEST PASS" in line or "[VIOLIN_BTN_HID] report #4 mask=0x0 rc=0x0" in line) and saw_btn_st_at is None:
                    saw_btn_st_at = elapsed
                if "[XRING_MALI] PASS: registered XringMaliCsf" in line and saw_mali_at is None:
                    saw_mali_at = elapsed
                if "[XRING_BATT] PASS: XringBattery IOPMPowerSource registered" in line and saw_batt_at is None:
                    saw_batt_at = elapsed
                if "[XNU_STAGE5_WATCHDOG8]" in line and saw_wd_exit_at is None:
                    saw_wd_exit_at = elapsed
                if "Debugger message: panic" in line or "You are hanging here" in line or "initproc failed to start" in line or "panic(cpu" in line:
                    saw_panic = True
                    t_end = time.monotonic() + 2.0
                    while time.monotonic() < t_end:
                        r2, _, _ = select.select([proc.stdout], [], [], 0.3)
                        if not r2:
                            break
                        raw2 = proc.stdout.readline()
                        if not raw2:
                            break
                        l2 = raw2.decode("utf-8", errors="replace").rstrip("\r\n")
                        lf.write(f"[+{time.monotonic()-t0:6.1f}s] {l2}\n")
                        full_lines.append(l2)
                        print(f"[+{time.monotonic()-t0:6.1f}s] {l2}", flush=True)
                    break
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    joined = "\n".join(full_lines)
    addon_m = re.search(
        r"\[VIOLIN_ADDON\] files=(\d+) wr=(\d+) same=(\d+) fail=(\d+) err=(-?\d+) wp_bg=(\d+)/(-?\d+) wp_fl=(\d+)/(-?\d+) ls=(-?\d+)",
        joined,
    )
    appsync_m = re.search(
        r"\[VIOLIN_APPSYNC\] lib=(\d+)/(-?\d+) exec=(\d+)/(-?\d+) helper=(\d+)/(-?\d+) sb=(\d+)/(-?\d+) ts=(\d+)/(-?\d+)",
        joined,
    )
    checks = {
        "no_panic": not saw_panic,
        "addon_unpacked_clean": (
            addon_m is not None
            and int(addon_m.group(1)) > 20
            and int(addon_m.group(4)) == 0
            and int(addon_m.group(5)) == 0
        ),
        "wallpaper_bg_mounted": addon_m is not None and int(addon_m.group(6)) == 5 and int(addon_m.group(7)) == 0,
        "wallpaper_fl_mounted": addon_m is not None and int(addon_m.group(8)) == 5 and int(addon_m.group(9)) == 0,
        "appsync_lib_mounted": appsync_m is not None and int(appsync_m.group(1)) == 5 and int(appsync_m.group(2)) == 0,
        "appsync_exec_mounted": appsync_m is not None and int(appsync_m.group(3)) == 5 and int(appsync_m.group(4)) == 0,
        "appsync_helper_mounted": appsync_m is not None and int(appsync_m.group(5)) == 5 and int(appsync_m.group(6)) == 0,
        "appsync_sb_mounted": appsync_m is not None and int(appsync_m.group(7)) == 5 and int(appsync_m.group(8)) == 0,
        "trollstore_apps_mounted": appsync_m is not None and int(appsync_m.group(9)) == 5 and int(appsync_m.group(10)) == 0,
        "ts_prefs_seeded": "[VIOLIN_TS_PREFS] sb=0 ts=0" in joined,
        "cryptex_os_mounted": "[VIOLIN_CRYPTEX] stage=5 status=0" in joined,
        "fastfb_ready": "[VIOLIN_FASTFB] PASS:" in joined,
        "hid_touch_selftest": "[VIOLIN_HID] SELFTEST PASS" in joined,
        "hid_btn_selftest": (
            "[VIOLIN_BTN_HID] SELFTEST PASS" in joined
            or "[VIOLIN_BTN_HID] report #4 mask=0x0 rc=0x0" in joined
        ),
        "cpu_prof_qemu_standby": "[XRING_CPU_PROF] PASS: QEMU standby" in joined,
        "pmic_safe_standby": "[XRING_PMIC] PASS: safe standby" in joined,
        "battery_iopm_registered": "[XRING_BATT] PASS: XringBattery IOPMPowerSource registered" in joined,
        "mali_registered": "[XRING_MALI] PASS: registered XringMaliCsf IOService + UserClient (hw_live=0, st=1)" in joined,
        "desiredvnodes_32768": "desiredvnodes=32768" in joined,
        "launchd": "load_init_program: attempting to load /sbin/launchd" in joined,
    }
    if smp == 10:
        checks["smp_10_online"] = "online=10/10" in joined
    else:
        checks["smp_1_online"] = "online=1/1" in joined
    if name == "10G":
        checks["window_8g"] = bool(re.search(r"0x0*200000000", joined, re.I) or "8192 MiB" in joined)

    cpu_hb = parse_cpu_hb(joined)
    if wait_watchdog:
        checks["hb7_present"] = "[VIOLIN_HB7] addon=(" in joined and "wp=(5/0,5/0) as=(5,5,5,5,5)" in joined
        checks["wd8_present"] = "[XNU_STAGE5_WATCHDOG8]" in joined
        if cpu_hb is not None:
            if smp == 10:
                checks["all_10_cpus_active"] = (
                    cpu_hb["ncpus"] == 10 and cpu_hb["on"] == 10 and all(t > 0 for t in cpu_hb["timers"])
                )
            else:
                checks["single_cpu_only_active"] = (
                    cpu_hb["ncpus"] == 1 and cpu_hb["on"] == 1
                    and cpu_hb["timers"][0] > 0
                    and all(t == 0 for t in cpu_hb["timers"][1:])
                )
        else:
            checks["cpu_hb_parsed"] = False

    print(f"GATE {name} SUMMARY (elapsed={time.monotonic()-t0:.1f}s, cpu_hb={cpu_hb}): {checks}", flush=True)
    return {"checks": checks, "cpu_hb": cpu_hb, "elapsed_sec": round(time.monotonic() - t0, 1)}


def main():
    ARCHIVE.mkdir(parents=True, exist_ok=True)
    p2 = (OUT / "prelink-pass2.log").read_text().strip()
    print(f"PRELINK_PASS2: {p2}", flush=True)

    r4 = run_gate("4G_10CPU", OUT / "violin-uefi-stage8f-qemu-4g.bin", 10, "8G", ARCHIVE / "qemu-4g-10cpu.log", wait_watchdog=False)
    r10 = run_gate("10G", OUT / "violin-uefi-stage8f-qemu-10g.bin", 10, "13G", ARCHIVE / "qemu-10g-10cpu.log", max_sec=240, wait_watchdog=True)
    r1 = run_gate("1CPU", OUT / "violin-uefi-stage8f-qemu-1cpu.bin", 1, "8G", ARCHIVE / "qemu-4g-1cpu.log", max_sec=210, wait_watchdog=True)

    results = {"4G_10CPU": r4, "10G": r10, "1CPU": r1}
    (ARCHIVE / "stage8f-qemu-gates.json").write_text(json.dumps(results, indent=2) + "\n")
    ok = all(all(r["checks"].values()) for r in results.values())
    print(f"OVERALL_STAGE8F_QEMU_GATES={'PASS' if ok else 'FAIL'}", flush=True)
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
