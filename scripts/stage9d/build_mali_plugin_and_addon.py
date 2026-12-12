#!/usr/bin/env python3
"""Build NativeMaliMetal.bundle (arm64e, PAC-rewritten Rust bridge + Objective-C++ Metal frontend
+ embedded signed libvulkan_panfrost.dylib), pack unified Stage-9C and Stage-9D NGPUADD2 payloads
(combining Stage-8F wallpaper + AppSync + TrollStore 2.1.1 + NativeMaliMetal.bundle), and generate
trustcache-stage9d.bundle.

Runs natively on WSL Linux without macOS Xcode/codesign.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import struct
import subprocess
import sys
import tempfile

SCRIPT_DIR = Path(__file__).resolve().parent
VIOLIN = SCRIPT_DIR.parents[1]
SOURCE_ROOT = VIOLIN.parent
UNIXNU = SOURCE_ROOT / "UniXNU"
COMMON = SOURCE_ROOT / "UniXNU-xring-o1-common"

TOOLCHAIN = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "toolchain-arm64e"
LLVM_BIN = TOOLCHAIN / "llvm/bin"
CLT_BIN = TOOLCHAIN / "CommandLineTools/usr/bin"
STAGE8F = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage8f-wallpaper-trollstore"
SDK = STAGE8F / "sdk/iPhoneOS16.5.sdk"
LDID_HOST = STAGE8F / "host-ldid/ldid-host"
OUT = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage9d-mali-metal"

BRIDGE_A = OUT / "bridge/ios27/libmali_metal_bridge.a"
PANVK_DYLIB = OUT / "panvk/libvulkan_panfrost.dylib"
PANVK_INFO = OUT / "panvk/panvk-build-info.json"
VULKAN_INC = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage9c-mali-metal/src/mesa/include"
ABI_INC = COMMON / "drivers/XringMaliCsf"
ADRENO_METAL_DIR = OUT / "upstream/AdrenoMetal"
PLUGIN_MM = VIOLIN / "drivers/ViolinMaliMetal/NativeMaliMetalPlugin.mm"

PAC_RENAMES = {
    "_pthread_create": "_nmb_pac_pthread_create",
    "__tlv_atexit": "_nmb_pac_tlv_atexit",
    "_atexit": "_nmb_pac_atexit",
    "___cxa_atexit": "_nmb_pac_cxa_atexit",
    "__dyld_register_func_for_add_image": "_nmb_pac_dyld_register_func_for_add_image",
    "__Unwind_Backtrace": "_nmb_pac_Unwind_Backtrace",
    "_dlsym": "_nmb_pac_dlsym",
}


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def run(cmd, env=None, cwd=None):
    s = [str(c) for c in cmd]
    print(f"+ {' '.join(s)}", flush=True)
    subprocess.run(s, check=True, env=env, cwd=cwd)


def ensure_extra_framework_stubs(s8f, env: dict):
    """Ensure arm64e Mach-O stubs exist for Metal, IOSurface, CoreFoundation, and libobjc in SDK."""
    s8f.ensure_arm64e_stub_sdk()
    # Add iOS 17+ waitUntilSignaledValue:timeoutMS: protocol method to working SDK copy of MTLEvent.h
    mtl_event_h = SDK / "System/Library/Frameworks/Metal.framework/Headers/MTLEvent.h"
    if mtl_event_h.is_file():
        ev_txt = mtl_event_h.read_text(encoding="utf-8")
        if "waitUntilSignaledValue:" not in ev_txt:
            anchor = "@property (readwrite) uint64_t signaledValue;"
            assert anchor in ev_txt
            mtl_event_h.write_text(
                ev_txt.replace(
                    anchor,
                    "- (BOOL)waitUntilSignaledValue:(uint64_t)value timeoutMS:(uint64_t)milliseconds;\n\n" + anchor,
                    1,
                ),
                encoding="utf-8",
            )
            print("Patched working SDK copy Metal/MTLEvent.h with iOS 17 waitUntilSignaledValue:timeoutMS:", flush=True)
    clang = LLVM_BIN / "clang"
    ld = CLT_BIN / "ld"
    sys_stub = SDK / "usr/lib/libSystem.B.dylib"
    objc_stub = SDK / "usr/lib/libobjc.A.dylib"

    targets = [
        ("Metal", SDK / "System/Library/Frameworks/Metal.framework/Metal.tbd",
         SDK / "System/Library/Frameworks/Metal.framework/Metal"),
        ("IOSurface", SDK / "System/Library/Frameworks/IOSurface.framework/IOSurface.tbd",
         SDK / "System/Library/Frameworks/IOSurface.framework/IOSurface"),
        ("CoreFoundation", SDK / "System/Library/Frameworks/CoreFoundation.framework/CoreFoundation.tbd",
         SDK / "System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"),
    ]
    missing = [(name, tbd, out_p) for name, tbd, out_p in targets if not out_p.is_file()]
    if not missing:
        return

    with tempfile.TemporaryDirectory(prefix="metal-stubs-", dir=OUT) as td:
        w = Path(td)
        for name, tbd, out_p in missing:
            assert tbd.is_file(), f"Missing SDK TBD: {tbd}"
            install_name, compat, current, syms = s8f.parse_tbd_arm64e_exports(tbd)
            lines = [".text"]
            for s in syms:
                q = s.replace("\\", "\\\\").replace('"', '\\"')
                lines.append(".p2align 2")
                lines.append(f'.globl "{q}"')
                lines.append(f'"{q}":')
                lines.append("  ret")
            sp = w / f"{name}.s"
            op = w / f"{name}.o"
            sp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            run([clang, "-target", "arm64e-apple-ios27.0", "-c", sp, "-o", op], env=env)
            deps = [sys_stub]
            if objc_stub.is_file():
                deps.append(objc_stub)
            run([
                ld, "-dynamic", "-dylib", "-arch", "arm64e",
                "-platform_version", "ios", "27.0", "16.5",
                "-install_name", install_name,
                "-compatibility_version", compat,
                "-current_version", current,
                op, *deps, "-o", out_p,
            ], env=env)
            print(f"Generated arm64e Mach-O stub: {out_p.name} ({len(syms)} syms)", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()

    sys.path.insert(0, str(VIOLIN / "scripts/stage8f"))
    import build_appsync_and_trollstore as s8f

    for p in (BRIDGE_A, PANVK_DYLIB, PANVK_INFO, PLUGIN_MM, LDID_HOST):
        assert p.is_file(), f"Missing required input: {p}"

    env = dict(os.environ)
    env["PATH"] = f"{CLT_BIN}:{LLVM_BIN}:/usr/bin:/bin"
    env["LC_ALL"] = "C"
    env["ZERO_AR_DATE"] = "1"
    ensure_extra_framework_stubs(s8f, env)

    plugin_out = OUT / "plugin"
    if plugin_out.exists():
        shutil.rmtree(plugin_out)
    bundle = plugin_out / "NativeMaliMetal.bundle"
    bundle.mkdir(parents=True)

    # Compute source identity + gpu-build.json
    bridge_meta = json.loads(BRIDGE_A.with_suffix(".a.json").read_text())
    panvk_meta = json.loads(PANVK_INFO.read_text())
    src_hash = hashlib.sha256(PLUGIN_MM.read_bytes() + (ADRENO_METAL_DIR / "NativeBridgeMetalFrontend.mm").read_bytes()).hexdigest()
    (bundle / "gpu-build.json").write_text(json.dumps({
        "metal_source_sha256": src_hash,
        "target": "ios27",
        "driver": "panvk-v13-g925",
        "runtime": bridge_meta["identity"]["runtime"],
        "panvk_uuid": panvk_meta["uuid"],
        "cache_build": bridge_meta["identity"]["runtime"] + "-" + panvk_meta["uuid"],
    }, indent=2) + "\n")

    # 1. Redefine the 7 Rust callback-accepting imports for arm64e PAC boundary
    objcopy = next(p for p in [str(LLVM_BIN / "llvm-objcopy"), "/usr/bin/llvm-objcopy"] if Path(p).is_file())
    pac_bridge = plugin_out / "libmali_metal_bridge_pac.a"
    run([objcopy, *[f"--redefine-sym={a}={b}" for a, b in PAC_RENAMES.items()], BRIDGE_A, pac_bridge], env=env)

    # 2. Compile RustPacBoundary.c
    clang = LLVM_BIN / "clang"
    clangxx = LLVM_BIN / "clang++"
    base_flags = [
        "-target", "arm64e-apple-ios27.0",
        "-isysroot", str(SDK),
        f"-B{CLT_BIN}",
        "-O2", "-g", "-Wall", "-Wextra",
        "-fstack-protector-strong",
        f'-DNATIVE_METAL_BUILD_ID="{src_hash}"',
    ]
    boundary_o = plugin_out / "RustPacBoundary.o"
    run([
        clang, *base_flags, "-std=c11",
        "-I", VULKAN_INC,
        "-c", ADRENO_METAL_DIR / "bridge/RustPacBoundary.c",
        "-o", boundary_o,
    ], env=env)

    # 3. Compile & link NativeMaliMetal bundle executable
    exe = bundle / "NativeMaliMetal"
    link_map = plugin_out / "NativeMaliMetal.map"
    compat_h = VIOLIN / "drivers/ViolinMaliMetal/ViolinMetalCompat.h"
    run([
        clangxx, *base_flags,
        "-std=c++17", "-fobjc-arc", "-Wno-deprecated-declarations", "-Wno-unused-function",
        "-bundle",
        "-include", compat_h,
        "-I", ABI_INC,
        "-I", ADRENO_METAL_DIR,
        "-I", VULKAN_INC,
        "-x", "objective-c++",
        PLUGIN_MM,
        ADRENO_METAL_DIR / "NativeBridgeMetalFrontend.mm",
        "-x", "none",
        pac_bridge,
        boundary_o,
        f"-Wl,-map,{link_map}",
        "-Wl,-dead_strip",
        "-Wl,-ios_version_min,27.0",
        "-Wl,-fixup_chains",
        "-lobjc",
        "-framework", "Foundation",
        "-framework", "CoreFoundation",
        "-framework", "Metal",
        "-framework", "IOSurface",
        "-o", exe,
    ], env=env)

    # 4. Rewrite Rust indirect branches (blr/br -> bl/b nmb_pac_call_xN) for arm64e PAC
    run([sys.executable, "-B", UNIXNU / "scripts/rust-pac-rewrite.py", exe, link_map, "libmali_metal_bridge_pac.a"], env=env)

    # 5. Strip local symbols, move .dSYM outside bundle (never ship 278 MB debug symbols!), verify arm64e header
    dsym = bundle / "NativeMaliMetal.dSYM"
    if dsym.exists():
        dst_dsym = plugin_out / "NativeMaliMetal.dSYM"
        if dst_dsym.exists():
            shutil.rmtree(dst_dsym)
        shutil.move(str(dsym), str(dst_dsym))
    strip_bin = CLT_BIN / "strip" if (CLT_BIN / "strip").is_file() else Path("/usr/bin/llvm-strip")
    run([strip_bin, "-x", exe], env=env)
    hdr = exe.read_bytes()[:16]
    magic, cputype, subtype = struct.unpack_from("<III", hdr, 0)
    assert (magic, cputype, subtype & 0xFFFFFF) == (0xFEEDFACF, 0x100000C, 2), f"Bad Mach-O header: {(hex(magic), hex(cputype), hex(subtype))}"

    # 6. Place pre-signed 4 KiB libvulkan_panfrost.dylib inside NativeMaliMetal.bundle BEFORE outer bundle seal
    dst_panvk = bundle / "libvulkan_panfrost.dylib"
    shutil.copyfile(PANVK_DYLIB, dst_panvk)
    dst_panvk.chmod(0o755)
    panvk_sha_before = sha256_file(dst_panvk)

    # 7. Write Info.plist and shallow-sign NativeMaliMetal.bundle (-w preserves libvulkan_panfrost.dylib signature!)
    (bundle / "Info.plist").write_bytes(plistlib.dumps({
        "CFBundleIdentifier": "org.unixnu.NativeMaliMetal",
        "CFBundleExecutable": "NativeMaliMetal",
        "CFBundlePackageType": "BNDL",
        "CFBundleVersion": "1",
        "CFBundleShortVersionString": "1",
        "NSPrincipalClass": "NativeMaliMetalDevice",
        "MinimumOSVersion": "27.0",
    }, fmt=plistlib.FMT_XML))

    bundle_cs = s8f.sign_bundle_with_ldid(
        LDID_HOST, bundle, "NativeMaliMetal", "org.unixnu.NativeMaliMetal", work=plugin_out
    )
    assert sha256_file(dst_panvk) == panvk_sha_before, "Shallow bundle sign mutated libvulkan_panfrost.dylib!"
    panvk_cs = s8f.parse_macho_codesig(dst_panvk, verify_pages=True)
    print(f"VERIFIED NativeMaliMetal.bundle (exe cdhash={bundle_cs['cdhash']}, panvk cdhash={panvk_cs['cdhash']})", flush=True)

    # 8. Pack BOTH Stage-9C (unpublished) and Stage-9D (published) NGPUADD2 payloads
    #    preserving 100% of Stage-8F wallpaper + AppSync + TrollStore 2.1.1!
    s8f_overlays = STAGE8F / "overlays"
    s8f_appsync = STAGE8F / "appsync"
    base_dirs = [
        ("wallpaper", s8f_overlays / "wallpaper"),
        ("wallpaper-floating", s8f_overlays / "wallpaper-floating"),
        ("appsync/lib", s8f_appsync / "lib"),
        ("appsync/libexec", s8f_appsync / "libexec"),
        ("appsync/helper", s8f_appsync / "helper"),
        ("appsync/coreservices", s8f_appsync / "coreservices"),
        ("appsync/applications", s8f_appsync / "applications"),
    ]

    addons_9c = plugin_out / "addons-9c"
    addons_9d = plugin_out / "addons-9d"
    shutil.copytree(bundle, addons_9c / "NativeMaliMetal.bundle")
    shutil.copytree(bundle, addons_9d / "NativeMaliMetal.bundle")
    (addons_9d / "NativeMaliMetal.publish").write_text("stage9d-g925\n")

    addon_9c = OUT / "kernel-stage9c.gpuaddon"
    addon_9d = OUT / "kernel-stage9d.gpuaddon"
    n9c, _ = s8f.pack_ngpuadd2(addon_9c, base_dirs + [("addons", addons_9c)])
    n9d, _ = s8f.pack_ngpuadd2(addon_9d, base_dirs + [("addons", addons_9d)])

    # 9. Append NativeMaliMetal + libvulkan_panfrost.dylib CDHashes onto trustcache-stage8f.bundle
    base_tc = STAGE8F / "trustcache-stage8f.bundle"
    assert base_tc.is_file(), f"Missing Stage-8F trustcache: {base_tc}"
    out_tc = OUT / "trustcache-stage9d.bundle"
    new_hashes = sorted({bundle_cs["cdhash"], panvk_cs["cdhash"]})
    run([sys.executable, "-B", UNIXNU / "scripts/trust-append-module.py", base_tc, out_tc, *new_hashes], env=env)

    report = {
        "bundle": str(bundle),
        "exe_bytes": exe.stat().st_size,
        "exe_cdhash": bundle_cs["cdhash"],
        "panvk_bytes": dst_panvk.stat().st_size,
        "panvk_cdhash": panvk_cs["cdhash"],
        "addon_9c": str(addon_9c),
        "addon_9c_bytes": addon_9c.stat().st_size,
        "addon_9c_files": n9c,
        "addon_9c_sha256": sha256_file(addon_9c),
        "addon_9d": str(addon_9d),
        "addon_9d_bytes": addon_9d.stat().st_size,
        "addon_9d_files": n9d,
        "addon_9d_sha256": sha256_file(addon_9d),
        "trustcache": str(out_tc),
        "trustcache_bytes": out_tc.stat().st_size,
        "trustcache_sha256": sha256_file(out_tc),
        "added_cdhashes": new_hashes,
    }
    (OUT / "stage9d-userspace-report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(
        f"PASS: Stage-9C & Stage-9D Metal userspace stack ready!\n"
        f"  NativeMaliMetal.bundle: exe={exe.stat().st_size} B (cdhash={bundle_cs['cdhash']})\n"
        f"  libvulkan_panfrost:     {dst_panvk.stat().st_size} B (cdhash={panvk_cs['cdhash']})\n"
        f"  kernel-stage9c.gpuaddon:{addon_9c.stat().st_size / (1<<20):.2f} MiB ({n9c} files)\n"
        f"  kernel-stage9d.gpuaddon:{addon_9d.stat().st_size / (1<<20):.2f} MiB ({n9d} files)\n"
        f"  trustcache-stage9d:     {out_tc.stat().st_size} B (+{len(new_hashes)} CDHashes)",
        flush=True,
    )


if __name__ == "__main__":
    main()
