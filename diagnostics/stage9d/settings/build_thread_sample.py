import os
"""Build a temporary Stage-9D main-thread sampler on the parallel-CS baseline."""

import argparse
import importlib.util
from pathlib import Path
import shutil
import sys


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BUILDER = ROOT / "source/UniXNU-violin/scripts/stage9d/build_stage9d_kernel.py"
spec = importlib.util.spec_from_file_location("stage9d", BUILDER)
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--watchdog-sec", default=300, type=int)
parser.add_argument("--output", default=ROOT / "outputs/stage9-gpu-metal/stage9d/settings-thread", type=Path)
args = parser.parse_args()

baseline = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage9d-parallel-cs"
out = Path("/opt/unixnu-out") / ("stage9d-" + args.output.name)
out.mkdir(exist_ok=True)
for name in ("kernel-stage9d.gpuaddon", "trustcache-stage9d.bundle", "kmd"):
    link = out / name
    if not link.exists():
        link.symlink_to((baseline / name).resolve(strict=True))
build.OUT = out

tree = build.STAGE7J / "tree/.cache/xnu-work"
bsd_init = tree / "bsd/kern/bsd_init.c"
ubc_subr = tree / "bsd/kern/ubc_subr.c"
thread_c = tree / "osfmk/kern/thread.c"
original = {path: path.read_bytes() for path in (bsd_init, ubc_subr, thread_c)}
run = build.run


def insert_before(source, marker, text):
    assert source.count(marker) == 1, marker
    return source.replace(marker, text + marker, 1)


def run_diagnostic(cmd, **kwargs):
    if len(cmd) > 2 and Path(cmd[2]).name == "build_mali_kmd.py":
        return
    if len(cmd) > 2 and Path(cmd[2]).name == "apply_stage9d_xnu_hooks.py":
        run(cmd, **kwargs)
        source = insert_before(bsd_init.read_text(), "#include <kern/startup.h>",
                               "#include <sys/proc_private.h>\n")
        source = insert_before(source, "/* VIOLIN_STAGE8A_HB_START */",
                               (HERE / "settings-heartbeat.inc").read_text() + "\n")
        source = insert_before(source, "\tuint32_t wdt_kick_en = 0U;",
                               '\tuint32_t sample_mode = 0, sample_count = 0;\n'
                               '\tPE_parse_boot_argn("violin-settings-bt", &sample_mode, sizeof(sample_mode));\n')
        marker = "/* VIOLIN_STAGE9D_METAL_HB_END */"
        assert source.count(marker) == 1, marker
        source = source.replace(marker, marker + '\n'
                                '\t\tif (sample_mode == 1 || sample_mode == 2) {\n'
                                '\t\t\tviolin_thread_heartbeat(sample_mode == 1 ? "Preferences" : "launchd", &sample_count);\n'
                                '\t\t}')
        bsd_init.write_text(source)
        source = insert_before(thread_c.read_text(), "#include <kern/kalloc.h>",
                               "#include <kern/backtrace.h>\n#include <kdp/kdp_dyld.h>\n")
        thread_c.write_text(source + "\n" + (HERE / "settings-thread.inc").read_text())
        ubc_subr.write_bytes((baseline / "ubc_subr.parallel.c").read_bytes())
        return
    if len(cmd) > 2 and Path(cmd[2]).name == "build-stage3-payload.py":
        if str(cmd[cmd.index("--out") + 1]).endswith("qemu-10g.fat"):
            index = cmd.index("--args") + 1
            cmd[index] = cmd[index].replace("violin_stage5_watchdog=240", "violin_stage5_watchdog=600")
            cmd[index] += " violin-settings-bt=2"
    return run(cmd, **kwargs)


build.run = run_diagnostic
sys.argv = [str(BUILDER), "--mode", "stage9d", "--watchdog-sec", str(args.watchdog_sec),
            "--extra-live-args", "fb-bgra=1 violin-fast-fb-threads=8 violin-settings-bt=1"]
try:
    build.main()
finally:
    for path, content in original.items():
        path.write_bytes(content)

archive = args.output
archive.mkdir(exist_ok=True)
for name in ("stage9d-build-summary.json", "violin-stage9d-live-10g-warm-boot_b.img"):
    shutil.copyfile(out / name, archive / name)
