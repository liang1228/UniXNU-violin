#!/usr/bin/env python3
"""Read-only extractor for 24A446 OS.raw.dmg assets needed by Stage-8F (wallpapers + AppSync).

Extracts strictly into an external build directory (never inside git):
  - Library/Wallpaper/Collections/iPadOS_17~ipad.wallpaperCollection/Wallpapers/
      7570.iPadOS_17-1032w-1376h@2x~ipad.wallpaper/{Background,Floating}.ca
  - usr/libexec/{installd,backboardd}
  - System/Library/PrivateFrameworks/MobileInstallation.framework/XPCServices/
      com.apple.MobileInstallationHelperService.xpc/
  - System/Library/CoreServices/SpringBoard.app/

Verifies all 4 AppSync SHA-256 binary pins against upstream scripts/appsync/build.py.
"""
import argparse
import hashlib
import json
import sys
from pathlib import Path

PINS = {
    "usr/libexec/installd": "5c80de3423681dec4c8c16dce4d8dd86d26039e8d29639b8b2cd1f53d187aac1",
    "usr/libexec/backboardd": "fbba7fd2925990dd859b24629ecab5cdbf6f2fac8c1c357ec0f9e412ded75559",
    "System/Library/PrivateFrameworks/MobileInstallation.framework/XPCServices/"
    "com.apple.MobileInstallationHelperService.xpc/com.apple.MobileInstallationHelperService":
        "154bb529fd044777c0f823740955f65b0ba96a169d3953df5d117e9b8b5e1914",
    "System/Library/CoreServices/SpringBoard.app/SpringBoard":
        "85dfb1b386ee009dfc0b7eb914c66aa7646d062254d18881a99647b55d7ffaee",
}

TARGETS = [
    "Library/Wallpaper/Collections/iPadOS_17~ipad.wallpaperCollection/Wallpapers/"
    "7570.iPadOS_17-1032w-1376h@2x~ipad.wallpaper/7570.iPadOS_17_Background-1032w-1376h@2x~ipad.ca",
    "Library/Wallpaper/Collections/iPadOS_17~ipad.wallpaperCollection/Wallpapers/"
    "7570.iPadOS_17-1032w-1376h@2x~ipad.wallpaper/7570.iPadOS_17_Floating-1032w-1376h@2x~ipad.ca",
    "usr/libexec/installd",
    "usr/libexec/backboardd",
    "System/Library/PrivateFrameworks/MobileInstallation.framework/XPCServices/"
    "com.apple.MobileInstallationHelperService.xpc",
    "System/Library/CoreServices/SpringBoard.app",
]


def extract_tree(vol, rel_path: str, out_root: Path, stats: dict) -> None:
    node = vol.get("/" + rel_path.lstrip("/"))
    dest = out_root / rel_path
    if node.is_dir():
        dest.mkdir(parents=True, exist_ok=True)
        for entry in sorted(node.iterdir(), key=lambda x: x.name):
            child_rel = rel_path.rstrip("/") + "/" + entry.name
            extract_tree(vol, child_rel, out_root, stats)
    elif node.is_symlink():
        # Preserve symlink target as text or skip if target is outside; dissect exposes link_target
        target = getattr(node, "link_target", None)
        if target:
            stats["symlinks"].append((rel_path, target))
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        data = node.open().read()
        dest.write_bytes(data)
        stats["files"] += 1
        stats["bytes"] += len(data)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--os-dmg", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--apfs-deps", type=Path, default=None)
    args = parser.parse_args()

    if args.apfs_deps:
        sys.path.insert(0, str(args.apfs_deps))
    from dissect.apfs import APFS

    args.out.mkdir(parents=True, exist_ok=True)
    stats = {"files": 0, "bytes": 0, "symlinks": []}
    with args.os_dmg.open("rb") as f:
        vol = APFS(f).volumes[0]
        print(f"Opened OS volume: {vol.name} ({vol.uuid})", flush=True)
        for t in TARGETS:
            print(f"Extracting /{t} ...", flush=True)
            extract_tree(vol, t, args.out, stats)

    verified = {}
    for rel, expected in PINS.items():
        p = args.out / rel
        assert p.is_file(), f"Missing extracted target: {p}"
        got = hashlib.sha256(p.read_bytes()).hexdigest()
        assert got == expected, f"SHA-256 mismatch for {rel}: got {got}, expected {expected}"
        verified[rel] = got
        print(f"PIN OK: {rel} ({got[:16]}..)", flush=True)

    report = {
        "os_dmg": str(args.os_dmg),
        "extracted_files": stats["files"],
        "extracted_bytes": stats["bytes"],
        "symlinks": stats["symlinks"],
        "verified_pins": verified,
    }
    (args.out / "extract-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"PASS: extracted {stats['files']} files ({stats['bytes'] / (1<<20):.2f} MiB), 4/4 AppSync pins verified", flush=True)


if __name__ == "__main__":
    main()
