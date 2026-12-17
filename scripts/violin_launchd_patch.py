#!/usr/bin/env python3
"""Open-source launchd cache patcher for UniXNU-violin (iPadOS 27.0.1 24A446).

Composes only pure open-source board policies (zero DRM/proprietary patches):
  1. Disables com.apple.locationd (prevents known 24A446 EXC_ARM_PAC_FAIL CPU spin loop;
     IMU orientation does not depend on locationd).
  2. Disables com.apple.airplayd (prevents 24A446 crash-loop and FrontBoard 0x8BADF00D watchdog kills).
  3. Enables and configures com.apple.bluetoothd + com.apple.BlueTool (bt@2.7a: points BlueTool
     to /usr/libexec/violin-bluetool -R on demand, sets ACI BT / H4BC:POSIX env vars and
     ThrottleInterval=2 / ExitTimeOut=5 on bluetoothd without disabling).
  4. Registers com.violin.dropbear (public-key-only SSH on port 2222, idle 0% CPU until
     /private/var/root/.ssh/authorized_keys exists).
  5. Registers com.violin.hotd (USB Dual-CDC diagnostic / profiling helper).
"""
from __future__ import annotations

import copy
import plistlib

LOCATIOND_PLIST_KEY = "/System/Library/LaunchDaemons/com.apple.locationd.plist"
AIRPLAYD_PLIST_KEY = "/System/Library/LaunchDaemons/com.apple.airplayd.plist"
BLUETOOL_PLIST_KEY = "/System/Library/LaunchDaemons/com.apple.BlueTool.plist"
BLUETOOTHD_PLIST_KEY = "/System/Library/LaunchDaemons/com.apple.bluetoothd.plist"
DROPBEAR_PLIST_KEY = "/System/Library/LaunchDaemons/com.violin.dropbear.plist"
HOTD_PLIST_KEY = "/System/Library/LaunchDaemons/com.violin.hotd.plist"

BLUETOOL_EXEC_PATH = "/usr/libexec/violin-bluetool"
BLUETOOTHD_ENV_OVERRIDES: dict[str, str] = {
    "OS_ACTIVITY_ENABLE_DYNAMIC": "1",
    "BT_CHIP": "ACI BT",
    "BT_HCI_TRANSPORT": "H4BC:POSIX",
}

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


def patch_launchd_cache_bytes(
    src_plist_bytes: bytes,
    enable_dropbear: bool = True,
    enable_hotd: bool = True,
    enable_bluetooth: bool = True,
) -> tuple[bytes, dict]:
    pl = plistlib.loads(src_plist_bytes)
    ld = pl.setdefault("LaunchDaemons", {})
    if LOCATIOND_PLIST_KEY in ld and isinstance(ld[LOCATIOND_PLIST_KEY], dict):
        ld[LOCATIOND_PLIST_KEY]["Disabled"] = True
    if AIRPLAYD_PLIST_KEY in ld and isinstance(ld[AIRPLAYD_PLIST_KEY], dict):
        ld[AIRPLAYD_PLIST_KEY]["Disabled"] = True
    if enable_bluetooth:
        if BLUETOOL_PLIST_KEY in ld and isinstance(ld[BLUETOOL_PLIST_KEY], dict):
            bt_tool = copy.deepcopy(ld[BLUETOOL_PLIST_KEY])
            bt_tool["Program"] = BLUETOOL_EXEC_PATH
            bt_tool["ProgramArguments"] = [BLUETOOL_EXEC_PATH, "-R"]
            bt_tool["MachServices"] = {"com.apple.BlueTool": True}
            bt_tool["UserName"] = "mobile"
            bt_tool["EnablePressuredExit"] = False
            bt_tool["EnableTransactions"] = True
            bt_tool["ThrottleInterval"] = 2
            bt_tool.pop("RunAtLoad", None)
            bt_tool.pop("Disabled", None)
            ld[BLUETOOL_PLIST_KEY] = bt_tool
        if BLUETOOTHD_PLIST_KEY in ld and isinstance(ld[BLUETOOTHD_PLIST_KEY], dict):
            btd = copy.deepcopy(ld[BLUETOOTHD_PLIST_KEY])
            btd.pop("Disabled", None)
            env_vars = dict(btd.get("EnvironmentVariables") or {})
            env_vars.update(BLUETOOTHD_ENV_OVERRIDES)
            btd["EnvironmentVariables"] = env_vars
            btd["ThrottleInterval"] = 2
            btd["ExitTimeOut"] = 5
            ld[BLUETOOTHD_PLIST_KEY] = btd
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
        "airplayd_disabled": bool(ld.get(AIRPLAYD_PLIST_KEY, {}).get("Disabled")),
        "bluetoothd_enabled": ld.get(BLUETOOTHD_PLIST_KEY, {}).get("Disabled") is not True,
        "bluetool_patched": ld.get(BLUETOOL_PLIST_KEY, {}).get("Program") == BLUETOOL_EXEC_PATH,
        "dropbear_registered": DROPBEAR_PLIST_KEY in ld,
        "hotd_registered": HOTD_PLIST_KEY in ld,
    }


def _selftest() -> None:
    sample = plistlib.dumps({
        "LaunchDaemons": {
            LOCATIOND_PLIST_KEY: {"Label": "com.apple.locationd", "Disabled": False},
            AIRPLAYD_PLIST_KEY: {"Label": "com.apple.airplayd", "Disabled": False},
            BLUETOOL_PLIST_KEY: {"Label": "com.apple.BlueTool", "Program": "/usr/sbin/BlueTool", "RunAtLoad": True},
            BLUETOOTHD_PLIST_KEY: {"Label": "com.apple.bluetoothd", "Disabled": True, "UserName": "mobile"},
        }
    }, fmt=plistlib.FMT_BINARY)
    out, audit = patch_launchd_cache_bytes(sample)
    assert audit["locationd_disabled"] is True
    assert audit["airplayd_disabled"] is True
    assert audit["bluetoothd_enabled"] is True
    assert audit["bluetool_patched"] is True
    assert audit["dropbear_registered"] is True
    assert audit["hotd_registered"] is True
    assert audit["disabled_true"] == 2
    parsed = plistlib.loads(out)["LaunchDaemons"]
    assert parsed[DROPBEAR_PLIST_KEY]["Label"] == "com.violin.dropbear"
    assert parsed[BLUETOOTHD_PLIST_KEY]["EnvironmentVariables"]["BT_CHIP"] == "ACI BT"
    print("[violin_launchd_patch] SELFTEST PASS:", audit)


if __name__ == "__main__":
    _selftest()
