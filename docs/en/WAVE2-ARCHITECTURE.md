# XRING O1 (`violin`) Wave 2 Architecture & Confirmed Boundaries

> **Language**: [简体中文](../WAVE2-ARCHITECTURE.md) | English

## 1. Multi-Repository Format 2 Layout

- [`liang1228/UniXNU-violin`](https://github.com/liang1228/UniXNU-violin): Board DTS, Format 2 `board.toml`/`feeds.toml`/`porting.toml`, Audio HAL, userspace tools, and `modules/usb-mirror` submodule.
- [`liang1228/UniXNU-xring-o1-common`](https://github.com/liang1228/UniXNU-xring-o1-common): Shared XRING O1 XNU drivers (`ArmCpu`, `XringUfs`, `XringMaliCsf`, `XringWifi`, `XringAudio`, `XringBt`, `XringSensors`, `XringUsbHost`, `XringVcodec`, `XringPower`, `XringPerf`, `XringDwc3`) and 4 XNU SoC patches.
- [`liang1228/NativeMaliMetal`](https://github.com/liang1228/NativeMaliMetal): Standalone native Darwin `arm64e` Mali CSF v13 Metal V2 stack (`NativeMaliMetalV2.bundle`, zero runtime Vulkan dependency).
- [`liang1228/uefi-violin`](https://github.com/liang1228/uefi-violin): 11.75 GiB Bank 1 EDK II firmware, VNPDISK2 IEEE CRC-32, XHEE Hyplog, and offline charger guard.
- [`liang1228/UniXNU-usb-mirror`](https://github.com/liang1228/UniXNU-usb-mirror): USB-C live screen mirroring, serial telemetry streaming, and reverse input control.

## 2. Hardware & OS Invariants (Confirmed Negative Results)

1. **LPAE GPU Page Tables Require `SH=3` (`PRJ-068`)**: Omitting Inner Shareable causes stale GPU page-table/ring reads and Immortalis-G925 MMU faults.
2. **XNU `IOConnectMapMemory64` Requires `0x401u` WriteCombine (`PRJ-069`)**: Incorrect cache attributes break CSF shared-queue coherency.
3. **38.4 MHz to 24.0 MHz Virtual Mach Timebase (`04-xring-o1-timebase-24mhz.patch` + `03-xring-o1-thread-policy-rt-fix.patch`)**: XRING O1 runs CNTFRQ at `38.4 MHz`, while `24A446` CoreAudio assumes `24 MHz` and requests 1200-tick RT quantums; both division-free `5/8` scaling and RT minimum quantum promotion are required.
4. **Quad-Woofer Speaker Protection (`XringAudio` v1.6)**: Maintain `active_play_mask=0x2B`, `AMP_HPF_PCM_EN=1`, `WD_MODE=0`, and the non-union 2-bundle HAL overlay.
5. **Keep `com.apple.locationd` Disabled**: On `24A446`, `locationd` hits repeated `EXC_ARM_PAC_FAIL` and spins at 98% CPU, stalling SpringBoard and other daemons; IMU rotation works independently.
6. **Flashing Safety Boundary**: `EDK2-XRING` removes `fastboot boot`; always keep a verified stock `boot_b` backup and never touch `boot_a`, `vendor_boot_a`, `xhee_a/b`, or GPT partitions.
