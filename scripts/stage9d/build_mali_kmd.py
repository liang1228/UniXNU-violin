#!/usr/bin/env python3
"""
Build Stage-9B-3 Kernel Driver Archives:
  1. libXringMaliCsf.a (XringMaliCsfCore.o + XringMaliCsfKmdCore.o + XringMaliCsf.o + MaliCsfFwBlob.o)
  2. libXringMaliAccelerator.late.a (XringMaliAccelerator.late.o + original-bindings.o + original-addresses.o)

Runs:
  - Host ASan+UBSan TDD + freestanding AArch64 compile check
  - OEM mali_csffw.bin SHA-256 verification (strictly under ${UNIXNU_OUT_DIR:-./out}/, never in git)
  - Full arm64e PAC vtable audit on XringMaliCsf, AGXDeviceUserClient, and AGXAccelerator
"""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import struct
import subprocess
import sys

SCRIPT_DIR = Path(__file__).resolve().parent
VIOLIN = Path(os.environ.get("UNIXNU_VIOLIN_DIR", str(SCRIPT_DIR.parents[1])))
SOURCE_ROOT = VIOLIN.parent
UNIXNU = Path(os.environ.get("UNIXNU_DIR", str(SOURCE_ROOT / "UniXNU")))
COMMON = Path(os.environ.get("UNIXNU_COMMON_DIR", str(SOURCE_ROOT / "UniXNU-xring-o1-common")))

STAGE7J = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage7j-qemu-launchd"
OUT = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage9d-mali-metal/kmd"

OEM_MALI_FW = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage9-gpu/firmware/mali_csffw.bin"
OEM_MALI_FW_SHA256 = "30f1a912a6bc507b1e562e91755aeffd1184a7cb73793dc5b9e24edfbe08b181"
OEM_MALI_FW_BYTES = 307200

TOOLCHAIN = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "toolchain-arm64e"
CLT = TOOLCHAIN / "CommandLineTools/usr"
XCTC = TOOLCHAIN / "XcodeDefault.xctoolchain/usr"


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


def make_compile_cmd(rec: dict, src: Path, out_o: Path, extra_args: list[str]) -> list[str]:
    args = rec["arguments"]
    cmd: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == rec["file"]:
            cmd.append(str(src))
        elif a == "-o":
            cmd.extend(["-o", str(out_o)])
            i += 1
        elif a in ("-MF", "-MT", "-MQ", "-MJ"):
            i += 1
        elif a in ("-MD", "-MMD", "-MP"):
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
    assert OEM_MALI_FW.is_file(), f"Missing OEM Mali CSF FW: {OEM_MALI_FW}"
    assert OEM_MALI_FW.stat().st_size == OEM_MALI_FW_BYTES
    assert sha256_file(OEM_MALI_FW) == OEM_MALI_FW_SHA256

    OUT.mkdir(parents=True, exist_ok=True)
    obj_dir = OUT / "obj"
    obj_dir.mkdir(parents=True, exist_ok=True)

    tree = STAGE7J / "tree"
    env = linux_env(tree)
    host_env = dict(os.environ)
    host_env["PATH"] = "/usr/bin:/bin"

    mali_dir = COMMON / "drivers/XringMaliCsf"

    # 1. Host ASan+UBSan TDD + freestanding AArch64 check
    run(["bash", mali_dir / "tests/run_tdd.sh"], env=host_env)

    # 2. Load helper modules from repo
    spec = importlib.util.spec_from_file_location("bvs", VIOLIN / "scripts/build-violin-source-storage.py")
    bvs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bvs)
    os.environ["UNIXNU_XNU_ARCH"] = "arm64e"
    os.environ["UNIXNU_IOS_VERSION"] = "27.0.1"
    kt = bvs.load_module("kernel_target", UNIXNU / "scripts/kernel_target.py")
    sys.path.insert(0, str(UNIXNU / "kits/XnuPrelink"))
    from native_prelink import macho as ordinary_macho

    def parse_arm64e_macho(data: bytes):
        if len(data) >= 12 and (struct.unpack_from("<I", data, 8)[0] & 0xFF) == 2:
            data = data[:8] + bytes(4) + data[12:]
        return ordinary_macho(data)

    obj_base = tree / "build/xnu/ios-obj/DEVELOPMENT_ARM64_BCM2837"
    cpp_rec = json.loads((obj_base / "iokit/DEVELOPMENT/IOPlatformExpert.cpo.json").read_text().strip().rstrip(","))
    c_rec = json.loads((obj_base / "bsd/DEVELOPMENT/bsd_init.o.json").read_text().strip().rstrip(","))
    vm_compat_h = STAGE7J / "storage/stage7j_xnu12377_vm_compat.h"
    ar = bvs.find_tool(["llvm-ar", "llvm-ar-21", "llvm-ar-20", "ar"])
    objcopy = str(TOOLCHAIN / "llvm/bin/llvm-objcopy")
    if not Path(objcopy).is_file():
        objcopy = bvs.find_tool(["llvm-objcopy", "llvm-objcopy-21", "llvm-objcopy-20"])
    clang_bin = str(TOOLCHAIN / "llvm/bin/clang")

    # 3. Compile XringMaliCsfCore.c, XringMaliCsfKmdCore.c, XringMaliCsf.cpp, MaliCsfFwBlob.S
    c_extra = ["-std=c11", "-Wall", "-Wextra", "-Werror", "-I", str(mali_dir)]
    core_o = obj_dir / "XringMaliCsfCore.o"
    run(make_compile_cmd(c_rec, mali_dir / "XringMaliCsfCore.c", core_o, c_extra),
        env=env, cwd=c_rec["directory"], log_path=obj_dir / "XringMaliCsfCore.log")
    kt.check_object(core_o.read_bytes(), core_o.name)

    kmd_core_o = obj_dir / "XringMaliCsfKmdCore.o"
    run(make_compile_cmd(c_rec, mali_dir / "XringMaliCsfKmdCore.c", kmd_core_o, c_extra),
        env=env, cwd=c_rec["directory"], log_path=obj_dir / "XringMaliCsfKmdCore.log")
    kt.check_object(kmd_core_o.read_bytes(), kmd_core_o.name)

    cpp_extra = [
        "-Wall", "-Wextra", "-Werror",
        "-Wno-unused-parameter",
        "-Wno-c99-designator",
        "-Wno-missing-designated-field-initializers",
        "-Wno-reorder-init-list",
        "-Wno-deprecated-enum-enum-conversion",
        "-Wno-unnecessary-virtual-specifier",
        "-Wno-overloaded-virtual",
        "-I", str(tree / ".cache/xnu-work/osfmk"),
        "-I", str(mali_dir),
        "-include", str(vm_compat_h),
    ]
    mali_o = obj_dir / "XringMaliCsf.o"
    run(make_compile_cmd(cpp_rec, mali_dir / "XringMaliCsf.cpp", mali_o, cpp_extra),
        env=env, cwd=cpp_rec["directory"], log_path=obj_dir / "XringMaliCsf.log")
    kt.check_object(mali_o.read_bytes(), mali_o.name)

    # Assemble build-local OEM Mali CSF firmware blob
    fw_s = obj_dir / "MaliCsfFwBlob.S"
    fw_o = obj_dir / "MaliCsfFwBlob.o"
    fw_s.write_text(
        ".section __DATA,__const\n"
        ".p2align 4\n"
        ".globl _xring_mali_fw_blob\n"
        "_xring_mali_fw_blob:\n"
        f'.incbin "{OEM_MALI_FW}"\n'
        ".p2align 2\n"
        ".globl _xring_mali_fw_size\n"
        "_xring_mali_fw_size:\n"
        f".long {OEM_MALI_FW_BYTES}\n"
    )
    run([clang_bin, "-target", "arm64e-apple-ios27.0", "-c", str(fw_s), "-o", str(fw_o)], env=env)
    kt.check_object(fw_o.read_bytes(), fw_o.name)

    mali_a = OUT / "libXringMaliCsf.a"
    mali_a.unlink(missing_ok=True)
    run([ar, "rcs", str(mali_a), str(core_o), str(kmd_core_o), str(mali_o), str(fw_o)], env=env)

    # 4. Build late-init AGXAccelerator : public IOAcceleratorES against ioaccelerator-base-abi-24A446.json
    plan_path = UNIXNU / "scripts/data/ioaccelerator-base-abi-24A446.json"
    plan = json.loads(plan_path.read_text())
    assert not plan["operational_overrides"] and plan["instance_bytes"] == 136 and plan["virtual_entries"] == 168

    accel_o = obj_dir / "XringMaliAccelerator.o"
    run(make_compile_cmd(cpp_rec, mali_dir / "XringMaliAccelerator.cpp", accel_o, cpp_extra),
        env=env, cwd=cpp_rec["directory"], log_path=obj_dir / "XringMaliAccelerator.log")
    kt.check_object(accel_o.read_bytes(), accel_o.name)

    raw = accel_o.read_bytes()
    im = parse_arm64e_macho(raw)
    st = next(p for c, p, _ in im["commands"] if c == 2)
    at, count, strings, _ = struct.unpack_from("<4I", raw, st + 8)
    syms = []
    for k in range(count):
        ix, kind, _sec, _desc, va = struct.unpack_from("<IBBHQ", raw, at + k * 16)
        syms.append((raw[strings + ix:raw.index(b"\0", strings + ix)].decode(), va, kind))

    mangled = "15IOAcceleratorES"
    bindings = {
        f"__ZN{mangled}C2EPK11OSMetaClass": int(plan["protected_compatible_constructor_aliases"][0], 16),
        f"__ZN{mangled}D2Ev": int(plan["nondeleting_destructor"], 16),
        f"__ZN{mangled}10gMetaClassE": int(plan["metaclass"], 16),
    }
    undef = {n for n, _, k in syms if k == 1 and mangled in n}
    extra_undef = undef - set(bindings)
    assert not extra_undef and (undef & set(bindings)), f"Unexpected IOAcceleratorES imports: {sorted(extra_undef)}"

    slide = int(plan["collection_slide"], 16)
    text_s, addr_s = ".text\n.p2align 2\n", ""
    for n, a in sorted(bindings.items()):
        if n not in undef:
            continue
        if n.endswith("gMetaClassE"):
            addr_s += f".globl {n}\n.set {n}, {a + slide:#x}\n"
        else:
            addr_s += f".globl {n}.original\n.set {n}.original, {a + slide:#x}\n"
            text_s += f".globl {n}\n{n}:\n bti c\n b {n}.original\n"

    bind_s = obj_dir / "agx-original-bindings.S"
    addr_s_path = obj_dir / "agx-original-addresses.S"
    bind_o = obj_dir / "agx-original-bindings.o"
    addr_o = obj_dir / "agx-original-addresses.o"
    bind_s.write_text(text_s)
    addr_s_path.write_text(addr_s)
    run([clang_bin, "-target", "arm64e-apple-ios27.0", "-c", str(bind_s), "-o", str(bind_o)], env=env)
    run([clang_bin, "-target", "arm64e-apple-ios27.0", "-c", str(addr_s_path), "-o", str(addr_o)], env=env)

    accel_late_o = obj_dir / "XringMaliAccelerator.late.o"
    run([
        objcopy,
        "--remove-section=__DATA,__mod_init_func",
        "--globalize-symbol=__GLOBAL__sub_I_XringMaliAccelerator.cpp",
        str(accel_o), str(accel_late_o),
    ], env=env)

    def get_text_bytes(p: Path) -> bytes:
        b = p.read_bytes()
        sec = next(s for g in parse_arm64e_macho(b)["segments"] for s in g["sections"] if s["name"] == "__text")
        return b[sec["fileoff"]:sec["fileoff"] + sec["size"]]

    assert get_text_bytes(accel_o) == get_text_bytes(accel_late_o), "llvm-objcopy modified __text unexpectedly!"

    accel_a = OUT / "libXringMaliAccelerator.late.a"
    accel_a.unlink(missing_ok=True)
    run([ar, "rcs", str(accel_a), str(accel_late_o), str(bind_o), str(addr_o)], env=env)

    # 5. arm64e PAC vtable audit on all 3 classes
    iosvc_cpo = obj_base / "iokit/DEVELOPMENT/IOService.cpo"
    iouc_cpo = obj_base / "iokit/DEVELOPMENT/IOUserClient.cpo"
    pac_report = {
        "XringMaliCsf": audit_vtable_pac(bvs, mali_o, "__ZTV12XringMaliCsf", iosvc_cpo, "__ZTV9IOService"),
        "AGXDeviceUserClient": audit_vtable_pac(bvs, mali_o, "__ZTV19AGXDeviceUserClient", iouc_cpo, "__ZTV12IOUserClient"),
        "AGXAccelerator": audit_vtable_pac(bvs, accel_late_o, "__ZTV14AGXAccelerator", iosvc_cpo, "__ZTV9IOService"),
    }
    (OUT / "pac-vtable-audit.json").write_text(json.dumps(pac_report, indent=2) + "\n")
    print("PAC_VTABLE_AUDIT_PASS:", json.dumps(pac_report), flush=True)
    print(f"STAGE9B3_KMD_READY:\n  {mali_a}\n  {accel_a}", flush=True)


if __name__ == "__main__":
    main()
