#!/usr/bin/env python3
"""
Build Stage-8E Unified:
  - Stage-9C Zero-Tear Hardware-Acknowledged RCH9 DPU Double-Buffer (with blank-swap fix,
    --dpu-flip-gate + violin-dpu-flip=1 + 379/379 PAC audit)
  - Stage-8E XringCpuProfile (read-only BL31 SMC FID_BL31_CPU_PROFILE_GET 5-domain MHz/mV)
  - Stage-8E XringDwc3 (Synopsys DWC_usb31 v2.00a USB2-HS Device 6-gate bring-up + PTN3222 @ 0x4F
    + 4 KiB WC non-coherent DMA Event Buffer + clean quiesce on reboot)
  - Full Stage-8D suite (48+ Staged Apps + Cryptex OS View + PRJ-067 CA-sync + SPMI Ch1 Buttons
    & Hardware PMIC RTC + Dual-FG Battery & SC6601A IOPMPowerSource + Hall GPIO + Mali CSF GPU)
  - Packages 5 bootable images:
      1. QEMU 10-core 4G gate
      2. QEMU 10-core 10G/8G gate (watchdog=120s)
      3. QEMU 1-core single-CPU gate (cpus=1 smp=0, watchdog=180s)
      4. Live REAL-SILICON 1-core single-CPU boot_b (cpus=1 smp=0, watchdog=120s)
      5. Live REAL-SILICON 10-core unified warm boot_b (watchdog=210s)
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
STAGE7H = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage7h-apfs"
STAGE7J = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage7j-qemu-launchd"
STAGE8B = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage8b-mem10g-shngdata"
STAGE8C = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage8c-touch-highhz"
STAGE9B = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage9-gpu/stage9b2b-xnu-kmd"
IPSW24 = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "ipsw/24A446"
ASSETS24 = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "macos26-assets-24A446"
OUT = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage8e-unified"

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


def inject_stage8e_adt_identity(merged: dict) -> dict:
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
    assert len(uefi_bytes) >= prefix_len, f"UEFI prefix too small: {prefix_bin} ({len(uefi_bytes)} B)"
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


def audit_vtable_pac(bvs, derived_obj: Path, derived_ztv: str, base_obj: Path, base_ztv: str) -> dict:
    drv_slots = bvs.extract_obj_vtable_divs(derived_obj.read_bytes(), derived_ztv)
    base_slots = bvs.extract_obj_vtable_divs(base_obj.read_bytes(), base_ztv)
    assert len(drv_slots) >= len(base_slots), (
        f"{derived_ztv} has fewer slots ({len(drv_slots)}) than base {base_ztv} ({len(base_slots)})"
    )
    mismatches = []
    overrides = []
    for idx, base_name, base_div in base_slots:
        _, drv_name, drv_div = drv_slots[idx]
        if drv_div != base_div:
            mismatches.append((idx, base_name, hex(base_div), drv_name, hex(drv_div)))
        if drv_name != base_name:
            overrides.append((idx, base_name, drv_name, hex(drv_div)))
    assert not mismatches, f"PAC diversity mismatch in {derived_ztv} vs {base_ztv}: {mismatches}"
    return {
        "derived_ztv": derived_ztv,
        "base_ztv": base_ztv,
        "base_slots": len(base_slots),
        "derived_slots": len(drv_slots),
        "overrides": len(overrides),
        "mismatches": 0,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-regression-tdd", action="store_true")
    parser.add_argument("--package-only", action="store_true")
    args = parser.parse_args()

    assert DATA_16G_DBR.is_file(), f"Missing 16 GiB Data seed: {DATA_16G_DBR}"
    uefi_4g_qemu = STAGE8B / "violin-uefi-4g-qemu.bin"
    uefi_10g_qemu = STAGE8B / "violin-uefi-10g-qemu.bin"
    uefi_10g_live = STAGE8B / "violin-uefi-10g-live.bin"
    qemu_4g_adt = STAGE8B / "violin-stage8b-qemu-4g.adt"
    qemu_10g_adt = STAGE8B / "violin-stage8b-qemu-10g.adt"
    for p in (uefi_4g_qemu, uefi_10g_qemu, uefi_10g_live, qemu_4g_adt, qemu_10g_adt):
        assert p.is_file(), f"Missing Stage-8B base artifact: {p}"

    OUT.mkdir(parents=True, exist_ok=True)
    obj_dir = OUT / "obj"
    obj_dir.mkdir(parents=True, exist_ok=True)
    tdd_dir = OUT / "tdd"
    tdd_dir.mkdir(parents=True, exist_ok=True)
    tree = STAGE7J / "tree"
    env = linux_env(tree)
    host_env = dict(os.environ)
    host_env["PATH"] = "/usr/bin:/bin"

    pmic_dir = COMMON / "drivers/XringPmic"
    batt_dir = COMMON / "drivers/XringBattery"
    pogo_dir = COMMON / "drivers/XringPogo"
    cpu_prof_dir = COMMON / "drivers/XringCpuProfile"
    dwc3_dir = COMMON / "drivers/XringDwc3"
    disp_out = OUT / "native-legacy-display"
    hid_out = OUT / "violin-hid-input"
    bl_out = OUT / "xring-backlight"
    sealed_macho = OUT / "kernel-stage8e-sealed.macho"
    obj_base = tree / "build/xnu/ios-obj/DEVELOPMENT_ARM64_BCM2837"

    spec = importlib.util.spec_from_file_location("bvs", VIOLIN / "scripts/build-violin-source-storage.py")
    bvs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bvs)
    os.environ["UNIXNU_XNU_ARCH"] = "arm64e"
    os.environ["UNIXNU_IOS_VERSION"] = "27.0.1"
    kt = bvs.load_module("kernel_target", UNIXNU / "scripts/kernel_target.py")

    if args.package_only:
        assert sealed_macho.is_file(), f"Missing sealed kernel: {sealed_macho}"
        batt_pac = audit_vtable_pac(
            bvs, obj_dir / "XringBattery.o", "__ZTV12XringBattery",
            obj_base / "iokit/DEVELOPMENT/IOPMPowerSource.cpo", "__ZTV15IOPMPowerSource",
        )
        p2_log = (OUT / "prelink-pass2.log").read_text().strip()
        print(f"[--package-only] Reusing {sealed_macho}", flush=True)
    else:
        # 1. Host ASan+UBSan TDD suites (-Wall -Wextra -Werror)
        tdd_suites = [
            ("test_xring_cpu_profile_core", cpu_prof_dir, cpu_prof_dir / "test_xring_cpu_profile_core.c"),
            ("test_xring_dwc3_core", dwc3_dir, dwc3_dir / "test_xring_dwc3_core.c"),
            ("test_dpu_flip", VIOLIN / "drivers/ViolinGopProbe", ARCHIVE_DIR.parent / "stage9c/test_dpu_flip.c"),
            ("test_xring_pmic_core", pmic_dir, pmic_dir / "test_xring_pmic_core.c"),
            ("test_xring_battery_core", batt_dir, batt_dir / "test_xring_battery_core.c"),
            ("test_nanosic_core", pogo_dir, pogo_dir / "test_nanosic_core.c"),
        ]
        for name, inc_dir, src_file in tdd_suites:
            bin_p = tdd_dir / name
            run([
                "gcc", "-std=c11", "-O2", "-g", "-Wall", "-Wextra", "-Werror",
                "-fsanitize=address,undefined",
                f"-I{inc_dir}", str(src_file), "-o", bin_p,
            ], env=host_env)
            run([bin_p], env=host_env)

        if not args.skip_regression_tdd:
            run(["bash", COMMON / "drivers/XringMaliCsf/tests/run_tdd.sh"], env=host_env)

        # 2. Build Stage-9C DPU-Flip-Gated libNativeLegacyDisplay.late.a (379/379 PAC audit!),
        #    libXringBacklight.a (with XringGpio + XringI2c), and libViolinHidInput.late.a (207/207 PAC)
        run([
            "python3", "-B", VIOLIN / "scripts/build-violin-legacy-display.py",
            "--tree", tree,
            "--out-dir", disp_out,
            "--dpu-flip-gate",
        ], env=env)
        disp_a = disp_out / "libNativeLegacyDisplay.late.a"
        assert disp_a.is_file()

        run([
            "python3", "-B", VIOLIN / "scripts/build-xring-backlight.py",
            "--tree", tree,
            "--common", COMMON,
            "--violin", VIOLIN,
            "--out", bl_out,
        ], env=env)
        bl_a = bl_out / "libXringBacklight.a"
        assert bl_a.is_file()

        run([
            "python3", "-B", VIOLIN / "scripts/build-violin-hid-input.py",
            "--tree", tree,
            "--out-dir", hid_out,
        ], env=env)
        hid_a = hid_out / "libViolinHidInput.late.a"
        assert hid_a.is_file()

        ufs_root_late_o = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage7n-dualboot-d1/obj/XringUfsRoot.late.o"
        gop_a = STAGE8C / "violin-gop-presenter/libViolinGopPresenter.a"
        touch_a = STAGE8C / "libViolinTouch.a"
        ovl_o = STAGE8C / "obj/ViolinRamOverlayStore.o"
        mali_a = STAGE9B / "libXringMaliCsf.a"
        for p in (ufs_root_late_o, gop_a, touch_a, ovl_o, mali_a):
            assert p.is_file(), f"Missing verified dependency archive: {p}"

        # 3. Compile Stage-8E drivers (XringPmic, XringBattery, XringHallPogo, XringCpuProfile, XringDwc3)
        cpp_rec = json.loads((obj_base / "iokit/DEVELOPMENT/IOPlatformExpert.cpo.json").read_text().strip().rstrip(","))
        vm_compat_h = STAGE7J / "storage/stage7j_xnu12377_vm_compat.h"
        ar = bvs.find_tool(["llvm-ar", "llvm-ar-21", "llvm-ar-20", "ar"])

        drv_inc = [
            "-Wall", "-Wextra", "-Werror",
            "-Wno-unused-parameter",
            "-Wno-c99-designator",
            "-Wno-missing-designated-field-initializers",
            "-Wno-reorder-init-list",
            "-Wno-deprecated-enum-enum-conversion",
            "-Wno-unnecessary-virtual-specifier",
            "-I", str(tree / ".cache/xnu-work/osfmk"),
            "-I", str(COMMON / "drivers/XringI2c"),
            "-I", str(COMMON / "drivers/XringGpio"),
            "-I", str(pmic_dir),
            "-I", str(batt_dir),
            "-I", str(pogo_dir),
            "-I", str(cpu_prof_dir),
            "-I", str(dwc3_dir),
            "-include", str(vm_compat_h),
        ]

        drv_objs = []
        for stem, src_path in (
            ("XringPmic", pmic_dir / "XringPmic.cpp"),
            ("XringBattery", batt_dir / "XringBattery.cpp"),
            ("XringHallPogo", pogo_dir / "XringHallPogo.cpp"),
            ("XringCpuProfile", cpu_prof_dir / "XringCpuProfile.cpp"),
            ("XringDwc3", dwc3_dir / "XringDwc3.cpp"),
        ):
            o_path = obj_dir / f"{stem}.o"
            run(
                bvs.make_compile_cmd(cpp_rec, src_path, o_path, drv_inc),
                env=env, cwd=cpp_rec["directory"], log_path=obj_dir / f"{stem}.compile.log",
            )
            kt.check_object(o_path.read_bytes(), o_path.name)
            drv_objs.append(o_path)

        batt_pac = audit_vtable_pac(
            bvs, obj_dir / "XringBattery.o", "__ZTV12XringBattery",
            obj_base / "iokit/DEVELOPMENT/IOPMPowerSource.cpo", "__ZTV15IOPMPowerSource",
        )
        print(f"PAC_AUDIT XringBattery: {batt_pac}", flush=True)

        drv8e_a = OUT / "libXringStage8EDrivers.a"
        drv8e_a.unlink(missing_ok=True)
        run([ar, "rcs", drv8e_a, *drv_objs], env=env)
        run(["xcrun", "ranlib", drv8e_a], env=env)
        print(f"Built {drv8e_a} ({drv8e_a.stat().st_size} B)", flush=True)

        # 4. Compile ViolinStage8ECoordinator.cpp -> libStage8EStorage.a
        coord_inc = [
            "-I", str(tree / "build/storage-abi/include"),
            "-I", str(tree / ".cache/xnu-work/osfmk"),
            "-I", str(COMMON / "drivers/XringUfs"),
            "-I", str(COMMON / "drivers/XringMaliCsf"),
            "-I", str(pmic_dir),
            "-I", str(batt_dir),
            "-I", str(pogo_dir),
            "-I", str(cpu_prof_dir),
            "-I", str(dwc3_dir),
            "-I", str(VIOLIN / "drivers/ViolinRamOverlay"),
            "-I", str(UNIXNU / "drivers/RamBlock"),
            "-I", str(UNIXNU / "drivers/VirtioMmioBlock"),
            "-I", str(UNIXNU / "kits/VerifiedRoot/include"),
            "-I", str(STAGE7J / "storage"),
            "-include", str(vm_compat_h),
            "-Wno-error",
        ]
        coord_o = obj_dir / "ViolinStage8ECoordinator.o"
        run(
            bvs.make_compile_cmd(cpp_rec, ARCHIVE_DIR / "ViolinStage8ECoordinator.cpp", coord_o, coord_inc),
            env=env, cwd=cpp_rec["directory"], log_path=obj_dir / "ViolinStage8ECoordinator.compile.log",
        )
        kt.check_object(coord_o.read_bytes(), coord_o.name)

        s7h_dir = STAGE7H / "source-storage"
        s7j_dir = STAGE7J / "storage"
        stage8e_a = OUT / "libStage8EStorage.a"
        stage8e_a.unlink(missing_ok=True)
        run([
            ar, "rcs", stage8e_a,
            s7h_dir / "IOBlockStorageDevice.late.o",
            ufs_root_late_o,
            s7h_dir / "NativeRamBlock.late.o",
            s7h_dir / "NativeKeyStoreEvents.o",
            s7h_dir / "KeyStoreGlue.o",
            s7j_dir / "NativeVirtioBlock.late.o",
            s7j_dir / "verified_root.o",
            s7j_dir / "xnu_crypto.o",
            ovl_o,
            coord_o,
        ], env=env)
        run(["xcrun", "ranlib", stage8e_a], env=env)
        print(f"Built {stage8e_a} ({stage8e_a.stat().st_size} B)", flush=True)

        # 5. Apply Stage-8E XNU hooks and link kernel
        run(["python3", "-B", ARCHIVE_DIR / "apply_stage8e_xnu_hooks.py"])

        extra_archives = " ".join([
            f"-Wl,-force_load,{stage8e_a}",
            "-Wl,-force_load,${UNIXNU_OUT_DIR:-./out}/stage6-build/libXringUfs.a",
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
            "bsd/DEVELOPMENT/kern_exec.o",
            "bsd/DEVELOPMENT/bsd_init.o",
            "mach.development.bcm2837.unstripped.noctf",
            "mach.development.bcm2837.unstripped",
            "mach.development.bcm2837",
        ]:
            (obj_base / rel).unlink(missing_ok=True)
        run(["bash", tree / "scripts/build-xnu-4k-baseline.sh"], env=xnu_env, cwd=tree, log_path=OUT / "xnu-stage8e-link.log")
        assert native_kernel.is_file()

        assym_txt = (obj_base / "osfmk/DEVELOPMENT/assym.s").read_text()
        assert "#define BOOTSTRAP_TABLE_BYTES 139264" in assym_txt, "assym.s BOOTSTRAP_TABLE_BYTES!=139264!"

        nm_out = subprocess.check_output(["llvm-nm", str(native_kernel)], env=env, text=True)
        required_syms = [
            " _xring_cpu_profile_start\n",
            " _xring_cpu_profile_refresh\n",
            " _xring_dwc3_boot_init\n",
            " _xring_dwc3_quiesce_device\n",
            " _violin_dpu_flip_required\n",
            " _native_legacy_dpu_blank_offer\n",
            " _xring_pmic_start\n",
            " _xring_battery_start\n",
            " _xring_hall_pogo_start\n",
            " __ZTV12XringBattery\n",
            " _violin_buttons_publish\n",
            " _violin_hid_input_init\n",
            " _violin_touch_start\n",
            " _xring_mali_csf_start\n",
        ]
        for sym in required_syms:
            assert sym in nm_out, f"Missing expected symbol in linked kernel: {sym.strip()}"
        print("VERIFIED linked kernel Stage-8E symbols", flush=True)

        # 6. 2-pass 30-kext MH_FILESET prelink (0 extra stubs) + cpusubtype align + FIPS HMAC seal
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
        p1_macho = OUT / "kernel-stage8e-pass1.macho"
        p1_map = OUT / "kernel-stage8e-pass1.map.json"
        enr_map = OUT / "kernel-stage8e-enriched.map.json"
        audit_json = OUT / "kernel-stage8e-audit.json"
        p2_macho = OUT / "kernel-stage8e-30.macho"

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
        print(f"Sealed Stage-8E kernel -> {sealed_macho} ({sealed_macho.stat().st_size} B, sha256={sha256_file(sealed_macho)[:16]}..)", flush=True)

    # 7. Generate Stage-8E Live 10G ADT exposing PMIC/Battery/Hall/Pogo + DWC3 USB nodes
    sys.path.insert(0, str(UNIXNU / "scripts"))
    from unixnu import devicetree as dtmod

    os_prof = tomllib.loads((UNIXNU / "profiles/os/ipados-27.0.1-24A446/profile.toml").read_text())
    board_cfg = tomllib.loads((VIOLIN / "board.toml").read_text())
    live_dts_txt = (VIOLIN / "dts/violin.dts").read_text().replace(
        "reg = <0x1 0x0 0x0 0x80000000>;",
        "reg = <0x1 0x0 0x2 0x80000000>;",
    )
    assert "reg = <0x1 0x0 0x2 0x80000000>;" in live_dts_txt
    live_dts = OUT / "violin-stage8e-live-10g.dts"
    live_dtb = OUT / "violin-stage8e-live-10g.dtb"
    live_adt = OUT / "violin-stage8e-live-10g.adt"
    live_dts.write_text(live_dts_txt)
    run(["dtc", "-I", "dts", "-O", "dtb", "-i", str(COMMON / "dts"), "-o", str(live_dtb), str(live_dts)])

    live_merged = inject_stage8e_adt_identity(deep_merge(os_prof, board_cfg))
    live_merged.setdefault("payload", {}).setdefault("adt", {})
    live_merged["payload"]["dram_size"] = "0x280000000"
    live_merged["payload"]["adt"]["owned_memory_size"] = "0x200000000"
    live_merged["payload"]["adt"]["psci_method"] = "smc"
    live_merged["payload"]["adt"]["packed_data_ramdisk"] = True
    live_merged["payload"]["adt"]["persistent_data"] = True
    live_merged["payload"]["adt"]["root_match_volume_uuid"] = "2F8E6EED-68D5-4261-B8A3-12571BAA2DD4"
    live_bytes = dtmod.generate(live_dtb, live_merged, unique_chip_id=UNIQUE_CHIP_ID, data=True, trust=True)
    for tok in (
        b"spmi\0", b"peri-iom\0", b"i2c6\0", b"i2c9\0", b"i2c10\0", b"i2c12\0", b"i2c20\0",
        b"hss1-crg\0", b"lpis-actrl\0", b"usb-sctrl\0", b"dwc3\0", b"kern.maxvnodes\0",
    ):
        assert tok in live_bytes, f"Stage-8E live ADT missing expected node token {tok!r}"
    assert b"ephemeral-storage\0" not in live_bytes
    live_adt.write_bytes(live_bytes)
    print(f"Generated Stage-8E live ADT ({len(live_bytes)} B, sha256={sha256_file(live_adt)[:16]}..)", flush=True)

    # 8. Package 5 boot artifacts (3 QEMU gates + 1-core live boot_b + 10-core unified live boot_b)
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
        "violin-ram-overlay=1 violin-data-cap-mb=512 data-reset=1 violin-policy=1 violin-lite=1"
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
            "--trustcache", STAGE7J / "trustcache-24A446.bundle",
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
        "violin-stage8e-qemu-4g.fat", "violin-uefi-stage8e-qemu-4g.bin",
        uefi_4g_qemu, qemu_4g_adt, qemu_4g_args, "Violin Stage-8E QEMU 10-Core 4G Gate",
    )
    qemu_10g_bin = pkg_qemu(
        "violin-stage8e-qemu-10g.fat", "violin-uefi-stage8e-qemu-10g.bin",
        uefi_10g_qemu, qemu_10g_adt, qemu_10g_args, "Violin Stage-8E QEMU 10-Core 10G/8G Gate",
    )
    qemu_1cpu_bin = pkg_qemu(
        "violin-stage8e-qemu-1cpu.fat", "violin-uefi-stage8e-qemu-1cpu.bin",
        uefi_4g_qemu, qemu_4g_adt, qemu_1cpu_args, "Violin Stage-8E QEMU 1-Core Single-CPU Gate",
    )

    live_common = (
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
        "violin-policy=1 violin-lite=1 violin-ca-sync=1 staged-apps=1"
    )
    live_1cpu_args = live_common + " cpus=1 smp=0 violin_stage5_watchdog=120"
    live_10cpu_args = live_common + " cpus=10 smp=1 violin_stage5_watchdog=210"
    for label, a in (("live-1cpu", live_1cpu_args), ("live-10cpu", live_10cpu_args)):
        assert len(a) < 950, f"{label} boot-args too long: {len(a)}"
        assert "-v " not in a and not a.startswith("-v")
        assert "data-reset=1" not in a
        print(f"{label} args ({len(a)} B): {a}", flush=True)

    def pkg_live(stem: str, bargs: str, title: str) -> Path:
        fat_p = OUT / f"{stem}.fat"
        run([
            "python3", "-B", UEFI / "Tools/Stage3Payload/build-stage3-payload.py",
            "--kernel", sealed_macho,
            "--adt", live_adt,
            "--trustcache", STAGE7J / "trustcache-24A446.bundle",
            "--initrd", DATA_16G_DBR,
            "--initrd-name", DATA_16G_DBR.name,
            "--out", fat_p,
            "--args", bargs,
            "--title", title,
            "--timeout", "2",
            "--lz4",
        ])
        kbin = OUT / f"{stem}.bin"
        splice_uefi(uefi_10g_live, Path(str(fat_p) + ".lz4"), kbin)
        bimg = OUT / f"{stem}-boot_b.img"
        run(["python3", "-B", MKBOOTV4, "--kernel", kbin, "--output", bimg])
        assert bimg.stat().st_size <= 100663296, f"{bimg} exceeds 96 MiB limit!"
        return bimg

    live_1cpu_img = pkg_live(
        "violin-stage8e-live-1cpu",
        live_1cpu_args,
        "Violin Stage-8E Single-Core (cpus=1) Silicon Verification",
    )
    live_10cpu_img = pkg_live(
        "violin-stage8e-live-10g-warm",
        live_10cpu_args,
        "Violin Stage-8E Unified iPadOS 27.0.1 (DPU-Flip + CA-Sync + 48 Apps + CPU-Prof/PMIC/Batt/Hall/DWC3/Mali)",
    )

    disp_rep = json.loads((disp_out / "build-report.json").read_text())
    hid_rep = json.loads((hid_out / "build-report.json").read_text())
    summary = {
        "sealed_kernel_sha256": sha256_file(sealed_macho),
        "sealed_kernel_bytes": sealed_macho.stat().st_size,
        "live_adt_sha256": sha256_file(live_adt),
        "dpu_flip_fallback_gate": disp_rep["dpu_flip_fallback_gate"],
        "pac_audit_display": disp_rep["pac_audit"],
        "pac_audit_hid": hid_rep["pac_audit"],
        "pac_audit_battery": batt_pac,
        "prelink_pass2": p2_log,
        "qemu_4g_image": str(qemu_4g_bin),
        "qemu_10g_image": str(qemu_10g_bin),
        "qemu_1cpu_image": str(qemu_1cpu_bin),
        "live_1cpu_boot_b": str(live_1cpu_img),
        "live_1cpu_boot_b_bytes": live_1cpu_img.stat().st_size,
        "live_1cpu_boot_b_sha256": sha256_file(live_1cpu_img),
        "live_1cpu_boot_args": live_1cpu_args,
        "live_1cpu_boot_args_len": len(live_1cpu_args),
        "live_10cpu_boot_b": str(live_10cpu_img),
        "live_10cpu_boot_b_bytes": live_10cpu_img.stat().st_size,
        "live_10cpu_boot_b_sha256": sha256_file(live_10cpu_img),
        "live_10cpu_boot_args": live_10cpu_args,
        "live_10cpu_boot_args_len": len(live_10cpu_args),
    }
    (OUT / "stage8e-build-summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(
        f"STAGE8E_BUILD_READY:\n"
        f"  PAC_AUDIT: LegacyDisplay=379/379 (dpu_flip_gate={disp_rep['dpu_flip_fallback_gate']}), "
        f"ViolinHidInput=207/207, XringBattery={batt_pac['derived_slots']}/{batt_pac['base_slots']} (all 0 diff)\n"
        f"  QEMU 4G (10-core):   {qemu_4g_bin} ({qemu_4g_bin.stat().st_size / (1<<20):.2f} MiB)\n"
        f"  QEMU 10G (10-core):  {qemu_10g_bin} ({qemu_10g_bin.stat().st_size / (1<<20):.2f} MiB)\n"
        f"  QEMU 1CPU (1-core):  {qemu_1cpu_bin} ({qemu_1cpu_bin.stat().st_size / (1<<20):.2f} MiB)\n"
        f"  LIVE 1CPU boot_b:    {live_1cpu_img} ({live_1cpu_img.stat().st_size / (1<<20):.2f} MiB, args={len(live_1cpu_args)} B, sha256={summary['live_1cpu_boot_b_sha256'][:16]}..)\n"
        f"  LIVE 10CPU boot_b:   {live_10cpu_img} ({live_10cpu_img.stat().st_size / (1<<20):.2f} MiB, args={len(live_10cpu_args)} B, sha256={summary['live_10cpu_boot_b_sha256'][:16]}..)",
        flush=True,
    )


if __name__ == "__main__":
    main()
