# UniXNU-violin

UniXNU Format 2 device repository for **Xiaomi Pad 7S Pro** (`violin` / `O81A` / `XRING O1`, 10-core `arm64e`, ARM Immortalis-G925 MC16, 16 GiB LPDDR5X, 3200x2136 @ 120 Hz), targeting `iPadOS 27.0.1 (24A446)` (primary) and `macOS 27.3 (26C5035r)` (via `os_overrides`).

## Highlights (Wave 3.0a–3.0i Open-Source Release, 2026-12-18)

- **Format 2 Compliant & Modular**: Four-layer profile (`arch` -> `xring-o1` SoC -> `ipados-27.0.1-24A446` OS -> `violin` board), verified `board.toml`, `feeds.toml` pinned Wave 3.0i commits, `proprietary-files.txt` firmware SHA-256 inventory (zero binaries committed), canonical `scripts/package.sh`, and structured 14-area `porting.toml` (`porting-record.py check` PASS).
- **Wave 3.0i Scheduler, Coherency & PM (`boot_b` Resident, `0` CrashReporter Delta)**:
  - `sched_clutch` `policy=3` (`07-xring-o1-sched-x925.patch`) routing `FIXPRI/FG/IN/DF` to Cortex-X925 (`+78%..+509%` 1T gains, `64M_1T Copy 39.88 GB/s` = 93.1% of Android 17, `10T Read 78.68 GB/s`).
  - 8× `BCM2837` `arm64e` XNU perf overrides (`ssbs=1`, `crypto=1`, 64-bit `ccidx=1`, `idle_tlb=core`, `idle_pop=1`, `ui_tg=1`) + atomic 4-`.o` `SH_INNER_MEMORY (0x3)` stacked on `pmap_wc_fix`.
  - `XringPerf` (`perf-120hz@2.7`) `PM v9.5` unlocking `9600 Mbps` DDR / `1594 MHz` L3 / `1200 MHz` GPU + thermal-bounded `perf120.bench_opp`, plus Mali Arch 13 PA-range flush & MMU fault isolation (`v2.6b`).
- **Native Mali Metal V2 (`NativeMaliMetal`, `15/15` Pixel Gate)**: Standalone `arm64e` Metal V2 stack for Immortalis-G925 MC16 (`PAN_ARCH=13`, `.nmvalhall` v7/ABI 11, zero runtime Vulkan/libLLVM dependency) with `wave2.9q..3.0h` 360-degree portrait fix, Defect A2 queue sync, M1/M2 flicker cure, and `NmSmallBufSlab` 1 MiB WC small-buffer slab suballocator. Live `/usr/libexec/violin_pixel_regression` passes **`15/15` (`max_delta=0`)**.
- **Wave 2.9l–3.0e Full Peripheral & Subsystem Bring-Up**:
  - **VCodec (`v2.6`)**: VC9000E/D + `AppleD5500` paravirt H.264/HEVC 8-bit/10-bit B-pyramid + AV1 probe (`13/13` HW streams + `--av1` PASS).
  - **Bluetooth (`v2.7a`)**: MT6639 Skywalk/H4BC (`bt.enable=2` zero-touch `READY(15)` + Wi-Fi 7 coexistence).
  - **Sensors (`v2.4`)**: NuttX SensorHub PL320 IPC (`rot=3`, 360-degree auto-rotation, `0 Hz` screen-off idle pause).
  - **Cryptex VFS & `shared_region`**: `09-xring-o1-cryptex-vfs-shared-region.patch` (`10/10` live `violin-cryptex-probe` PASS).
  - **Core Stack**: 10-core SMP (`2x A520 + 6x A725 + 2x X925`), 11.75 GiB Bank 1 / 8 GiB XNU window, Dual-Boot D1 (RO `SHNGROOT v2` + RW `SHNGDATA` alongside untouched Android slot `a`), 120 Hz DPU double-buffer + dual `KTZ8866A` backlight, FF-A `xsp1` + SPI9 `NVT-36536` touch, `XringAudio` v1.6 + 24 MHz timebase, USB Dual-CDC (`violin-hotd`) & Host, FastCharge v2.2 & LowBat guard.
- **Clean Open-Source Scope**: Zero OEM/Apple binaries, zero experimental Track 2 VM/pager objects, and zero personal host paths or serial numbers.

## Live Silicon Benchmark Summary (`wave3.0h` vs `wave3.0i` vs `Android 17`)

Measured cold on-device (`26.8–27.1 C`, 3-run median) via `userspace/perf-suite`:
- **Honest DVFS Disclosure**: Under `perf120.bench_opp=1` (auto-restored to `0` post-run, fail-closed at `SoC >= 75 C` or `batt >= 41.0 C`), `PM v9.5` caps Cortex-X925 at its sustainable non-turbo OPP (`3398 MHz`, `l3=1594 MHz`, `gpu=1200 MHz`, `ddr=9600 Mbps`). Android 17 (`slot a`) uses stock dynamic DVFS with higher X925 turbo ceilings (~3.7 GHz) on short 1T bursts.

| Metric | Unit | `w3h dynamic` | `w3i dynamic` | `w3i bench-opp` | `Android 17` | `w3i opp vs Android` |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| `BENCH_MEM_COPY_64M_1T` | GB/s | 25.61 | 25.37 | **39.88** | 42.83 | -6.9% (93.1%) |
| `BENCH_MEM_READ_64M_10T` | GB/s | 41.96 | 35.92 | **78.68** | 50.08 | **+57.1%** |
| `BENCH_MEM_TRIAD_64M_10T` | GB/s | 44.38 | 43.73 | **49.58** | 46.25 | **+7.2%** |
| `BENCH_SSBS_HISTOGRAM` | MB/s | 161.46 | **983.12** | **1553.43** | 2949.57 | -47.3% |
| `BENCH_ALU_FP32_FMA` | GFLOPS | 2364.21 | 2369.68 | **2384.57** | 1353.01 | **+76.2%** |
| `BENCH_ALU_FP16_FMA` | GFLOPS | 4490.14 | 4472.42 | **4528.80** | 2632.70 | **+72.0%** |
| `BENCH_SGEMM_1024` | GFLOPS | 172.45 | 172.64 | **172.69** | 115.79 | **+49.1%** |
| `BENCH_BLUR_3K_6PASS` | ms (FPS) | 3.34 (299.5) | 3.34 (299.7) | **3.08 (324.76)** | 3.89 (257.34) | **+20.8% (+26.2%)** |
| `BENCH_PIXEL_REGRESSION` | pass | 14/15 | **15/15** | **15/15 (`max_delta=0`)** | N/A | — |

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
