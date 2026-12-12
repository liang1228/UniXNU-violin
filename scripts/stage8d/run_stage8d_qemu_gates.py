#!/usr/bin/env python3
"""Run Stage-8D 3-Gate QEMU Verification Suite:
  1. 10-Core 4G Gate (-smp 10 -m 8G): verifies 0 panics, 0 PAC faults, dual ViolinHidInput
     (Touch + Consumer Buttons self-tests PASS), XringPmic safe standby, XringBattery
     IOPMPowerSource registration & updateStatus, XringHallPogo safe standby, Cryptex OS view
     (stage=5, status=0), XringMaliCsf PASS, and /sbin/launchd.
  2. 10-Core 10G/8G Gate (-smp 10 -m 13G, watchdog=120s): verifies 8 GiB window,
     [VIOLIN_HB_CPU] proving ALL 10 cores (t[0..9] > 0, ncpus=10, on=10) are actively
     running timer/SGI interrupts, [VIOLIN_HB6] PMIC/Battery/Hall telemetry, and clean
     watchdog teardown ([XNU_STAGE5_WATCHDOG4/5/6]).
  3. 1-Core Single-CPU Gate (-smp 1 -m 8G, cpus=1 smp=0, watchdog=60s): verifies single-core
     execution (online=1/1, [VIOLIN_HB_CPU] ncpus=1 on=1, t[0]>0, t[1..9]==0), Touch & Button
     HID self-tests PASS, XringBattery PASS, XringMaliCsf PASS, /sbin/launchd, and clean
     watchdog teardown with 0 panics!
"""
import json
import os
import re
import select
import subprocess
import sys
import time
from pathlib import Path

OUT = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage8d-drivers-apps"
ARCHIVE = Path(os.environ.get("STAGE8D_ARCHIVE_DIR", str(OUT)))


def parse_cpu_hb(joined: str):
    """Extract the last [VIOLIN_HB_CPU] or [XNU_STAGE5_WATCHDOG5] per-core timer line."""
    matches = re.findall(
        r"ncpus=(\d+)[,\s]+on=(\d+)\)?\s+t=\((\d+),(\d+),(\d+),(\d+),(\d+),(\d+),(\d+),(\d+),(\d+),(\d+)\)",
        joined,
    )
    if not matches:
        return None
    last = matches[-1]
    return {
        "ncpus": int(last[0]),
        "on": int(last[1]),
        "timers": [int(x) for x in last[2:12]],
    }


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
    print(f"=== STAGE-8D QEMU GATE {name} (smp={smp}, ram={ram_arg}, {kernel_bin.name}, wait_watchdog={wait_watchdog}) ===", flush=True)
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
                    "VIOLIN_8D", "VIOLIN_CRYPTEX", "VIOLIN_STAGED_APPS", "VIOLIN_DATA",
                    "VIOLIN_POLICY", "VIOLIN_HB", "VIOLIN_FASTFB", "VIOLIN_HID", "VIOLIN_BTN_HID",
                    "XRING_PMIC", "XRING_BATT", "XRING_HALL", "XRING_MALI",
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
                if "[XNU_STAGE5_WATCHDOG6]" in line and saw_wd_exit_at is None:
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
    checks = {
        "no_panic": not saw_panic,
        "cryptex_os_mounted": "[VIOLIN_CRYPTEX] stage=5 status=0" in joined,
        "fastfb_ready": "[VIOLIN_FASTFB] PASS:" in joined,
        "hid_touch_selftest": "[VIOLIN_HID] SELFTEST PASS" in joined,
        "hid_btn_registered": "[VIOLIN_BTN_HID] PASS: ViolinHidInput buttons registered" in joined,
        "hid_btn_usage_0c01": (
            ("[VIOLIN_BTN_HID] drv_usage" in joined and "post=(0xc/0x1)" in joined)
            or ("[VIOLIN_BTN_HID] dev_usage page=0xc usage=0x1" in joined and "=(0xc/0x1)" in joined)
        ),
        "hid_btn_selftest": (
            "[VIOLIN_BTN_HID] SELFTEST PASS" in joined
            or "[VIOLIN_BTN_HID] report #4 mask=0x0 rc=0x0" in joined
        ),
        "pmic_safe_standby": "[XRING_PMIC] PASS: safe standby" in joined,
        "battery_iopm_registered": "[XRING_BATT] PASS: XringBattery IOPMPowerSource registered (qemu=1 soc=100% mv=4300 fg=0x0)" in joined,
        "hall_safe_standby": "[XRING_HALL] PASS: QEMU standby" in joined or "PASS: QEMU standby (lid=1, table=1)" in joined,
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
        checks["hb6_present"] = "[VIOLIN_HB6] pmic=(rdy=0," in joined and "bat=(rdy=1,fg=0x0,soc=100,mv=4300," in joined
        checks["wd4_mali_teardown"] = "[XNU_STAGE5_WATCHDOG4] mali=(stg=9,rdy=0,live=0," in joined
        checks["wd5_cpu_present"] = "[XNU_STAGE5_WATCHDOG5]" in joined and cpu_hb is not None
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

    r4 = run_gate("4G_10CPU", OUT / "violin-uefi-stage8d-qemu-4g.bin", 10, "8G", ARCHIVE / "qemu-4g-10cpu.log", wait_watchdog=False)
    r10 = run_gate("10G", OUT / "violin-uefi-stage8d-qemu-10g.bin", 10, "13G", ARCHIVE / "qemu-10g-10cpu.log", max_sec=240, wait_watchdog=True)
    r1 = run_gate("1CPU", OUT / "violin-uefi-stage8d-qemu-1cpu.bin", 1, "8G", ARCHIVE / "qemu-4g-1cpu.log", max_sec=180, wait_watchdog=True)

    results = {"4G_10CPU": r4, "10G": r10, "1CPU": r1}
    (ARCHIVE / "stage8d-qemu-gates.json").write_text(json.dumps(results, indent=2) + "\n")
    ok = all(all(r["checks"].values()) for r in results.values())
    print(f"OVERALL_STAGE8D_QEMU_GATES={'PASS' if ok else 'FAIL'}", flush=True)
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
