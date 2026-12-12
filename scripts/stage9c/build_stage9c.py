#!/usr/bin/env python3
import os
"""Build the isolated PRJ-067 async-renderer experiment using Stage-9B gates.

The Stage-9B builder and historical artifacts stay intact. Only its generated
XNU exec hook and packaged boot arguments differ in this first experiment.
"""
import importlib.util
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
OUT = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage9c-prj067/async-policy"

def main():
    global OUT
    dpu_blank = "--dpu-blank" in sys.argv
    if dpu_blank:
        sys.argv.remove("--dpu-blank")
    dpu_flip = dpu_blank or "--dpu-flip" in sys.argv
    if dpu_flip:
        if "--dpu-flip" in sys.argv:
            sys.argv.remove("--dpu-flip")
        OUT = OUT.with_name("dpu-blank" if dpu_blank else "dpu-flip")
    spec = importlib.util.spec_from_file_location("stage9b", HERE.parent / "stage9b/build_stage9b.py")
    base = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(base)
    base.OUT = OUT
    original_run = base.run
    packaged_args = {}

    def run(cmd, **kwargs):
        cmd = list(cmd)
        if len(cmd) > 2 and Path(str(cmd[2])).name == "build-stage3-payload.py":
            i = cmd.index("--args") + 1
            # Default-zero debug options leave room in the 950-byte budget.
            args = cmd[i].replace("sched_preemption_disable_debug_mode=0 ", "")
            args = args.replace("violin_stage5_watchdog=190", "violin_stage5_watchdog=300")
            args += " violin-ca-sync=1"
            if dpu_flip:
                args = args.replace("violin-fast-fb=1 ", "")  # Presenter defaults to enabled.
                args = args.replace("violin_stage5_watchdog=300", "violin_stage5_watchdog=190")
                args += " violin-dpu-flip=1"
            assert len(args) < 950
            cmd[i] = args
            packaged_args[Path(cmd[cmd.index("--out")+1]).name] = args
        result = original_run(cmd, **kwargs)
        if len(cmd) > 2 and Path(str(cmd[2])).name == "apply_stage9b_xnu_hooks.py":
            original_run(["python3", "-B", HERE / "apply_stage9c_xnu_hooks.py"])
            obj = base.STAGE7J / "tree/build/xnu/ios-obj/DEVELOPMENT_ARM64_BCM2837/bsd/DEVELOPMENT/kern_exec.o"
            obj.unlink(missing_ok=True)
        return result

    base.run = run
    if dpu_flip:
        # Rebuild this changed dependency. Reuse other historical archives through
        # checked links; never overwrite the Stage-8C build or the first experiment.
        deps = OUT / "deps"
        deps.mkdir(parents=True, exist_ok=True)
        for name in ("violin-hid-input", "violin-gop-presenter", "libViolinTouch.a", "obj"):
            target = base.STAGE8C / name
            link = deps / name
            if not link.exists():
                link.symlink_to(target, target_is_directory=target.is_dir())
            assert link.resolve() == target.resolve()
        tree = base.STAGE7J / "tree"
        original_run(["python3", "-B", base.VIOLIN / "scripts/build-violin-legacy-display.py",
                      "--tree", tree, "--out-dir", deps / "native-legacy-display",
                      "--dpu-flip-gate"], env=base.linux_env(tree))
        base.STAGE8C = deps
    base.main()
    p = OUT / "stage9b-build-summary.json"
    summary = json.loads(p.read_text())
    summary["live_warm_boot_args"] = packaged_args["violin-stage9b-live-10g-warm.fat"]
    summary["experiment"] = "PRJ-067 CA_DISABLE_ASYNCHRONOUS=1 in backboardd, opt-in violin-ca-sync=1"
    if dpu_flip:
        summary["experiment"] += "; pinned contiguous back buffer + hardware-acknowledged RCH9 flip"
    (OUT / "stage9c-build-summary.json").write_text(json.dumps(summary, indent=2)+"\n")

if __name__ == "__main__":
    main()
