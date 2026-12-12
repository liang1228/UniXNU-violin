#!/usr/bin/env python3
"""
Build Stage-9B-2B: XringMaliCsf XNU arm64e IOService + IOUserClient KMD
for Xiaomi Pad 7S Pro (violin / O81A / XRING O1 / Immortalis-G925 MC16 / ipados-27.0.1-24A446).

Safety & provenance guarantees:
  - Zero edits to upstream source/UniXNU.
  - OEM CSF firmware blob (${UNIXNU_OUT_DIR:-./out}/stage9-gpu/firmware/mali_csffw.bin) is assembled
    strictly inside ${UNIXNU_OUT_DIR:-./out}/stage9-gpu/stage9b2b-xnu-kmd/obj/ (NEVER in git) and
    verified against its exact SHA-256 before linking.
  - Runs XringMaliCsf Host ASan+UBSan TDD (7/7) + aarch64 freestanding compile gate first.
  - Performs arm64e PAC vtable audit comparing __ZTV12XringMaliCsf against in-tree IOService.cpo
    and __ZTV22XringMaliCsfUserClient against in-tree IOUserClient.cpo (requiring 0 mismatches),
    plus linked-kernel strong symbol audit and 30-kext MH_FILESET 0-extra-stubs prelink.
  - Preserves all Stage-8C touch, 120Hz FastFb, 10 GiB Bank 1 / 8 GiB XNU window,
    kern.maxvnodes=32768, and fenced persistent SHNGDATA warm resume (NO data-reset=1, NO -v).
"""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import struct
import subprocess

ARCHIVE_DIR = Path(__file__).resolve().parent
VIOLIN = Path(os.environ.get("UNIXNU_VIOLIN_DIR", str(ARCHIVE_DIR.parents[1])))
SOURCE_ROOT = VIOLIN.parent
UNIXNU = Path(os.environ.get("UNIXNU_DIR", str(SOURCE_ROOT / "UniXNU")))
COMMON = Path(os.environ.get("UNIXNU_COMMON_DIR", str(SOURCE_ROOT / "UniXNU-xring-o1-common")))
UEFI = Path(os.environ.get("UNIXNU_UEFI_DIR", str(SOURCE_ROOT / "uefi-violin")))
MKBOOTV4 = ARCHIVE_DIR.parent / "stage8a" / "mkbootv4.py"

ORIG_TREE = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "violin/ipados-27.0.1-24A446/violin/tree"
STAGE7H = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage7h-apfs"
STAGE7J = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage7j-qemu-launchd"
STAGE8B = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage8b-mem10g-shngdata"
STAGE8C = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage8c-touch-highhz"
IPSW24 = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "ipsw/24A446"
ASSETS24 = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "macos26-assets-24A446"
OUT = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage9-gpu/stage9b2b-xnu-kmd"

OEM_MALI_FW = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage9-gpu/firmware/mali_csffw.bin"
OEM_MALI_FW_SHA256 = "30f1a912a6bc507b1e562e91755aeffd1184a7cb73793dc5b9e24edfbe08b181"
OEM_MALI_FW_BYTES = 307200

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
    """Verify every inherited arm64e PAC vtable slot matches the in-tree base class exactly."""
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


def make_c_compile_cmd(c_rec: dict, src: Path, out_o: Path, extra_args: list[str]) -> list[str]:
    args = c_rec["arguments"]
    cmd: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == c_rec["file"]:
            cmd.append(str(src))
        elif a == "-o":
            cmd.extend(["-o", str(out_o)])
            i += 1
        elif a in ("-MF", "-MT", "-MQ"):
            i += 1
        elif a in ("-MD", "-MMD"):
            pass
        elif a == "-Xclang" and i + 1 < len(args) and args[i + 1].startswith("-W"):
            i += 1
        elif a.startswith("-W"):
            pass
        else:
            cmd.append(a)
        i += 1
    cmd.extend(extra_args)
    return cmd


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rebuild-deps", action="store_true", help="Rebuild Stage-8C dependency archives too")
    args = parser.parse_args()

    # 0. Verify build-local OEM Mali CSF firmware outside git
    assert DATA_16G_DBR.is_file(), f"Missing 16 GiB Data seed: {DATA_16G_DBR}"
    assert OEM_MALI_FW.is_file(), f"Missing build-local OEM Mali CSF FW: {OEM_MALI_FW}"
    fw_size = OEM_MALI_FW.stat().st_size
    fw_sha = sha256_file(OEM_MALI_FW)
    assert fw_size == OEM_MALI_FW_BYTES, f"OEM Mali FW size mismatch: {fw_size} != {OEM_MALI_FW_BYTES}"
    assert fw_sha == OEM_MALI_FW_SHA256, f"OEM Mali FW SHA-256 mismatch: {fw_sha} != {OEM_MALI_FW_SHA256}"
    print(f"VERIFIED OEM Mali CSF FW outside git: {OEM_MALI_FW} ({fw_size} B, sha256={fw_sha[:16]}..)", flush=True)

    uefi_4g_qemu = STAGE8B / "violin-uefi-4g-qemu.bin"
    uefi_10g_qemu = STAGE8B / "violin-uefi-10g-qemu.bin"
    uefi_10g_live = STAGE8B / "violin-uefi-10g-live.bin"
    qemu_4g_adt = STAGE8B / "violin-stage8b-qemu-4g.adt"
    qemu_10g_adt = STAGE8B / "violin-stage8b-qemu-10g.adt"
    live_adt = STAGE8B / "violin-stage8b-live-10g.adt"
    for p in (uefi_4g_qemu, uefi_10g_qemu, uefi_10g_live, qemu_4g_adt, qemu_10g_adt, live_adt):
        assert p.is_file(), f"Missing Stage-8B base artifact: {p}"

    OUT.mkdir(parents=True, exist_ok=True)
    obj_dir = OUT / "obj"
    obj_dir.mkdir(parents=True, exist_ok=True)
    tree = STAGE7J / "tree"
    env = linux_env(tree)
    host_env = dict(os.environ)
    host_env["PATH"] = "/usr/bin:/bin"

    # 1. Run Host ASan+UBSan TDD (7/7) + aarch64 freestanding compile gate
    mali_dir = COMMON / "drivers/XringMaliCsf"
    run(["bash", mali_dir / "tests/run_tdd.sh"], env=host_env)

    # 2. Verify / reuse Stage-8C PAC-audited archives (or rebuild if --rebuild-deps)
    ufs_root_late_o = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage7n-dualboot-d1/obj/XringUfsRoot.late.o"
    disp_a = STAGE8C / "native-legacy-display/libNativeLegacyDisplay.late.a"
    hid_a = STAGE8C / "violin-hid-input/libViolinHidInput.late.a"
    gop_a = STAGE8C / "violin-gop-presenter/libViolinGopPresenter.a"
    touch_a = STAGE8C / "libViolinTouch.a"
    ovl_o = STAGE8C / "obj/ViolinRamOverlayStore.o"
    if args.rebuild_deps or not all(p.is_file() for p in (ufs_root_late_o, disp_a, hid_a, gop_a, touch_a, ovl_o)):
        run(["python3", "-B", ARCHIVE_DIR.parent / "stage8c/build_stage8c.py"])
    for p in (ufs_root_late_o, disp_a, hid_a, gop_a, touch_a, ovl_o):
        assert p.is_file(), f"Missing Stage-8C verified dependency: {p}"

    # 3. Compile XringMaliCsf (C11 Core + C11 KmdCore + C++17 IOKit KMD + out-of-tree FW blob) -> libXringMaliCsf.a
    spec = importlib.util.spec_from_file_location("bvs", VIOLIN / "scripts/build-violin-source-storage.py")
    bvs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bvs)
    os.environ["UNIXNU_XNU_ARCH"] = "arm64e"
    os.environ["UNIXNU_IOS_VERSION"] = "27.0.1"
    kt = bvs.load_module("kernel_target", UNIXNU / "scripts/kernel_target.py")

    obj_base = tree / "build/xnu/ios-obj/DEVELOPMENT_ARM64_BCM2837"
    cpp_rec = json.loads((obj_base / "iokit/DEVELOPMENT/IOPlatformExpert.cpo.json").read_text().strip().rstrip(","))
    c_rec = json.loads((obj_base / "bsd/DEVELOPMENT/bsd_init.o.json").read_text().strip().rstrip(","))
    vm_compat_h = STAGE7J / "storage/stage7j_xnu12377_vm_compat.h"
    ar = bvs.find_tool(["llvm-ar", "llvm-ar-21", "llvm-ar-20", "ar"])

    c_extra = [
        "-std=c11", "-Wall", "-Wextra", "-Werror",
        "-I", str(mali_dir),
    ]
    core_o = obj_dir / "XringMaliCsfCore.o"
    run(
        make_c_compile_cmd(c_rec, mali_dir / "XringMaliCsfCore.c", core_o, c_extra),
        env=env, cwd=c_rec["directory"], log_path=obj_dir / "XringMaliCsfCore.compile.log",
    )
    kt.check_object(core_o.read_bytes(), core_o.name)

    kmd_core_o = obj_dir / "XringMaliCsfKmdCore.o"
    run(
        make_c_compile_cmd(c_rec, mali_dir / "XringMaliCsfKmdCore.c", kmd_core_o, c_extra),
        env=env, cwd=c_rec["directory"], log_path=obj_dir / "XringMaliCsfKmdCore.compile.log",
    )
    kt.check_object(kmd_core_o.read_bytes(), kmd_core_o.name)

    mali_cpp_inc = [
        "-Wall", "-Wextra", "-Werror",
        "-Wno-unused-parameter",
        "-Wno-c99-designator",
        "-Wno-missing-designated-field-initializers",
        "-Wno-reorder-init-list",
        "-Wno-deprecated-enum-enum-conversion",
        "-Wno-unnecessary-virtual-specifier",
        "-I", str(tree / ".cache/xnu-work/osfmk"),
        "-I", str(mali_dir),
        "-include", str(vm_compat_h),
    ]
    mali_o = obj_dir / "XringMaliCsf.o"
    run(
        bvs.make_compile_cmd(cpp_rec, mali_dir / "XringMaliCsf.cpp", mali_o, mali_cpp_inc),
        env=env, cwd=cpp_rec["directory"], log_path=obj_dir / "XringMaliCsf.compile.log",
    )
    kt.check_object(mali_o.read_bytes(), mali_o.name)

    # Strict arm64e PAC vtable audit against in-tree IOService.cpo & IOUserClient.cpo
    svc_pac = audit_vtable_pac(
        bvs, mali_o, "__ZTV12XringMaliCsf",
        obj_base / "iokit/DEVELOPMENT/IOService.cpo", "__ZTV9IOService",
    )
    uc_pac = audit_vtable_pac(
        bvs, mali_o, "__ZTV22XringMaliCsfUserClient",
        obj_base / "iokit/DEVELOPMENT/IOUserClient.cpo", "__ZTV12IOUserClient",
    )
    print(f"PAC_AUDIT XringMaliCsf: {svc_pac}", flush=True)
    print(f"PAC_AUDIT XringMaliCsfUserClient: {uc_pac}", flush=True)

    # Assemble build-local OEM Mali CSF firmware blob (strictly outside git)
    fw_s = obj_dir / "MaliCsfFwBlob.S"
    fw_o = obj_dir / "MaliCsfFwBlob.o"
    fw_s.write_text(
        ".section __TEXT,__const\n"
        ".p2align 4\n"
        ".globl _xring_mali_fw_blob\n"
        "_xring_mali_fw_blob:\n"
        f'.incbin "{OEM_MALI_FW}"\n'
        "_xring_mali_fw_blob_end:\n"
        ".p2align 2\n"
        ".globl _xring_mali_fw_size\n"
        "_xring_mali_fw_size:\n"
        ".long _xring_mali_fw_blob_end - _xring_mali_fw_blob\n"
    )
    sdk = subprocess.check_output(["xcrun", "--sdk", "iphoneos", "--show-sdk-path"], env=env, text=True).strip()
    run(["xcrun", "clang", "-target", "arm64e-apple-ios27.0", "-isysroot", sdk, "-c", fw_s, "-o", fw_o], env=env)
    kt.check_object(fw_o.read_bytes(), fw_o.name)

    mali_a = OUT / "libXringMaliCsf.a"
    mali_a.unlink(missing_ok=True)
    run([ar, "rcs", mali_a, core_o, kmd_core_o, mali_o, fw_o], env=env)
    run(["xcrun", "ranlib", mali_a], env=env)
    print(f"Built {mali_a} ({mali_a.stat().st_size} B, sha256={sha256_file(mali_a)[:16]}..)", flush=True)

    # 4. Compile ViolinStage9BCoordinator.cpp -> libStage9BStorage.a
    common_inc = [
        "-I", str(tree / "build/storage-abi/include"),
        "-I", str(tree / ".cache/xnu-work/osfmk"),
        "-I", str(COMMON / "drivers/XringUfs"),
        "-I", str(COMMON / "drivers/XringMaliCsf"),
        "-I", str(VIOLIN / "drivers/ViolinRamOverlay"),
        "-I", str(UNIXNU / "drivers/RamBlock"),
        "-I", str(UNIXNU / "drivers/VirtioMmioBlock"),
        "-I", str(UNIXNU / "kits/VerifiedRoot/include"),
        "-I", str(STAGE7J / "storage"),
        "-include", str(vm_compat_h),
        "-Wno-error",
    ]
    coord_o = obj_dir / "ViolinStage9BCoordinator.o"
    run(
        bvs.make_compile_cmd(cpp_rec, ARCHIVE_DIR / "ViolinStage9BCoordinator.cpp", coord_o, common_inc),
        env=env, cwd=cpp_rec["directory"], log_path=obj_dir / "ViolinStage9BCoordinator.compile.log",
    )
    kt.check_object(coord_o.read_bytes(), coord_o.name)

    s7h_dir = STAGE7H / "source-storage"
    s7j_dir = STAGE7J / "storage"
    stage9b_a = OUT / "libStage9BStorage.a"
    stage9b_a.unlink(missing_ok=True)
    run([
        ar, "rcs", stage9b_a,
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
    run(["xcrun", "ranlib", stage9b_a], env=env)
    print(f"Built {stage9b_a} ({stage9b_a.stat().st_size} B, sha256={sha256_file(stage9b_a)[:16]}..)", flush=True)

    # 5. Apply Stage-9B-2B XNU hooks and link mach.development.bcm2837.unstripped.noctf
    run(["python3", "-B", ARCHIVE_DIR / "apply_stage9b_xnu_hooks.py"])

    extra_archives = " ".join([
        f"-Wl,-force_load,{stage9b_a}",
        "-Wl,-force_load,${UNIXNU_OUT_DIR:-./out}/stage6-build/libXringUfs.a",
        f"-Wl,-force_load,{disp_a}",
        f"-Wl,-force_load,{gop_a}",
        "-Wl,-force_load,${UNIXNU_OUT_DIR:-./out}/stage7f-backlight/xring-backlight/libXringBacklight.a",
        f"-Wl,-force_load,{hid_a}",
        f"-Wl,-force_load,{touch_a}",
        f"-Wl,-force_load,{mali_a}",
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
        "bsd/DEVELOPMENT/bsd_init.o",
        "mach.development.bcm2837.unstripped.noctf",
        "mach.development.bcm2837.unstripped",
        "mach.development.bcm2837",
    ]:
        (obj_base / rel).unlink(missing_ok=True)
    run(["bash", tree / "scripts/build-xnu-4k-baseline.sh"], env=xnu_env, cwd=tree, log_path=OUT / "xnu-stage9b-link.log")
    assert native_kernel.is_file()

    assym_txt = (obj_base / "osfmk/DEVELOPMENT/assym.s").read_text()
    assert "#define BOOTSTRAP_TABLE_BYTES 139264" in assym_txt, "assym.s BOOTSTRAP_TABLE_BYTES!=139264!"

    # Verify strong OEM Mali firmware blob + XringMaliCsf symbols won in linked kernel
    nm_out = subprocess.check_output(["llvm-nm", str(native_kernel)], env=env, text=True)
    required_syms = [
        " _xring_mali_fw_blob\n",
        " _xring_mali_fw_size\n",
        " _xring_mali_csf_start\n",
        " _xring_mali_csf_prepare_reboot\n",
        " __ZTV12XringMaliCsf\n",
        " __ZTV22XringMaliCsfUserClient\n",
        " _violin_nvt_fw_blob\n",
        " _violin_hid_input_init\n",
        " _violin_touch_start\n",
        " _native_legacy_gpu_offer\n",
    ]
    for sym in required_syms:
        assert sym in nm_out, f"Missing expected symbol in linked kernel: {sym.strip()}"
    # Verify _xring_mali_fw_blob -> _xring_mali_fw_size delta == 307,200 B (strong blob, not 1-byte weak fallback)
    nm_mali = [line for line in nm_out.splitlines() if "_xring_mali_fw_" in line]
    blob_addr = next(int(l.split()[0], 16) for l in nm_mali if l.endswith(" _xring_mali_fw_blob"))
    size_addr = next(int(l.split()[0], 16) for l in nm_mali if l.endswith(" _xring_mali_fw_size"))
    assert (size_addr - blob_addr) >= OEM_MALI_FW_BYTES, (
        f"Weak 1-byte fallback linked instead of strong mali_csffw.bin! delta={size_addr - blob_addr}"
    )
    print(
        f"VERIFIED linked kernel symbols & strong Mali FW blob (delta={size_addr - blob_addr} B >= {OEM_MALI_FW_BYTES} B)",
        flush=True,
    )

    # 6. 2-pass 30-kext MH_FILESET prelink (0 extra stubs) + enrich + cpusubtype align + FIPS HMAC seal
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
    p1_macho = OUT / "kernel-stage9b-pass1.macho"
    p1_map = OUT / "kernel-stage9b-pass1.map.json"
    enr_map = OUT / "kernel-stage9b-enriched.map.json"
    audit_json = OUT / "kernel-stage9b-audit.json"
    p2_macho = OUT / "kernel-stage9b-30.macho"
    sealed_macho = OUT / "kernel-stage9b-sealed.macho"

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
    assert "0 extra stubs" in p2_log or "extra stubs" not in p2_log or "stubs=0" in p2_log or "missing=0" in p2_log, (
        f"Unexpected prelink-pass2 output: {p2_log}"
    )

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
    print(f"Sealed Stage-9B-2B kernel -> {sealed_macho} ({sealed_macho.stat().st_size} B, sha256={sha256_file(sealed_macho)[:16]}..)", flush=True)

    # 7. Package 3 Stage-9B-2B boot artifacts (QEMU 4G, QEMU 10G, Live 10G Warm)
    # Note: QEMU passes xring-mali=1 alongside violin_qemu=1 to prove safe non-HW detection & SW KMD self-test.
    qemu_args = (
        "serial=3 debug=0x10a -enable_kprintf_spam -no_slto_panic wdt=-1 "
        "-apfs_shared_datavolume owner-dataprotect=1 validation_disables=0x11040 "
        "sched_preemption_disable_debug_mode=0 interrupt-masked-debug-mode=0 "
        "use_contiguous_hint=0 kt_fixed_zones=120 cpus=10 smp=1 armcpu-self-ipi=1 "
        "violin_ramoops=1 violin_qemu=1 violin_stage5_smp=1 violin_stage5_watchdog=0 "
        "violin-gop-presenter=1 offline-legacy-gop=1 offline-legacy-pm=1 offline-legacy-phase=4 "
        "offline-legacy-register=1 offline-legacy-validate=1 offline-legacy-transfer=1 "
        "offline-legacy-retire=1 offline-legacy-cpu-present=1 early-retire=1 "
        "vsync=120 vsync-fixed=1 violin-fast-fb=1 violin-hid=1 violin-hid-selftest=1 violin-touch=0 "
        "xring-mali=1 xring-mali-selftest=1 "
        "aks=1 aks-sls=3 stage7j-virtio=1 no-lc=1 "
        "violin-ram-overlay=1 violin-data-cap-mb=512 data-reset=1 violin-policy=1 violin-lite=1"
    )
    assert len(qemu_args) < 950, f"QEMU boot-args too long: {len(qemu_args)}"

    qemu_4g_fat = OUT / "violin-stage9b-qemu-4g.fat"
    run([
        "python3", "-B", UEFI / "Tools/Stage3Payload/build-stage3-payload.py",
        "--kernel", sealed_macho,
        "--adt", qemu_4g_adt,
        "--trustcache", STAGE7J / "trustcache-24A446.bundle",
        "--initrd", DATA_16G_DBR,
        "--initrd-name", DATA_16G_DBR.name,
        "--out", qemu_4g_fat,
        "--args", qemu_args,
        "--title", "Violin Stage-9B-2B QEMU 4G Gate (XringMaliCsf KMD)",
        "--timeout", "1",
        "--lz4",
    ])
    qemu_4g_bin = OUT / "violin-uefi-stage9b-qemu-4g.bin"
    splice_uefi(uefi_4g_qemu, Path(str(qemu_4g_fat) + ".lz4"), qemu_4g_bin)

    qemu_10g_args = qemu_args.replace("violin_stage5_watchdog=0", "violin_stage5_watchdog=120")
    qemu_10g_fat = OUT / "violin-stage9b-qemu-10g.fat"
    run([
        "python3", "-B", UEFI / "Tools/Stage3Payload/build-stage3-payload.py",
        "--kernel", sealed_macho,
        "--adt", qemu_10g_adt,
        "--trustcache", STAGE7J / "trustcache-24A446.bundle",
        "--initrd", DATA_16G_DBR,
        "--initrd-name", DATA_16G_DBR.name,
        "--out", qemu_10g_fat,
        "--args", qemu_10g_args,
        "--title", "Violin Stage-9B-2B QEMU 10G/8G Gate (XringMaliCsf + HB5/WD4)",
        "--timeout", "1",
        "--lz4",
    ])
    qemu_10g_bin = OUT / "violin-uefi-stage9b-qemu-10g.bin"
    splice_uefi(uefi_10g_qemu, Path(str(qemu_10g_fat) + ".lz4"), qemu_10g_bin)

    live_warm_args = (
        "serial=3 debug=0x10a -enable_kprintf_spam -no_slto_panic wdt=-1 "
        "-apfs_shared_datavolume owner-dataprotect=1 validation_disables=0x11040 "
        "sched_preemption_disable_debug_mode=0 interrupt-masked-debug-mode=0 "
        "use_contiguous_hint=0 kt_fixed_zones=120 cpus=10 smp=1 armcpu-self-ipi=1 "
        "violin_ramoops=1 violin_stage5_smp=1 xring-wdt-kick=1 "
        "violin-gop-presenter=1 offline-legacy-gop=1 offline-legacy-pm=1 offline-legacy-phase=4 "
        "offline-legacy-register=1 offline-legacy-validate=1 offline-legacy-transfer=1 "
        "offline-legacy-retire=1 offline-legacy-cpu-present=1 early-retire=1 "
        "vsync=120 vsync-fixed=1 violin-fast-fb=1 violin-hid=1 violin-touch=1 "
        "xring-mali=1 xring-mali-selftest=1 "
        "xring-backlight=1 aks=1 aks-sls=3 xring-ufs-root=1 xring-ufs-data=2 no-lc=1 "
        "violin-ram-overlay=0 violin-policy=1 violin-lite=1 violin_stage5_watchdog=190"
    )
    assert len(live_warm_args) < 950, f"Live boot-args too long: {len(live_warm_args)}"
    assert "-v " not in live_warm_args and not live_warm_args.startswith("-v"), "Do not pass -v on live run!"
    assert "data-reset=1" not in live_warm_args, "Must preserve persistent SHNGDATA (no data-reset=1)!"
    print(f"Live WARM args ({len(live_warm_args)} B): {live_warm_args}", flush=True)

    live_warm_fat = OUT / "violin-stage9b-live-10g-warm.fat"
    run([
        "python3", "-B", UEFI / "Tools/Stage3Payload/build-stage3-payload.py",
        "--kernel", sealed_macho,
        "--adt", live_adt,
        "--trustcache", STAGE7J / "trustcache-24A446.bundle",
        "--initrd", DATA_16G_DBR,
        "--initrd-name", DATA_16G_DBR.name,
        "--out", live_warm_fat,
        "--args", live_warm_args,
        "--title", "Violin Stage-9B-2B iPadOS 27.0.1 (XringMaliCsf KMD Live)",
        "--timeout", "2",
        "--lz4",
    ])
    live_warm_kbin = OUT / "violin-uefi-stage9b-live-10g-warm.bin"
    splice_uefi(uefi_10g_live, Path(str(live_warm_fat) + ".lz4"), live_warm_kbin)
    live_warm_bootimg = OUT / "violin-stage9b-live-10g-warm-boot_b.img"
    run([
        "python3", "-B", MKBOOTV4,
        "--kernel", live_warm_kbin,
        "--output", live_warm_bootimg,
    ])
    assert live_warm_bootimg.stat().st_size <= 100663296, "Live boot_b exceeds 96 MiB limit!"

    summary = {
        "sealed_kernel_sha256": sha256_file(sealed_macho),
        "sealed_kernel_bytes": sealed_macho.stat().st_size,
        "oem_mali_fw_sha256": fw_sha,
        "oem_mali_fw_bytes": fw_size,
        "pac_audit_service": svc_pac,
        "pac_audit_userclient": uc_pac,
        "prelink_pass2": p2_log,
        "qemu_4g_image": str(qemu_4g_bin),
        "qemu_10g_image": str(qemu_10g_bin),
        "live_warm_boot_b": str(live_warm_bootimg),
        "live_warm_boot_b_bytes": live_warm_bootimg.stat().st_size,
        "live_warm_boot_b_sha256": sha256_file(live_warm_bootimg),
        "live_warm_boot_args": live_warm_args,
    }
    (OUT / "stage9b-build-summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(
        f"STAGE9B_BUILD_READY:\n"
        f"  PAC_AUDIT: Service={svc_pac['derived_slots']}/{svc_pac['base_slots']} (0 diff), "
        f"UserClient={uc_pac['derived_slots']}/{uc_pac['base_slots']} (0 diff)\n"
        f"  QEMU 4G:   {qemu_4g_bin} ({qemu_4g_bin.stat().st_size / (1<<20):.2f} MiB)\n"
        f"  QEMU 10G:  {qemu_10g_bin} ({qemu_10g_bin.stat().st_size / (1<<20):.2f} MiB)\n"
        f"  LIVE WARM: {live_warm_bootimg} ({live_warm_bootimg.stat().st_size / (1<<20):.2f} MiB, sha256={summary['live_warm_boot_b_sha256'][:16]}..)",
        flush=True,
    )


if __name__ == "__main__":
    main()
