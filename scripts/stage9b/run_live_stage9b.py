import os
#!/usr/bin/env python3
"""
Stage-9B-2B live boot_b XNU arm64e XringMaliCsf KMD validation runner for violin (<device-serial>).
- Strictly flashes ONLY inactive boot_b (NEVER touches slot _a / LUN 2 GPT #1..#80 / userdata / SHNGROOT).
- Uses native adb.exe / fastboot.exe and passes multi-line root scripts via stdin (PRJ-061).
- Waits for violin_stage5_watchdog=150 clean XringMaliCsf prepareReboot() teardown and auto-fallback to Android _a.
- Captures dual-ring ramoops (console-ramoops-0 + pmsg-ramoops-0) and verifies all Stage-9B-2B hardware assertions.
- Retains verified Stage-9B-2B on boot_b if ALL checks pass (active slot stays _a Android 17);
  automatically restores Stage-8C v2 boot_b in finally if ANY check fails or an error occurs.
"""
import argparse
import hashlib
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time

SERIAL = "<device-serial>"
ROOT = pathlib.Path(os.environ.get("UNIXNU_WORKSPACE", ".")).resolve()
OUT_DIR = ROOT / "outputs" / "stage9-gpu-metal" / "stage9b2b-xnu-kmd"
STAGE9B_IMG = pathlib.Path(
    r"\\wsl.localhost\Ubuntu\opt\unixnu-out\stage9-gpu\stage9b2b-xnu-kmd\violin-stage9b-live-10g-warm-boot_b.img"
)
RESTORE_BOOT_B = ROOT / "outputs" / "stage8c-touch-highhz" / "live-unlock-v2" / "violin-stage8c-v2-boot_b.img"

STAGE9B_SUMMARY = pathlib.Path(
    r"\\wsl.localhost\Ubuntu\opt\unixnu-out\stage9-gpu\stage9b2b-xnu-kmd\stage9b-build-summary.json"
)
EXPECTED_BOOT_A_SHA = "ed207321139883dfcfae36a7f0b56ec2be8050ebef9984e0f38aa1c411a9ae91"
EXPECTED_SHNGROOT_4K_SHA = "0d7121e2d3e81c945a780f84762007e8cd91b4fc4a7581566f18513b5fbab809"
MAX_BOOT_B_BYTES = 96 * 1024 * 1024


def find_tool(name: str) -> str:
    for cand in [
        rf"C:\Users\<user>\AppData\Local\Android\Sdk\platform-tools\{name}.exe",
        rf"C:\platform-tools\{name}.exe",
    ]:
        if pathlib.Path(cand).exists():
            return cand
    p = shutil.which(f"{name}.exe") or shutil.which(name)
    if p:
        return p
    raise FileNotFoundError(f"Cannot locate {name}.exe")


ADB = find_tool("adb")
FASTBOOT = find_tool("fastboot")


def run_cmd(cmd, timeout=60, check=True, input_text=None):
    res = subprocess.run(
        cmd,
        input=input_text,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    out = res.stdout.strip()
    print(f"$ {' '.join(cmd)} -> rc={res.returncode}", flush=True)
    if out:
        for line in out.splitlines()[:35]:
            print(f"  {line}", flush=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"Command failed (rc={res.returncode}): {' '.join(cmd)}\n{out}")
    return res


def run_su(script: str, timeout=60, check=True):
    return run_cmd(
        [ADB, "-s", SERIAL, "shell", "su"],
        timeout=timeout,
        check=check,
        input_text=script.rstrip("\n") + "\nexit\n",
    )


def wait_adb(timeout_s=360):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            r = subprocess.run(
                [ADB, "-s", SERIAL, "get-state"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=10,
            )
            if r.returncode == 0 and r.stdout.strip() == "device":
                return True
        except subprocess.TimeoutExpired:
            pass
        time.sleep(2.5)
    return False


def wait_fastboot(timeout_s=60):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            r = subprocess.run(
                [FASTBOOT, "-s", SERIAL, "getvar", "current-slot"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=10,
            )
            if r.returncode == 0 and "current-slot" in r.stdout:
                return r.stdout.strip()
        except subprocess.TimeoutExpired:
            pass
        time.sleep(1.5)
    raise TimeoutError("Timed out waiting for fastboot")


def verify_shngroot_and_boot_a():
    sh = "\n".join([
        "BOOT_A=$(sha256sum /dev/block/by-name/boot_a | awk '{print $1}')",
        "UD=$(readlink -f /dev/block/by-name/userdata)",
        "DISK=$(echo \"$UD\" | sed -E 's/[0-9]+$//')",
        "SHNG=$(dd if=\"$DISK\" bs=4096 skip=95535096 count=1 status=none | sha256sum | awk '{print $1}')",
        "CRASH=$(getprop vendor.minidump.crash_reason)",
        "SLOT=$(getprop ro.boot.slot_suffix)",
        "echo \"BOOT_A_SHA=$BOOT_A\"",
        "echo \"SHNGROOT_4K_SHA=$SHNG\"",
        "echo \"CRASH=$CRASH\"",
        "echo \"SLOT=$SLOT\"",
    ])
    out = run_su(sh, timeout=60).stdout
    info = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            if k in ("BOOT_A_SHA", "SHNGROOT_4K_SHA", "CRASH", "SLOT"):
                info[k] = v.strip()
    assert info.get("BOOT_A_SHA") == EXPECTED_BOOT_A_SHA, f"boot_a mismatch!\n{out}"
    assert info.get("SHNGROOT_4K_SHA") == EXPECTED_SHNGROOT_4K_SHA, f"SHNGROOT mismatch!\n{out}"
    return info


def restore_stage8c_boot_b():
    print("\n=== Restoring Stage-8C v2 boot_b & Verifying Integrity ===", flush=True)
    if not wait_adb(timeout_s=240):
        raise RuntimeError("Device did not return to ADB for boot_b restore!")
    slot = run_cmd([ADB, "-s", SERIAL, "shell", "getprop", "ro.boot.slot_suffix"]).stdout.strip()
    print(f"ACTIVE_SLOT_FOR_RESTORE={slot}", flush=True)
    assert slot == "_a", f"Expected _a before restore, got {slot}"

    img_bytes = RESTORE_BOOT_B.read_bytes()
    img_sha = hashlib.sha256(img_bytes).hexdigest()
    img_len = len(img_bytes)
    run_cmd([ADB, "-s", SERIAL, "push", str(RESTORE_BOOT_B), "/data/local/tmp/boot_b_restore.img"], timeout=120)
    run_su(
        "dd if=/data/local/tmp/boot_b_restore.img of=/dev/block/by-name/boot_b bs=4096 && sync && rm -f /data/local/tmp/boot_b_restore.img",
        timeout=120,
    )
    chk = run_su(
        f"dd if=/dev/block/by-name/boot_b bs=4096 count={img_len // 4096} status=none | sha256sum",
        timeout=60,
    ).stdout
    assert img_sha in chk, f"Restored boot_b prefix hash mismatch! expected {img_sha}\n{chk}"
    verify_shngroot_and_boot_a()
    print(f"RESTORE_STAGE8C_BOOT_B_VERIFIED=OK (sha256={img_sha})", flush=True)


def evaluate_ramoops(text: str, crash_reason: str) -> dict:
    has_panic = any(
        tok in text
        for tok in ("Debugger message: panic", "panic(cpu", "You are hanging here", "initproc failed to start")
    )
    checks = {
        "no_panic": not has_panic,
        "crash_normal": crash_reason == "Normal",
        "smp_10": "online=10/10" in text,
        "display_ok": "[VIOLIN_LEGACY] PASS: NativeLegacyDisplay" in text and "[VIOLIN_FASTFB] PASS:" in text,
        "hid_ok": "[VIOLIN_HID] PASS: ViolinHidInput registered" in text,
        "memrepair_pass": "[XRING_MALI] MEMREPAIR PASS:" in text,
        "mcu_ready": (
            "[XRING_MALI] MCU_READY: gpu_id=0xd8300015" in text
            and "glb=0x30a0000(v3.10.0)" in text
        ),
        "hw_selftest_pass": (
            "[XRING_MALI] HW_SELFTEST PASS:" in text
            and "data=(0x56494f4c,0x494e3942,0x1337c0de,0x44444444)" in text
            and "sync=0xcafebabf" in text
            and "flt=0x0" in text
        ),
        "mali_registered_live": "[XRING_MALI] PASS: registered XringMaliCsf IOService + UserClient (hw_live=1)" in text,
        "hb5_mali_live": (
            "[VIOLIN_HB5] mali=(stg=7,rdy=1,live=1,id=0xd8300015,glb=0x30a0000,mr=1,st=1," in text
        ),
        "reboot_teardown_pass": (
            "[XRING_MALI] REBOOT_TEARDOWN PASS: mcu_st=0 sub_off=0 vdd_off=0" in text
        ),
        "wd4_mali_teardown": (
            "[XNU_STAGE5_WATCHDOG4] mali=(stg=9,rdy=0,live=1,id=0xd8300015,glb=0x30a0000,mr=1,st=1," in text
        ),
    }
    return checks


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--capture-only", action="store_true", help="Skip flashing; wait for Android _a and capture ramoops")
    ap.add_argument("--pre-boot-id", default="", help="Optional previous boot_id when using --capture-only")
    ap.add_argument("--wait-timeout", type=int, default=1500, help="Seconds to wait for 7x slot_b auto-fallback to Android _a")
    args = ap.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    assert STAGE9B_IMG.exists(), f"Missing {STAGE9B_IMG}"
    assert RESTORE_BOOT_B.exists(), f"Missing {RESTORE_BOOT_B}"

    img_size = STAGE9B_IMG.stat().st_size
    assert img_size <= MAX_BOOT_B_BYTES, f"Image too large for boot_b: {img_size}"

    tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="violin-stage9b-"))
    local_img = tmp_dir / "violin-stage9b-live-10g-warm-boot_b.img"
    shutil.copyfile(STAGE9B_IMG, local_img)
    img_sha = hashlib.sha256(local_img.read_bytes()).hexdigest()
    print(f"STAGE9B_IMG_SHA256={img_sha} bytes={img_size}", flush=True)
    if STAGE9B_SUMMARY.exists():
        expected_sha = json.loads(STAGE9B_SUMMARY.read_text(encoding="utf-8")).get("live_warm_boot_b_sha256", "")
        assert img_sha == expected_sha, f"SHA-256 mismatch vs build summary: {img_sha} != {expected_sha}"

    flashed = args.capture_only
    all_pass = False
    pre_boot_id = args.pre_boot_id
    if not args.capture_only:
        print("=== Pre-Flight Device & Slot Check ===", flush=True)
        assert wait_adb(timeout_s=30), "Device not online via ADB"
        pre_info = verify_shngroot_and_boot_a()
        assert pre_info.get("SLOT") == "_a", f"Refusing to start on non-_a slot: {pre_info}"
        pre_boot_id = run_cmd([ADB, "-s", SERIAL, "shell", "cat", "/proc/sys/kernel/random/boot_id"]).stdout.strip()
        print(f"PRE_BOOT_ID={pre_boot_id} PRE_INFO={pre_info}", flush=True)

    summary = {
        "serial": SERIAL,
        "image_sha256": img_sha,
        "image_bytes": img_size,
        "pre_boot_id": pre_boot_id,
    }

    try:
        t_boot = time.monotonic()
        if not args.capture_only:
            print("\n=== Rebooting to Fastboot & Flashing Stage-9B-2B to boot_b ===", flush=True)
            run_cmd([ADB, "-s", SERIAL, "reboot", "bootloader"], timeout=30)
            fb_slot = wait_fastboot(timeout_s=60)
            print(f"FASTBOOT_READY: {fb_slot}", flush=True)

            run_cmd([FASTBOOT, "-s", SERIAL, "flash", "boot_b", str(local_img)], timeout=120)
            flashed = True
            run_cmd([FASTBOOT, "-s", SERIAL, "set_active", "b"], timeout=30)
            run_cmd([FASTBOOT, "-s", SERIAL, "reboot"], timeout=30)
            t_boot = time.monotonic()
            print(
                "\n=== Booting Stage-9B-2B on slot _b (expect 7x ~166s auto-fallback to Android _a) ===",
                flush=True,
            )
            time.sleep(30)
        else:
            print(
                f"\n=== Capture-Only Mode: waiting up to {args.wait_timeout}s for Android _a ADB ===",
                flush=True,
            )

        assert wait_adb(timeout_s=args.wait_timeout), "Timed out waiting for Android _a after Stage-9B-2B live run!"
        time.sleep(4)
        elapsed_boot = round(time.monotonic() - t_boot, 1)
        post_boot_id = run_cmd([ADB, "-s", SERIAL, "shell", "cat", "/proc/sys/kernel/random/boot_id"]).stdout.strip()
        print(f"POST_BOOT_ID={post_boot_id} (elapsed={elapsed_boot}s)", flush=True)
        if pre_boot_id:
            assert post_boot_id != pre_boot_id, "boot_id did not change!"

        post_info = verify_shngroot_and_boot_a()
        print(f"POST_INFO={post_info}", flush=True)
        assert post_info.get("SLOT") == "_a", f"Expected _a after auto-fallback, got {post_info}"

        print("\n=== Capturing Dual-Ring ramoops ===", flush=True)
        c_exec = subprocess.run(
            [ADB, "-s", SERIAL, "exec-out", "su", "-c", "cat /sys/fs/pstore/console-ramoops-0"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )
        p_exec = subprocess.run(
            [ADB, "-s", SERIAL, "exec-out", "su", "-c", "cat /sys/fs/pstore/pmsg-ramoops-0"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )
        c_bytes = c_exec.stdout
        p_bytes = p_exec.stdout
        (OUT_DIR / "console-ramoops-0.log").write_bytes(c_bytes)
        (OUT_DIR / "pmsg-ramoops-0.log").write_bytes(p_bytes)
        c_sha = hashlib.sha256(c_bytes).hexdigest()
        p_sha = hashlib.sha256(p_bytes).hexdigest()
        print(f"CONSOLE_RAMOOPS: bytes={len(c_bytes)} sha256={c_sha}", flush=True)
        print(f"PMSG_RAMOOPS:    bytes={len(p_bytes)} sha256={p_sha}", flush=True)
        print(f"DUAL_RING_IDENTICAL={c_bytes == p_bytes}", flush=True)

        text = c_bytes.decode("utf-8", errors="replace")
        print("\n=== FILTERED KEY RAMOOPS LINES ===", flush=True)
        for line in text.splitlines():
            if any(
                k in line
                for k in (
                    "[XRING_MALI]",
                    "[VIOLIN_HB5]",
                    "[XNU_STAGE5_WATCHDOG",
                    "[XNU_VIOLIN_EXIT]",
                    "[VIOLIN_9B]",
                    "[VIOLIN_LEGACY] PASS:",
                    "[VIOLIN_FASTFB] PASS:",
                    "[VIOLIN_HID] PASS:",
                    "[VIOLIN_TOUCH]",
                    "[VIOLIN_DATA]",
                    "online=10/10",
                    "panic",
                    "Debugger message",
                )
            ):
                print(line, flush=True)

        checks = evaluate_ramoops(text, post_info.get("CRASH", ""))
        all_pass = all(checks.values())
        print(f"\nSTAGE9B_LIVE_CHECKS={checks}", flush=True)
        print(f"OVERALL_STAGE9B_LIVE={'PASS' if all_pass else 'FAIL'}", flush=True)

        summary.update({
            "post_boot_id": post_boot_id,
            "elapsed_s": elapsed_boot,
            "post_info": post_info,
            "console_ramoops_bytes": len(c_bytes),
            "console_ramoops_sha256": c_sha,
            "pmsg_ramoops_bytes": len(p_bytes),
            "pmsg_ramoops_sha256": p_sha,
            "dual_ring_identical": c_bytes == p_bytes,
            "checks": checks,
            "overall_pass": all_pass,
        })
    finally:
        if flashed and not all_pass:
            restore_stage8c_boot_b()
            summary["boot_b_state"] = "RESTORED_STAGE8C_V2"
        elif flashed and all_pass:
            chk = run_su(
                f"dd if=/dev/block/by-name/boot_b bs=4096 count={img_size // 4096} status=none | sha256sum",
                timeout=60,
            ).stdout
            assert img_sha in chk, f"Stage-9B-2B boot_b verification mismatch!\n{chk}"
            summary["boot_b_state"] = "RETAINED_STAGE9B2B_VERIFIED_ACTIVE_SLOT_A"
            print("BOOT_B_STATE=RETAINED_STAGE9B2B_VERIFIED_ACTIVE_SLOT_A", flush=True)
        shutil.rmtree(tmp_dir, ignore_errors=True)
        (OUT_DIR / "live-summary.json").write_text(
            json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )

    if not all_pass:
        sys.exit(1)


if __name__ == "__main__":
    main()
