#!/usr/bin/env python3
"""
Build Stage-8F: iPadOS 27 Native Wallpaper (Dual-Layer PNG + Data-Protection Fix) +
AppSync 24A446 (Dynamic User Trust + On-Device Signer + BacklightMode) +
TrollStore 2.1.1 (Cleanly Re-Signed + Native arm64e trollstorehelper + Offline arm64e ldid),
on top of the full Stage-8E Unified baseline (DPU RCH9 Zero-Tear Double-Buffer, CA-Sync,
48 Staged Apps, 10-Core/1-Core SMP, XringCpuProfile, PMIC/RTC, Dual-FG/SC6601A, Hall, Mali CSF).
"""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tomllib

ARCHIVE_DIR = Path(__file__).resolve().parent
VIOLIN = Path(os.environ.get("UNIXNU_VIOLIN_DIR", str(ARCHIVE_DIR.parents[1])))
SOURCE_ROOT = VIOLIN.parent
UNIXNU = Path(os.environ.get("UNIXNU_DIR", str(SOURCE_ROOT / "UniXNU")))
COMMON = Path(os.environ.get("UNIXNU_COMMON_DIR", str(SOURCE_ROOT / "UniXNU-xring-o1-common")))
UEFI = Path(os.environ.get("UNIXNU_UEFI_DIR", str(SOURCE_ROOT / "uefi-violin")))
MKBOOTV4 = ARCHIVE_DIR.parent / "stage8a" / "mkbootv4.py"
UNIQUE_CHIP_ID = os.environ.get("VIOLIN_UNIQUE_CHIP_ID", "<device-serial>")

ORIG_TREE = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "violin/ipados-27.0.1-24A446/violin/tree"
STAGE7J = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage7j-qemu-launchd"
STAGE7K = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage7k-launchd-4g"
STAGE8B = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage8b-mem10g-shngdata"
STAGE8C = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage8c-touch-highhz"
STAGE8E = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage8e-unified"
STAGE9B = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage9-gpu/stage9b2b-xnu-kmd"
IPSW24 = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "ipsw/24A446"
ASSETS24 = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "macos26-assets-24A446"
OUT = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage8f-wallpaper-trollstore"

TOOLCHAIN = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "toolchain-arm64e"
CLT = TOOLCHAIN / "CommandLineTools/usr"
XCTC = TOOLCHAIN / "XcodeDefault.xctoolchain/usr"

DATA_16G_DBR = ASSETS24 / "data-24A446-16g-skipsetup.dbr"
DATA_16G_UUID = "984BC5BC-EEAE-4F31-A08C-B14E57FC3124"


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def run(cmd, env=None, cwd=None, log_path=None):
    print(f"+ {' '.join(map(str, cmd))}", flush=True)
    if log_path:
        with open(log_path, "w") as lf:
            r = subprocess.run([str(c) for c in cmd], env=env, cwd=cwd, stdout=lf, stderr=subprocess.STDOUT)
        if r.returncode != 0:
            tail = Path(log_path).read_text(errors="replace")[-4000:]
            raise SystemExit(f"Command failed rc={r.returncode}; tail of {log_path}:\n{tail}")
    else:
        subprocess.run([str(c) for c in cmd], env=env, cwd=cwd, check=True)


def linux_env(tree: Path) -> dict:
    fakeroot = tree / ".cache/fakeroot"
    env = dict(os.environ)
    env.update({
        "PYTHONDONTWRITEBYTECODE": "1",
        "LC_ALL": "C",
        "ZERO_AR_DATE": "1",
        "UNIXNU_TOOLCHAIN": str(TOOLCHAIN),
        "CLT_PREFIX": str(CLT),
        "XCTOOLCHAIN_PREFIX": str(XCTC),
        "XNU_TOOLCHAIN_BIN": f"{CLT / 'bin'} {XCTC / 'bin'}",
        "UNIXNU_SDKROOT": str(fakeroot),
        "UNIXNU_SDK_VERSION": "27.0",
        "UNIXNU_IOS_VERSION": "27.0",
        "UNIXNU_XNU_ARCH": "arm64e",
        "UNIXNU_XNU_TARGET": "ios",
        "UNIXNU_PLATFORM_PATH": str(fakeroot / "Platforms/iPhoneOS.platform"),
        "CROSS_CLANG": str(TOOLCHAIN / "llvm/bin/clang"),
        "DARWIN_TRIPLE": "arm64e-apple-ios27.0",
        "CROSS_EXTRA_FLAGS": "-mllvm -disable-atexit-based-global-dtor-lowering",
        "CCC_OVERRIDE_OPTIONS": "# +-Wno-missing-designated-field-initializers +-Wno-unused-but-set-global",
        "PATH": f"{CLT / 'bin'}:{TOOLCHAIN / 'bin'}:{tree / 'scripts/linux'}:/opt/unixnu-linux/bin:{os.environ.get('PATH', '')}",
    })
    return env


def deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def inject_stage8f_adt_identity(merged: dict) -> dict:
    adt = merged.setdefault("adt", {})
    defaults_u32 = adt.setdefault("defaults", {}).setdefault("u32", {})
    defaults_u32["kern.maxvnodes"] = 32768
    chosen_u32 = adt.setdefault("chosen", {}).setdefault("u32", {})
    chosen_u32["display-scale"] = 2
    chosen_u32["display-rotation"] = 0
    adt["product"] = {
        "string": {
            "product-name": "iPad Pro (13-inch) (M4)",
            "product-description": "iPad Pro (13-inch) (M4)",
            "artwork-device-idiom": "pad",
            "artwork-display-gamut": "sRGB",
            "compatible-device-fallback": "iPad17,3",
        },
        "u32": {
            "artwork-device-subtype": 2732,
            "artwork-scale-factor": 2,
            "thin-bezel": 1,
        },
    }
    adt["buttons"] = {
        "string": {
            "compatible": "buttons",
            "device_type": "buttons",
        },
        "strings": {
            "button-names": ["hold", "voldown", "volup"],
        },
        "u32": {
            "home-button-type": 2,
        },
    }
    return merged


def splice_uefi(prefix_bin: Path, fat_lz4: Path, out_bin: Path) -> None:
    uefi_bytes = prefix_bin.read_bytes()
    prefix_len = 4096 + 4194304
    assert len(uefi_bytes) >= prefix_len, f"UEFI prefix too small: {prefix_bin}"
    img = bytearray(uefi_bytes[:prefix_len])
    lz4_payload = fat_lz4.read_bytes()
    uncomp_size = struct.unpack_from("<Q", lz4_payload, 6)[0]
    pad = (-len(lz4_payload)) % 512
    stored = lz4_payload + (b"\x00" * pad)
    trailer = struct.pack("<8sQQQ", b"VNPDISK2", len(stored), uncomp_size, 0)
    img += trailer + stored
    aligned_total = ((len(img) + 0xFFFF) // 0x10000) * 0x10000
    struct.pack_into("<Q", img, 0x10, aligned_total)
    out_bin.write_bytes(bytes(img))


def run_appsync_host_tdd(tdd_dir: Path, xnu_work: Path, host_env: dict) -> None:
    """Run upstream test-trust.c + TrollStore platform-exemption check + MachOTests under ASan+UBSan."""
    # 1. Host C11 ASan+UBSan test for appsync_trust.inc (provide BSD strnstr shim via -include)
    strnstr_h = tdd_dir / "linux_strnstr_shim.h"
    strnstr_h.write_text(
        '#include <stddef.h>\n'
        '#include <string.h>\n'
        'static inline const char *strnstr(const char *hay, const char *needle, size_t len) {\n'
        '    size_t nlen = strlen(needle);\n'
        '    if (nlen == 0) return hay;\n'
        '    for (size_t i = 0; i + nlen <= len && hay[i]; ++i) {\n'
        '        if (memcmp(hay + i, needle, nlen) == 0) return hay + i;\n'
        '    }\n'
        '    return NULL;\n'
        '}\n'
    )
    bin_p = tdd_dir / "test_upstream_appsync_trust"
    run([
        "gcc", "-std=c11", "-O1", "-g", "-Wall", "-Wextra", "-Werror",
        "-fsanitize=address,undefined", "-pthread",
        "-include", strnstr_h,
        f"-I{xnu_work / 'bsd/kern'}",
        UNIXNU / "scripts/appsync/test-trust.c", "-o", bin_p,
    ], env=host_env)
    run([bin_p], env=host_env)

    # 1b. Verify Stage-8F appsync_is_user_code TrollStore platform-binary exemption
    ex_c = tdd_dir / "test_stage8f_ts_exemption.c"
    ex_c.write_text(
        '#include <assert.h>\n'
        '#include <stdbool.h>\n'
        '#include <stdint.h>\n'
        '#include <stdio.h>\n'
        '#include <string.h>\n'
        'typedef int kern_return_t;\n'
        'enum { KERN_SUCCESS, KERN_FAILURE, KERN_NOT_SUPPORTED, KERN_INVALID_ARGUMENT, KERN_RESOURCE_SHORTAGE };\n'
        'enum { kTCReturnSuccess, kTCReturnNotFound, kTCReturnFailure, kTCQueryTypeAll = 0, kTCTypeEngineering = 1 };\n'
        '#define CONFIG_SPTM 1\n'
        'static uint32_t g_appsync = 1;\n'
        'static void PE_parse_boot_argn(const char *a, void *o, size_t s) { (void)a; memcpy(o, &g_appsync, s); }\n'
        '#include "appsync_trust.inc"\n'
        'int main(void) {\n'
        '    assert(appsync_is_user_code("/private/var/containers/Bundle/Application/UUID/User.app/User") == true);\n'
        '    assert(appsync_is_user_code("/private/var/containers/Bundle/Application/UUID/TrollStore.app/TrollStore") == false);\n'
        '    assert(appsync_is_user_code("/Applications/TrollStore.app/TrollStore") == false);\n'
        '    assert(appsync_is_user_code("/System/Library/CoreServices/SpringBoard.app/SpringBoard") == false);\n'
        '    g_appsync = 0;\n'
        '    assert(appsync_is_user_code("/private/var/containers/Bundle/Application/UUID/User.app/User") == false);\n'
        '    puts("PASS: Stage-8F appsync_is_user_code TrollStore exemption");\n'
        '    return 0;\n'
        '}\n'
    )
    ex_bin = tdd_dir / "test_stage8f_ts_exemption"
    run([
        "gcc", "-std=c11", "-O1", "-g", "-Wall", "-Wextra", "-Werror", "-Wno-unused-parameter",
        "-fsanitize=address,undefined",
        "-include", strnstr_h,
        f"-I{xnu_work / 'bsd/kern'}",
        ex_c, "-o", ex_bin,
    ], env=host_env)
    run([ex_bin], env=host_env)

    # 2. Upstream MachOTests unittest
    run([
        sys.executable, "-B", "-m", "unittest", "-v",
        "test.MachOTests",
    ], env=dict(host_env, PYTHONPATH=str(UNIXNU / "scripts/appsync")))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package-only", action="store_true")
    parser.add_argument("--skip-driver-tdd", action="store_true")
    args = parser.parse_args()

    addon_bin = OUT / "kernel-stage8f.gpuaddon"
    tc_bundle = OUT / "trustcache-stage8f.bundle"
    assert addon_bin.is_file(), f"Missing Stage-8F NGPUADD2 addon (run Step 3 first): {addon_bin}"
    assert tc_bundle.is_file(), f"Missing Stage-8F trustcache bundle (run Step 3 first): {tc_bundle}"
    assert DATA_16G_DBR.is_file(), f"Missing 16 GiB Data seed: {DATA_16G_DBR}"

    uefi_4g_qemu = STAGE8B / "violin-uefi-4g-qemu.bin"
    uefi_10g_qemu = STAGE8B / "violin-uefi-10g-qemu.bin"
    uefi_10g_live = STAGE8B / "violin-uefi-10g-live.bin"
    qemu_4g_dtb = STAGE7K / "violin-stage7k-qemu-4g.dtb"
    qemu_10g_dtb = STAGE8B / "violin-stage8b-qemu-10g.dtb"
    for p in (uefi_4g_qemu, uefi_10g_qemu, uefi_10g_live, qemu_4g_dtb, qemu_10g_dtb):
        assert p.is_file(), f"Missing base artifact: {p}"

    # Verify Stage-8E driver archives are present (zero modifications to drivers in Stage-8F)
    stage8e_a = STAGE8E / "libStage8EStorage.a"
    drv8e_a = STAGE8E / "libXringStage8EDrivers.a"
    disp_a = STAGE8E / "native-legacy-display/libNativeLegacyDisplay.late.a"
    bl_a = STAGE8E / "xring-backlight/libXringBacklight.a"
    hid_a = STAGE8E / "violin-hid-input/libViolinHidInput.late.a"
    gop_a = STAGE8C / "violin-gop-presenter/libViolinGopPresenter.a"
    touch_a = STAGE8C / "libViolinTouch.a"
    mali_a = STAGE9B / "libXringMaliCsf.a"
    ufs_a = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage6-build/libXringUfs.a"
    for p in (stage8e_a, drv8e_a, disp_a, bl_a, hid_a, gop_a, touch_a, mali_a, ufs_a):
        assert p.is_file(), f"Missing Stage-8E verified driver archive: {p}"

    OUT.mkdir(parents=True, exist_ok=True)
    tdd_dir = OUT / "tdd"
    tdd_dir.mkdir(parents=True, exist_ok=True)
    tree = STAGE7J / "tree"
    xnu_work = tree / ".cache/xnu-work"
    env = linux_env(tree)
    host_env = dict(os.environ)
    host_env["PATH"] = "/usr/bin:/bin"
    obj_base = tree / "build/xnu/ios-obj/DEVELOPMENT_ARM64_BCM2837"
    sealed_macho = OUT / "kernel-stage8f-sealed.macho"

    if args.package_only:
        assert sealed_macho.is_file(), f"Missing sealed kernel: {sealed_macho}"
        p2_log = (OUT / "prelink-pass2.log").read_text().strip()
        print(f"[--package-only] Reusing {sealed_macho}", flush=True)
    else:
        # 1. Apply Stage-8F XNU hooks first so appsync_trust.inc is written into xnu-work
        run(["python3", "-B", ARCHIVE_DIR / "apply_stage8f_xnu_hooks.py"])

        # 2. Run Stage-8F AppSync Host ASan+UBSan TDD + MachOTests
        run_appsync_host_tdd(tdd_dir, xnu_work, host_env)

        if not args.skip_driver_tdd:
            pmic_dir = COMMON / "drivers/XringPmic"
            batt_dir = COMMON / "drivers/XringBattery"
            pogo_dir = COMMON / "drivers/XringPogo"
            cpu_prof_dir = COMMON / "drivers/XringCpuProfile"
            dwc3_dir = COMMON / "drivers/XringDwc3"
            for name, inc_dir, src_file in (
                ("test_xring_cpu_profile_core", cpu_prof_dir, cpu_prof_dir / "test_xring_cpu_profile_core.c"),
                ("test_xring_dwc3_core", dwc3_dir, dwc3_dir / "test_xring_dwc3_core.c"),
                ("test_dpu_flip", VIOLIN / "drivers/ViolinGopProbe", ARCHIVE_DIR.parent / "stage9c/test_dpu_flip.c"),
                ("test_xring_pmic_core", pmic_dir, pmic_dir / "test_xring_pmic_core.c"),
                ("test_xring_battery_core", batt_dir, batt_dir / "test_xring_battery_core.c"),
                ("test_nanosic_core", pogo_dir, pogo_dir / "test_nanosic_core.c"),
            ):
                bin_p = tdd_dir / name
                run([
                    "gcc", "-std=c11", "-O2", "-g", "-Wall", "-Wextra", "-Werror",
                    "-fsanitize=address,undefined", f"-I{inc_dir}", str(src_file), "-o", bin_p,
                ], env=host_env)
                run([bin_p], env=host_env)

        # 3. Rebuild touched XNU BSD objects & link native kernel
        extra_archives = " ".join([
            f"-Wl,-force_load,{stage8e_a}",
            f"-Wl,-force_load,{ufs_a}",
            f"-Wl,-force_load,{disp_a}",
            f"-Wl,-force_load,{gop_a}",
            f"-Wl,-force_load,{bl_a}",
            f"-Wl,-force_load,{hid_a}",
            f"-Wl,-force_load,{touch_a}",
            f"-Wl,-force_load,{mali_a}",
            f"-Wl,-force_load,{drv8e_a}",
        ])
        xnu_env = dict(env)
        xnu_env.update({
            "JOBS": "12",
            "UNIXNU_XNU_TAG": "xnu-12377.121.6",
            "UNIXNU_XNU_COMMIT": "ac9718fb1af618d5ce8678d0dc6e8a58f252216f",
            "UNIXNU_XNU_DARWIN": "25.5.0",
            "UNIXNU_XNU_VERSION": "12377.121.6",
            "UNIXNU_LIBPLATFORM_TAG": "libplatform-375.120.2",
            "UNIXNU_LIBDISPATCH_TAG": "libdispatch-1542.100.32",
            "UNIXNU_AVAILABILITYVERSIONS_TAG": "AvailabilityVersions-157.2",
            "UNIXNU_DRIVERKIT_TAG": "xnu-12377.121.6",
            "UNIXNU_TRUSTCACHE_TAG": "xnu-8796.101.5",
            "UNIXNU_PATCH_LIST": "already-applied",
            "UNIXNU_GENERATED_DIR": str(tree / "build/generated"),
            "XNU_BUILD_ARCHIVES": "1",
            "XNU_KERNEL_CHAINED_FIXUPS": "1",
            "XNU_CRYPTO_BOOTSTRAP": "source",
            "XNU_SOURCE_CORECRYPTO14": "1",
            "XNU_SOURCE_PTHREAD": "1",
            "XNU_ARM_DT_PLATFORM": "1",
            "XNU_ARMCPU": "1",
            "XNU_NATIVE_ARCH_TIMER": "1",
            "XNU_NATIVE_PAN": "1",
            "XNU_SOURCE_MOCKFS": "1",
            "XNU_DT_PANIC_REGION": "1",
            "XNU_BOOT_PROGRESS": "0",
            "XNU_ARMVIRT_PLATFORM": "0",
            "XNU_NATIVE_LEGACY_DISPLAY": "0",
            "XNU_TRUST_CACHE_RUNTIME": "1",
            "XNU_NATIVE_CS_HASH_CACHE": "1",
            "XNU_SOURCE_STORAGE": "1",
            "XNU_NATIVE_RAM_BLOCK": "1",
            "XNU_OWNER_ROOT_AUDIT": "1",
            "XNU_OWNER_ROOT_TRUST": "1",
            "XNU_OWNER_CACHE_MOUNT": "1",
            "XNU_OWNER_UNION_SYSTEMOS": "1",
            "XNU_OWNER_BOOT_MANIFEST": "1",
            "XNU_OWNER_CACHE_STARTUP": "1",
            "XNU_OWNER_DATA_MOUNT": "1",
            "XNU_OWNER_ROOT_VOLUME_UUID": "2F8E6EED-68D5-4261-B8A3-12571BAA2DD4",
            "XNU_OWNER_CACHE_VOLUME_UUID": "F914C62A-AD00-47C6-8281-5746291C339A",
            "XNU_OWNER_DATA_VOLUME_UUID": DATA_16G_UUID,
            "XNU_EXTRA_LD_ARCHIVES": extra_archives,
        })

        native_kernel = obj_base / "mach.development.bcm2837.unstripped.noctf"
        for rel in [
            "bsd/DEVELOPMENT/kpi_vfs.o",
            "bsd/DEVELOPMENT/bind_vfsops.o",
            "bsd/DEVELOPMENT/kern_trustcache.o",
            "bsd/DEVELOPMENT/ubc_subr.o",
            "bsd/DEVELOPMENT/kern_exec.o",
            "bsd/DEVELOPMENT/kern_exit.o",
            "bsd/DEVELOPMENT/kern_sig.o",
            "bsd/DEVELOPMENT/bsd_init.o",
            "mach.development.bcm2837.unstripped.noctf",
            "mach.development.bcm2837.unstripped",
            "mach.development.bcm2837",
        ]:
            (obj_base / rel).unlink(missing_ok=True)

        run(["bash", tree / "scripts/build-xnu-4k-baseline.sh"], env=xnu_env, cwd=tree, log_path=OUT / "xnu-stage8f-link.log")
        assert native_kernel.is_file()

        assym_txt = (obj_base / "osfmk/DEVELOPMENT/assym.s").read_text()
        assert "#define BOOTSTRAP_TABLE_BYTES 139264" in assym_txt

        nm_out = subprocess.check_output(["llvm-nm", str(native_kernel)], env=env, text=True)
        for sym in (
            " _appsync_trust_user_code\n",
            " _appsync_is_user_code\n",
            " _native_ram_block_gpu_addon\n",
            " _native_gpu_addon5_stage\n",
            " _violin_as_lib_stage\n",
            " _violin_as_ts_stage\n",
            " _violin_dpu_flip_required\n",
            " _xring_cpu_profile_start\n",
            " _xring_pmic_start\n",
            " _xring_battery_start\n",
            " _xring_mali_csf_start\n",
        ):
            assert sym in nm_out, f"Missing expected symbol in linked kernel: {sym.strip()}"
        print("VERIFIED linked kernel Stage-8F symbols (appsync + gpu_addon + wallpaper + all Stage-8E drivers)", flush=True)

        # 4. 2-pass 30-kext MH_FILESET prelink (0 extra stubs) + cpusubtype align + FIPS HMAC seal
        kc_path = IPSW24 / "kernelcache.decompressed"
        ref_kc = ORIG_TREE / "build/xnu/fileset-reference/mach.release.bcm2837.unstripped.noctf"
        roots = [
            "com.apple.AppleFSCompression.AppleFSCompressionTypeZlib",
            "com.apple.driver.AppleARMPlatform",
            "com.apple.driver.AppleARMWatchdogTimer",
            "com.apple.driver.AppleAudioClockLibs",
            "com.apple.driver.AppleEffaceableStorage",
            "com.apple.driver.AppleIISController",
            "com.apple.driver.AppleM2ScalerCSCDriver",
            "com.apple.driver.AppleMobileFileIntegrity",
            "com.apple.driver.ApplePMGR",
            "com.apple.driver.IODARTFamily",
            "com.apple.filesystems.apfs",
            "com.apple.iokit.CoreAnalyticsFamily",
            "com.apple.iokit.IOAVFamily",
            "com.apple.iokit.IOAudio2Family",
            "com.apple.iokit.IOCECFamily",
            "com.apple.iokit.IOCryptoAcceleratorFamily",
            "com.apple.iokit.IOHDCPFamily",
            "com.apple.iokit.IOHIDEventDriver",
            "com.apple.iokit.IOHIDFamily",
            "com.apple.iokit.IOMobileGraphicsFamily",
            "com.apple.iokit.IOReportFamily",
            "com.apple.iokit.IOSlowAdaptiveClockingFamily",
            "com.apple.iokit.IOStorageFamily",
            "com.apple.iokit.IOSurface",
            "com.apple.kec.Libm",
            "com.apple.kec.corecrypto",
            "com.apple.kext.AppleMatch",
            "com.apple.kext.CoreTrust",
            "com.apple.security.AppleImage4",
            "com.apple.security.sandbox",
        ]
        emit = UNIXNU / "kits/XnuPrelink/emit_prelink.py"
        enrich = VIOLIN / "scripts/enrich-fileset-map.py"
        p1_macho = OUT / "kernel-stage8f-pass1.macho"
        p1_map = OUT / "kernel-stage8f-pass1.map.json"
        enr_map = OUT / "kernel-stage8f-enriched.map.json"
        audit_json = OUT / "kernel-stage8f-audit.json"
        p2_macho = OUT / "kernel-stage8f-30.macho"

        base_prelink = [
            "python3", "-B", emit,
            "--kernel", native_kernel,
            "--prelinked", kc_path,
            "--fileset-reference", ref_kc,
            "--slide=-0x1000000",
            "--early-security-init", "com.apple.driver.AppleMobileFileIntegrity=0xfffffe00092551ac",
            "--allow-missing",
        ]
        for r in roots:
            base_prelink += ["--root", r]

        for stale in (
            p1_macho, p1_map, p1_macho.with_suffix(".json"),
            p2_macho, p2_macho.with_suffix(".map.json"), p2_macho.with_suffix(".json"),
            enr_map, sealed_macho,
        ):
            stale.unlink(missing_ok=True)

        run(base_prelink + ["--output", p1_macho], env=env, log_path=OUT / "prelink-pass1.log")
        run([
            "python3", "-B", enrich,
            "--unixnu", UNIXNU,
            "--prelinked", kc_path,
            "--reference", ref_kc,
            "--native", native_kernel,
            "--in-map", p1_map,
            "--out-map", enr_map,
            "--audit-out", audit_json,
        ], env=env, log_path=OUT / "enrich.log")
        run(base_prelink + ["--fileset-map", enr_map, "--output", p2_macho], env=env, log_path=OUT / "prelink-pass2.log")
        p2_log = (OUT / "prelink-pass2.log").read_text().strip()
        print(p2_log, flush=True)
        assert "0 extra stubs" in p2_log or "extra stubs" not in p2_log or "stubs=0" in p2_log or "missing=0" in p2_log

        data = bytearray(p2_macho.read_bytes())
        outer_sub = struct.unpack_from("<I", data, 8)[0]
        assert outer_sub == 0xC0000002
        ncmds = struct.unpack_from("<I", data, 16)[0]
        pos = 32
        aligned = False
        for _ in range(ncmds):
            cmd, cmdsz = struct.unpack_from("<2I", data, pos)
            if cmd == 0x80000035:
                foff = struct.unpack_from("<Q", data, pos + 16)[0]
                stroff = struct.unpack_from("<I", data, pos + 24)[0]
                end = data.index(b"\0", pos + stroff)
                if data[pos + stroff:end].decode() == "com.apple.kernel":
                    struct.pack_into("<I", data, foff + 8, outer_sub)
                    aligned = True
                    break
            pos += cmdsz
        assert aligned
        sealed_macho.write_bytes(bytes(data))
        run(["python3", "-B", UNIXNU / "scripts/seal-source-crypto-kernel.py", sealed_macho], env=env)
        print(f"Sealed Stage-8F kernel -> {sealed_macho} ({sealed_macho.stat().st_size} B, sha256={sha256_file(sealed_macho)[:16]}..)", flush=True)

    # 5. Generate ALL 3 Stage-8F ADTs with addon=True (so DarwinBoot loads GpuAddon in BOTH QEMU & Live!)
    sys.path.insert(0, str(UNIXNU / "scripts"))
    from unixnu import devicetree as dtmod

    os_prof = tomllib.loads((UNIXNU / "profiles/os/ipados-27.0.1-24A446/profile.toml").read_text())
    board_cfg = tomllib.loads((VIOLIN / "board.toml").read_text())

    def gen_adt(dtb_path: Path, out_adt: Path, dram_sz: str, owned_sz: str, psci: str, label: str, extra_toks=()):
        merged = inject_stage8f_adt_identity(deep_merge(os_prof, board_cfg))
        merged.setdefault("payload", {}).setdefault("adt", {})
        merged["payload"]["dram_size"] = dram_sz
        merged["payload"]["adt"]["owned_memory_size"] = owned_sz
        merged["payload"]["adt"]["psci_method"] = psci
        merged["payload"]["adt"]["packed_data_ramdisk"] = True
        merged["payload"]["adt"]["persistent_data"] = True
        merged["payload"]["adt"]["root_match_volume_uuid"] = "2F8E6EED-68D5-4261-B8A3-12571BAA2DD4"
        blob = dtmod.generate(dtb_path, merged, unique_chip_id=UNIQUE_CHIP_ID, data=True, trust=True, addon=True)
        for tok in (b"PackedRAMDisk\0", b"TrustCache\0", b"GpuAddon\0", b"kern.maxvnodes\0", *extra_toks):
            assert tok in blob, f"{label} ADT missing token {tok!r}"
        assert b"ephemeral-storage\0" not in blob
        out_adt.write_bytes(blob)
        print(f"Generated Stage-8F {label} ADT ({len(blob)} B, GpuAddon=yes, sha256={sha256_file(out_adt)[:16]}..)", flush=True)
        return out_adt

    qemu_4g_adt = gen_adt(qemu_4g_dtb, OUT / "violin-stage8f-qemu-4g.adt", "0x100000000", "0xD0000000", "hvc", "qemu-4g")
    qemu_10g_adt = gen_adt(qemu_10g_dtb, OUT / "violin-stage8f-qemu-10g.adt", "0x280000000", "0x200000000", "hvc", "qemu-10g")

    live_dts_txt = (VIOLIN / "dts/violin.dts").read_text().replace(
        "reg = <0x1 0x0 0x0 0x80000000>;",
        "reg = <0x1 0x0 0x2 0x80000000>;",
    )
    assert "reg = <0x1 0x0 0x2 0x80000000>;" in live_dts_txt
    live_dts = OUT / "violin-stage8f-live-10g.dts"
    live_dtb = OUT / "violin-stage8f-live-10g.dtb"
    live_dts.write_text(live_dts_txt)
    run(["dtc", "-I", "dts", "-O", "dtb", "-i", str(COMMON / "dts"), "-o", str(live_dtb), str(live_dts)])
    live_adt = gen_adt(
        live_dtb, OUT / "violin-stage8f-live-10g.adt", "0x280000000", "0x200000000", "smc", "live-10g",
        extra_toks=(b"spmi\0", b"i2c6\0", b"i2c9\0", b"i2c10\0", b"i2c12\0", b"i2c20\0", b"dwc3\0"),
    )

    # 6. Package 4 bootable artifacts (3 QEMU gates + 10-core live warm boot_b)
    qemu_common = (
        "serial=3 debug=0x10a -enable_kprintf_spam -no_slto_panic wdt=-1 "
        "-apfs_shared_datavolume owner-dataprotect=1 validation_disables=0x11040 "
        "use_contiguous_hint=0 kt_fixed_zones=120 armcpu-self-ipi=1 "
        "violin_ramoops=1 violin_qemu=1 violin_stage5_smp=1 "
        "violin-gop-presenter=1 offline-legacy-gop=1 offline-legacy-pm=1 offline-legacy-phase=4 "
        "offline-legacy-register=1 offline-legacy-validate=1 offline-legacy-transfer=1 "
        "offline-legacy-retire=1 offline-legacy-cpu-present=1 early-retire=1 "
        "vsync=120 vsync-fixed=1 violin-dpu-flip=1 violin-hid=1 violin-hid-selftest=1 "
        "violin-btn-selftest=1 violin-touch=0 xring-cpu-prof=1 xring-pmic=1 xring-batt=1 "
        "xring-hall=1 xring-dwc3=1 xring-mali=1 xring-mali-selftest=1 violin-ca-sync=1 "
        "aks=1 aks-sls=3 stage7j-virtio=1 no-lc=1 "
        "violin-ram-overlay=1 violin-data-cap-mb=512 data-reset=1 violin-policy=1 violin-lite=1 "
        "gpu-addon=1 appsync=1"
    )
    qemu_4g_args = qemu_common + " cpus=10 smp=1 violin_stage5_watchdog=0"
    qemu_10g_args = qemu_common + " cpus=10 smp=1 violin_stage5_watchdog=120"
    qemu_1cpu_args = qemu_common + " cpus=1 smp=0 violin_stage5_watchdog=180"
    for label, a in (("qemu-4g", qemu_4g_args), ("qemu-10g", qemu_10g_args), ("qemu-1cpu", qemu_1cpu_args)):
        assert len(a) < 950, f"{label} boot-args too long: {len(a)}"

    def pkg_qemu(fat_name: str, bin_name: str, prefix: Path, adt: Path, bargs: str, title: str) -> Path:
        fat_p = OUT / fat_name
        run([
            "python3", "-B", UEFI / "Tools/Stage3Payload/build-stage3-payload.py",
            "--kernel", sealed_macho,
            "--adt", adt,
            "--trustcache", tc_bundle,
            "--gpu-addon", addon_bin,
            "--initrd", DATA_16G_DBR,
            "--initrd-name", DATA_16G_DBR.name,
            "--out", fat_p,
            "--args", bargs,
            "--title", title,
            "--timeout", "1",
            "--lz4",
        ])
        out_b = OUT / bin_name
        splice_uefi(prefix, Path(str(fat_p) + ".lz4"), out_b)
        return out_b

    qemu_4g_bin = pkg_qemu(
        "violin-stage8f-qemu-4g.fat", "violin-uefi-stage8f-qemu-4g.bin",
        uefi_4g_qemu, qemu_4g_adt, qemu_4g_args, "Violin Stage-8F QEMU 10-Core 4G Gate",
    )
    qemu_10g_bin = pkg_qemu(
        "violin-stage8f-qemu-10g.fat", "violin-uefi-stage8f-qemu-10g.bin",
        uefi_10g_qemu, qemu_10g_adt, qemu_10g_args, "Violin Stage-8F QEMU 10-Core 10G/8G Gate",
    )
    qemu_1cpu_bin = pkg_qemu(
        "violin-stage8f-qemu-1cpu.fat", "violin-uefi-stage8f-qemu-1cpu.bin",
        uefi_4g_qemu, qemu_4g_adt, qemu_1cpu_args, "Violin Stage-8F QEMU 1-Core Single-CPU Gate",
    )

    live_10cpu_args = (
        "serial=3 debug=0x10a -enable_kprintf_spam -no_slto_panic wdt=-1 "
        "-apfs_shared_datavolume owner-dataprotect=1 validation_disables=0x11040 "
        "use_contiguous_hint=0 kt_fixed_zones=120 armcpu-self-ipi=1 "
        "violin_ramoops=1 violin_stage5_smp=1 xring-wdt-kick=1 "
        "violin-gop-presenter=1 offline-legacy-gop=1 offline-legacy-pm=1 offline-legacy-phase=4 "
        "offline-legacy-register=1 offline-legacy-validate=1 offline-legacy-transfer=1 "
        "offline-legacy-retire=1 offline-legacy-cpu-present=1 early-retire=1 "
        "vsync=120 vsync-fixed=1 violin-dpu-flip=1 violin-hid=1 violin-touch=1 "
        "xring-cpu-prof=1 xring-pmic=1 xring-batt=1 xring-hall=1 xring-dwc3=1 "
        "xring-mali=1 xring-mali-selftest=1 xring-backlight=1 aks=1 aks-sls=3 "
        "xring-ufs-root=1 xring-ufs-data=2 no-lc=1 violin-ram-overlay=0 "
        "violin-policy=1 violin-lite=1 violin-ca-sync=1 staged-apps=1 "
        "gpu-addon=1 appsync=1 cpus=10 smp=1 violin_stage5_watchdog=210"
    )
    assert len(live_10cpu_args) < 950, f"live-10cpu boot-args too long: {len(live_10cpu_args)}"
    assert "-v " not in live_10cpu_args and not live_10cpu_args.startswith("-v")
    assert "data-reset=1" not in live_10cpu_args
    print(f"live-10cpu args ({len(live_10cpu_args)} B): {live_10cpu_args}", flush=True)

    live_fat = OUT / "violin-stage8f-live-10g-warm.fat"
    run([
        "python3", "-B", UEFI / "Tools/Stage3Payload/build-stage3-payload.py",
        "--kernel", sealed_macho,
        "--adt", live_adt,
        "--trustcache", tc_bundle,
        "--gpu-addon", addon_bin,
        "--initrd", DATA_16G_DBR,
        "--initrd-name", DATA_16G_DBR.name,
        "--out", live_fat,
        "--args", live_10cpu_args,
        "--title", "Violin Stage-8F iPadOS 27.0.1 (Wallpaper + AppSync + TrollStore + Unified Drivers)",
        "--timeout", "2",
        "--lz4",
    ])
    live_bin = OUT / "violin-stage8f-live-10g-warm.bin"
    splice_uefi(uefi_10g_live, Path(str(live_fat) + ".lz4"), live_bin)
    live_boot_b = OUT / "violin-stage8f-live-10g-warm-boot_b.img"
    run(["python3", "-B", MKBOOTV4, "--kernel", live_bin, "--output", live_boot_b])
    assert live_boot_b.stat().st_size <= 100663296, f"{live_boot_b} exceeds 96 MiB limit!"

    summary = {
        "sealed_kernel_sha256": sha256_file(sealed_macho),
        "sealed_kernel_bytes": sealed_macho.stat().st_size,
        "addon_sha256": sha256_file(addon_bin),
        "addon_bytes": addon_bin.stat().st_size,
        "trustcache_sha256": sha256_file(tc_bundle),
        "trustcache_bytes": tc_bundle.stat().st_size,
        "live_adt_sha256": sha256_file(live_adt),
        "prelink_pass2": p2_log,
        "qemu_4g_image": str(qemu_4g_bin),
        "qemu_10g_image": str(qemu_10g_bin),
        "qemu_1cpu_image": str(qemu_1cpu_bin),
        "live_10cpu_boot_b": str(live_boot_b),
        "live_10cpu_boot_b_bytes": live_boot_b.stat().st_size,
        "live_10cpu_boot_b_sha256": sha256_file(live_boot_b),
        "live_10cpu_boot_args": live_10cpu_args,
        "live_10cpu_boot_args_len": len(live_10cpu_args),
    }
    (OUT / "stage8f-build-summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(
        f"STAGE8F_BUILD_READY:\n"
        f"  QEMU 4G (10-core):  {qemu_4g_bin} ({qemu_4g_bin.stat().st_size / (1<<20):.2f} MiB)\n"
        f"  QEMU 10G (10-core): {qemu_10g_bin} ({qemu_10g_bin.stat().st_size / (1<<20):.2f} MiB)\n"
        f"  QEMU 1CPU (1-core): {qemu_1cpu_bin} ({qemu_1cpu_bin.stat().st_size / (1<<20):.2f} MiB)\n"
        f"  LIVE 10CPU boot_b:  {live_boot_b} ({live_boot_b.stat().st_size / (1<<20):.2f} MiB, args={len(live_10cpu_args)} B, sha256={summary['live_10cpu_boot_b_sha256'][:16]}..)",
        flush=True,
    )


if __name__ == "__main__":
    main()
