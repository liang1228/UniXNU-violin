#!/usr/bin/env python3
"""Regression check for the watchdog hook that is final in Stage-9D."""

import importlib.util
import tempfile
from pathlib import Path


REPO = Path(__file__).resolve().parents[2]
HOOK = REPO / "scripts" / "stage8e" / "apply_stage8e_xnu_hooks.py"


def main() -> None:
    spec = importlib.util.spec_from_file_location("stage8e_hooks", HOOK)
    hooks = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hooks)

    with tempfile.TemporaryDirectory(prefix="violin-watchdog-test-") as tmp:
        xnu_work = Path(tmp)
        bsd_init = xnu_work / "bsd" / "kern" / "bsd_init.c"
        bsd_init.parent.mkdir(parents=True)
        bsd_init.write_text(
            "/* VIOLIN_STAGE8A_HB_START */\n"
            "static void stale_watchdog(void) {}\n"
            "/* VIOLIN_STAGE8A_HB_END */\n"
        )
        hooks.patch_bsd_init_stage8e(xnu_work)
        patched = bsd_init.read_text()

    required = (
        "while (elapsed < sec)",
        "IOSleep(step * 1000U);",
        "elapsed += step;",
    )
    forbidden = (
        "sec > 600U",
        "sec = 15U",
    )
    missing = [needle for needle in required if needle not in patched]
    present = [needle for needle in forbidden if needle in patched]
    if missing or present:
        raise SystemExit(
            f"watchdog duration regression: missing={missing!r} forbidden={present!r}"
        )

    print("WATCHDOG_DURATION_REGRESSION=PASS")


if __name__ == "__main__":
    main()
