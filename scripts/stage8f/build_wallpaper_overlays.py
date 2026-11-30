#!/usr/bin/env python3
"""Build Linux-native iPadOS 27 (24A446) PNG wallpaper overlays (Background + Floating).

Mirrors upstream source/UniXNU/scripts/make-wallpaper-overlay.py using heif-convert + Pillow
so it runs natively in WSL Linux without macOS sips.
"""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from PIL import Image

PROFILES = {
    "ipados27": (
        "Library/Wallpaper/Collections/iPadOS_17~ipad.wallpaperCollection/Wallpapers/"
        "7570.iPadOS_17-1032w-1376h@2x~ipad.wallpaper/"
        "7570.iPadOS_17_Background-1032w-1376h@2x~ipad.ca",
        {
            "Background%20Light": "Background-Light",
            "Background%20Dark": "Background-Dark",
        },
        None,  # Keep original 1620x1080 size
    ),
    "ipados27-floating": (
        "Library/Wallpaper/Collections/iPadOS_17~ipad.wallpaperCollection/Wallpapers/"
        "7570.iPadOS_17-1032w-1376h@2x~ipad.wallpaper/"
        "7570.iPadOS_17_Floating-1032w-1376h@2x~ipad.ca",
        {
            name.replace(" ", "%20"): name.replace(" ", "-")
            for name in (
                "Aqua Dark",
                "Aqua Light",
                "Green Dark",
                "Green Light",
                "Orange Dark",
                "Orange Light",
                "Red Dark",
                "Red Light",
                "Red Landscape Patch",
                "Red Yellow Edge Patch Dark",
                "Red Yellow Edge Patch Light",
                "Yellow Dark",
                "Yellow Light",
            )
        },
        -1000,  # Divide width & height by 3 when pixelWidth > 1000 (matches upstream)
    ),
}


def build_profile(os_root: Path, out_dir: Path, profile: str) -> dict:
    rel_ca, images, edge = PROFILES[profile]
    source = os_root / rel_ca
    assert (source / "main.caml").is_file(), f"Missing wallpaper animation: {source / 'main.caml'}"
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    for name in ("index.xml", "assetManifest.caml"):
        (out_dir / name).write_bytes((source / name).read_bytes())

    main_caml = (source / "main.caml").read_text(encoding="utf-8")
    converted = []
    with tempfile.TemporaryDirectory(prefix=f"wp-{profile}-") as td:
        tmp = Path(td)
        for image_url_name, png_stem in images.items():
            main_caml = main_caml.replace(
                f'"/assets/{image_url_name}.HEIC"', f'"/{png_stem}.png"'
            ).replace(
                f'"assets/{image_url_name}.HEIC"', f'"{png_stem}.png"'
            )
            heic_path = source / "assets" / (image_url_name.replace("%20", " ") + ".HEIC")
            assert heic_path.is_file(), f"Missing HEIC asset: {heic_path}"
            raw_png = tmp / f"{png_stem}.raw.png"
            subprocess.run(
                ["heif-convert", "-q", "100", str(heic_path), str(raw_png)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            # heif-convert may emit stem-1.png when aux/depth images exist; pick primary
            if not raw_png.is_file():
                cands = sorted(tmp.glob(f"{png_stem}.raw*.png"))
                assert cands, f"heif-convert produced no PNG for {heic_path}"
                raw_png = cands[0]
            out_png = out_dir / f"{png_stem}.png"
            with Image.open(raw_png) as im:
                orig_w, orig_h = im.size
                if edge and edge < 0 and orig_w > -edge:
                    new_w = max(1, orig_w // 3)
                    new_h = max(1, orig_h // 3)
                    im = im.resize((new_w, new_h), Image.Resampling.LANCZOS)
                elif edge and edge > 0 and max(orig_w, orig_h) > edge:
                    scale = edge / float(max(orig_w, orig_h))
                    im = im.resize((max(1, int(orig_w * scale)), max(1, int(orig_h * scale))), Image.Resampling.LANCZOS)
                final_w, final_h = im.size
                im.save(out_png, format="PNG", optimize=True)
            converted.append({
                "src": heic_path.name,
                "dst": out_png.name,
                "orig_size": [orig_w, orig_h],
                "out_size": [final_w, final_h],
                "bytes": out_png.stat().st_size,
            })

    assert ".HEIC\"/>" not in main_caml and ".HEIC\"" not in main_caml, (
        f"main.caml in {profile} still references .HEIC!"
    )
    (out_dir / "main.caml").write_text(main_caml, encoding="utf-8")
    total_bytes = sum(p.stat().st_size for p in out_dir.iterdir() if p.is_file())
    print(f"Built {profile} -> {out_dir} ({len(converted)} PNGs, {total_bytes / (1<<20):.2f} MiB)", flush=True)
    return {
        "profile": profile,
        "out_dir": str(out_dir),
        "images": converted,
        "total_bytes": total_bytes,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--os-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    bg = build_profile(args.os_root, args.out / "wallpaper", "ipados27")
    fl = build_profile(args.os_root, args.out / "wallpaper-floating", "ipados27-floating")
    rep = {"background": bg, "floating": fl, "combined_bytes": bg["total_bytes"] + fl["total_bytes"]}
    (args.out / "wallpaper-report.json").write_text(json.dumps(rep, indent=2) + "\n", encoding="utf-8")
    print(f"PASS: dual-layer iPadOS 27 wallpaper overlays ready ({rep['combined_bytes'] / (1<<20):.2f} MiB)", flush=True)


if __name__ == "__main__":
    main()
