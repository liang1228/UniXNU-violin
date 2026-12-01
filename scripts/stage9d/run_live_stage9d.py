#!/usr/bin/env python3
"""Safe unattended live boot_b validation runner for Stage-9C (EL0 Vulkan+Metal smoke) and
Stage-9D (full hardware Metal UI + BGRA8888 + wallpaper + TrollStore 2.1.1) on Xiaomi Pad 7S Pro
(violin / serial 0401481180981540).

Safety invariants:
  - Targets ONLY serial 0401481180981540 (refuses any other device).
  - Strictly uses native platform-tools adb.exe/fastboot.exe.
  - Never modifies Android slot _a, LUN 2 GPT, userdata, or SHNGROOT v2 (verifies ed207321... & 0d7121e2...).
  - Backs up full 96 MiB current boot_b with SHA-256 verification before flashing; auto-restores
    on failure (or when --always-restore is passed).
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
    t_matches = re.findall(
        r"ncpus=(\d+)[,\s]+on=(\d+)\)?\s+t=\((\d+),(\d+),(\d+),(\d+),(\d+),(\d+),(\d+),(\d+),(\d+),(\d+)\)",
        text,
    )
    if not t_matches:
        return None
    last_t = t_matches[-1]
    return {"ncpus": int(last_t[0]), "on": int(last_t[1]), "timers": [int(x) for x in last_t[2:12]]}


def analyze_live_ramoops(text: str, crash_reason: str, mode: str) -> dict:
    cpu_hb = parse_cpu_hb(text)
    has_panic = any(k in text for k in ("Debugger message: panic", "panic(cpu", "You are hanging here"))

    addon_m = re.search(
        r"\[VIOLIN_ADDON\] files=(\d+) wr=(\d+) ext=(\d+)/(-?\d+) fail=(\d+) wp_bg=(\d+)/(-?\d+) wp_fl=(\d+)/(-?\d+) ls=(-?\d+)",
        text,
    )
    appsync_m = re.search(
        r"\[VIOLIN_APPSYNC\] lib=(\d+)/(-?\d+) exec=(\d+)/(-?\d+) helper=(\d+)/(-?\d+) sb=(\d+)/(-?\d+) ts=(\d+)/(-?\d+)",
        text,
    )
    dpu_acks = re.findall(
        r"\[VIOLIN_DPU_FLIP\] ACK #(\d+) front=(0x[0-9a-fA-F]+) raw=(0x[0-9a-fA-F]+) rdma_irq=(0x[0-9a-fA-F]+)",
        text,
    )
    dpu_rdma_err_mask = 0
    for _, _, _, rdma in dpu_acks:
        dpu_rdma_err_mask |= int(rdma, 16) & 0xC0FF
    dpu_faults = [l for l in text.splitlines() if "[VIOLIN_DPU_FLIP]" in l and ("FAULT:" in l or "BLOCKED:" in l)]
    backboardd_exits = [l for l in text.splitlines() if "[VIOLIN_EXIT" in l and " name=backboardd " in l]
    sb_exits = [l for l in text.splitlines() if "[VIOLIN_EXIT" in l and " name=SpringBoard " in l]
    sbr_exits = [l for l in text.splitlines() if "[VIOLIN_EXIT" in l and " name=SBRendererService " in l]

    metal_lines = [l for l in text.splitlines() if "[VIOLIN_METAL" in l or "[XRING_MALI]" in l or "[VIOLIN_HB5]" in l]
    hb5_matches = re.findall(
        r"\[VIOLIN_HB5\].*mali=\(([^)]*)\)",
        text,
    )
    last_mali_hb = hb5_matches[-1] if hb5_matches else ""
    cli_m = re.search(r"cli=(\d+)", last_mali_hb)
    sub_m = re.search(r"sub=(\d+)", last_mali_hb)
    flt_m = re.search(r"flt=(\d+)", last_mali_hb)
    mali_cli = int(cli_m.group(1)) if cli_m else 0
    mali_sub = int(sub_m.group(1)) if sub_m else 0
    mali_flt = int(flt_m.group(1)) if flt_m else -1

    checks = {
        "ramoops_nonempty": len(text) > 10000,
        "crash_normal": crash_reason.strip() == "Normal",
        "no_panic": not has_panic,
        "addon_unpacked_clean": addon_m is not None and int(addon_m.group(1)) > 25 and int(addon_m.group(5)) == 0,
        "wallpaper_bg_mounted": addon_m is not None and int(addon_m.group(6)) == 5 and int(addon_m.group(7)) == 0,
        "wallpaper_fl_mounted": addon_m is not None and int(addon_m.group(8)) == 5 and int(addon_m.group(9)) == 0,
        "extensions_bindfs_mounted": (
            (addon_m is not None and int(addon_m.group(3)) == 5 and int(addon_m.group(4)) == 0)
            or "acc=1 ext=5/0" in text
        ),
        "appsync_all_five_mounted": (
            appsync_m is not None
            and all(int(appsync_m.group(k)) == 5 and int(appsync_m.group(k + 1)) == 0 for k in (1, 3, 5, 7, 9))
        ),
        "cryptex_os_mounted": "[VIOLIN_CRYPTEX] stage=5 status=0" in text,
        "dpu_flip_ready": "[VIOLIN_DPU_FLIP] READY " in text,
        "dpu_flip_acks_present": len(dpu_acks) > 0,
        "dpu_flip_no_fault_or_blocked": len(dpu_faults) == 0,
        "dpu_rdma_err_zero": dpu_rdma_err_mask == 0,
        "backboardd_zero_crashes": len(backboardd_exits) == 0,
        "springboard_zero_crashes": len(sb_exits) == 0,
        "smp_10_online": "online=10/10" in text,
        "all_10_cpus_active": cpu_hb is not None and cpu_hb["ncpus"] == 10 and cpu_hb["on"] == 10 and all(t > 0 for t in cpu_hb["timers"]),
        "mali_hw_live": "[XRING_MALI] PASS: registered XringMaliCsf + AGXAccelerator (hw_live=1" in text,
        "mali_hw_phase2_selftest_pass": "call=0xca119b03 fence64=0x100000001 flt=0x0" in text,
        "agx_accelerator_published": "[XRING_MALI] PASS: published AGXAccelerator" in text,
        "mali_zero_gpu_faults": mali_flt == 0,
        "watchdog_clean_exit": "[XNU_STAGE5_WATCHDOG8]" in text and "[XNU_VIOLIN_EXIT]" in text,
    }

    if mode == "stage9c":
        has_66f0 = ("66f0" in text.lower()) or bool(re.search(r"\bmk=\d+/26352\b", text))
        has_65f0 = ("65f0" in text.lower()) or bool(re.search(r"\bmk=\d+/26096\b", text)) or has_66f0
        checks["stage9c_metal_selftest_pass"] = ("M s0 c0 r0 i0" in text) and has_65f0
        checks["stage9c_frontend_checks_pass"] = (" F0" in text) and has_66f0
    elif mode == "stage9d":
        checks["stage9d_fb_bgra_patched"] = ("6e42" in text.lower()) or bool(re.search(r"\bmk=\d+/28226\b", text))
        checks["stage9d_device_published"] = ("6803" in text.lower()) or bool(re.search(r"\bmk=\d+/26627\b", text))
        checks["stage9d_gpu_clients_active"] = mali_cli > 0 and mali_sub > 1
        checks["stage9d_sbrenderer_zero_crashes"] = len(sbr_exits) == 0

    return {
        "mode": mode,
        "checks": checks,
        "cpu_hb": cpu_hb,
        "last_mali_hb": last_mali_hb,
        "mali_cli": mali_cli,
        "mali_sub": mali_sub,
        "mali_flt": mali_flt,
        "dpu_ack_count": len(dpu_acks),
        "dpu_rdma_err_mask": hex(dpu_rdma_err_mask),
        "backboardd_exits": backboardd_exits,
        "springboard_exits": sb_exits,
        "sbrenderer_exits": sbr_exits,
        "metal_lines_tail": metal_lines[-100:],
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mode", choices=("stage9c", "stage9d"), required=True)
    ap.add_argument("--boot-img", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--wait-sec", type=int, default=2000)
    ap.add_argument("--always-restore", action="store_true")
    args = ap.parse_args()

    assert Path(ADB).is_file() and Path(FASTBOOT).is_file()
    boot_img = Path(args.boot_img)
    assert boot_img.is_file() and boot_img.stat().st_size <= 100663296
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    devs = run_cmd([ADB, "-s", SERIAL, "devices", "-l"]).stdout
    online = [p[0] for l in devs.splitlines() for p in [l.split()] if len(p) >= 2 and p[1] == "device"]
    if SERIAL not in online:
        raise SystemExit(f"Target tablet {SERIAL} not online in ADB!\n{devs}")

    pre_script = r"""
SLOT=$(getprop ro.boot.slot_suffix)
CRASH=$(getprop vendor.minidump.crash_reason)
BOOT_A_SHA=$(sha256sum /dev/block/by-name/boot_a | awk '{print $1}')
BOOT_B_SHA=$(sha256sum /dev/block/by-name/boot_b | awk '{print $1}')
UD=$(readlink -f /dev/block/by-name/userdata)
LUN2=$(echo "$UD" | sed -E 's/[0-9]+$//')
SHNG_HDR_SHA=$(dd if="$LUN2" bs=4096 skip=95535096 count=1 2>/dev/null | sha256sum | awk '{print $1}')
echo "SLOT=$SLOT"
echo "CRASH=$CRASH"
echo "BOOT_A_SHA=$BOOT_A_SHA"
echo "BOOT_B_SHA=$BOOT_B_SHA"
echo "SHNG_HDR_SHA=$SHNG_HDR_SHA"
true
"""
    pre_out = adb_su(pre_script)
    (out_dir / "android-preflight.txt").write_text(pre_out, encoding="utf-8")
    kv = {k.strip(): v.strip() for l in pre_out.splitlines() if "=" in l for k, v in [l.split("=", 1)]}
    print("PREFLIGHT:", json.dumps(kv, indent=2), flush=True)
    assert kv.get("SLOT") == "_a", f"Refusing: Android must be on slot _a (got {kv.get('SLOT')!r})"
    assert kv.get("BOOT_A_SHA", "").startswith(EXPECTED_BOOT_A_PREFIX)
    assert kv.get("SHNG_HDR_SHA", "").startswith(EXPECTED_SHNGROOT_PREFIX)

    backup_b = out_dir / "boot_b_backup.img"
    adb_su("dd if=/dev/block/by-name/boot_b of=/data/local/tmp/boot_b_backup.img bs=1048576 && chmod 644 /data/local/tmp/boot_b_backup.img")
    run_cmd([ADB, "-s", SERIAL, "pull", "/data/local/tmp/boot_b_backup.img", str(backup_b)])
    adb_su("rm -f /data/local/tmp/boot_b_backup.img")
    backup_sha = sha256_file(backup_b)
    assert backup_sha == kv["BOOT_B_SHA"], f"boot_b backup SHA mismatch: {backup_sha} vs {kv['BOOT_B_SHA']}"
    print(f"Verified full boot_b backup -> {backup_b} (sha256={backup_sha})", flush=True)

    img_sha = sha256_file(boot_img)
    print(f"Flashing {args.mode.upper()} boot_b ({boot_img.stat().st_size} B, sha256={img_sha})...", flush=True)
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
    print(f"Booted {args.mode.upper()} on slot _b at {time.strftime('%H:%M:%S')}; waiting up to {args.wait_sec}s for warm PSCI reset back to Android _a...", flush=True)
    returned = False
    while time.monotonic() - t0 < args.wait_sec:
        time.sleep(15)
        d = run_cmd([ADB, "-s", SERIAL, "devices"], check=False).stdout
        if any(len(line.split()) >= 2 and line.split()[0] == SERIAL and line.split()[1] == "device" for line in d.splitlines()):
            returned = True
            break
    elapsed = round(time.monotonic() - t0, 1)
    if not returned:
        raise SystemExit(f"Tablet did not return to Android within {args.wait_sec}s!")
    print(f"Tablet returned to Android after {elapsed}s!", flush=True)

    time.sleep(6)
    post_out = adb_su(pre_script)
    (out_dir / "android-postflight.txt").write_text(post_out, encoding="utf-8")
    pkv = {k.strip(): v.strip() for l in post_out.splitlines() if "=" in l for k, v in [l.split("=", 1)]}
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
    analysis = analyze_live_ramoops(console_txt, pkv.get("CRASH", ""), args.mode)
    analysis["elapsed_sec"] = elapsed
    analysis["boot_img_sha256"] = img_sha
    analysis["console_bytes"] = len(console_txt)
    analysis["pmsg_bytes"] = len(pmsg_txt)
    analysis["rings_identical"] = rings_match
    analysis["boot_a_intact"] = pkv.get("BOOT_A_SHA") == kv.get("BOOT_A_SHA")
    analysis["shngroot_hdr_intact"] = pkv.get("SHNG_HDR_SHA") == kv.get("SHNG_HDR_SHA")
    all_ok = all(analysis["checks"].values()) and analysis["boot_a_intact"] and analysis["shngroot_hdr_intact"]
    analysis["overall"] = "PASS" if all_ok else "FAIL"

    restored = False
    if args.always_restore or not all_ok:
        print("Restoring pre-test full 96 MiB boot_b...", flush=True)
        run_cmd([ADB, "-s", SERIAL, "push", str(backup_b), "/data/local/tmp/boot_b_restore.img"])
        adb_su("dd if=/data/local/tmp/boot_b_restore.img of=/dev/block/by-name/boot_b bs=1048576 conv=fsync && rm -f /data/local/tmp/boot_b_restore.img")
        restored_sha = adb_su("sha256sum /dev/block/by-name/boot_b | awk '{print $1}'").strip()
        assert restored_sha == backup_sha
        restored = True
        print(f"Restored boot_b verified sha256={restored_sha}", flush=True)
    analysis["boot_b_restored"] = restored

    (out_dir / f"{args.mode}-live-summary.json").write_text(json.dumps(analysis, indent=2) + "\n", encoding="utf-8")
    print(f"OVERALL_{args.mode.upper()}_LIVE={analysis['overall']} (elapsed={elapsed}s, console={len(console_txt)}B, rings_identical={rings_match}, restored={restored})", flush=True)
    print("CHECKS:", json.dumps(analysis["checks"], indent=2), flush=True)
    print("METAL_LINES_TAIL:\n" + "\n".join(analysis["metal_lines_tail"][-40:]), flush=True)
    if not all_ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
