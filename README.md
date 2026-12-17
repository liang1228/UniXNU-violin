# UniXNU-violin

UniXNU Format 2 device repository for **Xiaomi Pad 7S Pro** (`violin` / `O81A` / `XRING O1`, 10-core `arm64e`, ARM Immortalis-G925 MC16, 16 GiB LPDDR5X, 3200x2136 @ 120 Hz), targeting `iPadOS 27.0.1 (24A446)` (primary) and `macOS 27.3 (26C5035r)` (via `os_overrides`).

## Highlights (Wave 2 Open-Source Release)

- **Format 2 Compliant & Modular**: Four-layer profile (`arch` -> `xring-o1` SoC -> `ipados-27.0.1-24A446` OS -> `violin` board), verified `board.toml`, `feeds.toml` pinned commits, `proprietary-files.txt` firmware SHA-256 inventory (zero binaries committed), canonical `scripts/package.sh`, and structured 14-area `porting.toml`.
- **Native Mali Metal V2 (`NativeMaliMetal`)**: Standalone `arm64e` Metal V2 stack for Immortalis-G925 MC16 (`PAN_ARCH=13`, `.nmvalhall` v7/ABI 11, folded `v3.2` IOSurface LRU + dual-row NEON YCbCr optimizations, zero runtime Vulkan/libLLVM dependency).
- **10-Core SMP + 11.75 GiB Bank 1 + Dual-Boot D1**: Full 10-core bring-up (`2x A520 + 6x A725 + 2x X925`), 8 GiB XNU owned memory window, strictly read-only UFS 4.1 `SHNGROOT v2` + range-fenced persistent `SHNGDATA` alongside untouched Android slot `a`.
- **Full Peripheral Stack**: 120 Hz DPU double-buffer display + dual `KTZ8866A` backlight fix, FF-A `xsp1` + SPI9 `NVT-36536` multi-touch with bottom-edge unlock, `XringAudio` v1.6 + `ViolinAudioPlugIn.driver` + 24 MHz virtual timebase, MT6639 Wi-Fi (PCIe) & BT (UART), SensorHub IMU/ALS, USB Dual-CDC (`violin-hotd`), USB Host, VC9000E/D VCodec + Media SMMUv3, FastCharge v2.2 & LowBat guard, and optional pubkey-only Dropbear SSH.
- **Clean Open-Source Scope**: Zero OEM/Apple binaries, zero DRM/proprietary bypass tooling, and zero personal host paths or serial numbers.

## Companion Repositories

Clone repositories as siblings under a common workspace directory:

```sh
git clone https://github.com/UniXNU/UniXNU.git
git clone https://github.com/liang1228/UniXNU-xring-o1-common.git
git clone https://github.com/liang1228/NativeMaliMetal.git
git clone https://github.com/liang1228/uefi-violin.git
git clone --recurse-submodules https://github.com/liang1228/UniXNU-violin.git
```

| Repository | Role |
| --- | --- |
| [`liang1228/UniXNU-violin`](https://github.com/liang1228/UniXNU-violin) | Format 2 board config, DTS, Audio HAL, userspace tools, `porting.toml` & docs |
| [`liang1228/UniXNU-xring-o1-common`](https://github.com/liang1228/UniXNU-xring-o1-common) | Shared XRING O1 SoC drivers (`VCodec v2.6`, `BT v2.7a`, `Sensors v2.4`, `Perf v2.7`) & XNU patches (`01`..`10`) |
| [`liang1228/NativeMaliMetal`](https://github.com/liang1228/NativeMaliMetal) | Standalone native `arm64e` Mali CSF v13 Metal V2 compiler & runtime |
| [`liang1228/uefi-violin`](https://github.com/liang1228/uefi-violin) | EDK II `ViolinPkg` 11.75 GiB UEFI firmware, VNPDISK2 CRC-32 & offline charger |
| [`liang1228/UniXNU-usb-mirror`](https://github.com/liang1228/UniXNU-usb-mirror) | USB-C screen mirror & reverse control submodule (`modules/usb-mirror`) |

## Format 2 Validation Commands

Run from the sibling `../UniXNU` checkout (copy `local.toml.example` to `local.toml` for local SoC/driver overrides):

```sh
dtc -I dts -O dtb -i ../UniXNU-xring-o1-common/dts -o /tmp/violin.dtb ../UniXNU-violin/dts/violin.dts
python3 scripts/porting-record.py check --device ../UniXNU-violin
./unixnu defconfig violin_defconfig -D ../UniXNU-violin
./unixnu status --json -D ../UniXNU-violin
./unixnu tree -D ../UniXNU-violin
```

## Documentation & Records

- Porting record: [porting.toml](porting.toml)
- Verification matrices: [reports/WAVE3-VERIFICATION-SUMMARY.md](reports/WAVE3-VERIFICATION-SUMMARY.md) · [reports/WAVE2-VERIFICATION-SUMMARY.md](reports/WAVE2-VERIFICATION-SUMMARY.md)
- Architecture & confirmed boundaries: [docs/README.md](docs/README.md) | [English](docs/en/README.md)
- Official UniXNU guides: [Porting](https://unixnu.com/zh/porting/) · [Migration](https://unixnu.com/zh/porting/migration) · [Device Repository](https://unixnu.com/zh/porting/device-repository)

## License

`BSD-2-Clause-Patent` — see [LICENSE](LICENSE).
