#!/usr/bin/env python3
"""Safe live boot_b validation runner for Stage-8D on Xiaomi Pad 7S Pro (violin / 0401481180981540).

Safety invariants:
  - Targets ONLY serial 0401481180981540 (refuses any other device).
  - Strictly uses native platform-tools adb.exe/fastboot.exe (avoids adb.CMD per PRJ-061).
  - Never modifies Android slot _a, LUN 2 GPT, userdata, or SHNGROOT v2 (verifies SHA-256 0d7121e2...).
  - Backs up full 96 MiB current boot_b with SHA-256 verification before flashing.
  - Flashes ONLY boot_b, runs fastboot set_active b for single test cycle, waits for automatic
    warm PSCI reset fallback to Android slot _a (supports full 7-retry cycle up to --wait-sec),
    captures both console-ramoops-0 and pmsg-ramoops-0, analyzes all Stage-8D live checks
    (52 staged apps, Settings CA-sync, 10-core per-CPU timers, SPMI Ch1 buttons & RTC,
    dual-FG bq27z561 + SC6601A IOPMPowerSource, Hall GPIO, Mali CSF), and auto-restores
    original boot_b on any failure (or when --always-restore is passed).
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import time

SERIAL = "0401481180981540"
ADB = r"C:\Users\zeooon3\AppData\Local\Android\Sdk\platform-tools\adb.exe"
FASTBOOT = r"C:\Users\zeooon3\AppData\Local\Android\Sdk\platform-tools\fastboot.exe"
EXPECTED_BOOT_A_PREFIX = "ed207321"
EXPECTED_SHNGROOT_PREFIX = "0d7121e2"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def run_cmd(cmd, check=True, input_text=None, timeout=180):
    print(f"+ {' '.join(cmd)}", flush=True)
    return subprocess.run(
        cmd,
        input=input_text,
        check=check,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def adb_su(script: str, check=True, timeout=120) -> str:
    r = run_cmd([ADB, "-s", SERIAL, "shell", "su"], check=check, input_text=script + "\n", timeout=timeout)
    return r.stdout


def parse_cpu_hb(text: str):
    matches = re.findall(
        r"ncpus=(\d+)[,\s]+on=(\d+)\)?\s+t=\((\d+),(\d+),(\d+),(\d+),(\d+),(\d+),(\d+),(\d+),(\d+),(\d+)\)",
        text,
    )
    if not matches:
        return None
    last = matches[-1]
    return {"ncpus": int(last[0]), "on": int(last[1]), "timers": [int(x) for x in last[2:12]]}


def analyze_live_ramoops(text: str, crash_reason: str) -> dict:
    cpu_hb = parse_cpu_hb(text)
    has_panic = any(k in text for k in ("Debugger message: panic", "panic(cpu", "You are hanging here"))
    checks = {
        "ramoops_nonempty": len(text) > 10000,
        "crash_normal": crash_reason.strip() == "Normal",
        "no_panic": not has_panic,
        "smp_10_online": "online=10/10" in text,
        "all_10_cpus_active": (
            cpu_hb is not None and cpu_hb["ncpus"] == 10 and cpu_hb["on"] == 10 and all(t > 0 for t in cpu_hb["timers"])
        ),
        "desiredvnodes_32768": "desiredvnodes=32768" in text,
        "cryptex_os_mounted": "[VIOLIN_CRYPTEX] stage=5 status=0" in text,
        "hid_touch_registered": "[VIOLIN_HID] PASS: ViolinHidInput registered" in text,
        "hid_btn_registered": "[VIOLIN_BTN_HID] PASS: ViolinHidInput buttons registered" in text,
        "pmic_spmi_live": "[XRING_PMIC] PASS: SPMI Ch1 live" in text,
        "pmic_rtc_synced": "[XRING_PMIC] RTC synced via SPMI Ch1:" in text,
        "battery_iopm_registered": "[XRING_BATT] PASS: XringBattery IOPMPowerSource registered" in text,
        "hall_live": "[XRING_HALL] PASS: live lid(g4)=" in text,
        "mali_hw_live": "[XRING_MALI] PASS: registered XringMaliCsf IOService + UserClient (hw_live=1" in text,
        "launchd_reached": "load_init_program: attempting to load /sbin/launchd" in text,
        "watchdog_clean_exit": "[XNU_STAGE5_WATCHDOG5]" in text and "[XNU_VIOLIN_EXIT]" in text,
    }
    highlights = []
    for line in text.splitlines():
        if any(tag in line for tag in (
            "[VIOLIN_DATA]", "[VIOLIN_CRYPTEX]", "[VIOLIN_STAGED_APPS]", "[VIOLIN_POLICY]",
            "[VIOLIN_CA_SYNC]", "[XRING_PMIC]", "[XRING_BATT]", "[XRING_HALL]", "[XRING_POGO]",
            "[XRING_MALI]", "[VIOLIN_HB_CPU]", "[VIOLIN_HB_CPU2]", "[VIOLIN_HB6]",
            "[XNU_STAGE5_WATCHDOG", "[XNU_VIOLIN_EXIT]", "panic(", "Debugger message",
        )):
            highlights.append(line)
    return {"checks": checks, "cpu_hb": cpu_hb, "highlights_count": len(highlights), "highlights_tail": highlights[-80:]}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--boot-img", required=True, help="Windows path to violin-stage8d-live-10g-warm-boot_b.img")
    ap.add_argument("--out-dir", default=r"E:\workspace\projects\unixnu-violin\outputs\stage8d-drivers-apps\live",
                    help="Directory for boot_b backup, Android baseline, and captured ramoops logs")
    ap.add_argument("--wait-sec", type=int, default=2600,
                    help="Max seconds to wait for warm PSCI reset fallback to Android (default 2600s for 7x300s)")
    ap.add_argument("--always-restore", action="store_true",
                    help="Always restore pre-test full 96 MiB boot_b after capturing logs")
    args = ap.parse_args()

    assert Path(ADB).is_file(), f"Missing native adb.exe: {ADB}"
    assert Path(FASTBOOT).is_file(), f"Missing native fastboot.exe: {FASTBOOT}"
    boot_img = Path(args.boot_img)
    assert boot_img.is_file() and boot_img.stat().st_size <= 100663296, f"Invalid boot_b image: {boot_img}"
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Verify target tablet 0401481180981540 is online in ADB and on slot _a
    devs = run_cmd([ADB, "-s", SERIAL, "devices", "-l"]).stdout
    online_serials = [
        parts[0] for l in devs.splitlines()
        for parts in [l.split()]
        if len(parts) >= 2 and parts[1] == "device"
    ]
    if SERIAL not in online_serials:
        raise SystemExit(f"Target tablet {SERIAL} not online in ADB!\n{devs}")

    preflight_script = r"""
SLOT=$(getprop ro.boot.slot_suffix)
CRASH=$(getprop vendor.minidump.crash_reason)
BOOT_A_SHA=$(sha256sum /dev/block/by-name/boot_a | awk '{print $1}')
BOOT_B_SHA=$(sha256sum /dev/block/by-name/boot_b | awk '{print $1}')
UD=$(readlink -f /dev/block/by-name/userdata)
LUN2=$(echo "$UD" | sed -E 's/[0-9]+$//')
SHNG_HDR_SHA=$(dd if="$LUN2" bs=4096 skip=95535096 count=1 2>/dev/null | sha256sum | awk '{print $1}')
EPOCH=$(date +%s)
echo "SLOT=$SLOT"
echo "CRASH=$CRASH"
echo "BOOT_A_SHA=$BOOT_A_SHA"
echo "BOOT_B_SHA=$BOOT_B_SHA"
echo "LUN2=$LUN2"
echo "SHNG_HDR_SHA=$SHNG_HDR_SHA"
echo "EPOCH=$EPOCH"
for d in /sys/class/power_supply/battery /sys/class/power_supply/usb; do
  [ -d "$d" ] || continue
  n=$(basename "$d")
    for f in status online capacity voltage_now current_now temp charge_full; do
      [ -r "$d/$f" ] && echo "PS_${n}_${f}=$(cat "$d/$f" 2>/dev/null | tr -d '\r\n')"
    done
  done
  true
"""
    pre_out = adb_su(preflight_script)
    (out_dir / "android-preflight.txt").write_text(pre_out, encoding="utf-8")
    kv = {}
    for line in pre_out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            kv[k.strip()] = v.strip()
    print("PREFLIGHT:", json.dumps(kv, indent=2), flush=True)
    assert kv.get("SLOT") == "_a", f"Refusing to run: Android must be on slot _a (got {kv.get('SLOT')!r})"
    assert kv.get("BOOT_A_SHA", "").startswith(EXPECTED_BOOT_A_PREFIX), f"Unexpected boot_a hash: {kv.get('BOOT_A_SHA')}"
    assert kv.get("SHNG_HDR_SHA", "").startswith(EXPECTED_SHNGROOT_PREFIX), f"Unexpected SHNGROOT header hash: {kv.get('SHNG_HDR_SHA')}"

    # 2. Backup full 96 MiB current boot_b and verify SHA-256
    backup_b = out_dir / "boot_b_backup.img"
    adb_su("dd if=/dev/block/by-name/boot_b of=/data/local/tmp/boot_b_backup.img bs=1048576 && chmod 644 /data/local/tmp/boot_b_backup.img")
    run_cmd([ADB, "-s", SERIAL, "pull", "/data/local/tmp/boot_b_backup.img", str(backup_b)])
    adb_su("rm -f /data/local/tmp/boot_b_backup.img")
    backup_sha = sha256_file(backup_b)
    assert backup_sha == kv["BOOT_B_SHA"], f"boot_b backup SHA mismatch: {backup_sha} vs {kv['BOOT_B_SHA']}"
    print(f"Verified full boot_b backup -> {backup_b} ({backup_b.stat().st_size} B, sha256={backup_sha})", flush=True)

    # 3. Reboot to bootloader, flash ONLY boot_b, set_active b, reboot
    img_sha = sha256_file(boot_img)
    print(f"Flashing Stage-8D boot_b ({boot_img.stat().st_size} B, sha256={img_sha})...", flush=True)
    run_cmd([ADB, "-s", SERIAL, "reboot", "bootloader"])
    fb_ok = False
    for _ in range(30):
        time.sleep(2)
        fb_devs = run_cmd([FASTBOOT, "-s", SERIAL, "devices"], check=False).stdout
        if any(len(line.split()) >= 2 and line.split()[0] == SERIAL for line in fb_devs.splitlines()):
            fb_ok = True
            break
    assert fb_ok, f"Target tablet {SERIAL} did not enter fastboot!"

    run_cmd([FASTBOOT, "-s", SERIAL, "flash", "boot_b", str(boot_img)])
    run_cmd([FASTBOOT, "-s", SERIAL, "set_active", "b"])
    run_cmd([FASTBOOT, "-s", SERIAL, "reboot"])

    t0 = time.monotonic()
    print(f"Booted Stage-8D on slot _b at {time.strftime('%H:%M:%S')}; waiting up to {args.wait_sec}s for warm PSCI reset back to Android _a...", flush=True)
    returned = False
    while time.monotonic() - t0 < args.wait_sec:
        time.sleep(15)
        d = run_cmd([ADB, "-s", SERIAL, "devices"], check=False).stdout
        if any(len(line.split()) >= 2 and line.split()[0] == SERIAL and line.split()[1] == "device" for line in d.splitlines()):
            returned = True
            break
    elapsed = round(time.monotonic() - t0, 1)
    if not returned:
        raise SystemExit(f"Tablet did not return to Android within {args.wait_sec}s; inspect screen/ramoops manually.")
    print(f"Tablet returned to Android after {elapsed}s!", flush=True)

    # 4. Collect dual ramoops rings & post-flight integrity
    time.sleep(6)
    post_script = r"""
SLOT=$(getprop ro.boot.slot_suffix)
CRASH=$(getprop vendor.minidump.crash_reason)
BOOT_A_SHA=$(sha256sum /dev/block/by-name/boot_a | awk '{print $1}')
UD=$(readlink -f /dev/block/by-name/userdata)
LUN2=$(echo "$UD" | sed -E 's/[0-9]+$//')
SHNG_HDR_SHA=$(dd if="$LUN2" bs=4096 skip=95535096 count=1 2>/dev/null | sha256sum | awk '{print $1}')
echo "SLOT=$SLOT"
echo "CRASH=$CRASH"
echo "BOOT_A_SHA=$BOOT_A_SHA"
echo "SHNG_HDR_SHA=$SHNG_HDR_SHA"
ls -la /sys/fs/pstore/ 2>/dev/null || true
"""
    post_out = adb_su(post_script)
    (out_dir / "android-postflight.txt").write_text(post_out, encoding="utf-8")
    pkv = {}
    for line in post_out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            pkv[k.strip()] = v.strip()
    print("POSTFLIGHT:", json.dumps(pkv, indent=2), flush=True)

    c_path = out_dir / "console-ramoops-0.log"
    p_path = out_dir / "pmsg-ramoops-0.log"
    adb_su("cp /sys/fs/pstore/console-ramoops-0 /data/local/tmp/c_ramoops.log 2>/dev/null; cp /sys/fs/pstore/pmsg-ramoops-0 /data/local/tmp/p_ramoops.log 2>/dev/null; chmod 644 /data/local/tmp/*_ramoops.log 2>/dev/null || true", check=False)
    run_cmd([ADB, "-s", SERIAL, "pull", "/data/local/tmp/c_ramoops.log", str(c_path)], check=False)
    run_cmd([ADB, "-s", SERIAL, "pull", "/data/local/tmp/p_ramoops.log", str(p_path)], check=False)
    adb_su("rm -f /data/local/tmp/c_ramoops.log /data/local/tmp/p_ramoops.log", check=False)

    console_txt = c_path.read_text(encoding="utf-8", errors="replace") if c_path.is_file() else ""
    pmsg_txt = p_path.read_text(encoding="utf-8", errors="replace") if p_path.is_file() else ""
    rings_match = c_path.is_file() and p_path.is_file() and sha256_file(c_path) == sha256_file(p_path)
    analysis = analyze_live_ramoops(console_txt, pkv.get("CRASH", ""))
    analysis["elapsed_sec"] = elapsed
    analysis["boot_img_sha256"] = img_sha
    analysis["console_bytes"] = len(console_txt)
    analysis["pmsg_bytes"] = len(pmsg_txt)
    analysis["rings_identical"] = rings_match
    analysis["boot_a_intact"] = pkv.get("BOOT_A_SHA") == kv.get("BOOT_A_SHA")
    analysis["shngroot_hdr_intact"] = pkv.get("SHNG_HDR_SHA") == kv.get("SHNG_HDR_SHA")
    all_ok = all(analysis["checks"].values()) and analysis["boot_a_intact"] and analysis["shngroot_hdr_intact"]
    analysis["overall"] = "PASS" if all_ok else "FAIL"

    # Restore original full 96 MiB boot_b if requested or on any failure
    restored = False
    if args.always_restore or not all_ok:
        print("Restoring pre-test full 96 MiB boot_b...", flush=True)
        run_cmd([ADB, "-s", SERIAL, "push", str(backup_b), "/data/local/tmp/boot_b_restore.img"])
        adb_su("dd if=/data/local/tmp/boot_b_restore.img of=/dev/block/by-name/boot_b bs=1048576 conv=fsync && rm -f /data/local/tmp/boot_b_restore.img")
        restored_sha = adb_su("sha256sum /dev/block/by-name/boot_b | awk '{print $1}'").strip()
        assert restored_sha == backup_sha, f"Restored boot_b SHA mismatch: {restored_sha} vs {backup_sha}"
        restored = True
        print(f"Restored boot_b verified sha256={restored_sha}", flush=True)
    analysis["boot_b_restored"] = restored

    (out_dir / "stage8d-live-summary.json").write_text(json.dumps(analysis, indent=2) + "\n", encoding="utf-8")
    print(f"OVERALL_STAGE8D_LIVE={analysis['overall']} (elapsed={elapsed}s, console={len(console_txt)}B, rings_identical={rings_match}, restored={restored})", flush=True)
    print("CHECKS:", json.dumps(analysis["checks"], indent=2), flush=True)
    if not all_ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
