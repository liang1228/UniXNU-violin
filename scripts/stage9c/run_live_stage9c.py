import os
#!/usr/bin/env python3
"""Bounded boot_b experiment; restore the exact pre-test boot_b afterwards.

Initialization checks do not constitute PRJ-067 interaction acceptance.
The baseline serial, boot_a and SHNGROOT checks come from the Stage-9B runner.
"""
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from datetime import datetime
from analyze_prj067 import analyze

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
BUILD = Path(r"\\wsl.localhost\Ubuntu\opt\unixnu-out\stage9c-prj067\async-policy")
OUTPUT = ROOT / "outputs/stage9c-prj067/async-policy"

def main():
    global BUILD, OUTPUT
    if "--dpu-blank" in sys.argv or "--dpu-flip" in sys.argv:
        option = "--dpu-blank" if "--dpu-blank" in sys.argv else "--dpu-flip"
        sys.argv.remove(option)
        BUILD = BUILD.with_name(option[2:])
        OUTPUT = OUTPUT.with_name(option[2:])
    spec = importlib.util.spec_from_file_location("live", HERE.parent/"stage9b/run_live_stage9b.py")
    live = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(live)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    manifest = OUTPUT / "preflight.json"
    if manifest.exists():
        raise SystemExit("Existing experiment: choose a new output directory; do not overwrite logs")
    info = live.verify_shngroot_and_boot_a()
    assert info["SLOT"] == "_a"
    product = live.run_cmd([live.ADB,"-s",live.SERIAL,"shell","getprop","ro.product.device"]).stdout.strip()
    assert product == "violin"
    backup = Path(os.environ.get("UNIXNU_SCRATCH_DIR", "./scratch")) / ("boot_b-before-"+datetime.now().strftime("%Y%m%d-%H%M%S")+".img")
    r = subprocess.run([live.ADB,"-s",live.SERIAL,"exec-out","su","-c","cat /dev/block/by-name/boot_b"],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60, check=True)
    assert len(r.stdout) == 100663296
    backup.write_bytes(r.stdout)
    backup_sha = hashlib.sha256(r.stdout).hexdigest()
    check = live.run_su("sha256sum /dev/block/by-name/boot_b").stdout
    assert backup_sha in check
    manifest.write_text(json.dumps({"pre_info":info,"backup":str(backup),"backup_sha256":backup_sha},indent=2)+"\n")
    live.OUT_DIR = OUTPUT
    live.STAGE9B_IMG = BUILD / "violin-stage9b-live-10g-warm-boot_b.img"
    live.STAGE9B_SUMMARY = BUILD / "stage9c-build-summary.json"
    live.RESTORE_BOOT_B = backup
    print("Stage-9C PRJ-067: actual boot arguments are in stage9c-build-summary.json; inherited Stage-9B labels are historical", flush=True)
    try:
        live.main()
    finally:
        if live.wait_adb(timeout_s=60):
            slot = live.run_cmd([live.ADB,"-s",live.SERIAL,"shell","getprop","ro.boot.slot_suffix"]).stdout.strip()
            if slot == "_a":
                current = live.run_su("sha256sum /dev/block/by-name/boot_b").stdout
                if backup_sha not in current:
                    live.restore_stage8c_boot_b()
                final = live.run_su("sha256sum /dev/block/by-name/boot_b").stdout
                assert backup_sha in final
                (OUTPUT/"restore.json").write_text(json.dumps({"restored_exact_backup":True,"boot_b_sha256":backup_sha,"active_slot":"_a"},indent=2)+"\n")
        console = OUTPUT / "console-ramoops-0.log"
        if console.exists():
            result = analyze(console.read_text(errors="replace"))
            (OUTPUT/"prj067-runtime.json").write_text(json.dumps(result, indent=2)+"\n")
        p = OUTPUT / "live-summary.json"
        if p.exists():
            result = json.loads(p.read_text())
            result["initialization_pass"] = result.pop("overall_pass",False)
            result["prj067_interaction_accepted"] = False
            result["boot_b_state"] = "SEE_RESTORE_JSON"
            p.write_text(json.dumps(result,indent=2)+"\n")
        if not (OUTPUT/"restore.json").exists():
            raise RuntimeError("Exact boot_b restoration not verified; recovery is still required")

if __name__ == "__main__":
    main()
