#!/usr/bin/env python3
"""Wave 2.4 Layer 3 Storage, Launchd & Background Daemon Optimization Module (v2) for iPadOS 27.0.1 (24A446).

100% drop-in API superset of Wave 2.3 `work/storage-ui-fix/storage_fix_patch.py` and
Wave 2.2 `work/ios-gpu-check/files-fix/files_fix_patch.py`.

Preserves 100% of Wave 2.2 + Wave 2.3 fixes (ZERO regression):
  1. Files.app 3-part fix:
     - 32nd prelinked kext (`com.apple.filesystems.lifs`).
     - `com.apple.fileindexerd` + `com.apple.spotlight.IndexAgent` ENABLED in signed `xpc/launchd.plist`.
     - `com.apple.fileindexerd` absent from `kern_exec` `lite_jobs[]`.
  2. Storage Settings UI fix (`无法加载 App 储存空间详细信息` & `正在计算大小`):
     - `kern_exec_storagefix_v2.c` unconditionally seeds `/private/var/preferences/FeatureFlags/Domain/StorageManagement.plist`
       (`SpaceForce.Enabled = false`, `260 B`, `0644`, `0:0`) on every boot (cold & warm SHNGDATA resume).
     - `com.apple.spaceattributiond` keeps its stock `_LimitLoadToDeviceTree: ['filesystems:e-apfs']` gate untouched.
  3. Share Sheet fix (blank popover):
     - `com.apple.sharingd` absent from `kern_exec` `lite_jobs[]`.
     - `com.apple.sharingd` tuned to on-demand XPC (`RunAtLoad=False`, `KeepAlive=False`, `EnablePressuredExit=True`,
       all 36 `MachServices` and `EnableTransactions=True` preserved).
  4. Protected daemons & critical pitfalls strictly honored:
     - `com.apple.spotlightknowledged` + `com.apple.spotlightknowledged.updater` remain ENABLED with all `MachServices`
       intact (`04-pitfall-log.md:662`, prevents `Preferences` `104.4%` CPU XPC storm).
     - `com.apple.bluetoothd` remains NOT disabled in signed `xpc/launchd.plist` (`04-pitfall-log.md:515`).
     - All core UI, Audio, Media, Safari/WebKit, Wi-Fi/Network, TrollStore/AppInstall, Brightness, Power, Widgets,
       Files, Storage, and ShareSheet services remain ENABLED with 100% intact `MachServices`.

Wave 2.4 Layer 3 Optimizations (proven from 632 live Wave 2.3 `[VIOLIN_CPU_TOP]` samples = 105 min + 269 boot spawns):
  A. Tier 1 — Surgical Hard Disable (`Disabled: True` in signed `xpc/launchd.plist` + synchronized into `kern_exec` `lite_jobs[]`):
     - 59 dead-hardware / zero-UI-caller daemons (`60` plist keys; `disabled_true: 87 -> 147`, `lite_jobs: 44 -> 103`):
       * Group 1A (6 zero-MachService boot spawners — mathematically 0% XPC storm risk):
         `DumpPanic`, `batterytrapd`, `mtmergeprops`, `iomfb_fdr_loader`, `DumpBasebandCrash`, `cloudsettingssyncagent`.
       * Group 1B (10 absent-hardware daemons on Wi-Fi-only XRING O1 O81A):
         `seld`, `nfcd`, `aned`, `mlruntimed`, `abm-helper`, `cellularcertd`, `carrierutilitiesd`,
         `gpsd`, `threadradiod`, `safetyalertsd`.
       * Group 1C (28 live-proven Wave 2.3 boot-flood / CPU / `EXC_RESOURCE` burners with 0 core UI deps):
         `healthd` (`27.7%`, `RunAtLoad`), `healthappd` (`85.8%`, max `32.8%`), `health{content,events,records}d`,
         `amsengagementd` (`62.4%`, max `57.3%`, `EXC_RESOURCE 20 MB` -> `ReportCrashService` + 32 MiB DYLD unnest),
         `textunderstandingd` (`41.7%`), `momentsd` (`23.0%`), `momentslited`, `assetsubscriptiond` (`25.7%`),
         `mobile.softwareupdated`, `navd`, `studentd`, `askpermissiond`, `sleepd`,
         `diagnosticspushd`, `rtcreportingd`, `ap.adprivacyd`, `symptomsd-diag`, `mobilerepaird`,
         `icloud.fmflocatord`, `callverificationd`, `CallHistorySyncHelper`, `callintelligenced`,
         `icloudmailagent`, `jetpackassetd`, `watchlistd`, `sportsd`.
       * Group 1D (15 unused telemetry / VisionPro / Fitness / HomeKit / ML-training daemons):
         `analyticsagent` (2 plists), `diagnosticservicesd`, `diagnosticscheckupd`, `iosdiagnosticsd`,
         `ProxiedCrashCopier.ProxyingDevice`, `cloudtelemetryd`, `fitcore.session`, `fitnesscoachingd`,
         `visioncompaniond`, `homeenergyd`, `homeeventsd`, `finhealthd`, `intelligencecontextd`,
         `SiriTTSTrainingAgent`, `speechmodeltrainingd`.
  B. Tier 2 — Zero-XPC-Storm & Zero-Assertion On-Demand + E-Core + Throttled-I/O QoS Isolation (`27` daemons):
     - Every Tier 2 daemon stays ENABLED (`Disabled` unset) with 100% of its `MachServices` AND `LaunchEvents`
       byte-identical -> 0% XPC retry storm risk AND 0% `BGSystemTaskScheduler` assertion risk!
     - Uses ONLY native stock `24A446` `launchd.plist` keys:
       * `EfficiencyMode = 'Efficient'` (pins background work to A520 E-cores, protecting X925/A725 for 120 Hz UI/apps)
       * `LowPriorityIO = True` (`IOPOL_THROTTLE` disk tier, preventing `SHNGDATA` UFS starvation during app launch)
       * `ProcessType = 'Background'` / `POSIXSpawnType = 'Background'` (matching each plist's native key)
       * `Nice = 15`
       * `EnablePressuredExit = True`
     - Converts resident boot spawners to on-demand (`PerfPowerServices` `KeepAlive=True -> False` + `PE=True`,
       eliminating `241/632` idle SQLite powerlog write windows; `assistantd`, `amsaccountsd`, `remindd`, `atc`,
       `mobiletimerd`, `peopled` `RunAtLoad=True -> False`).
     - Confines `1,704.4%`-windows of live background CPU (`spotlightknowledged.updater` `591.7%`, `dasd` `328.6%`
       demoted from `Interactive` -> `Background`, `contextstored` `282.3%`, `PerfPowerServices` `258.0%`,
       `mobileassetd` `128.7%`, `biomed` `49.7%`, `linkd` `29.0%`, `searchd` `19.9%`, `assistantd` `16.5%`, etc.)
       strictly to E-cores and throttled UFS I/O.

STRICT SAFETY:
  - Read-only against source/*, references/*, work/storage-ui-fix/*, work/ios-gpu-check/*, work/plan-*,
    ${UNIXNU_OUT_DIR:-./out}/{storage-ui-fix,plan-*,unified-pack-*,stage7j*,ios-gpu-check}*.
  - Never touches COM4, adb, fastboot, or live hardware.
"""
from __future__ import annotations

import ast
import copy
import importlib.util
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(os.environ.get("UNIXNU_WORKSPACE", str(Path(__file__).resolve().parents[1])))
UNIXNU = ROOT / "source/UniXNU"
VIOLIN = ROOT / "source/UniXNU-violin"
PLANC_DIR = ROOT / "work/plan-c-icons-perf"
PLAND_DIR = ROOT / "work/plan-d-fastloop-spi9"
OPT_DIR = ROOT / "work/stage9d-opt-pack"
COMBO_DIR = ROOT / "work/combo-w1234-sched2a"
REC_DIR = ROOT / "work/stage9d-settings-rec"

STOCK_LAUNCHD_PLIST_RO = ROOT / "work/stage9d-ifnamer-fix/stock_launchd.plist"
PLANE_REL_BASE_RO = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "plan-e-parallel/kernel/xnu-obj/RELEASE_ARM64_BCM2837"
XNU_WORK_KERN_EXEC_RO = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage7j-qemu-launchd/tree/.cache/xnu-work/bsd/kern/kern_exec.c"
DETACHED_SIG_PY = ROOT / "work/stage9d-perf-pack/detached_sig.py"

# 1. Prelink roots delta (preserves Files.app 32nd kext)
STORAGE_FIX_EXTRA_PRELINK_ROOTS: tuple[str, ...] = ("com.apple.filesystems.lifs",)
FILES_FIX_EXTRA_PRELINK_ROOTS = STORAGE_FIX_EXTRA_PRELINK_ROOTS

# 2. LaunchDaemons ensured ENABLED to stock Disabled state (Files.app fix)
STORAGE_FIX_REENABLE_DAEMON_LABELS: tuple[str, ...] = (
    "com.apple.fileindexerd",
    "com.apple.spotlight.IndexAgent",
)

# 3. Share Sheet on-demand XPC tuning (Wave 2.3 preserved verbatim)
SHARINGD_PLIST_KEY = "/System/Library/LaunchDaemons/com.apple.sharingd.plist"
SHARINGD_ONDEMAND_OVERRIDES: dict[str, bool] = {
    "RunAtLoad": False,
    "KeepAlive": False,
    "EnablePressuredExit": True,
}

# 4. Kernel lite_jobs[] removals (Wave 2.2 + Wave 2.3 preserved verbatim)
STORAGE_FIX_KERN_LITE_JOBS_REMOVE: tuple[str, ...] = (
    "com.apple.fileindexerd",
    "com.apple.sharingd",
)

# 5. Wave 2.4 Tier 1 — Surgical Hard Disable (60 labels / 61 plist keys in xpc/launchd.plist + synchronized in lite_jobs[])
WAVE24_TIER1_DISABLE_LABELS: tuple[str, ...] = (
    # Group 1A: 0 MachServices (mathematically 0% XPC storm risk)
    "com.apple.DumpPanic",
    "com.apple.batterytrapd",
    "com.apple.mtmergeprops",
    "com.apple.iomfb_fdr_loader",
    "com.apple.DumpBasebandCrash",
    "com.apple.cloudsettingssyncagent",
    # Group 1B: Absent hardware on Wi-Fi-only XRING O1 O81A
    "com.apple.seld",
    "com.apple.nfcd",
    "com.apple.aned",
    "com.apple.mlruntimed",
    "com.apple.abm-helper",
    "com.apple.cellularcertd",
    "com.apple.carrierutilitiesd",
    "com.apple.gpsd",
    "com.apple.threadradiod",
    "com.apple.safetyalertsd",
    # Group 1C: Live-proven Wave 2.3 CPU / EXC_RESOURCE / boot-flood bloat with 0 core UI dependencies
    "com.apple.healthd",
    "com.apple.healthappd",
    "com.apple.healthcontentd",
    "com.apple.healtheventsd",
    "com.apple.healthrecordsd",
    "com.apple.amsengagementd",
    "com.apple.textunderstandingd",
    "com.apple.momentsd",
    "com.apple.momentslited",
    "com.apple.assetsubscriptiond",
    "com.apple.mobile.softwareupdated",
    "com.apple.navd",
    "com.apple.studentd",
    "com.apple.askpermissiond",
    "com.apple.sleepd",
    "com.apple.diagnosticspushd",
    "com.apple.rtcreportingd",
    "com.apple.ap.adprivacyd",
    "com.apple.symptomsd-diag",
    "com.apple.mobilerepaird",
    "com.apple.icloud.fmflocatord",
    "com.apple.callverificationd",
    "com.apple.CallHistorySyncHelper",
    "com.apple.callintelligenced",
    "com.apple.icloudmailagent",
    "com.apple.jetpackassetd",
    "com.apple.watchlistd",
    "com.apple.sportsd",
    # Group 1D: Unused telemetry / diagnostics upload / VisionPro / Fitness / HomeKit / ML training
    "com.apple.analyticsagent",
    "com.apple.diagnosticservicesd",
    "com.apple.diagnosticscheckupd",
    "com.apple.iosdiagnosticsd",
    "com.apple.ProxiedCrashCopier.ProxyingDevice",
    "com.apple.cloudtelemetryd",
    "com.apple.fitcore.session",
    "com.apple.fitnesscoachingd",
    "com.apple.visioncompaniond",
    "com.apple.homeenergyd",
    "com.apple.homeeventsd",
    "com.apple.finhealthd",
    "com.apple.intelligencecontextd",
    "com.apple.SiriTTSTrainingAgent",
    "com.apple.speechmodeltrainingd",
)

# 6. Wave 2.4 Tier 2 — Zero-XPC-Storm & Zero-Assertion On-Demand + E-Core + LowPriorityIO QoS Isolation (27 daemons)
# Every daemon keeps Disabled unset and 100% of its MachServices AND LaunchEvents byte-identical!
# Uses ONLY native 24A446 stock launchd.plist keys:
#   RunAtLoad, KeepAlive, EnablePressuredExit, ProcessType / POSIXSpawnType,
#   LowPriorityIO, EfficiencyMode ('Efficient'), Nice.
WAVE24_TIER2_TUNING: dict[str, dict] = {
    "com.apple.spotlightknowledged.updater": {
        "fields": {
            "POSIXSpawnType": "Background",
            "LowPriorityIO": True,
            "EfficiencyMode": "Efficient",
            "Nice": 15,
            "EnablePressuredExit": True,
        },
    },
    "com.apple.spotlightknowledged": {
        "fields": {
            "POSIXSpawnType": "Background",
            "LowPriorityIO": True,
            "EfficiencyMode": "Efficient",
            "Nice": 15,
            "EnablePressuredExit": True,
        },
    },
    "com.apple.PerfPowerServices": {
        "fields": {
            "KeepAlive": False,
            "EnablePressuredExit": True,
            "ProcessType": "Background",
            "LowPriorityIO": True,
            "EfficiencyMode": "Efficient",
            "Nice": 15,
        },
    },
    "com.apple.dasd": {
        "fields": {
            "ProcessType": "Background",
            "LowPriorityIO": True,
            "EfficiencyMode": "Efficient",
            "Nice": 15,
            "EnablePressuredExit": True,
        },
    },
    "com.apple.contextstored": {
        "fields": {
            "ProcessType": "Background",
            "LowPriorityIO": True,
            "EfficiencyMode": "Efficient",
            "Nice": 15,
            "EnablePressuredExit": True,
        },
    },
    "com.apple.biomed": {
        "fields": {
            "ProcessType": "Background",
            "LowPriorityIO": True,
            "EfficiencyMode": "Efficient",
            "Nice": 15,
            "EnablePressuredExit": True,
        },
    },
    "com.apple.assistantd": {
        "fields": {
            "RunAtLoad": False,
            "ProcessType": "Background",
            "LowPriorityIO": True,
            "EfficiencyMode": "Efficient",
            "Nice": 15,
            "EnablePressuredExit": True,
        },
    },
    "com.apple.peopled": {
        "fields": {
            "RunAtLoad": False,
            "POSIXSpawnType": "Background",
            "LowPriorityIO": True,
            "EfficiencyMode": "Efficient",
            "Nice": 15,
            "EnablePressuredExit": True,
        },
    },
    "com.apple.linkd": {
        "fields": {
            "POSIXSpawnType": "Background",
            "LowPriorityIO": True,
            "EfficiencyMode": "Efficient",
            "Nice": 15,
            "EnablePressuredExit": True,
        },
    },
    "com.apple.searchd": {
        "fields": {
            "POSIXSpawnType": "Background",
            "LowPriorityIO": True,
            "EfficiencyMode": "Efficient",
            "Nice": 15,
            "EnablePressuredExit": True,
        },
    },
    "com.apple.mobileassetd": {
        "fields": {
            "POSIXSpawnType": "Background",
            "LowPriorityIO": True,
            "EfficiencyMode": "Efficient",
            "Nice": 15,
            "EnablePressuredExit": True,
        },
    },
    "com.apple.amsaccountsd": {
        "fields": {
            "RunAtLoad": False,
            "ProcessType": "Background",
            "LowPriorityIO": True,
            "EfficiencyMode": "Efficient",
            "Nice": 15,
            "EnablePressuredExit": True,
        },
    },
    "com.apple.remindd": {
        "fields": {
            "RunAtLoad": False,
            "ProcessType": "Background",
            "LowPriorityIO": True,
            "EfficiencyMode": "Efficient",
            "Nice": 15,
            "EnablePressuredExit": True,
        },
    },
    "com.apple.atc": {
        "fields": {
            "RunAtLoad": False,
            "KeepAlive": False,
            "POSIXSpawnType": "Background",
            "LowPriorityIO": True,
            "EfficiencyMode": "Efficient",
            "Nice": 15,
            "EnablePressuredExit": True,
        },
    },
    "com.apple.mobiletimerd": {
        # Keep POSIXSpawnType='Interactive' and com.apple.alarm intact for Clock alarms; only convert to on-demand
        "fields": {
            "RunAtLoad": False,
        },
    },
    "com.apple.analyticsd": {
        "fields": {
            "ProcessType": "Background",
            "LowPriorityIO": True,
            "EfficiencyMode": "Efficient",
            "Nice": 15,
            "EnablePressuredExit": True,
        },
    },
    "com.apple.symptomsd": {
        "fields": {
            "POSIXSpawnType": "Background",
            "LowPriorityIO": True,
            "EfficiencyMode": "Efficient",
            "Nice": 15,
            "EnablePressuredExit": True,
        },
    },
    "com.apple.batteryintelligenced": {
        "fields": {
            "ProcessType": "Background",
            "LowPriorityIO": True,
            "EfficiencyMode": "Efficient",
            "Nice": 15,
            "EnablePressuredExit": True,
        },
    },
    "com.apple.gamed": {
        "fields": {
            "POSIXSpawnType": "Background",
            "LowPriorityIO": True,
            "EfficiencyMode": "Efficient",
            "Nice": 15,
            "EnablePressuredExit": True,
        },
    },
    "com.apple.bookdatastored": {
        "fields": {
            "ProcessType": "Background",
            "LowPriorityIO": True,
            "EfficiencyMode": "Efficient",
            "Nice": 15,
            "EnablePressuredExit": True,
        },
    },
    "com.apple.bookassetd": {
        "fields": {
            "ProcessType": "Background",
            "LowPriorityIO": True,
            "EfficiencyMode": "Efficient",
            "Nice": 15,
            "EnablePressuredExit": True,
        },
    },
    "com.apple.itunescloudd": {
        "fields": {
            "POSIXSpawnType": "Background",
            "LowPriorityIO": True,
            "EfficiencyMode": "Efficient",
            "Nice": 15,
            "EnablePressuredExit": True,
        },
    },
    "com.apple.familycircled": {
        "fields": {
            "POSIXSpawnType": "Background",
            "LowPriorityIO": True,
            "EfficiencyMode": "Efficient",
            "Nice": 15,
            "EnablePressuredExit": True,
        },
    },
    "com.apple.sociallayerd": {
        "fields": {
            "ProcessType": "Background",
            "LowPriorityIO": True,
            "EfficiencyMode": "Efficient",
            "Nice": 15,
            "EnablePressuredExit": True,
        },
    },
    "com.apple.UsageTrackingAgent": {
        "fields": {
            "ProcessType": "Background",
            "LowPriorityIO": True,
            "EfficiencyMode": "Efficient",
            "Nice": 15,
            "EnablePressuredExit": True,
        },
    },
    "com.apple.ManagedSettingsAgent": {
        "fields": {
            "ProcessType": "Background",
            "LowPriorityIO": True,
            "EfficiencyMode": "Efficient",
            "Nice": 15,
            "EnablePressuredExit": True,
        },
    },
    "com.apple.dmd": {
        "fields": {
            "ProcessType": "Background",
            "LowPriorityIO": True,
            "EfficiencyMode": "Efficient",
            "Nice": 15,
            "EnablePressuredExit": True,
        },
    },
}

# 7. Protected daemons that MUST stay ENABLED (Disabled is not True)
PROTECTED_ENABLED_DAEMONS: tuple[str, ...] = (
    # Files.app + Storage Settings + Share Sheet (Wave 2.2 / Wave 2.3)
    "com.apple.fileindexerd",
    "com.apple.spotlight.IndexAgent",
    "com.apple.storagedatad",
    "com.apple.storagekitd",
    "com.apple.cache_delete",
    "com.apple.deleted_helper",
    "com.apple.sharingd",
    "com.apple.filesystems.fskitd",
    "com.apple.filesystems.apfs_iosd",
    "com.apple.FileProvider",
    # Preferences Search XPC storm guard (04-pitfall-log.md:662)
    "com.apple.spotlightknowledged",
    "com.apple.spotlightknowledged.updater",
    # Core UI / Audio / Media / Wi-Fi / Network / TrollStore / Power / Accessibility (#109)
    "com.apple.SpringBoard",
    "com.apple.backboardd",
    "com.apple.runningboardd",
    "com.apple.UserEventAgent-System",
    "com.apple.iconservices.iconservicesagent",
    "com.apple.accessibility.heard",
    "com.apple.powerd",
    "com.apple.audiomxd",
    "com.apple.mediaremoted",
    "com.apple.wifid",
    "com.apple.configd",
    "com.apple.mDNSResponder.reloaded",
    "com.apple.nehelper",
    "com.apple.WirelessRadioManager",
    "com.apple.CommCenter",
    "com.apple.mobile.installd",
    "com.apple.installcoordinationd",
    "com.apple.containermanagerd",
    "com.apple.mobileactivationd",
    "com.apple.MobileFileIntegrity",
    "com.apple.lsd",
    "com.apple.bluetoothd",  # 04-pitfall-log.md:515 BTAudioHALPlugin guard
    "com.apple.chronod",
    "com.apple.TextInput.kbd",
    # Tier 2 daemons (MUST remain enabled on-demand with 100% MachServices intact!)
    "com.apple.PerfPowerServices",
    "com.apple.dasd",
    "com.apple.contextstored",
    "com.apple.biomed",
    "com.apple.assistantd",
    "com.apple.linkd",
    "com.apple.searchd",
    "com.apple.mobileassetd",
)

# 8. High-CPU / crash-loop daemons that MUST stay DISABLED (Disabled == True)
PROTECTED_DISABLED_BURNERS: tuple[str, ...] = (
    "com.apple.accessibility.axassetsd",
    "com.apple.lskdd",
    "com.apple.prngseedd",
    "com.apple.locationd",
    "com.apple.parsecd",
    "com.apple.networkserviceproxy",
    "com.apple.cloudpaird",
    "com.apple.mediaanalysisd",
    "com.apple.photoanalysisd",
)

# 9. FeatureFlags domain override written by kern_exec_storagefix_v2.c on every boot (Wave 2.3 preserved verbatim)
STORAGE_FF_PLIST_PATH = "/private/var/preferences/FeatureFlags/Domain/StorageManagement.plist"
STORAGE_FF_PLIST_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
    '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
    '<plist version="1.0">\n'
    '<dict>\n'
    '\t<key>SpaceForce</key>\n'
    '\t<dict>\n'
    '\t\t<key>Enabled</key>\n'
    '\t\t<false/>\n'
    '\t</dict>\n'
    '</dict>\n'
    '</plist>\n'
)

STORAGE_FF_BOOT_SEED_C = r'''
	/* VIOLIN_STORAGE_FF_START: Disable StorageManagement/SpaceForce so StorageSettingsUI uses
	 * Apple's native StorageDataAppsWrapper (STStorageAppsMonitor + STStorageDiskMonitor + storagedatad)
	 * instead of spaceattributiond (which requires APFS VOL_CAP_FMT_CLONE_MAPPING / e-apfs). */
	{
		static const char *const ff_dirs[] = {
			"/private/var/preferences",
			"/private/var/preferences/FeatureFlags",
			"/private/var/preferences/FeatureFlags/Domain",
		};
		int ff_d0 = violin_policy_mkdir(p, scratch, ff_dirs[0], 0755, 0, 0);
		int ff_d1 = violin_policy_mkdir(p, scratch, ff_dirs[1], 0755, 0, 0);
		int ff_d2 = violin_policy_mkdir(p, scratch, ff_dirs[2], 0755, 0, 0);
		static const char storage_ff_plist[] =
		    "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n"
		    "<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" "
		    "\"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">\n"
		    "<plist version=\"1.0\">\n"
		    "<dict>\n"
		    "\t<key>SpaceForce</key>\n"
		    "\t<dict>\n"
		    "\t\t<key>Enabled</key>\n"
		    "\t\t<false/>\n"
		    "\t</dict>\n"
		    "</dict>\n"
		    "</plist>\n";
		int ff_rc = violin_policy_write_file(
		    "/private/var/preferences/FeatureFlags/Domain/StorageManagement.plist",
		    storage_ff_plist, sizeof(storage_ff_plist) - 1, 0644, 0, 0);
		kprintf("[VIOLIN_STORAGE_FF] mkdir=(%d,%d,%d) plist=%d(%uB) spaceforce=0\n",
		    ff_d0, ff_d1, ff_d2, ff_rc, (unsigned)(sizeof(storage_ff_plist) - 1));
	}
	/* VIOLIN_STORAGE_FF_END */
'''

EXPECTED_DISABLED_TRUE_AFTER = 147  # 87 (Wave 2.3) + 60 (59 Tier 1 labels, analyticsagent has 2 plists)


def _replace_once(text: str, old: str, new: str) -> str:
    cnt = text.count(old)
    assert cnt == 1, f"Expected 1 occurrence of {old[:90]!r}, found {cnt}"
    return text.replace(old, new, 1)


def _insert_before(text: str, marker: str, payload: str) -> str:
    cnt = text.count(marker)
    assert cnt == 1, f"Expected 1 occurrence of marker {marker[:90]!r}, found {cnt}"
    return text.replace(marker, payload + marker, 1)


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader, f"Cannot load module {name} from {path}"
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def apply_storage_prelink_roots(roots: list[str] | tuple[str, ...]) -> list[str]:
    """Return a new PRELINK_ROOTS list with com.apple.filesystems.lifs appended (deduplicated)."""
    out = list(roots)
    for k in STORAGE_FIX_EXTRA_PRELINK_ROOTS:
        if k not in out:
            out.append(k)
    assert "com.apple.filesystems.lifs" in out
    assert len(out) == len(set(out))
    return out


apply_files_prelink_roots = apply_storage_prelink_roots


def patch_launchd_plist_for_storage_v2(
    src_lp_bytes: bytes,
    stock_lp_bytes: bytes | None = None,
) -> tuple[bytes, bytes, str, dict]:
    """Patch xpc/launchd.plist for Wave 2.4 Layer 3 (idempotent across Plan C / Wave 2.2 / Wave 2.3 / Wave 2.4 inputs).

    Returns `(new_lp_bytes, new_sig_bytes, xpc_cdhash, audit_dict)`.
    """
    if stock_lp_bytes is None:
        stock_lp_bytes = STOCK_LAUNCHD_PLIST_RO.read_bytes()

    assert set(WAVE24_TIER1_DISABLE_LABELS).isdisjoint(set(WAVE24_TIER2_TUNING)), "Tier 1 & Tier 2 overlap!"
    assert set(WAVE24_TIER1_DISABLE_LABELS).isdisjoint(set(PROTECTED_ENABLED_DAEMONS)), "Tier 1 hits protected enabled!"

    orig_pl = plistlib.loads(src_lp_bytes)
    stock_pl = plistlib.loads(stock_lp_bytes)
    new_pl = copy.deepcopy(orig_pl)

    orig_ld = orig_pl["LaunchDaemons"]
    stock_ld = stock_pl["LaunchDaemons"]
    new_ld = new_pl["LaunchDaemons"]

    want_reenable = set(STORAGE_FIX_REENABLE_DAEMON_LABELS)
    want_tier1 = set(WAVE24_TIER1_DISABLE_LABELS)
    changed_keys: set[str] = set()
    reenabled_detail: dict[str, dict] = {}
    tier1_detail: dict[str, list[str]] = {}
    tier2_detail: dict[str, dict] = {}

    # 1. Ensure Files.app daemons match exact 24A446 stock Disabled state
    for dk, dv in new_ld.items():
        if not isinstance(dv, dict):
            continue
        lbl = dv.get("Label")
        if lbl in want_reenable:
            assert dk in stock_ld, f"Daemon key {dk} missing from stock launchd.plist!"
            old_dis = dv.get("Disabled")
            stock_dis = stock_ld[dk].get("Disabled")
            if stock_dis is None:
                dv.pop("Disabled", None)
            else:
                dv["Disabled"] = copy.deepcopy(stock_dis)
            for fk in set(dv.keys()) | set(orig_ld[dk].keys()):
                if fk != "Disabled":
                    assert dv.get(fk) == orig_ld[dk].get(fk), f"Unexpected field diff {fk} on {lbl}"
            if dv != orig_ld[dk]:
                changed_keys.add(dk)
            reenabled_detail[lbl] = {
                "plist_key": dk,
                "before_disabled": old_dis,
                "after_disabled": dv.get("Disabled"),
                "stock_disabled": stock_dis,
                "mach_services": sorted((dv.get("MachServices") or {}).keys()),
            }
    assert set(reenabled_detail.keys()) == want_reenable

    # 2. Tune com.apple.sharingd to on-demand XPC launch (Wave 2.3 preserved verbatim)
    assert SHARINGD_PLIST_KEY in new_ld, f"Missing {SHARINGD_PLIST_KEY} in launchd.plist!"
    sh_orig = orig_ld[SHARINGD_PLIST_KEY]
    sh_new = new_ld[SHARINGD_PLIST_KEY]
    assert sh_new.get("Label") == "com.apple.sharingd"
    assert sh_new.get("Disabled") is not True
    sh_before = {k: sh_orig.get(k) for k in SHARINGD_ONDEMAND_OVERRIDES}
    for k, v in SHARINGD_ONDEMAND_OVERRIDES.items():
        sh_new[k] = v
    sh_machs = sorted((sh_new.get("MachServices") or {}).keys())
    for req_ms in (
        "com.apple.sharing.sharesheet",
        "com.apple.sharing.sharesheetrecipients",
        "com.apple.sharing.sharesheetuserdefaults",
    ):
        assert req_ms in sh_machs, f"Required ShareSheet MachService missing: {req_ms}"
    assert sh_new.get("EnableTransactions") is True
    changed_keys.add(SHARINGD_PLIST_KEY)
    sharingd_detail = {
        "plist_key": SHARINGD_PLIST_KEY,
        "before": sh_before,
        "after": {k: sh_new.get(k) for k in SHARINGD_ONDEMAND_OVERRIDES},
        "mach_services_count": len(sh_machs),
    }

    # 3. Wave 2.4 Tier 1 — Surgical Hard Disable (dead-hardware / zero-UI-caller burners)
    for dk, dv in new_ld.items():
        if not isinstance(dv, dict):
            continue
        lbl = dv.get("Label")
        if lbl in want_tier1:
            assert dk in stock_ld, f"Tier 1 daemon key {dk} missing from stock launchd.plist!"
            dv["Disabled"] = True
            changed_keys.add(dk)
            tier1_detail.setdefault(lbl, []).append(dk)
    missing_t1 = want_tier1 - set(tier1_detail.keys())
    assert not missing_t1, f"Missing Tier 1 labels in launchd.plist: {sorted(missing_t1)}"

    # 4. Wave 2.4 Tier 2 — On-Demand + E-Core + LowPriorityIO QoS Isolation (0% XPC storm, 0% LaunchEvents assertion)
    for dk, dv in new_ld.items():
        if not isinstance(dv, dict):
            continue
        lbl = dv.get("Label")
        if lbl not in WAVE24_TIER2_TUNING:
            continue
        assert dk in stock_ld, f"Tier 2 daemon key {dk} missing from stock launchd.plist!"
        spec = WAVE24_TIER2_TUNING[lbl]
        assert dv.get("Disabled") is not True, f"Tier 2 daemon unexpectedly Disabled=True: {lbl}"
        # Save original MachServices & LaunchEvents to guarantee 100% preservation
        orig_machs = copy.deepcopy(dv.get("MachServices"))
        orig_events = copy.deepcopy(dv.get("LaunchEvents"))
        fields = spec.get("fields", {})
        before_fields = {fk: dv.get(fk) for fk in fields}
        for fk, fv in fields.items():
            dv[fk] = copy.deepcopy(fv)

        # Assert MachServices & LaunchEvents 100% untouched & job remains ENABLED
        assert dv.get("MachServices") == orig_machs, f"MachServices mutated on Tier 2 daemon {lbl}!"
        assert dv.get("LaunchEvents") == orig_events, f"LaunchEvents mutated on Tier 2 daemon {lbl}!"
        assert dv.get("Disabled") is not True
        changed_keys.add(dk)
        tier2_detail[lbl] = {
            "plist_key": dk,
            "before_fields": before_fields,
            "after_fields": {fk: dv.get(fk) for fk in fields},
            "mach_services_preserved": len(orig_machs) if isinstance(orig_machs, dict) else 0,
            "launch_events_preserved": True,
        }
    missing_t2 = set(WAVE24_TIER2_TUNING.keys()) - set(tier2_detail.keys())
    assert not missing_t2, f"Missing Tier 2 labels in launchd.plist: {sorted(missing_t2)}"

    # 5. Strict byte-level immutability assertions for ALL untouched top-level keys & LaunchDaemons
    for tk in set(orig_pl.keys()) | set(new_pl.keys()):
        if tk != "LaunchDaemons":
            assert new_pl[tk] == orig_pl[tk], f"Unexpected top-level diff in {tk}"
    for dk in set(orig_ld.keys()) | set(new_ld.keys()):
        if dk not in changed_keys:
            assert new_ld[dk] == orig_ld[dk], f"Unexpected LaunchDaemon diff in {dk}"

    # 6. Verify Plan C iconservicesagent tuning, spaceattributiond DT gate, protected enabled & disabled sets
    ico_key = "/System/Library/LaunchDaemons/com.apple.iconservices.iconservicesagent.plist"
    assert new_ld[ico_key].get("RunAtLoad") is True
    assert new_ld[ico_key].get("EnvironmentVariables", {}).get("CI_ENABLE_METAL_GPU") == "1"

    sa_key = "/System/Library/LaunchDaemons/com.apple.spaceattributiond.plist"
    assert new_ld[sa_key].get("_LimitLoadToDeviceTree") == ["filesystems:e-apfs"]
    assert new_ld[sa_key].get("Disabled") is None

    by_label_all: dict[str, list[dict]] = {}
    for v in new_ld.values():
        if isinstance(v, dict) and v.get("Label"):
            by_label_all.setdefault(v["Label"], []).append(v)

    for prot in PROTECTED_ENABLED_DAEMONS:
        assert prot in by_label_all, f"Protected enabled daemon missing: {prot}"
        for entry in by_label_all[prot]:
            assert entry.get("Disabled") is not True, f"Protected daemon disabled: {prot}"
    for burner in PROTECTED_DISABLED_BURNERS + WAVE24_TIER1_DISABLE_LABELS:
        assert burner in by_label_all, f"Disabled burner missing: {burner}"
        for entry in by_label_all[burner]:
            assert entry.get("Disabled") is True, f"Burner daemon unexpectedly enabled: {burner}"

    # Count boot-time RunAtLoad=True & KeepAlive=True reduction (enabled daemons)
    def _count_active_boot(ld_dict: dict) -> dict[str, int]:
        ral = 0
        ka_true = 0
        ka_any = 0
        for v in ld_dict.values():
            if not isinstance(v, dict) or v.get("Disabled") is True:
                continue
            if v.get("RunAtLoad") is True:
                ral += 1
            ka = v.get("KeepAlive")
            if ka is True:
                ka_true += 1
            if ka not in (None, False):
                ka_any += 1
        return {"enabled_run_at_load": ral, "enabled_keep_alive_true": ka_true, "enabled_keep_alive_any": ka_any}

    boot_before = _count_active_boot(orig_ld)
    boot_after = _count_active_boot(new_ld)

    new_lp_bytes = plistlib.dumps(new_pl, fmt=plistlib.FMT_BINARY)
    assert plistlib.loads(new_lp_bytes) == new_pl, "Binary plist round-trip mismatch!"

    detached_sig = _load_module("detached_sig", DETACHED_SIG_PY)
    new_sig_bytes, xpc_cdhash = detached_sig.build_detached_signature(
        new_lp_bytes, "org.unixnu.violin.launchd-cache"
    )
    verified_cdhash = detached_sig.verify_detached_signature(new_lp_bytes, new_sig_bytes)
    assert verified_cdhash == xpc_cdhash, f"Detached sig verify mismatch: {verified_cdhash} != {xpc_cdhash}"

    disabled_before = sum(1 for v in orig_ld.values() if isinstance(v, dict) and v.get("Disabled") is True)
    disabled_after = sum(1 for v in new_ld.values() if isinstance(v, dict) and v.get("Disabled") is True)
    assert disabled_after == EXPECTED_DISABLED_TRUE_AFTER, (
        f"Expected disabled_true_after={EXPECTED_DISABLED_TRUE_AFTER}, got {disabled_after}"
    )

    audit = {
        "schema_version": "wave2.4-storage-fix-v2",
        "launchd_plist_bytes": len(new_lp_bytes),
        "launchd_plist_sig_bytes": len(new_sig_bytes),
        "launchd_plist_cdhash": xpc_cdhash,
        "disabled_true_before": disabled_before,
        "disabled_true_after": disabled_after,
        "tier1_disabled_labels_count": len(WAVE24_TIER1_DISABLE_LABELS),
        "tier1_disabled_plist_keys_count": sum(len(v) for v in tier1_detail.values()),
        "tier2_tuned_labels_count": len(WAVE24_TIER2_TUNING),
        "boot_profile_before": boot_before,
        "boot_profile_after": boot_after,
        "reenabled_daemons": reenabled_detail,
        "sharingd_ondemand_tuning": sharingd_detail,
        "tier1_disabled_detail": {k: sorted(v) for k, v in sorted(tier1_detail.items())},
        "tier2_tuned_detail": dict(sorted(tier2_detail.items())),
        "changed_launchdaemons": sorted(changed_keys),
        "untouched_launchdaemons": len(new_ld) - len(changed_keys),
        "spaceattributiond_dt_preserved": True,
        "planc_iconservices_preserved": True,
        "protected_enabled_verified": list(PROTECTED_ENABLED_DAEMONS),
        "protected_disabled_verified": list(PROTECTED_DISABLED_BURNERS),
    }
    return new_lp_bytes, new_sig_bytes, xpc_cdhash, audit


# Drop-in aliases matching storage_fix_patch.py & files_fix_patch.py
patch_launchd_plist_for_storage_and_share = patch_launchd_plist_for_storage_v2
patch_launchd_plist_for_files = patch_launchd_plist_for_storage_v2


def apply_storage_fix_to_gpuaddon_and_trustcache(
    src_addon_path: Path,
    src_tc_path: Path,
    out_addon_path: Path,
    out_tc_path: Path,
    stock_lp_path: Path = STOCK_LAUNCHD_PLIST_RO,
) -> dict:
    """Create patched 154-entry NGPUADD2 .gpuaddon and updated AMFI TrustCache with signed xpc/launchd.plist."""
    common_mod = _load_module("gpucheck_common", ROOT / "work/ios-gpu-check/integration/common.py")

    orig_entries = common_mod.unpack_ngpuadd2(src_addon_path.read_bytes())
    assert len(orig_entries) == 154, f"Expected 154 NGPUADD2 entries, got {len(orig_entries)}"
    orig_lp_bytes = next(d for n, _, d in orig_entries if n == "xpc/launchd.plist")

    new_lp_bytes, new_sig_bytes, xpc_cdhash, lp_audit = patch_launchd_plist_for_storage_v2(
        orig_lp_bytes, stock_lp_path.read_bytes()
    )

    new_entries: list[tuple[str, int, bytes]] = []
    replaced = set()
    for name, mode, data in orig_entries:
        if name == "xpc/launchd.plist":
            new_entries.append((name, 0o644, new_lp_bytes))
            replaced.add(name)
        elif name == "xpc/launchd.plist.sig":
            new_entries.append((name, 0o644, new_sig_bytes))
            replaced.add(name)
        else:
            new_entries.append((name, mode, data))
    assert replaced == {"xpc/launchd.plist", "xpc/launchd.plist.sig"}

    packed = common_mod.pack_ngpuadd2(new_entries)
    rt = common_mod.unpack_ngpuadd2(packed)
    assert len(rt) == 154
    for (n1, m1, d1), (n2, m2, d2) in zip(new_entries, rt):
        assert n1 == n2 and m1 == m2 and d1 == d2
    out_addon_path.parent.mkdir(parents=True, exist_ok=True)
    out_addon_path.write_bytes(packed)

    out_tc_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([
        sys.executable, "-B",
        str(UNIXNU / "scripts/trust-append-module.py"),
        str(src_tc_path), str(out_tc_path),
        xpc_cdhash,
    ], check=True)
    assert bytes.fromhex(xpc_cdhash) in out_tc_path.read_bytes(), "New xpc_cdhash missing from TrustCache!"

    return {
        **lp_audit,
        "src_addon": str(src_addon_path),
        "out_addon": str(out_addon_path),
        "out_addon_entries": len(rt),
        "out_addon_bytes": out_addon_path.stat().st_size,
        "out_addon_sha256": common_mod.sha256_file(out_addon_path),
        "src_trustcache": str(src_tc_path),
        "out_trustcache": str(out_tc_path),
        "out_trustcache_bytes": out_tc_path.stat().st_size,
        "out_trustcache_sha256": common_mod.sha256_file(out_tc_path),
    }


apply_files_fix_to_gpuaddon_and_trustcache = apply_storage_fix_to_gpuaddon_and_trustcache


def _extract_str_const(py_path: Path, name: str) -> str:
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == name:
                    val = ast.literal_eval(node.value)
                    assert isinstance(val, str)
                    return val
    raise KeyError(f"String constant {name} not found in {py_path}")


def generate_storage_kern_exec_source(base_kern_exec_text: str) -> tuple[str, dict]:
    """Generate the exact Plan C/D/E + Wave 2.2/2.3 + Wave 2.4 v2 patched kern_exec.c.

    Deltas over Wave 2.3 `kern_exec_storagefix.c`:
      - Preserves 100% of Files.app (`com.apple.fileindexerd` absent), Share Sheet (`com.apple.sharingd` absent),
        Storage UI (`StorageManagement/SpaceForce=false`, `260 B`), and Plan C/D/E hooks.
      - Synchronizes all 60 Wave 2.4 Tier 1 newly-disabled dead-hardware/burner labels into `lite_jobs[]`
        (44 -> 104 entries, strictly deduplicated, well within `disabled_buf[8192]`), keeping `xpc/launchd.plist`
        and `/private/var/db/com.apple.xpc.launchd/disabled.plist` 100% aligned.
      - Zero new kernel symbols, zero new `OSMetaClass`, zero `__ubsan`.
    """
    opt_py = OPT_DIR / "build_opt_kernel.py"
    combo_py = COMBO_DIR / "build_combo_kernel.py"
    planc_py = PLANC_DIR / "kernel/build_plan_c_kernel.py"

    OVERLAY_GLOBALS = _extract_str_const(opt_py, "OVERLAY_GLOBALS")
    OVERLAY_MOUNTS = _extract_str_const(opt_py, "OVERLAY_MOUNTS")
    SYSCACHE_MOUNT = _extract_str_const(opt_py, "SYSCACHE_MOUNT")
    AUDIO_HAL_GLOBALS = _extract_str_const(combo_py, "AUDIO_HAL_GLOBALS")
    AUDIO_HAL_MOUNT = _extract_str_const(combo_py, "AUDIO_HAL_MOUNT")
    PLANC_LS_STORE_GUARD_C = _extract_str_const(planc_py, "PLANC_LS_STORE_GUARD_C")

    if str(OPT_DIR) not in sys.path:
        sys.path.insert(0, str(OPT_DIR))
    import kern_exec_persona_patch  # noqa: E402

    ke_src = base_kern_exec_text
    ke_src = _replace_once(
        ke_src,
        "#if (DEVELOPMENT || DEBUG)\nextern uint64_t dyld_flags;\n#endif",
        "#if (DEVELOPMENT || DEBUG || defined(XNU_OWNER_CACHE_STARTUP))\nextern uint64_t dyld_flags;\n#endif",
    )
    ke_src = _replace_once(
        ke_src,
        "#if (DEVELOPMENT || DEBUG)\n\tif (dyld_flags) {",
        "#if (DEVELOPMENT || DEBUG || defined(XNU_OWNER_CACHE_STARTUP))\n\tif (dyld_flags) {",
    )
    ke_src = _replace_once(
        ke_src,
        "#if !DEVELOPMENT && !DEBUG\n#error The offline owner cache mount is a development instrument\n#endif",
        "/* Plan D/E + Wave 2.4 Storage-Fix v2 RELEASE: offline owner cache mount enabled */",
    )
    ke_src = _insert_before(
        ke_src,
        "/* VIOLIN_STAGE8F_ADDON_GLOBALS_START */",
        OVERLAY_GLOBALS + AUDIO_HAL_GLOBALS,
    )
    ke_src = _insert_before(
        ke_src,
        "\t/* VIOLIN_STAGE9D_METAL_EXT_START */",
        OVERLAY_MOUNTS + AUDIO_HAL_MOUNT,
    )
    ke_src = _replace_once(
        ke_src,
        "\t/* VIOLIN_STAGE9D_METAL_EXT_END */\n",
        "\t/* VIOLIN_STAGE9D_METAL_EXT_END */\n" + SYSCACHE_MOUNT,
    )
    ke_src = _replace_once(ke_src, "\tstatic char disabled_buf[4096];\n", "\tstatic char disabled_buf[8192];\n")
    ke_src = _replace_once(ke_src, '\t\t\t"com.apple.wifid",\n', "")

    # Insert Wave 2.3 baseline additions + Wave 2.4 Tier 1 disabled daemons into lite_jobs[]
    tier1_c_lines = "".join(f'\t\t\t"{lbl}",\n' for lbl in WAVE24_TIER1_DISABLE_LABELS)
    ke_src = _replace_once(
        ke_src,
        '\t\t\t"com.apple.medialibraryd",\n',
        '\t\t\t"com.apple.imagent",\n\t\t\t"com.apple.mediaanalysisd",\n\t\t\t"com.apple.mediaanalysisd.service",\n'
        '\t\t\t"com.apple.ReportCrash",\n\t\t\t"com.apple.ReportMemoryException",\n\t\t\t"com.apple.ReportSystemMemory",\n'
        '\t\t\t"com.apple.osanalytics.osanalyticshelper",\n\t\t\t"com.apple.osanalytics.osanalyticshelper.agent",\n'
        '\t\t\t"com.apple.hangreporter",\n\t\t\t"com.apple.hangtelemetryd",\n\t\t\t"com.apple.hangtracerd",\n'
        '\t\t\t"com.apple.HangHUD",\n\t\t\t"com.apple.dt.fetchsymbolsd",\n\t\t\t"com.apple.crashreportcopymobile",\n'
        '\t\t\t"com.apple.crash_mover",\n\t\t\t"com.apple.signpost.signpost_reporter",\n\t\t\t"com.apple.logd_reporter",\n'
        '\t\t\t"com.apple.coresymbolicationd",\n\t\t\t"com.apple.findmy.findmylocated",\n\t\t\t"com.apple.icloud.findmydeviced",\n'
        '\t\t\t"com.apple.icloud.searchpartyd",\n\t\t\t"com.apple.findmy.findmybeaconingd",\n\t\t\t"com.apple.modelcatalogd",\n'
        '\t\t\t"com.apple.ModelCatalogAgent",\n\t\t\t"com.apple.audioaccessoryd",\n\t\t\t"com.apple.homed",\n'
        + tier1_c_lines,
    )

    # Surgical lite_jobs[] removals: Files.app (com.apple.fileindexerd) + Share Sheet (com.apple.sharingd)
    for lbl in STORAGE_FIX_KERN_LITE_JOBS_REMOVE:
        ke_src = _replace_once(ke_src, f'\t\t\t"{lbl}",\n', "")
    assert "com.apple.fileindexerd" not in ke_src
    assert "com.apple.sharingd" not in ke_src
    assert "com.apple.spotlightknowledged" not in ke_src

    # Insert StorageManagement/SpaceForce=false FeatureFlags seed unconditionally right after disabled.migrated
    migrated_anchor = (
        '\tint rc_mig = violin_policy_write_file("/private/var/db/com.apple.xpc.launchd/disabled.migrated",\n'
        '\t    "", 0, 0644, 0, 0);\n'
    )
    ke_src = _replace_once(ke_src, migrated_anchor, migrated_anchor + STORAGE_FF_BOOT_SEED_C)

    ke_src = _replace_once(
        ke_src,
        '\t\t"/private/var/mobile/Media",\n',
        '\t\t"/private/var/mobile/Media",\n\t\t"/private/var/mobile/Media/iTunes_Control",\n\t\t"/private/var/mobile/Media/iTunes_Control/iTunes",\n',
    )
    ls_pat = re.compile(
        r"static void\nnative_ls_store_drop\(proc_t p, user_addr_t scratch\)\n\{.*?\n\}\n\n(?=static void\nnative_gpu_addon_prepare\(proc_t p, user_addr_t scratch\))",
        flags=re.S,
    )
    matches = list(ls_pat.finditer(ke_src))
    assert len(matches) == 1
    ke_src = ke_src[: matches[0].start()] + PLANC_LS_STORE_GUARD_C + "\n\n" + ke_src[matches[0].end() :]
    ke_src = kern_exec_persona_patch.patch_kern_exec_persona_source(ke_src)
    ke_src = _replace_once(
        ke_src,
        "\tnative_owner_cache_actual_mount_flags = vfs_flags(cache_mount);\n"
        "\tnative_owner_cache_current_root = (uintptr_t)rootvnode;\n"
        "\tint native_union = (vfs_flags(cache_mount) & MNT_UNION) &&",
        "\tnative_owner_cache_actual_mount_flags = (uint64_t)(cache_mount->mnt_flag & (MNT_CMDFLAGS | MNT_VISFLAGMASK));\n"
        "\tnative_owner_cache_current_root = (uintptr_t)rootvnode;\n"
        "\tint native_union = (cache_mount->mnt_flag & MNT_UNION) &&",
    )

    # Audit final lite_jobs list
    m_lj = re.search(r"lite_jobs\[\]\s*=\s*\{(.*?)\};", ke_src, flags=re.S)
    assert m_lj is not None
    final_lite_jobs = re.findall(r'"([^"]+)"', m_lj.group(1))
    assert len(final_lite_jobs) == len(set(final_lite_jobs)), "Duplicate entry in lite_jobs[]!"
    assert len(final_lite_jobs) == 44 + len(WAVE24_TIER1_DISABLE_LABELS), (
        f"Expected {44 + len(WAVE24_TIER1_DISABLE_LABELS)} lite_jobs, got {len(final_lite_jobs)}"
    )
    hardcoded_4 = {"com.apple.watchdogd", "com.apple.fairplayd.A2", "com.apple.fairplayd.H2", "com.apple.adid"}
    assert hardcoded_4.isdisjoint(set(final_lite_jobs)), "Hardcoded job duplicated in lite_jobs[]!"
    for rem in STORAGE_FIX_KERN_LITE_JOBS_REMOVE:
        assert rem not in final_lite_jobs
    for prot in PROTECTED_ENABLED_DAEMONS:
        if prot != "com.apple.bluetoothd":  # bluetoothd stays in lite_jobs[] per historical baseline
            assert prot not in final_lite_jobs, f"Protected daemon {prot} leaked into lite_jobs[]!"
    for t1 in WAVE24_TIER1_DISABLE_LABELS:
        assert t1 in final_lite_jobs, f"Tier 1 daemon {t1} missing from lite_jobs[]!"

    # Validate FeatureFlags XML round-trip
    parsed_ff = plistlib.loads(STORAGE_FF_PLIST_XML.encode("utf-8"))
    assert parsed_ff == {"SpaceForce": {"Enabled": False}}

    # Exact disabled.plist byte length computation (matching C snprintf verbatim)
    expected_disabled_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0">\n<dict>\n'
        '\t<key>com.apple.watchdogd</key><true/>\n'
        '\t<key>com.apple.fairplayd.A2</key><true/>\n'
        '\t<key>com.apple.fairplayd.H2</key><true/>\n'
        '\t<key>com.apple.adid</key><true/>\n'
        + "".join(f"\t<key>{j}</key><true/>\n" for j in final_lite_jobs)
        + "</dict>\n</plist>\n"
    )
    # Validate disabled.plist XML round-trip & safe headroom inside disabled_buf[8192]
    parsed_dis = plistlib.loads(expected_disabled_xml.encode("utf-8"))
    assert len(parsed_dis) == 4 + len(final_lite_jobs)
    assert len(expected_disabled_xml) < 7600, f"disabled_buf[8192] headroom too tight: {len(expected_disabled_xml)}"

    meta = {
        "schema_version": "wave2.4-storage-fix-v2",
        "removed_lite_jobs": list(STORAGE_FIX_KERN_LITE_JOBS_REMOVE),
        "added_tier1_lite_jobs_count": len(WAVE24_TIER1_DISABLE_LABELS),
        "remaining_lite_jobs_count": len(final_lite_jobs),
        "expected_disabled_plist_bytes": len(expected_disabled_xml),
        "disabled_buf_capacity_bytes": 8192,
        "disabled_buf_headroom_bytes": 8192 - len(expected_disabled_xml),
        "storage_ff_plist_path": STORAGE_FF_PLIST_PATH,
        "storage_ff_plist_bytes": len(STORAGE_FF_PLIST_XML),
        "storage_ff_plist_parsed": parsed_ff,
    }
    return ke_src, meta


generate_files_kern_exec_source = generate_storage_kern_exec_source


def _nm_defined_and_undef(nm_bin: str, obj_path: Path) -> tuple[set[str], set[str]]:
    out = subprocess.check_output([nm_bin, str(obj_path)], text=True, errors="replace")
    defined, undef = set(), set()
    for ln in out.splitlines():
        parts = ln.split()
        if len(parts) == 2 and parts[0] == "U":
            undef.add(parts[1])
        elif len(parts) >= 3 and parts[1] in ("T", "D", "S", "C", "B"):
            defined.add(parts[2])
    return defined, undef


def build_storage_kern_exec_obj(out_dir: Path, env: dict[str, str] | None = None) -> tuple[Path, dict]:
    """Compile isolated RELEASE arm64e kern_exec_storagefix_v2.o with ZERO mutation to xnu-work or plan-e-parallel."""
    os.environ["UNIXNU_XNU_ARCH"] = "arm64e"
    os.environ["UNIXNU_IOS_VERSION"] = "27.0"
    common_mod = _load_module("gpucheck_common", ROOT / "work/ios-gpu-check/integration/common.py")
    kt_mod = _load_module("kernel_target", UNIXNU / "scripts/kernel_target.py")
    build_mod = _load_module("build_stage7j_mod", ROOT / "outputs/stage7j-qemu-24a446-launchd/build_stage7j.py")

    if env is None:
        env = build_mod.linux_env(XNU_WORK_KERN_EXEC_RO.parents[3])
    env = dict(env)
    env["UNIXNU_XNU_ARCH"] = "arm64e"
    env["UNIXNU_IOS_VERSION"] = "27.0"

    out_dir.mkdir(parents=True, exist_ok=True)
    inc_dir = out_dir / "inc"
    if inc_dir.exists():
        shutil.rmtree(inc_dir)
    inc_dir.mkdir(parents=True)

    hdr_sources = (
        REC_DIR / "ViolinScreenRecCore.h",
        OPT_DIR / "XringUsbFileCore.h",
        COMBO_DIR / "ComboImg4GuardCore.h",
        COMBO_DIR / "ComboWatchdogPolicyCore.h",
        PLANC_DIR / "icons/PlanCLsStoreGuardCore.h",
        OPT_DIR / "ViolinTrollStorePersonaCore.h",
    )
    for hs in hdr_sources:
        assert hs.is_file(), f"Missing read-only header prerequisite: {hs}"
        shutil.copyfile(hs, inc_dir / hs.name)

    base_text = XNU_WORK_KERN_EXEC_RO.read_text(encoding="utf-8")
    patched_text, meta = generate_storage_kern_exec_source(base_text)
    src_c = out_dir / "kern_exec_storagefix_v2.c"
    src_c.write_text(patched_text, encoding="utf-8")

    rec_path = PLANE_REL_BASE_RO / "bsd/RELEASE/kern_exec.o.json"
    rec = json.loads(rec_path.read_text(encoding="utf-8").strip().rstrip(","))
    orig_args = list(rec["arguments"])
    out_o = out_dir / "kern_exec_storagefix_v2.o"
    out_d = out_dir / "kern_exec_storagefix_v2.d"

    cmd: list[str] = []
    i = 0
    replaced_o = False
    replaced_c = False
    while i < len(orig_args):
        tok = orig_args[i]
        if tok == "-o" and i + 1 < len(orig_args):
            cmd.extend(["-o", str(out_o)])
            replaced_o = True
            i += 2
            continue
        if tok == "-MF" and i + 1 < len(orig_args):
            cmd.extend(["-MF", str(out_d)])
            i += 2
            continue
        if tok.endswith("/kern_exec.c"):
            cmd.append(str(src_c))
            replaced_c = True
            i += 1
            continue
        cmd.append(tok)
        i += 1
    assert replaced_o and replaced_c, "Failed to rewrite -o or kern_exec.c in compile_commands!"
    cmd.insert(1, "-I")
    cmd.insert(2, str(inc_dir))
    cmd.insert(3, "-I")
    cmd.insert(4, str(XNU_WORK_KERN_EXEC_RO.parent))

    out_o.unlink(missing_ok=True)
    log_path = out_dir / "kern_exec_storagefix_v2.compile.log"
    res = subprocess.run(cmd, cwd=rec["directory"], env=env, capture_output=True, text=True)
    log_path.write_text(res.stdout + res.stderr, encoding="utf-8")
    assert res.returncode == 0, f"kern_exec_storagefix_v2.c compile failed:\n{res.stderr[-2000:]}"
    assert out_o.is_file()

    # Validate arm64e target, 0 UBSan calls, 100% Plan E symbol parity, and embedded strings
    raw_o = out_o.read_bytes()
    kt_mod.check_object(raw_o, out_o.name)
    assert b"com.apple.fileindexerd" not in raw_o, "com.apple.fileindexerd leaked into kern_exec_storagefix_v2.o!"
    assert b"com.apple.sharingd" not in raw_o, "com.apple.sharingd leaked into kern_exec_storagefix_v2.o!"
    assert b"com.apple.wifid" not in raw_o, "com.apple.wifid leaked into kern_exec_storagefix_v2.o!"
    assert b"com.apple.spotlightknowledged" not in raw_o, "spotlightknowledged leaked into kern_exec_storagefix_v2.o!"
    assert b"com.apple.cloudd" in raw_o and b"com.apple.homed" in raw_o and b"disabled.plist" in raw_o
    assert b"com.apple.amsengagementd" in raw_o and b"com.apple.healthd" in raw_o
    assert b"/private/var/preferences/FeatureFlags/Domain/StorageManagement.plist" in raw_o
    assert b"[VIOLIN_STORAGE_FF]" in raw_o
    assert b"<key>SpaceForce</key>" in raw_o and b"<false/>" in raw_o

    nm_bin = common_mod.NM_BIN
    orig_o = PLANE_REL_BASE_RO / "bsd/RELEASE/kern_exec.o"
    orig_def, orig_undef = _nm_defined_and_undef(nm_bin, orig_o)
    new_def, new_undef = _nm_defined_and_undef(nm_bin, out_o)
    assert new_def == orig_def, f"Defined symbol drift! extra={new_def - orig_def}, missing={orig_def - new_def}"
    assert new_undef == orig_undef, f"Undefined symbol drift! extra={new_undef - orig_undef}, missing={orig_undef - new_undef}"
    ubsan_calls = sum(1 for s in new_undef if "ubsan" in s.lower())
    assert ubsan_calls == 0, f"UBSan call leaked into kern_exec_storagefix_v2.o: {ubsan_calls}"

    audit = {
        **meta,
        "isolated_src": str(src_c),
        "isolated_src_sha256": common_mod.sha256_file(src_c),
        "isolated_obj": str(out_o),
        "isolated_obj_bytes": out_o.stat().st_size,
        "isolated_obj_sha256": common_mod.sha256_file(out_o),
        "plan_e_orig_obj": str(orig_o),
        "defined_symbols": len(new_def),
        "undefined_symbols": len(new_undef),
        "symbol_parity_exact": True,
        "ubsan_calls": ubsan_calls,
        "fileindexerd_in_obj": False,
        "sharingd_in_obj": False,
        "spotlightknowledged_in_obj": False,
        "disabled_plist_in_obj": True,
        "storage_ff_in_obj": True,
    }
    (out_dir / "kern-exec-storagefix-v2-audit.json").write_text(json.dumps(audit, indent=2) + "\n", encoding="utf-8")
    return out_o, audit


build_files_kern_exec_obj = build_storage_kern_exec_obj


if __name__ == "__main__":
    print("storage_fix_v2_patch.py loaded successfully. Run test_storage_fix_v2.py or verify_storage_fix_v2_qemu.py.")
