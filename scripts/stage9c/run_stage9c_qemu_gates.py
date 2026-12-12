#!/usr/bin/env python3
import os
"""Reuse the established initialization gates against Stage-9C artifacts."""
import importlib.util
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
OUT = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage9c-prj067/async-policy"

def main():
    global OUT
    if "--dpu-blank" in sys.argv or "--dpu-flip" in sys.argv:
        option = "--dpu-blank" if "--dpu-blank" in sys.argv else "--dpu-flip"
        sys.argv.remove(option)
        OUT = OUT.with_name(option[2:])
    spec = importlib.util.spec_from_file_location("gates", HERE.parent/"stage9b/run_stage9b_qemu_gates.py")
    gates = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gates)
    checks = {}
    for name, ram, watchdog in (("4G", "8G", False), ("10G", "13G", True)):
        checks[name] = gates.run_gate(name, OUT/f"violin-uefi-stage9b-qemu-{name.lower()}.bin",
                                      ram, OUT/f"qemu-{name.lower()}-gate.log", wait_watchdog=watchdog)
    (OUT/"qemu-checks.json").write_text(json.dumps(checks, indent=2)+"\n")
    if not all(all(c.values()) for c in checks.values()):
        raise SystemExit(1)
    print("PASS: Stage-9C QEMU initialization gates (physical UI acceptance pending)")

if __name__ == "__main__":
    main()
