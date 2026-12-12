#!/usr/bin/env python3
"""Open-source launchd cache patcher for UniXNU-violin (iPadOS 27.0.1 24A446).

Composes only pure open-source board policies:
  1. Disables com.apple.locationd (prevents known 24A446 EXC_ARM_PAC_FAIL CPU spin loop;
     IMU orientation does not depend on locationd).
  2. Registers com.violin.dropbear (public-key-only SSH on port 2222, idle 0% CPU until
     /private/var/root/.ssh/authorized_keys exists).
  3. Registers com.violin.hotd (USB Dual-CDC diagnostic / profiling helper).
"""
from __future__ import annotations

import copy
import plistlib

LOCATIOND_PLIST_KEY = "/System/Library/LaunchDaemons/com.apple.locationd.plist"
DROPBEAR_PLIST_KEY = "/System/Library/LaunchDaemons/com.violin.dropbear.plist"
HOTD_PLIST_KEY = "/System/Library/LaunchDaemons/com.violin.hotd.plist"

DROPBEAR_PLIST: dict = {
    "Label": "com.violin.dropbear",
    "Program": "/usr/libexec/dropbear",
    "ProgramArguments": [
        "/usr/libexec/dropbear", "-F", "-E", "-R", "-p", "2222",
        "-P", "/private/var/run/dropbear.pid", "-D", "/private/var/root/.ssh",
    ],
    "UserName": "root",
    "GroupName": "wheel",
    "RunAtLoad": False,
    "KeepAlive": {"PathState": {"/private/var/root/.ssh/authorized_keys": True}},
    "StandardErrorPath": "/private/var/log/dropbear.log",
    "ThrottleInterval": 3,
}

HOTD_PLIST: dict = {
    "Label": "com.violin.hotd",
    "Program": "/usr/libexec/violin-hotd",
    "ProgramArguments": ["/usr/libexec/violin-hotd"],
    "UserName": "root",
    "GroupName": "wheel",
    "RunAtLoad": True,
    "KeepAlive": True,
    "ThrottleInterval": 5,
}


def patch_launchd_cache_bytes(src_plist_bytes: bytes, enable_dropbear: bool = True, enable_hotd: bool = True) -> tuple[bytes, dict]:
    pl = plistlib.loads(src_plist_bytes)
    ld = pl.setdefault("LaunchDaemons", {})
    if LOCATIOND_PLIST_KEY in ld and isinstance(ld[LOCATIOND_PLIST_KEY], dict):
        ld[LOCATIOND_PLIST_KEY]["Disabled"] = True
    if enable_dropbear:
        ld[DROPBEAR_PLIST_KEY] = copy.deepcopy(DROPBEAR_PLIST)
    if enable_hotd:
        ld[HOTD_PLIST_KEY] = copy.deepcopy(HOTD_PLIST)
    out_bytes = plistlib.dumps(pl, fmt=plistlib.FMT_BINARY)
    disabled_cnt = sum(1 for v in ld.values() if isinstance(v, dict) and v.get("Disabled") is True)
    return out_bytes, {
        "launchd_plist_bytes": len(out_bytes),
        "disabled_true": disabled_cnt,
        "locationd_disabled": bool(ld.get(LOCATIOND_PLIST_KEY, {}).get("Disabled")),
        "dropbear_registered": DROPBEAR_PLIST_KEY in ld,
        "hotd_registered": HOTD_PLIST_KEY in ld,
    }


def _selftest() -> None:
    sample = plistlib.dumps({"LaunchDaemons": {LOCATIOND_PLIST_KEY: {"Label": "com.apple.locationd", "Disabled": False}}}, fmt=plistlib.FMT_BINARY)
    out, audit = patch_launchd_cache_bytes(sample)
    assert audit["locationd_disabled"] is True
    assert audit["dropbear_registered"] is True
    assert audit["hotd_registered"] is True
    assert audit["disabled_true"] == 1
    assert plistlib.loads(out)["LaunchDaemons"][DROPBEAR_PLIST_KEY]["Label"] == "com.violin.dropbear"
    print("[violin_launchd_patch] SELFTEST PASS:", audit)


if __name__ == "__main__":
    _selftest()
