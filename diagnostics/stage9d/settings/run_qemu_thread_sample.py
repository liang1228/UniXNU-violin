"""Verify the passive Stage-9D main-thread sampler in 10-core QEMU."""

import argparse
import importlib.util
from pathlib import Path
import re


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--tcg", choices=("single", "multi"), required=True)
root = Path(__file__).resolve().parents[2]
parser.add_argument("--output", type=Path,
                    default=root / "outputs/stage9-gpu-metal/stage9d/settings-thread")
args = parser.parse_args()
script = root / "source/UniXNU-violin/scripts/stage9d/run_stage9d_qemu_gates.py"
spec = importlib.util.spec_from_file_location("stage9d_qemu", script)
gates = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gates)
start = gates.subprocess.Popen


def start_tcg(argv, **kwargs):
    return start([argv[0], "-accel", f"tcg,thread={args.tcg}", *argv[1:]], **kwargs)


gates.subprocess.Popen = start_tcg
archive = args.output
out = Path("/opt/unixnu-out") / ("stage9d-" + archive.name)
log = archive / f"qemu-thread-{args.tcg}.log"
result = gates.run_gate("settings thread", out / "violin-uefi-stage9d-qemu-10g.bin",
                        10, "13G", log, max_sec=900, wait_watchdog=True)
text = log.read_text()
checks = {
    "no_panic": result["checks"]["no_panic"],
    "launchd_main_sample": bool(re.search(
        r"\[SETTINGS_THREAD\] sample=\d+ name=launchd pid=1 tid=[1-9]\d* .* error=0 frames=[1-9]\d*", text
    )),
    "user_pc": bool(re.search(r"\[SETTINGS_THREAD\] frame=0 pc=0x[1-9a-f][0-9a-f]*", text)),
    "stable_wait": bool(re.search(r"\[SETTINGS_THREAD\] sample=\d+ .* stable_wait=1 .* error=0 frames=[1-9]\d*", text)),
    "watchdog_exit": result["checks"]["wd8_present"],
}
print(checks)
assert all(checks.values())
