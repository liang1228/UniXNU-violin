#!/usr/bin/env python3
"""Stage-8F Step 3: Cross-compile AppSync 24A446 + arm64e ldid + TrollStore 2.1.1,
sign & strictly verify every Mach-O with real pinned Procursus ldid, pack NGPUADD2
kernel-stage8f.gpuaddon (wallpaper + wallpaper-floating + appsync + TrollStore.app),
and append all owner-signed CDHashes into trustcache-stage8f.bundle.

Runs natively on Linux WSL without macOS Xcode/codesign (uses toolchain-arm64e +
iPhoneOS16.5.sdk + host-compiled Procursus ldid + pure-Python CS verifier).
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
import tarfile
import tempfile
import zlib

SCRIPT_DIR = Path(__file__).resolve().parent
VIOLIN = SCRIPT_DIR.parents[1]
SOURCE_ROOT = VIOLIN.parent
UNIXNU = SOURCE_ROOT / "UniXNU"
APPSYNC_DIR = UNIXNU / "scripts/appsync"

TOOLCHAIN = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "toolchain-arm64e"
LLVM_BIN = TOOLCHAIN / "llvm/bin"
CLT_BIN = TOOLCHAIN / "CommandLineTools/usr/bin"
STAGE7J = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage7j-qemu-launchd"
OUT_ROOT = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage8f-wallpaper-trollstore"

SDK_PATH = OUT_ROOT / "sdk/iPhoneOS16.5.sdk"
SOURCES_DIR = OUT_ROOT / "sources"
OS_INPUTS = OUT_ROOT / "os-inputs"
OVERLAYS_DIR = OUT_ROOT / "overlays"
DEFAULT_TS_APP = Path(
    "/mnt/c/Users/<user>/.gemini/antigravity/brain/"
    "fc10f3a9-d608-4538-8e8a-80974e8896f3/scratch/trollstore_inspect/unpacked/TrollStore.app"
)

DYLIB_INSTALL_NAME = "/usr/lib/UniXNUAppSync.dylib"
SIGNER_LIB_NAME = "libunixnu-ldid.dylib"
SIGNER_INSTALL_NAME = "/usr/lib/" + SIGNER_LIB_NAME
SIGNER_EXPORT = "_unixnu_ldid_sign_bundle"

HELPER_REL = (
    "System/Library/PrivateFrameworks/MobileInstallation.framework/XPCServices/"
    "com.apple.MobileInstallationHelperService.xpc"
)
SPRINGBOARD_REL = "System/Library/CoreServices/SpringBoard.app"
SPRINGBOARD_COPY = "coreservices/SpringBoard.app"

PINS = {
    "usr/libexec/installd": (
        "libexec/installd",
        "5c80de3423681dec4c8c16dce4d8dd86d26039e8d29639b8b2cd1f53d187aac1",
    ),
    "usr/libexec/backboardd": (
        "libexec/backboardd",
        "fbba7fd2925990dd859b24629ecab5cdbf6f2fac8c1c357ec0f9e412ded75559",
    ),
    HELPER_REL + "/com.apple.MobileInstallationHelperService": (
        "helper/com.apple.MobileInstallationHelperService",
        "154bb529fd044777c0f823740955f65b0ba96a169d3953df5d117e9b8b5e1914",
    ),
    SPRINGBOARD_REL + "/SpringBoard": (
        "coreservices/SpringBoard.app/SpringBoard",
        "85dfb1b386ee009dfc0b7eb914c66aa7646d062254d18881a99647b55d7ffaee",
    ),
}

OPENSSL_CONFIG = """my %targets = (
    "unixnu-ios" => {
        inherit_from     => [ "ios-common" ],
        cflags           => add("-fno-common"),
        lib_cppflags     => add("-DL_ENDIAN"),
        bn_ops           => "SIXTY_FOUR_BIT_LONG RC4_CHAR",
    },
);
"""

MACHO_MAGICS = (b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf")
# Empty CSMAGIC_REQUIREMENTS SuperBlob (12 B, count=0): matches Apple `codesign --sign -`
# and original 24A446 ad-hoc binaries so MICodeSigningVerifier never evaluates ldid's
# synthetic Apple WWDR certificate Designated Requirement on ad-hoc binaries.
EMPTY_REQ_BYTES = bytes.fromhex("fade0c010000000c00000000")
EMPTY_REQ_SHA256 = hashlib.sha256(EMPTY_REQ_BYTES).digest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def run(cmd, env=None, cwd=None, capture=False):
    s = [str(c) for c in cmd]
    if not capture:
        print(f"+ {' '.join(s)}", flush=True)
    return subprocess.run(s, check=True, env=env, cwd=cwd, capture_output=capture, text=capture)


def parse_macho_codesig(path: Path, verify_pages: bool = True, bundle_dir: Path | None = None) -> dict:
    """Strictly parse and verify 64-bit Mach-O LC_CODE_SIGNATURE (SHA-256 CDHash, pages, entitlements, bundle slots)."""
    data = path.read_bytes()
    magic = struct.unpack_from("<I", data, 0)[0]
    assert magic == 0xFEEDFACF, f"{path}: expected 64-bit Mach-O, got {hex(magic)}"
    ncmds = struct.unpack_from("<I", data, 16)[0]
    pos = 32
    cs_off = cs_sz = 0
    for _ in range(ncmds):
        cmd, cmdsz = struct.unpack_from("<II", data, pos)
        if cmd == 0x1D:  # LC_CODE_SIGNATURE
            cs_off, cs_sz = struct.unpack_from("<II", data, pos + 8)
            break
        pos += cmdsz
    assert cs_off and cs_sz and cs_off + cs_sz <= len(data), f"{path}: missing/truncated LC_CODE_SIGNATURE"
    cs = data[cs_off : cs_off + cs_sz]
    sb_magic, sb_len, count = struct.unpack_from(">III", cs, 0)
    assert sb_magic == 0xFADE0CC0, f"{path}: bad SuperBlob magic {hex(sb_magic)}"
    assert sb_len <= cs_sz, f"{path}: SuperBlob exceeds LC_CODE_SIGNATURE"

    slots = {}
    for i in range(count):
        btype, boff = struct.unpack_from(">II", cs, 12 + i * 8)
        bmagic, blen = struct.unpack_from(">II", cs, boff)
        slots[btype] = (bmagic, cs[boff : boff + blen])

    # Extract XML & DER entitlements
    xml_ent_bytes = b""
    xml_ent_dict = {}
    if 0x5 in slots:
        bmagic, blob = slots[0x5]
        assert bmagic == 0xFADE7171, f"{path}: bad XML entitlement magic {hex(bmagic)}"
        xml_ent_bytes = blob[8:]
        xml_ent_dict = plistlib.loads(xml_ent_bytes) if xml_ent_bytes.strip() else {}
    has_der_ent = 0x7 in slots and slots[0x7][0] == 0xFADE7172

    # Pick SHA-256 CodeDirectory (slot 0x0 or alternate 0x1000)
    cds = []
    for slot_id in sorted(slots):
        bmagic, blob = slots[slot_id]
        if bmagic == 0xFADE0C02:
            (
                ver,
                flags,
                hash_off,
                ident_off,
                n_spec,
                n_code,
                code_limit,
                hash_size,
                hash_type,
                platform,
                page_size_log2,
            ) = struct.unpack_from(">IIIIIIIBBBB", blob, 8)
            ident_end = blob.index(b"\0", ident_off)
            ident = blob[ident_off:ident_end].decode("utf-8")
            page_size = (1 << page_size_log2) if page_size_log2 else 0
            if hash_type == 2:
                cdhash = hashlib.sha256(blob).digest()[:20].hex()
            elif hash_type == 1:
                cdhash = hashlib.sha1(blob).digest().hex()
            else:
                cdhash = ""
            cds.append({
                "slot": slot_id,
                "version": ver,
                "flags": flags,
                "hash_off": hash_off,
                "n_spec": n_spec,
                "n_code": n_code,
                "code_limit": code_limit,
                "hash_size": hash_size,
                "hash_type": hash_type,
                "platform": platform,
                "page_size": page_size,
                "identifier": ident,
                "cdhash": cdhash,
                "blob": blob,
            })

    sha256_cds = [c for c in cds if c["hash_type"] == 2]
    assert sha256_cds, f"{path}: no SHA-256 CodeDirectory found (cds={[(c['slot'], c['hash_type']) for c in cds]})"
    cd = sha256_cds[0]

    if verify_pages:
        assert cd["slot"] == 0, f"{path}: expected primary slot 0 SHA-256 CD, got slot {hex(cd['slot'])}"
        assert len(cds) == 1, f"{path}: unexpected extra/alternate CodeDirectories: {[hex(c['slot']) for c in cds]}"
        assert 0x10000 not in slots or len(slots[0x10000][1]) <= 8, f"{path}: unexpected CMS blob present!"
        assert (cd["flags"] & 0x2) != 0, f"{path}: missing CS_ADHOC flag (flags={hex(cd['flags'])})"
        assert cd["page_size"] == 4096, f"{path}: expected 4096-byte pages, got {cd['page_size']}"
        assert cd["hash_size"] == 32, f"{path}: expected 32-byte SHA-256 hashes, got {cd['hash_size']}"
        assert cd["code_limit"] == cs_off, f"{path}: code_limit {cd['code_limit']} != cs_off {cs_off}"

        # Verify every 4 KiB code page hash
        expected_pages = (cd["code_limit"] + 4095) // 4096
        assert cd["n_code"] == expected_pages, f"{path}: n_code {cd['n_code']} != {expected_pages}"
        blob = cd["blob"]
        for p_idx in range(cd["n_code"]):
            p_start = p_idx * 4096
            p_end = min(p_start + 4096, cd["code_limit"])
            want = blob[cd["hash_off"] + p_idx * 32 : cd["hash_off"] + (p_idx + 1) * 32]
            got = hashlib.sha256(data[p_start:p_end]).digest()
            assert got == want, f"{path}: code page {p_idx} SHA-256 mismatch!"

        # Verify empty requirements slot 0x2 and special slot -2
        assert 0x2 in slots and slots[0x2][1] == EMPTY_REQ_BYTES, (
            f"{path}: slot 0x2 must be empty 12B CSMAGIC_REQUIREMENTS, got {slots.get(0x2, (None, b''))[1].hex()}"
        )
        assert cd["n_spec"] >= 2, f"{path}: n_spec {cd['n_spec']} < 2"
        want_req = blob[cd["hash_off"] - 2 * 32 : cd["hash_off"] - 1 * 32]
        assert want_req == EMPTY_REQ_SHA256, f"{path}: special slot -2 hash mismatch!"

        # Verify bundle Info.plist (-1) and _CodeSignature/CodeResources (-3) when bundle-signed
        if bundle_dir is not None:
            info_p = bundle_dir / "Info.plist"
            cr_p = bundle_dir / "_CodeSignature/CodeResources"
            assert info_p.is_file(), f"{bundle_dir}: missing Info.plist"
            assert cr_p.is_file(), f"{bundle_dir}: missing _CodeSignature/CodeResources"
            assert cd["n_spec"] >= 3, f"{path}: bundle n_spec {cd['n_spec']} < 3"
            want_info = blob[cd["hash_off"] - 1 * 32 : cd["hash_off"]]
            got_info = hashlib.sha256(info_p.read_bytes()).digest()
            assert got_info == want_info, f"{path}: special slot -1 (Info.plist) mismatch!"
            want_cr = blob[cd["hash_off"] - 3 * 32 : cd["hash_off"] - 2 * 32]
            got_cr = hashlib.sha256(cr_p.read_bytes()).digest()
            assert got_cr == want_cr, f"{path}: special slot -3 (CodeResources) mismatch!"

        # Verify special slot hashes for XML entitlements (-5) and DER entitlements (-7)
        for spec_idx, slot_key in ((5, 0x5), (7, 0x7)):
            if slot_key in slots and cd["n_spec"] >= spec_idx:
                want = blob[cd["hash_off"] - spec_idx * 32 : cd["hash_off"] - (spec_idx - 1) * 32]
                got = hashlib.sha256(slots[slot_key][1]).digest()
                assert got == want, f"{path}: special slot -{spec_idx} hash mismatch!"

    return {
        "identifier": cd["identifier"],
        "cdhash": cd["cdhash"],
        "flags": cd["flags"],
        "hash_type": cd["hash_type"],
        "page_size": cd["page_size"],
        "xml_entitlements": xml_ent_dict,
        "xml_entitlements_bytes": xml_ent_bytes,
        "has_der_entitlements": has_der_ent,
        "slots": sorted(slots.keys()),
    }


def extract_sources(work: Path) -> dict:
    meta = json.loads((APPSYNC_DIR / "signer-sources.json").read_text())
    out = {}
    for name, rec in meta.items():
        arc = SOURCES_DIR / (rec["directory"] + ".tar.gz")
        assert arc.is_file(), f"Missing verified source tarball: {arc}"
        assert sha256_file(arc) == rec["sha256"], f"SHA-256 mismatch for {arc}"
        with tarfile.open(arc) as tf:
            tf.extractall(work, filter="data")
        out[name] = work / rec["directory"]
    return out


def build_host_ldid() -> Path:
    cache = OUT_ROOT / "host-ldid"
    cache.mkdir(parents=True, exist_ok=True)
    tool = cache / "ldid-host"
    stamp = cache / "sha256"
    patch_sha = sha256_file(APPSYNC_DIR / "ldid-adhoc.patch")
    if tool.is_file() and stamp.is_file() and stamp.read_text().strip() == f"{sha256_file(tool)}:{patch_sha}":
        print(f"Reusing cached host ldid: {tool}", flush=True)
        return tool

    with tempfile.TemporaryDirectory(prefix="host-ldid-", dir=cache) as td:
        work = Path(td)
        srcs = extract_sources(work)
        plist = srcs["libplist"]
        (work / "config.h").write_text(
            "\n".join(
                "#define " + n + " 1"
                for n in (
                    "HAVE_STRDUP", "HAVE_STRNDUP", "HAVE_STRERROR", "HAVE_GMTIME_R",
                    "HAVE_LOCALTIME_R", "HAVE_TIMEGM", "HAVE_STRPTIME", "HAVE_MEMMEM",
                    "HAVE_TM_TM_GMTOFF", "HAVE_TM_TM_ZONE", "__LITTLE_ENDIAN__",
                )
            )
            + '\n#define PACKAGE_VERSION "2.7.0"\n'
        )
        objs = []
        plist_srcs = sorted((plist / "src").glob("*.c")) + [
            p for p in sorted((plist / "libcnary").glob("*.c")) if p.name != "cnary.c"
        ]
        for src in plist_srcs:
            obj = work / (src.stem + ".o")
            run([
                "gcc", "-O2", "-DHAVE_CONFIG_H", "-DLIBPLIST_STATIC",
                "-I", work, "-I", plist / "include", "-I", plist / "src",
                "-I", plist / "libcnary/include", "-c", src, "-o", obj,
            ])
            objs.append(obj)
        run(["ar", "rcs", work / "libplist.a", *objs])
        ldid = srcs["ldid"]
        run(["patch", "-p1", "-i", APPSYNC_DIR / "ldid-adhoc.patch"], cwd=ldid)
        run([
            "g++", "-std=c++11", "-O2", '-DLDID_VERSION="UniXNU-af86971"',
            "-I", ldid, "-I", plist / "include",
            ldid / "ldid.cpp", work / "libplist.a", "-lcrypto", "-o", tool,
        ])
        tool.chmod(0o755)
        stamp.write_text(f"{sha256_file(tool)}:{patch_sha}\n")
    print(f"Built host Linux ldid -> {tool}", flush=True)
    return tool


def cross_env() -> dict:
    env = dict(os.environ)
    env["PATH"] = f"{CLT_BIN}:{LLVM_BIN}:/usr/bin:/bin"
    env["LC_ALL"] = "C"
    env["ZERO_AR_DATE"] = "1"
    return env


def parse_tbd_arm64e_exports(tbd_path: Path) -> tuple[str, str, str, list[str]]:
    """Parse a TAPI v4 .tbd (possibly multi-document) for arm64e-ios exported symbols."""
    import re
    import yaml

    raw = re.sub(r"^---\s+!tapi-tbd\S*", "---", tbd_path.read_text(encoding="utf-8"), flags=re.M)
    docs = list(yaml.safe_load_all(raw))
    top = docs[0]
    install_name = str(top["install-name"])
    compat = str(top.get("compatibility-version", "1.0.0"))
    current = str(top.get("current-version", "1.0.0"))
    syms = set()
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        for block in (doc.get("exports", []) or []) + (doc.get("reexports", []) or []):
            targets = block.get("targets", []) or []
            if not any(t in ("arm64e-ios", "arm64-ios") for t in targets):
                continue
            for key in ("symbols", "weak-symbols"):
                for s in block.get(key, []) or []:
                    s = str(s)
                    if s.startswith("$ld$"):
                        continue
                    syms.add(s)
            for c in block.get("objc-classes", []) or []:
                syms.add(f"_OBJC_CLASS_$_{c}")
                syms.add(f"_OBJC_METACLASS_$_{c}")
            for e in block.get("objc-eh-types", []) or []:
                syms.add(f"_OBJC_EHTYPE_$_{e}")
            for iv in block.get("objc-ivars", []) or []:
                syms.add(f"_OBJC_IVAR_$_{iv}")
    return install_name, compat, current, sorted(syms)


def ensure_arm64e_stub_sdk() -> None:
    """Generate genuine arm64e Mach-O .dylib stubs inside SDK_PATH for Apple ld64-956.6 (built without libtapi)."""
    stamp = SDK_PATH / ".unixnu-arm64e-stubs-v2"
    foundation_stub = SDK_PATH / "System/Library/Frameworks/Foundation.framework/Foundation"
    cxx_stub = SDK_PATH / "usr/lib/libc++.1.dylib"
    sys_stub = SDK_PATH / "usr/lib/libSystem.B.dylib"
    if stamp.is_file() and foundation_stub.is_file() and cxx_stub.is_file() and sys_stub.is_file():
        return

    env = cross_env()
    clang = LLVM_BIN / "clang"
    ld = CLT_BIN / "ld"

    with tempfile.TemporaryDirectory(prefix="arm64e-stubs-", dir=OUT_ROOT) as td:
        w = Path(td)

        def build_stub(tag: str, install_name: str, compat: str, current: str, syms: list[str], out_path: Path, deps=(), reexports=()):
            # Quote symbols in Mach-O assembler so C++/ObjC/special names assemble cleanly
            lines = [".text"]
            for s in syms:
                q = s.replace("\\", "\\\\").replace('"', '\\"')
                lines.append(".p2align 2")
                lines.append(f'.globl "{q}"')
                lines.append(f'"{q}":')
                lines.append("  ret")
            sp = w / f"{tag}.s"
            op = w / f"{tag}.o"
            sp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            run([clang, "-target", "arm64e-apple-ios27.0", "-c", sp, "-o", op], env=env, capture=True)
            cmd = [
                ld, "-dynamic", "-dylib", "-arch", "arm64e",
                "-platform_version", "ios", "27.0", "16.5",
                "-install_name", install_name,
                "-compatibility_version", compat,
                "-current_version", current,
                op,
            ]
            for d in deps:
                cmd.append(d)
            for r in reexports:
                cmd += ["-reexport_library", r]
            cmd += ["-o", out_path]
            out_path.parent.mkdir(parents=True, exist_ok=True)
            run(cmd, env=env, capture=True)
            print(f"Generated arm64e Mach-O stub: {out_path.name} ({len(syms)} syms)", flush=True)

        # Anchor /usr/lib/system/libsystem_kernel.dylib (ld64 accepts /usr/lib/system/* without -lSystem)
        kern_stub = w / "libsystem_kernel.dylib"
        build_stub("kern", "/usr/lib/system/libsystem_kernel.dylib", "1.0.0", "1.0.0", ["_mach_msg"], kern_stub)

        # 1. libSystem.B.dylib (+ libSystem.dylib symlink)
        iname, compat, curr, syms = parse_tbd_arm64e_exports(SDK_PATH / "usr/lib/libSystem.B.tbd")
        if "dyld_stub_binder" not in syms:
            syms.append("dyld_stub_binder")
        build_stub("libSystem", iname, compat, curr, syms, sys_stub, deps=[kern_stub])
        sys_link = SDK_PATH / "usr/lib/libSystem.dylib"
        if sys_link.is_symlink() or sys_link.exists():
            sys_link.unlink()
        sys_link.symlink_to("libSystem.B.dylib")

        # 2. libc++abi.dylib
        abi_stub = SDK_PATH / "usr/lib/libc++abi.dylib"
        iname, compat, curr, syms = parse_tbd_arm64e_exports(SDK_PATH / "usr/lib/libc++abi.tbd")
        build_stub("libcxxabi", iname, compat, curr, syms, abi_stub, deps=[sys_stub])

        # 3. libc++.1.dylib (+ libc++.dylib symlink)
        iname, compat, curr, syms = parse_tbd_arm64e_exports(SDK_PATH / "usr/lib/libc++.1.tbd")
        build_stub("libcxx", iname, compat, curr, syms, cxx_stub, deps=[sys_stub], reexports=[abi_stub])
        cxx_link = SDK_PATH / "usr/lib/libc++.dylib"
        if cxx_link.is_symlink() or cxx_link.exists():
            cxx_link.unlink()
        cxx_link.symlink_to("libc++.1.dylib")

        # 4. libobjc.A.dylib (+ libobjc.dylib symlink)
        objc_stub = SDK_PATH / "usr/lib/libobjc.A.dylib"
        iname, compat, curr, syms = parse_tbd_arm64e_exports(SDK_PATH / "usr/lib/libobjc.A.tbd")
        build_stub("libobjc", iname, compat, curr, syms, objc_stub, deps=[sys_stub])
        objc_link = SDK_PATH / "usr/lib/libobjc.dylib"
        if objc_link.is_symlink() or objc_link.exists():
            objc_link.unlink()
        objc_link.symlink_to("libobjc.A.dylib")

        # 5. CoreFoundation.framework/CoreFoundation
        cf_stub = SDK_PATH / "System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
        iname, compat, curr, syms = parse_tbd_arm64e_exports(
            SDK_PATH / "System/Library/Frameworks/CoreFoundation.framework/CoreFoundation.tbd"
        )
        build_stub("CoreFoundation", iname, compat, curr, syms, cf_stub, deps=[sys_stub, objc_stub])

        # 6. Foundation.framework/Foundation (re-exports CoreFoundation + libobjc)
        iname, compat, curr, syms = parse_tbd_arm64e_exports(
            SDK_PATH / "System/Library/Frameworks/Foundation.framework/Foundation.tbd"
        )
        build_stub(
            "Foundation", iname, compat, curr, syms, foundation_stub,
            deps=[sys_stub], reexports=[cf_stub, objc_stub],
        )

    stamp.write_text("ok\n")


def assert_arm64e_macho(path: Path) -> None:
    otool = CLT_BIN / "otool"
    hv = run([otool, "-hv", path], env=cross_env(), capture=True).stdout
    assert "ARM64" in hv and (" E " in hv or "\tE\t" in hv or " E\t" in hv or "  E " in hv), (
        f"{path} is NOT arm64e!\n{hv}"
    )
    ll = run([otool, "-l", path], env=cross_env(), capture=True).stdout
    assert "LC_DYLD_CHAINED_FIXUPS" in ll, f"{path} missing LC_DYLD_CHAINED_FIXUPS!"


def build_arm64e_signer() -> tuple[Path, Path, Path]:
    """Cross-compile arm64e libcrypto.a, libplist.a, libunixnu-ldid.dylib, and standalone arm64e ldid."""
    cache = OUT_ROOT / "signer-arm64e"
    cache.mkdir(parents=True, exist_ok=True)
    dylib = cache / SIGNER_LIB_NAME
    cli = cache / "ldid-arm64e"
    licenses = cache / "licenses"
    stamp = cache / "build.json"
    env = cross_env()
    clang = LLVM_BIN / "clang"
    clangxx = LLVM_BIN / "clang++"
    ar = CLT_BIN / "ar"
    ranlib = CLT_BIN / "ranlib"
    nm = CLT_BIN / "nm"
    otool = CLT_BIN / "otool"
    target_flags = ["-target", "arm64e-apple-ios27.0", "-isysroot", str(SDK_PATH), "-O2"]

    if (
        stamp.is_file()
        and dylib.is_file()
        and cli.is_file()
        and licenses.is_dir()
        and json.loads(stamp.read_text()).get("dylib_sha256") == sha256_file(dylib)
    ):
        print(f"Reusing cached arm64e signer: {dylib} + {cli}", flush=True)
        return dylib, cli, licenses

    with tempfile.TemporaryDirectory(prefix="arm64e-signer-", dir=cache) as td:
        work = Path(td)
        srcs = extract_sources(work)

        # 1. OpenSSL libcrypto.a (cached separately)
        crypto_cache = cache / "crypto-arm64e"
        crypto_stamp = crypto_cache / "sha256"
        if not (crypto_stamp.is_file() and (crypto_cache / "libcrypto.a").is_file()):
            bdir = work / "crypto"
            bdir.mkdir()
            conf = bdir / "unixnu-ios.conf"
            conf.write_text(OPENSSL_CONFIG)
            c_env = dict(
                env,
                CC=str(clang),
                CFLAGS=" ".join(target_flags),
                AR=str(ar),
                RANLIB=str(ranlib),
            )
            run(
                [
                    "perl", srcs["openssl"] / "Configure",
                    f"--config={conf}", "unixnu-ios",
                    "no-shared", "no-tests", "no-apps", "no-asm", "no-module", "no-engine",
                    f"--prefix={bdir / 'install'}",
                ],
                env=c_env,
                cwd=bdir,
            )
            run(["make", f"-j{min(os.cpu_count() or 4, 8)}", "build_libs"], env=c_env, cwd=bdir)
            crypto_cache.mkdir(exist_ok=True)
            shutil.copytree(srcs["openssl"] / "include", crypto_cache / "include", dirs_exist_ok=True)
            shutil.copytree(bdir / "include", crypto_cache / "include", dirs_exist_ok=True)
            shutil.copyfile(bdir / "libcrypto.a", crypto_cache / "libcrypto.a")
            crypto_stamp.write_text(sha256_file(crypto_cache / "libcrypto.a") + "\n")
        else:
            print(f"Reusing cached arm64e OpenSSL libcrypto.a", flush=True)

        # 2. libplist.a
        plist = srcs["libplist"]
        (work / "config.h").write_text(
            "\n".join(
                "#define " + n + " 1"
                for n in (
                    "HAVE_STRDUP", "HAVE_STRNDUP", "HAVE_STRERROR", "HAVE_GMTIME_R",
                    "HAVE_LOCALTIME_R", "HAVE_TIMEGM", "HAVE_STRPTIME", "HAVE_MEMMEM",
                    "HAVE_TM_TM_GMTOFF", "HAVE_TM_TM_ZONE", "__LITTLE_ENDIAN__",
                )
            )
            + '\n#define PACKAGE_VERSION "2.7.0"\n'
        )
        objs = []
        plist_srcs = sorted((plist / "src").glob("*.c")) + [
            p for p in sorted((plist / "libcnary").glob("*.c")) if p.name != "cnary.c"
        ]
        for src in plist_srcs:
            obj = work / (src.stem + ".o")
            run(
                [
                    clang, *target_flags, "-DHAVE_CONFIG_H", "-DLIBPLIST_STATIC",
                    "-I", work, "-I", plist / "include", "-I", plist / "src",
                    "-I", plist / "libcnary/include", "-c", src, "-o", obj,
                ],
                env=env,
            )
            objs.append(obj)
        run([ar, "rcs", work / "libplist.a", *objs], env=env)

        # 3. Patch Procursus ldid & compile libunixnu-ldid.dylib + standalone arm64e ldid
        ldid = srcs["ldid"]
        run(["patch", "-p1", "-i", APPSYNC_DIR / "ldid-adhoc.patch"], cwd=ldid)
        run(
            [
                clangxx, *target_flags, "-std=c++11", "-fvisibility=hidden",
                '-DLDID_VERSION="UniXNU-af86971"',
                "-I", ldid, "-I", crypto_cache / "include", "-I", plist / "include",
                "-c", APPSYNC_DIR / "ldid-library.cpp", "-o", work / "ldid-library.o",
            ],
            env=env,
        )
        run(
            [
                clangxx, *target_flags, "-dynamiclib",
                work / "ldid-library.o", crypto_cache / "libcrypto.a", work / "libplist.a",
                "-install_name", SIGNER_INSTALL_NAME,
                "-Wl,-exported_symbol," + SIGNER_EXPORT,
                "-Wl,-dead_strip",
                "-o", work / SIGNER_LIB_NAME,
            ],
            env=env,
        )
        exported = run([nm, "-gU", "-j", work / SIGNER_LIB_NAME], env=env, capture=True).stdout.split()
        assert exported == [SIGNER_EXPORT], f"Unexpected exports in {SIGNER_LIB_NAME}: {exported}"
        otool_out = run([otool, "-L", work / SIGNER_LIB_NAME], env=env, capture=True).stdout
        print(f"=== otool -L {SIGNER_LIB_NAME} ===\n{otool_out.strip()}", flush=True)

        # Standalone arm64e ldid CLI for TrollStore.app/ldid
        run(
            [
                clangxx, *target_flags, "-std=c++11",
                '-DLDID_VERSION="UniXNU-af86971"',
                "-I", ldid, "-I", crypto_cache / "include", "-I", plist / "include",
                "-c", ldid / "ldid.cpp", "-o", work / "ldid.o",
            ],
            env=env,
        )
        run(
            [
                clangxx, *target_flags,
                work / "ldid.o", crypto_cache / "libcrypto.a", work / "libplist.a",
                "-Wl,-dead_strip",
                "-o", work / "ldid-arm64e",
            ],
            env=env,
        )

        shutil.copyfile(work / SIGNER_LIB_NAME, dylib)
        dylib.chmod(0o755)
        shutil.copyfile(work / "ldid-arm64e", cli)
        cli.chmod(0o755)
        shutil.copyfile(work / "libplist.a", cache / "libplist.a")
        shutil.copyfile(work / "ldid-library.o", cache / "ldid-library.o")

        if licenses.exists():
            shutil.rmtree(licenses)
        licenses.mkdir()
        for name, cands in {
            "ldid": ["COPYING", "LICENSE"],
            "openssl": ["LICENSE.txt"],
            "libplist": ["COPYING.LESSER", "COPYING"],
        }.items():
            for fn in cands:
                sp = srcs[name] / fn
                if sp.is_file():
                    shutil.copyfile(sp, licenses / f"{name}-{fn}")

        stamp.write_text(json.dumps({
            "dylib_sha256": sha256_file(dylib),
            "cli_sha256": sha256_file(cli),
            "export": SIGNER_EXPORT,
        }, indent=2) + "\n")
    print(f"Built arm64e signer -> {dylib} ({dylib.stat().st_size} B) + {cli} ({cli.stat().st_size} B)", flush=True)
    return dylib, cli, licenses


def _ensure_empty_req(work: Path) -> Path:
    req_p = work / ".empty-requirements.bin"
    if not req_p.is_file():
        req_p.write_bytes(EMPTY_REQ_BYTES)
    return req_p


def sign_with_ldid(ldid_host: Path, target: Path, identifier: str, ent_xml: bytes | None = None, work: Path | None = None) -> dict:
    """Sign standalone Mach-O ad-hoc with SHA-256 4 KiB pages, empty requirements (-Q), exact identifier, and XML+DER entitlements."""
    wdir = work or target.parent
    req_p = _ensure_empty_req(wdir)
    cmd = [ldid_host, "-Hsha256", f"-Q{req_p}", f"-I{identifier}"]
    tmp_ent = None
    if ent_xml and ent_xml.strip():
        tmp_ent = wdir / f".ent-{target.name}.plist"
        tmp_ent.write_bytes(ent_xml)
        cmd.append(f"-S{tmp_ent}")
    else:
        cmd.append("-S")
    cmd.append(target)
    try:
        run(cmd)
    finally:
        if tmp_ent and tmp_ent.exists():
            tmp_ent.unlink()
    info = parse_macho_codesig(target, verify_pages=True)
    assert info["identifier"] == identifier, f"{target}: identifier {info['identifier']!r} != {identifier!r}"
    if ent_xml and ent_xml.strip():
        want_dict = plistlib.loads(ent_xml)
        assert info["xml_entitlements"] == want_dict, f"{target}: XML entitlements mismatch after signing!"
        assert info["has_der_entitlements"], f"{target}: missing DER entitlements slot 0x7!"
    return info


def sign_bundle_with_ldid(
    ldid_host: Path,
    bundle_dir: Path,
    exec_name: str,
    expected_identifier: str,
    ent_xml: bytes | None = None,
    work: Path | None = None,
) -> dict:
    """Shallow-sign a complete bundle (.app / .xpc) with SHA-256 4 KiB pages, empty requirements (-Q),
    sealing Info.plist (special -1) and freshly generated _CodeSignature/CodeResources (special -3)
    while leaving nested system/auxiliary Mach-O executables untouched (-w).
    """
    wdir = work or bundle_dir.parent
    req_p = _ensure_empty_req(wdir)
    # Remove any stale upstream _CodeSignature so ldid writes a clean seal for the exact bundle tree
    cs_dir = bundle_dir / "_CodeSignature"
    if cs_dir.exists():
        shutil.rmtree(cs_dir)
    cmd = [ldid_host, "-Hsha256", "-w", f"-Q{req_p}"]
    tmp_ent = None
    if ent_xml and ent_xml.strip():
        tmp_ent = wdir / f".ent-bundle-{bundle_dir.name}.plist"
        tmp_ent.write_bytes(ent_xml)
        cmd.append(f"-S{tmp_ent}")
    else:
        cmd.append("-S")
    cmd.append(bundle_dir)
    try:
        run(cmd)
    finally:
        if tmp_ent and tmp_ent.exists():
            tmp_ent.unlink()
    target = bundle_dir / exec_name
    target.chmod(0o755)
    info = parse_macho_codesig(target, verify_pages=True, bundle_dir=bundle_dir)
    assert info["identifier"] == expected_identifier, (
        f"{bundle_dir}: identifier {info['identifier']!r} != {expected_identifier!r}"
    )
    if ent_xml and ent_xml.strip():
        want_dict = plistlib.loads(ent_xml)
        assert info["xml_entitlements"] == want_dict, f"{bundle_dir}: XML entitlements mismatch after bundle signing!"
        assert info["has_der_entitlements"], f"{bundle_dir}: missing DER entitlements slot 0x7!"
    return info


def pack_ngpuadd2(out_path: Path, prefix_dirs: list[tuple[str, Path]]) -> tuple[int, list[str]]:
    entries = []
    seen = set()
    for prefix, base in prefix_dirs:
        assert base.is_dir(), f"Missing addon dir: {base}"
        for p in sorted(x for x in base.rglob("*") if x.is_file()):
            if p.name.startswith("._"):
                continue
            rel = prefix.rstrip("/") + "/" + p.relative_to(base).as_posix()
            raw_name = rel.encode("utf-8") + b"\0"
            assert len(raw_name) <= 160, f"NGPUADD2 path > 160 B: {rel} ({len(raw_name)} B)"
            assert rel not in seen, f"Duplicate addon path: {rel}"
            seen.add(rel)
            mode = 0o755 if os.access(p, os.X_OK) else 0o644
            entries.append((rel, mode, p.read_bytes()))

    body = bytearray()
    for rel, mode, content in entries:
        raw_name = rel.encode("utf-8") + b"\0"
        packed = zlib.compress(content, 9)
        body += struct.pack("<IIQQ", len(raw_name), mode, len(content), len(packed))
        body += raw_name + bytes(-len(raw_name) % 8)
        body += packed + bytes(-len(packed) % 8)
    blob = b"NGPUADD2" + struct.pack("<IIQ", len(entries), 0, 24 + len(body)) + bytes(body)
    out_path.write_bytes(blob)

    # Round-trip verify
    check = out_path.read_bytes()
    assert check[:8] == b"NGPUADD2"
    cnt, _, tot = struct.unpack_from("<IIQ", check, 8)
    assert cnt == len(entries) and tot == len(check)
    at = 24
    for i in range(cnt):
        plen, mode, size, packed_len = struct.unpack_from("<IIQQ", check, at)
        at += 24
        nm = check[at : at + plen - 1].decode()
        at += (plen + 7) & ~7
        dec = zlib.decompress(check[at : at + packed_len])
        assert len(dec) == size and nm == entries[i][0]
        at += (packed_len + 7) & ~7
    assert at == len(check)
    return len(entries), [e[0] for e in entries]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trollstore-app", type=Path, default=DEFAULT_TS_APP)
    args = parser.parse_args()

    assert SDK_PATH.is_dir(), f"Missing SDK: {SDK_PATH}"
    assert OS_INPUTS.is_dir(), f"Missing extracted 24A446 OS inputs: {OS_INPUTS}"
    assert (OVERLAYS_DIR / "wallpaper/main.caml").is_file(), "Missing wallpaper overlay (run Step 2 first)"
    assert (OVERLAYS_DIR / "wallpaper-floating/main.caml").is_file(), "Missing wallpaper-floating overlay"
    assert (args.trollstore_app / "Info.plist").is_file(), f"Missing unpacked TrollStore.app: {args.trollstore_app}"

    sys.path.insert(0, str(APPSYNC_DIR))
    from macho import add_dylib

    ldid_host = build_host_ldid()
    ensure_arm64e_stub_sdk()
    signer_dylib, ldid_arm64e, licenses_dir = build_arm64e_signer()
    assert_arm64e_macho(signer_dylib)
    assert_arm64e_macho(ldid_arm64e)

    # Preflight & patch all 4 pinned 24A446 OS binaries
    patched_os = {}
    for src_rel, (dst_rel, pin) in PINS.items():
        patched_os[dst_rel] = add_dylib((OS_INPUTS / src_rel).read_bytes(), DYLIB_INSTALL_NAME, pin)

    appsync_out = OUT_ROOT / "appsync"
    if appsync_out.exists():
        shutil.rmtree(appsync_out)

    env = cross_env()
    clang = LLVM_BIN / "clang"
    objc_base_flags = [
        "-target", "arm64e-apple-ios27.0", "-isysroot", str(SDK_PATH),
        "-fobjc-arc", "-O2", "-Wall", "-Wextra", "-Werror",
    ]
    objc_flags = [*objc_base_flags, "-framework", "Foundation"]

    with tempfile.TemporaryDirectory(prefix="stage8f-as-", dir=OUT_ROOT) as td:
        work = Path(td)
        for d in ("lib", "libexec", "helper", SPRINGBOARD_COPY, "applications/TrollStore.app"):
            (work / d).mkdir(parents=True, exist_ok=True)

        # 1. Build UniXNUAppSync.dylib (AppSync.m + Signing.m + BacklightMode.m)
        # IMPORTANT: Do NOT pass -framework Foundation alongside -Wl,-reexport_framework,Foundation!
        # Classic ld64-956.6 keeps the first LC_LOAD_DYLIB and drops LC_REEXPORT_DYLIB if both are passed.
        appsync_dylib = work / "lib/UniXNUAppSync.dylib"
        run(
            [
                clang, *objc_base_flags, "-dynamiclib",
                APPSYNC_DIR / "AppSync.m", APPSYNC_DIR / "Signing.m", APPSYNC_DIR / "BacklightMode.m",
                "-install_name", DYLIB_INSTALL_NAME,
                "-Wl,-reexport_framework,Foundation",
                "-Wl,-compatibility_version,3000",
                "-Wl,-current_version,5027.0.69",
                "-o", appsync_dylib,
            ],
            env=env,
        )
        appsync_dylib.chmod(0o755)
        assert_arm64e_macho(appsync_dylib)
        as_l = run([CLT_BIN / "otool", "-l", appsync_dylib], env=env, capture=True).stdout
        assert "cmd LC_REEXPORT_DYLIB" in as_l, f"UniXNUAppSync.dylib missing LC_REEXPORT_DYLIB!\n{as_l}"
        reexp_blocks = as_l.split("cmd LC_REEXPORT_DYLIB")[1:]
        assert any("/System/Library/Frameworks/Foundation.framework/Foundation" in b.split("Load command")[0] for b in reexp_blocks), (
            f"UniXNUAppSync.dylib does not re-export Foundation!\n{as_l}"
        )
        as_hv = run([CLT_BIN / "otool", "-hv", appsync_dylib], env=env, capture=True).stdout
        assert "NO_REEXPORTED_DYLIBS" not in as_hv, f"UniXNUAppSync.dylib must not have NO_REEXPORTED_DYLIBS!\n{as_hv}"
        print("VERIFIED UniXNUAppSync.dylib LC_REEXPORT_DYLIB -> Foundation.framework/Foundation", flush=True)
        signed_files = {}
        signed_files["appsync/lib/UniXNUAppSync.dylib"] = sign_with_ldid(
            ldid_host, appsync_dylib, "org.unixnu.appsync", work=work
        )

        # 2. Install & sign libunixnu-ldid.dylib + licenses
        dst_signer = work / "lib" / SIGNER_LIB_NAME
        shutil.copyfile(signer_dylib, dst_signer)
        dst_signer.chmod(0o755)
        signed_files[f"appsync/lib/{SIGNER_LIB_NAME}"] = sign_with_ldid(
            ldid_host, dst_signer, "org.unixnu.ldid", work=work
        )
        shutil.copytree(licenses_dir, work / "libexec/appsync-licenses")

        # 3. Build & sign unixnu-appinst
        appinst_bin = work / "libexec/unixnu-appinst"
        run([clang, *objc_flags, APPSYNC_DIR / "appinst.m", "-o", appinst_bin], env=env)
        appinst_bin.chmod(0o755)
        assert_arm64e_macho(appinst_bin)
        appinst_ent = plistlib.dumps({
            "application-identifier": "org.unixnu.appinst",
            "platform-application": True,
            "com.apple.private.mobileinstall.allowedSPI": ["Install", "InstallForLaunchServices"],
            "com.apple.security.exception.mach-lookup.global-name": ["com.apple.mobile.installd"],
        })
        signed_files["appsync/libexec/unixnu-appinst"] = sign_with_ldid(
            ldid_host, appinst_bin, "org.unixnu.appinst", ent_xml=appinst_ent, work=work
        )

        # 4. Copy helper & SpringBoard bundles + patch & sign all 4 pinned OS binaries
        # Complete bundles (helper .xpc, SpringBoard.app) MUST be bundle-signed so Info.plist (-1)
        # and freshly generated _CodeSignature/CodeResources (-3, sealing UniXNUAppSync.runtime)
        # pass installd's MICodeSigningVerifier during LaunchServices DB rebuilds!
        for src_dir, dst_dir in ((HELPER_REL, "helper"), (SPRINGBOARD_REL, SPRINGBOARD_COPY)):
            shutil.copytree(OS_INPUTS / src_dir, work / dst_dir, dirs_exist_ok=True)
            (work / dst_dir / "UniXNUAppSync.runtime").write_text("24A446\n")
            # Ensure all nested Mach-O executables keep 0o755 (extract_24a446_inputs writes 0o644)
            for p in (work / dst_dir).rglob("*"):
                if p.is_file() and p.read_bytes()[:4] in MACHO_MAGICS:
                    p.chmod(0o755)

        bundle_targets = {
            "helper/com.apple.MobileInstallationHelperService": (work / "helper", "com.apple.MobileInstallationHelperService"),
            "coreservices/SpringBoard.app/SpringBoard": (work / SPRINGBOARD_COPY, "SpringBoard"),
        }
        for src_rel, (dst_rel, pin) in PINS.items():
            orig_path = OS_INPUTS / src_rel
            orig_cs = parse_macho_codesig(orig_path, verify_pages=False)
            target = work / dst_rel
            target.write_bytes(patched_os[dst_rel])
            target.chmod(0o755)
            if dst_rel in bundle_targets:
                bdir, exe_name = bundle_targets[dst_rel]
                signed_files["appsync/" + dst_rel] = sign_bundle_with_ldid(
                    ldid_host, bdir, exe_name, orig_cs["identifier"],
                    ent_xml=orig_cs["xml_entitlements_bytes"], work=work,
                )
            else:
                signed_files["appsync/" + dst_rel] = sign_with_ldid(
                    ldid_host, target, orig_cs["identifier"],
                    ent_xml=orig_cs["xml_entitlements_bytes"], work=work,
                )

        # Verify any nested system Mach-Os inside helper/SpringBoard are untouched & executable (0o755)
        unchanged_sys_hashes = []
        for src_dir, dst_dir in ((HELPER_REL, "helper"), (SPRINGBOARD_REL, SPRINGBOARD_COPY)):
            for p in (work / dst_dir).rglob("*"):
                rel_key = "appsync/" + p.relative_to(work).as_posix()
                if not p.is_file() or rel_key in signed_files:
                    continue
                if p.read_bytes()[:4] in MACHO_MAGICS:
                    orig_nested = OS_INPUTS / src_dir / p.relative_to(work / dst_dir)
                    assert sha256_file(p) == sha256_file(orig_nested), f"Nested OS binary changed: {rel_key}"
                    assert os.access(p, os.X_OK), f"Nested OS binary missing +x: {rel_key}"
                    nested_cs = parse_macho_codesig(p, verify_pages=False)
                    unchanged_sys_hashes.append(nested_cs["cdhash"])

        # 5. Stage & cleanly re-sign TrollStore.app v2.1.1 + UniXNU native arm64e trollstorehelper + arm64e ldid
        ts_dst = work / "applications/TrollStore.app"
        for item in sorted(args.trollstore_app.rglob("*")):
            if item.name.startswith("._"):
                continue
            rel = item.relative_to(args.trollstore_app)
            out_p = ts_dst / rel
            if item.is_dir():
                out_p.mkdir(parents=True, exist_ok=True)
            elif item.is_file():
                out_p.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(item, out_p)

        # 5a. First individually sign all auxiliary Mach-Os inside TrollStore.app BEFORE outer bundle sealing (-w)
        orig_ph_cs = parse_macho_codesig(args.trollstore_app / "PersistenceHelper", verify_pages=False)
        assert orig_ph_cs["xml_entitlements"], "Missing entitlements in PersistenceHelper"
        ts_ph = ts_dst / "PersistenceHelper"
        ts_ph.chmod(0o755)
        signed_files["appsync/applications/TrollStore.app/PersistenceHelper"] = sign_with_ldid(
            ldid_host, ts_ph, "com.opa334.TrollStorePersistenceHelper",
            ent_xml=orig_ph_cs["xml_entitlements_bytes"], work=work,
        )

        # Build & sign UniXNU native arm64e trollstorehelper with exact official trollstorehelper entitlements
        orig_helper_cs = parse_macho_codesig(args.trollstore_app / "trollstorehelper", verify_pages=False)
        ts_helper = ts_dst / "trollstorehelper"
        run([clang, *objc_flags, SCRIPT_DIR / "trollstorehelper_unixnu.m", "-o", ts_helper], env=env)
        ts_helper.chmod(0o755)
        assert_arm64e_macho(ts_helper)
        signed_files["appsync/applications/TrollStore.app/trollstorehelper"] = sign_with_ldid(
            ldid_host,
            ts_helper,
            "com.opa334.trollstorehelper",
            ent_xml=orig_helper_cs["xml_entitlements_bytes"],
            work=work,
        )

        # Install & sign offline arm64e ldid inside TrollStore.app/ldid + ldid.version
        ts_ldid = ts_dst / "ldid"
        shutil.copyfile(ldid_arm64e, ts_ldid)
        ts_ldid.chmod(0o755)
        signed_files["appsync/applications/TrollStore.app/ldid"] = sign_with_ldid(
            ldid_host, ts_ldid, "org.unixnu.ldid-cli", work=work
        )
        (ts_dst / "ldid.version").write_text("UniXNU-af86971\n")

        # Record auxiliary binary hashes before shallow bundle sign so we assert -w never mutates them
        aux_shas = {nm: sha256_file(ts_dst / nm) for nm in ("PersistenceHelper", "trollstorehelper", "ldid")}

        # 5b. Shallow-sign complete TrollStore.app bundle (generates _CodeSignature/CodeResources + special -1/-2/-3/-5/-7)
        orig_ts_cs = parse_macho_codesig(args.trollstore_app / "TrollStore", verify_pages=False)
        assert orig_ts_cs["xml_entitlements"], "Missing entitlements in TrollStore"
        (ts_dst / "TrollStore").chmod(0o755)
        signed_files["appsync/applications/TrollStore.app/TrollStore"] = sign_bundle_with_ldid(
            ldid_host, ts_dst, "TrollStore", "com.opa334.TrollStore",
            ent_xml=orig_ts_cs["xml_entitlements_bytes"], work=work,
        )
        for nm, want_sha in aux_shas.items():
            assert sha256_file(ts_dst / nm) == want_sha, f"Shallow bundle sign mutated {nm}!"
        ts_cr = plistlib.loads((ts_dst / "_CodeSignature/CodeResources").read_bytes())
        for req_f in ("trollstorehelper", "PersistenceHelper", "ldid", "ldid.version"):
            assert req_f in ts_cr.get("files2", {}), f"TrollStore CodeResources missing {req_f}!"
        print(f"VERIFIED TrollStore.app bundle seal ({len(ts_cr.get('files2', {}))} resources in CodeResources)", flush=True)

        # Move finalized appsync tree into place
        appsync_out.mkdir(parents=True, exist_ok=True)
        for sub in ("lib", "libexec", "helper", "coreservices", "applications"):
            shutil.move(work / sub, appsync_out / sub)

    # 6. Pack NGPUADD2 kernel-stage8f.gpuaddon
    addon_out = OUT_ROOT / "kernel-stage8f.gpuaddon"
    n_files, file_list = pack_ngpuadd2(
        addon_out,
        [
            ("wallpaper", OVERLAYS_DIR / "wallpaper"),
            ("wallpaper-floating", OVERLAYS_DIR / "wallpaper-floating"),
            ("appsync/lib", appsync_out / "lib"),
            ("appsync/libexec", appsync_out / "libexec"),
            ("appsync/helper", appsync_out / "helper"),
            ("appsync/coreservices", appsync_out / "coreservices"),
            ("appsync/applications", appsync_out / "applications"),
        ],
    )

    # 7. Append all owner-signed CDHashes to trustcache-24A446.bundle -> trustcache-stage8f.bundle
    base_tc = STAGE7J / "trustcache-24A446.bundle"
    assert base_tc.is_file(), f"Missing base trustcache: {base_tc}"
    out_tc = OUT_ROOT / "trustcache-stage8f.bundle"
    all_cdhashes = sorted({info["cdhash"] for info in signed_files.values()} | set(unchanged_sys_hashes))
    run([sys.executable, "-B", UNIXNU / "scripts/trust-append-module.py", base_tc, out_tc, *all_cdhashes])

    # Write build report
    report = {
        "addon": str(addon_out),
        "addon_bytes": addon_out.stat().st_size,
        "addon_sha256": sha256_file(addon_out),
        "addon_files": n_files,
        "trustcache": str(out_tc),
        "trustcache_bytes": out_tc.stat().st_size,
        "trustcache_sha256": sha256_file(out_tc),
        "cdhashes": all_cdhashes,
        "signed_binaries": {
            k: {
                "identifier": v["identifier"],
                "cdhash": v["cdhash"],
                "flags": hex(v["flags"]),
                "page_size": v["page_size"],
                "entitlements_count": len(v["xml_entitlements"]),
                "has_der_entitlements": v["has_der_entitlements"],
            }
            for k, v in signed_files.items()
        },
    }
    (OUT_ROOT / "stage8f-addon-report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(
        f"PASS: Stage-8F addon & trustcache ready!\n"
        f"  NGPUADD2:   {addon_out} ({addon_out.stat().st_size / (1<<20):.2f} MiB, {n_files} files)\n"
        f"  TrustCache: {out_tc} ({out_tc.stat().st_size} B, +{len(all_cdhashes)} CDHashes)\n"
        f"  Signed Mach-Os ({len(signed_files)}):",
        flush=True,
    )
    for k, v in report["signed_binaries"].items():
        print(f"    - {k}: id={v['identifier']} cdhash={v['cdhash']} flags={v['flags']} ent={v['entitlements_count']} der={v['has_der_entitlements']}", flush=True)


if __name__ == "__main__":
    main()
