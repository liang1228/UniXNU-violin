#!/usr/bin/env python3
"""Cross-compile the arm64e-apple-ios27.0 Metal-to-Vulkan Rust bridge static library
(libmali_metal_bridge.a) natively on WSL Linux without macOS/Xcode.

Targets latest upstream UniXNU/metal2vulkan (development @ 87a869f7fc4b73265d4812c40d8cccb6a83c7b17,
0 carried patches) + UniXNU/AdrenoMetal (b25e48e51dfdf4b3889ede6e701ab7dd59929a03) without modifying
source/UniXNU. Output lives strictly under ${UNIXNU_OUT_DIR:-./out}/stage9d-mali-metal/bridge/.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

SCRIPT_DIR = Path(__file__).resolve().parent
VIOLIN = SCRIPT_DIR.parents[1]

OUT = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage9d-mali-metal/bridge"
TARGET_DIR = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage9d-mali-metal/m2v-target-v2"
UPSTREAM_DIR = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage9d-mali-metal/upstream"
SOURCE = UPSTREAM_DIR / "metal2vulkan"
ADRENO_METAL = UPSTREAM_DIR / "AdrenoMetal"
TOOLCHAIN = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "toolchain-arm64e"
SDK = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage8f-wallpaper-trollstore/sdk/iPhoneOS16.5.sdk"
RUSTUP_HOME = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "rustup"
CARGO_HOME = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "cargo"

PIN = "87a869f7fc4b73265d4812c40d8cccb6a83c7b17"
ADRENO_METAL_PIN = "b25e48e51dfdf4b3889ede6e701ab7dd59929a03"
PATCHES = [
    VIOLIN / "patches/metal2vulkan/0066-panvk-v13-noncoherent-and-optional-floor.patch",
]
ADRENO_METAL_PATCHES = [
    VIOLIN / "patches/adreno-metal/0001-selftest-keep-registry-alive.patch",
]


def git_tree(source: Path, *steps):
    index = OUT / "git-tree-index"
    index.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, GIT_INDEX_FILE=str(index))
    subprocess.run(["git", "-C", str(source), "read-tree", "HEAD"], env=env, check=True)
    for step in steps:
        subprocess.run(["git", "-C", str(source)] + step, env=env, check=True)
    tree = subprocess.check_output(["git", "-C", str(source), "write-tree"], env=env, text=True).strip()
    index.unlink(missing_ok=True)
    return tree


def check_runtime_interface(source: Path, bridge: Path):
    def strip_comments(p: Path) -> str:
        t = re.sub(r"/\*.*?\*/", "", p.read_text(), flags=re.S)
        return re.sub(r"//[^\n]*", "", t)

    lib_text = strip_comments(source / "crates/metal2vulkan-runtime/src/lib.rs")
    exports = set(re.findall(r"^pub\s+(?:unsafe\s+)?(?:struct|enum|trait|type|const|mod|fn)\s+(\w+)", lib_text, re.M))
    for stmt in re.findall(r"^pub\s+use\s+([^;]+);", lib_text, re.M):
        if "{" in stmt:
            for item in stmt[stmt.index("{") + 1:stmt.rindex("}")].split(","):
                item = item.strip()
                if item:
                    exports.add(item.split(" as ")[-1].split("::")[-1].strip())
        else:
            exports.add(stmt.split(" as ")[-1].split("::")[-1].strip())

    required = set()
    for path in sorted(bridge.glob("*.rs")):
        text = strip_comments(path)
        for group in re.findall(r"\buse\s+metal2vulkan_runtime::\{([^}]+)\}", text, re.S):
            for item in group.split(","):
                name = item.strip().split(" as ")[0].split("::")[0]
                if name:
                    required.add(name)
        aliases = {"metal2vulkan_runtime"} | set(re.findall(r"\buse\s+metal2vulkan_runtime\s+as\s+(\w+)", text))
        for alias in aliases:
            for name in re.findall(r"\b" + re.escape(alias) + r"::(\w+)", text):
                required.add(name)
    missing = sorted(required - exports)
    if missing:
        raise SystemExit(f"Runtime does not export required bridge items: {missing}")
    print(f"PASS: runtime interface check ({len(required)} root imports exported)", flush=True)


def assemble_fixture(llvm_as: str, source: Path, target: Path):
    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".air", delete=False) as stream:
        temporary = Path(stream.name)
    try:
        subprocess.run([llvm_as, "-o", str(temporary), str(source)], check=True)
        if not target.is_file() or temporary.read_bytes() != target.read_bytes():
            os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reuse-current", action="store_true")
    parser.add_argument("--manifest-only", action="store_true")
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()

    OUT.mkdir(parents=True, exist_ok=True)
    assert SOURCE.is_dir(), f"Missing upstream metal2vulkan checkout: {SOURCE}"
    assert ADRENO_METAL.is_dir(), f"Missing upstream AdrenoMetal checkout: {ADRENO_METAL}"
    head = subprocess.check_output(["git", "-C", str(SOURCE), "rev-parse", "HEAD"], text=True).strip()
    assert head == PIN, f"metal2vulkan HEAD {head} != pinned {PIN}"
    am_head = subprocess.check_output(["git", "-C", str(ADRENO_METAL), "rev-parse", "HEAD"], text=True).strip()
    assert am_head == ADRENO_METAL_PIN, f"AdrenoMetal HEAD {am_head} != pinned {ADRENO_METAL_PIN}"

    # Stage LF-normalized copies of project-local patches under OUT and apply idempotently
    patch_dir = OUT / "patches"
    patch_dir.mkdir(parents=True, exist_ok=True)
    norm_patches = []
    for patch in PATCHES:
        np = patch_dir / patch.name
        raw = patch.read_bytes().replace(b"\r\n", b"\n")
        if not np.is_file() or np.read_bytes() != raw:
            np.write_bytes(raw)
        norm_patches.append(np)

    states = [
        git_tree(SOURCE, *[["apply", "--cached", str(patch)] for patch in norm_patches[:count]])
        for count in range(len(norm_patches) + 1)
    ]
    current = git_tree(SOURCE, ["add", "-A"])
    if current not in states:
        raise SystemExit("metal2vulkan working tree differs from pinned revision + recorded patches")
    for patch in norm_patches[states.index(current):]:
        print(f"+ git apply {patch.name}", flush=True)
        subprocess.run(["git", "-C", str(SOURCE), "apply", str(patch)], check=True)
    assert git_tree(SOURCE, ["add", "-A"]) == states[-1]

    am_norm_patches = []
    for patch in ADRENO_METAL_PATCHES:
        np = patch_dir / ("am-" + patch.name)
        raw = patch.read_bytes().replace(b"\r\n", b"\n")
        if not np.is_file() or np.read_bytes() != raw:
            np.write_bytes(raw)
        am_norm_patches.append(np)
    am_states = [
        git_tree(ADRENO_METAL, *[["apply", "--cached", str(patch)] for patch in am_norm_patches[:count]])
        for count in range(len(am_norm_patches) + 1)
    ]
    am_current = git_tree(ADRENO_METAL, ["add", "-A"])
    if am_current not in am_states:
        raise SystemExit("AdrenoMetal working tree differs from pinned revision + recorded patches")
    for patch in am_norm_patches[am_states.index(am_current):]:
        print(f"+ git apply (AdrenoMetal) {patch.name}", flush=True)
        subprocess.run(["git", "-C", str(ADRENO_METAL), "apply", str(patch)], check=True)
    assert git_tree(ADRENO_METAL, ["add", "-A"]) == am_states[-1]
    check_runtime_interface(SOURCE, ADRENO_METAL / "bridge")

    llvm_as = next(
        (p for p in ["/usr/bin/llvm-as", str(TOOLCHAIN / "llvm/bin/llvm-as"), shutil.which("llvm-as") or ""]
         if p and Path(p).is_file()),
        None,
    )
    assert llvm_as, "llvm-as (LLVM 21+) not found"
    print(f"Using llvm-as: {llvm_as}", flush=True)

    air = OUT / "runtime_examples.air"
    fc_air = OUT / "function_constant.air"
    scanout_air = OUT / "scanout_convert.air"
    ycbcr_air = OUT / "ycbcr_convert.air"
    assemble_fixture(llvm_as, SOURCE / "crates/metal2vulkan-validation/fixtures/public/examples/runtime_examples.ll", air)
    assemble_fixture(llvm_as, SOURCE / "crates/metal2vulkan-validation/fixtures/public/kernel_function_constant_gate_fold.ll", fc_air)
    assemble_fixture(llvm_as, ADRENO_METAL / "shaders/scanout_convert.ll", scanout_air)
    assemble_fixture(llvm_as, ADRENO_METAL / "shaders/ycbcr_convert.ll", ycbcr_air)

    manifest = OUT / "Cargo.toml"
    manifest.write_text("\n".join([
        "[package]",
        'name = "mali-metal-bridge"',
        'version = "0.1.0"',
        'edition = "2024"',
        'rust-version = "1.98"',
        "[workspace]",
        "[lib]",
        'crate-type = ["staticlib"]',
        "path = " + json.dumps(str(ADRENO_METAL / "bridge/NativeMetalBridge.rs")),
        "[dependencies]",
        'metal2vulkan = { path = ' + json.dumps(str(SOURCE / "crates/metal2vulkan")) + ', features = ["ash"] }',
        'metal2vulkan-runtime = { path = ' + json.dumps(str(SOURCE / "crates/metal2vulkan-runtime")) + " }",
        'libc = "0.2"',
        'sha2 = { version = "0.10", features = ["asm"] }',
        "[profile.release]",
        'panic = "unwind"',
        "debug = 1",
        'lto = "fat"',
        "codegen-units = 1",
        "",
    ]))
    if args.manifest_only:
        print(f"MANIFEST_READY: {manifest}")
        return

    runtime_id = hashlib.sha256((PIN + "\n" + states[-1]).encode()).hexdigest()[:32]
    component_id = am_head
    bridge_inputs = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted((ADRENO_METAL / "bridge").glob("*.rs"))
    }
    bridge_inputs.update({
        "runtime_examples": hashlib.sha256(air.read_bytes()).hexdigest(),
        "function_constant": hashlib.sha256(fc_air.read_bytes()).hexdigest(),
        "scanout": hashlib.sha256(scanout_air.read_bytes()).hexdigest(),
        "ycbcr": hashlib.sha256(ycbcr_air.read_bytes()).hexdigest(),
    })
    identity = {
        "target": "ios27",
        "translator": PIN,
        "source_tree": states[-1],
        "component": component_id,
        "runtime": runtime_id,
        "manifest": hashlib.sha256(manifest.read_bytes()).hexdigest(),
        "inputs": bridge_inputs,
    }

    final = OUT / "ios27/libmali_metal_bridge.a"
    final.parent.mkdir(parents=True, exist_ok=True)
    meta = final.with_suffix(".a.json")
    if args.reuse_current and not args.check_only and final.is_file() and meta.is_file():
        rec = json.loads(meta.read_text())
        if rec.get("identity") == identity:
            digest = hashlib.sha256(final.read_bytes()).hexdigest()
            if digest == rec.get("sha256"):
                print(f"PASS: reused unchanged arm64e libmali_metal_bridge.a ({final.stat().st_size} B); runtime={runtime_id}", flush=True)
                return

    clang = str(TOOLCHAIN / "llvm/bin/clang")
    ar = next(
        (p for p in [str(TOOLCHAIN / "llvm/bin/llvm-ar"), "/usr/bin/llvm-ar", shutil.which("llvm-ar") or ""]
         if p and Path(p).is_file()),
        None,
    )
    assert Path(clang).is_file() and ar, f"Missing clang ({clang}) or llvm-ar ({ar})"
    assert SDK.is_dir(), f"Missing iPhoneOS SDK: {SDK}"

    # Create thin clang wrapper so Rust's `cc` crate never tries to invoke `xcrun` on Linux!
    wrap_dir = OUT / "bin"
    wrap_dir.mkdir(exist_ok=True)
    cc_wrap = wrap_dir / "arm64e-ios-clang"
    cc_wrap.write_text(
        "#!/bin/sh\n"
        f'exec "{clang}" -target arm64e-apple-ios27.0 -isysroot "{SDK}" "$@"\n'
    )
    cc_wrap.chmod(0o755)

    cargo = CARGO_HOME / "bin/cargo"
    assert cargo.is_file(), f"Missing cargo at {cargo}"

    env = dict(os.environ)
    env.update({
        "RUSTUP_HOME": str(RUSTUP_HOME),
        "CARGO_HOME": str(CARGO_HOME),
        "PATH": f"{CARGO_HOME / 'bin'}:{TOOLCHAIN / 'llvm/bin'}:/usr/bin:/bin",
        "RUSTC_BOOTSTRAP": "1",
        "NMB_COMPONENT_ID": component_id,
        "NMB_RUNTIME_ID": runtime_id,
        "NMB_FIXTURE_AIR": str(air),
        "NMB_FC_AIR": str(fc_air),
        "NMB_SCANOUT_AIR": str(scanout_air),
        "NMB_YCBCR_AIR": str(ycbcr_air),
        "IPHONEOS_DEPLOYMENT_TARGET": "27.0",
        "CC_arm64e_apple_ios": str(cc_wrap),
        "AR_arm64e_apple_ios": ar,
        "CARGO_TARGET_ARM64E_APPLE_IOS_AR": ar,
        "CARGO_TARGET_ARM64E_APPLE_IOS_LINKER": str(cc_wrap),
    })

    if args.check_only:
        cmd = [
            str(cargo), "+1.98.0",
            "-Z", "build-std=std,panic_unwind",
            "check",
            "--manifest-path", str(manifest),
            "--target", "arm64e-apple-ios",
            "--target-dir", str(TARGET_DIR),
        ]
        log = OUT / "check-ios27.log"
        print(f"+ {' '.join(cmd)} (log -> {log})", flush=True)
        with log.open("w") as stream:
            r = subprocess.run(cmd, env=env, stdout=stream, stderr=subprocess.STDOUT, timeout=7200)
        if r.returncode != 0:
            raise SystemExit(f"Cargo check failed rc={r.returncode}:\n{log.read_text(errors='replace')[-6000:]}")
        print(f"PASS: cargo check arm64e-apple-ios; translator={PIN[:12]} runtime={runtime_id}", flush=True)
        return

    cmd = [
        str(cargo), "+1.98.0",
        "-Z", "build-std=std,panic_unwind",
        "build", "--release",
        "--manifest-path", str(manifest),
        "--target", "arm64e-apple-ios",
        "--target-dir", str(TARGET_DIR),
    ]
    log = OUT / "build-ios27.log"
    print(f"+ {' '.join(cmd)} (log -> {log})", flush=True)
    with log.open("w") as stream:
        r = subprocess.run(cmd, env=env, stdout=stream, stderr=subprocess.STDOUT, timeout=7200)
    if r.returncode != 0:
        raise SystemExit(f"Cargo build failed rc={r.returncode}:\n{log.read_text(errors='replace')[-6000:]}")

    built = TARGET_DIR / "arm64e-apple-ios/release/libmali_metal_bridge.a"
    assert built.is_file(), f"Expected archive not produced: {built}"
    shutil.copyfile(built, final)
    digest = hashlib.sha256(final.read_bytes()).hexdigest()
    meta.write_text(json.dumps({"identity": identity, "sha256": digest}, indent=2) + "\n")
    print(f"PASS: libmali_metal_bridge.a ({final.stat().st_size} B, sha256={digest[:16]}...); translator={PIN[:12]} runtime={runtime_id}", flush=True)


if __name__ == "__main__":
    main()
