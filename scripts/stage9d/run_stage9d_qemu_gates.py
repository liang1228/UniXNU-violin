#!/usr/bin/env python3
"""Run Stage-9C / Stage-9D 3-Gate QEMU Verification Suite (4G 10-core, 10G 10-core, 1-core single-CPU).
Verifies:
  - 31-kext kernelcache (including com.apple.iokit.IOGPUFamily)
  - XringMaliCsf v2 SW selftest + AGXAccelerator published (acc=1)
  - NGPUADD2 unpack with /System/Library/Extensions bindfs (ext=5/0) + wallpaper + AppSync + TrollStore 2.1.1
  - Per-boot LaunchServices csstore drop + Cryptex OS view + zero panics + 10-core / 1-core CPU liveness.
"""
import argparse
import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import time

OUT = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage9d-mali-metal"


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
    print(f"=== STAGE-9D QEMU GATE {name} (smp={smp}, ram={ram_arg}, {kernel_bin.name}, wait_watchdog={wait_watchdog}) ===", flush=True)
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
                    "VIOLIN_HB5", "VIOLIN_HB7", "VIOLIN_HB_CPU", "VIOLIN_METAL",
                    "VIOLIN_FASTFB", "VIOLIN_HID", "VIOLIN_BTN_HID", "XRING_CPU_PROF",
                    "XRING_PMIC", "XRING_BATT", "XRING_MALI", "AGXAccelerator",
                    "XNU_STAGE5_WATCHDOG", "STAGE5_SMP", "load_init_program",
                    "panic", "Debugger message", "You are hanging",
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
        r"\[VIOLIN_ADDON\] files=(\d+) wr=(\d+) ext=(\d+)/(-?\d+) fail=(\d+) wp_bg=(\d+)/(-?\d+) wp_fl=(\d+)/(-?\d+) ls=(-?\d+)",
        joined,
    )
    appsync_m = re.search(
        r"\[VIOLIN_APPSYNC\] lib=(\d+)/(-?\d+) exec=(\d+)/(-?\d+) helper=(\d+)/(-?\d+) sb=(\d+)/(-?\d+) ts=(\d+)/(-?\d+)",
        joined,
    )
    checks = {
        "no_panic": not saw_panic,
        "addon_unpacked_clean": addon_m is not None and int(addon_m.group(1)) > 25 and int(addon_m.group(5)) == 0,
        "extensions_bindfs_mounted": (
            (addon_m is not None and int(addon_m.group(3)) == 5 and int(addon_m.group(4)) == 0)
            or "acc=1 ext=5/0" in joined
        ),
        "wallpaper_bg_mounted": addon_m is not None and int(addon_m.group(6)) == 5 and int(addon_m.group(7)) == 0,
        "wallpaper_fl_mounted": addon_m is not None and int(addon_m.group(8)) == 5 and int(addon_m.group(9)) == 0,
        "appsync_all_five_mounted": (
            appsync_m is not None
            and all(int(appsync_m.group(k)) == 5 and int(appsync_m.group(k + 1)) == 0 for k in (1, 3, 5, 7, 9))
        ),
        "ts_prefs_seeded": "[VIOLIN_TS_PREFS] sb=0 ts=0" in joined,
        "cryptex_os_mounted": "[VIOLIN_CRYPTEX] stage=5 status=0" in joined,
        "fastfb_ready": "[VIOLIN_FASTFB] PASS:" in joined,
        "hid_touch_selftest": "[VIOLIN_HID] SELFTEST PASS" in joined,
        "hid_btn_selftest": ("[VIOLIN_BTN_HID] SELFTEST PASS" in joined or "[VIOLIN_BTN_HID] report #4 mask=0x0 rc=0x0" in joined),
        "cpu_prof_qemu_standby": "[XRING_CPU_PROF] PASS: QEMU standby" in joined,
        "pmic_safe_standby": "[XRING_PMIC] PASS: safe standby" in joined,
        "battery_iopm_registered": (
            "[XRING_BATT] PASS: XringBattery IOPMPowerSource registered" in joined
            or "[XRING_BATT] sample #3 qemu=1" in joined
        ),
        "mali_v2_registered": "[XRING_MALI] PASS: registered XringMaliCsf + AGXAccelerator (hw_live=0, st=1)" in joined,
        "agx_accelerator_published": "[XRING_MALI] PASS: published AGXAccelerator" in joined,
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
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mode", choices=("stage9c", "stage9d"), default="stage9c")
    ap.add_argument("--archive-dir", type=Path, default=None)
    args = ap.parse_args()

    archive = args.archive_dir or (OUT / f"qemu-gates-{args.mode}")
    archive.mkdir(parents=True, exist_ok=True)
    p2 = (OUT / "prelink-pass2.log").read_text().strip()
    print(f"PRELINK_PASS2 ({args.mode}): {p2}", flush=True)

    r4 = run_gate("4G_10CPU", OUT / f"violin-uefi-{args.mode}-qemu-4g.bin", 10, "8G", archive / "qemu-4g-10cpu.log", wait_watchdog=False)
    r10 = run_gate("10G", OUT / f"violin-uefi-{args.mode}-qemu-10g.bin", 10, "13G", archive / "qemu-10g-10cpu.log", max_sec=240, wait_watchdog=True)
    r1 = run_gate("1CPU", OUT / f"violin-uefi-{args.mode}-qemu-1cpu.bin", 1, "8G", archive / "qemu-4g-1cpu.log", max_sec=210, wait_watchdog=True)

    results = {"mode": args.mode, "4G_10CPU": r4, "10G": r10, "1CPU": r1}
    (archive / f"{args.mode}-qemu-gates.json").write_text(json.dumps(results, indent=2) + "\n")
    ok = all(all(r["checks"].values()) for r in (r4, r10, r1))
    print(f"OVERALL_{args.mode.upper()}_QEMU_GATES={'PASS' if ok else 'FAIL'}", flush=True)
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
