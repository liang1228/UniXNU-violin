# UniXNU `violin` Wave 3.0a..3.0i Verification Summary (Sanitized)

Target hardware: **Xiaomi Pad 7S Pro** (`violin` / `O81A` / `XRING O1`, 10-core `arm64e`, ARM Immortalis-G925 MC16, 16 GiB LPDDR5X, 3200x2136 @ 120 Hz).
Target OS: `iPadOS 27.0.1 (24A446)`, `xnu-12377.121.6` `RELEASE_ARM64_BCM2837` 32-kext `MH_FILESET`.

## Companion Repositories & Commits

- `liang1228/uefi-violin`: `3d3c271134112473363ab51a3f62996f451a2383`
- `liang1228/UniXNU-xring-o1-common`: `e0a326f57aad388505d33d65205cf6815718e444`
- `liang1228/NativeMaliMetal`: `a353fdb9656be66bffd669381cb12099e7bcc1c0`
- `liang1228/UniXNU-usb-mirror`: mounted at `modules/usb-mirror`

## Wave 3.0a..3.0i Live Silicon Milestones (`boot_b` Resident, Zero `wave3.0f` Track 2)

1. **VCodec (`XringVcodec` v2.6 + `vt_d5500_probe`)**: Gate 0 Media SMMUv3 Q-channel teardown fix, H.264/HEVC 8-bit & 10-bit B-Pyramid (`AppleD5500` paravirt, default `vcodec.d5500=1` on real silicon, 21/21 Host TDD). Live `vt_d5500_probe` passes `13/13` HW streams (`59/59` frames bit-exact), `--error-recover`, and `--av1` (`av1_supported=0`, `decSpec=NULL`).
2. **Bluetooth (`XringBt` v2.7a + `violin-bluetool`)**: Skywalk `com.apple.uart.sk.bluetooth` / `H4BC:POSIX`, RGU fast cold-boot, NUL-terminated `IODeviceTree` `OSData` fix, Wi-Fi 7 coexistence barrier, `hvg_sysctl` `bluetoothd` wait (`10-xring-o1-hvg-sysctl-bt.patch`), default `bt.enable=2` (`READY(15)`, 49/49 Host TDD), and live `10/10` Wi-Fi 7 SSH coexistence.
3. **Sensors (`XringSensors` v2.4 + `ViolinHidInput`)**: Stage 2 NuttX SensorHub PL320 IPC (`sensors.shub=1`, `rot=3`, 19-group / 16-selftest Host TDD), 360-degree portrait/landscape auto-rotation, and screen-off `0.0 Hz` idle pause.
4. **Cryptex VFS & `bindfs` Shared Region (`09-xring-o1-cryptex-vfs-shared-region.patch` + `violin-cryptex-probe`)**: Clears `kern.dyld_flags` bit 3 for PID 2+ post-initproc resolution, hides root `Cryptex1,SystemOS` `MNT_UNION` `/usr/lib` dylibs, and allows read-only non-union `bindfs` `/private/preboot/Cryptexes/OS/System` dyld shared cache mapping (`10/10` live `violin-cryptex-probe` PASS, `0` `shared_region` rejections).
5. **Perf, Memory Coherency & Scheduling (`perf-120hz@2.7`, `05/06/07/08` XNU Patches)**:
   - `05-xring-o1-pmap-wc-and-sh-inner.patch`: `SH_INNER_MEMORY (0x3)` stacked with `pmap_wc_fix` across 4 atomic objects (`pmap`, `pmap_data`, `arm_vm_init`, `start`).
   - `06-xring-o1-bcm2837-perf.patch`: 8 isolated `arm64e` XNU optimizations (`ssbs=1`, `crypto=1`, 64-bit `ccidx=1` decoding 16 MiB DSU LLC, `idle_tlb=core`, `idle_pop=1`, `io_flush_skip`, `ui_tg=1` for `backboardd`/`SpringBoard`/`WindowServer`).
   - `07-xring-o1-sched-x925.patch`: `sched_clutch` `policy=3` (`violin_x925_1t=1` default) routing `FIXPRI/FG/IN/DF` to Cortex-X925 (`cpu8..9`) with `UT/BG` isolated to `E` (`cpu0..3`), `sched_edge_config_verify=PASS` (`strict=0`, `trans=0`, `iso=0`).
   - `08-xring-o1-subr-log-oslog-race.patch`: `/dev/oslog` SMP race fix eliminating `logd` spin storms.
   - `XringPerf` (`perf-120hz@2.7`): PM v9.5 unlocking `9600 Mbps` DDR / `1594 MHz` L3 / `1200 MHz` GPU + thermal-bounded `perf120.bench_opp`, Mali KMD `v2.6b` MMU fault isolation/recovery (`mali flt=0`), Display ProbeV16 (`dpu uf=0`).
6. **`NativeMaliMetal` (`wave2.9q`..`wave3.0h`, 11/11 Host TDD + `15/15` Pixel Gate)**:
   - Folded 360-degree portrait blit, P1-1..P1-4 smoothness, Defect A2 queue sync, M1/M2 flicker cure, and `NmSmallBufSlab` 1 MiB WC small-buffer slab suballocator (`Format v7 / ABI v11` preserved).
   - Live `/usr/libexec/violin_pixel_regression`: **`15/15 PASS`** on `--dump-dir` and **`15/15 PASS (max_delta=0)`** on `--compare-golden` (including `13_carenderer_layers` `crc32=98222cdf`).

## Live Silicon 3-Way Benchmarks (`wave3.0h` vs `wave3.0i` vs `Android 17`)

Measured cold on-device (`26.8-27.1 C`, 3-run median) using `userspace/perf-suite`:
- **Honest DVFS / Frequency Disclosure**: In `bench-opp` mode (`perf120.bench_opp=1`, auto-restored to `0` post-run, fail-closed at `SoC >= 75 C` or `batt >= 41.0 C`), PM v9.5 caps Cortex-X925 at its sustainable non-turbo OPP (`3398 MHz`, `cpu=1795/1891/3043/3398 MHz`, `l3=1594 MHz`, `gpu=1200 MHz`, `ddr=9600 Mbps`). Android 17 (`slot a`, `6.18.21-android17-5`, `Mali-G925-Immortalis` Vulkan `1.3.278`, NEON-matched `android_cpu_mem_bw`) runs stock dynamic DVFS with higher X925 turbo ceilings (~3.7 GHz) on short 1T bursts.

| Metric | Unit | `w3h dynamic` | `w3i dynamic` | `w3i bench-opp` | `w3i/w3h opp` | `Android 17` | `w3i opp vs Android` |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `BENCH_LAT_L1_16K` | ns | 3.34 | 3.34 | **2.12** | +24.0% | 1.20 | -76.7% |
| `BENCH_LAT_L2_512K` | ns | 10.98 | 10.98 | **6.97** | +17.4% | 2.01 | -246.8% |
| `BENCH_MEM_COPY_1M_1T` | GB/s | 26.24 | 24.70 | **41.20** | +169.1% | 100.84 | -59.1% |
| `BENCH_MEM_COPY_8M_1T` | GB/s | 25.95 | 25.91 | **40.76** | +182.7% | 73.66 | -44.7% |
| `BENCH_MEM_READ_64M_1T` | GB/s | 17.56 | 17.91 | **28.73** | +78.3% | 41.26 | -30.4% |
| `BENCH_MEM_WRITE_64M_1T` | GB/s | 19.50 | 19.10 | **22.95** | +146.0% | 50.48 | -54.5% |
| `BENCH_MEM_COPY_64M_1T` | GB/s | 25.61 | 25.37 | **39.88** | +176.2% | 42.83 | -6.9% |
| `BENCH_MEM_READ_64M_10T` | GB/s | 41.96 | 35.92 | **78.68** | +5.4% | 50.08 | **+57.1%** |
| `BENCH_MEM_TRIAD_64M_10T` | GB/s | 44.38 | 43.73 | **49.58** | +6.1% | 46.25 | **+7.2%** |
| `BENCH_SSBS_HISTOGRAM` | MB/s | 161.46 | **983.12** | **1553.43** | +0.1% | 2949.57 | -47.3% |
| `BENCH_CRYPTO_AES256_CTR` | MB/s | 2066.44 | 2067.31 | **3261.35** | -0.0% | 4196.49 | -22.3% |
| `BENCH_CRYPTO_SHA256` | MB/s | 912.03 | 912.13 | **1437.87** | -0.0% | 1665.34 | -13.7% |
| `BENCH_ALU_FP32_FMA` | GFLOPS | 2364.21 | 2369.68 | **2384.57** | +0.1% | 1353.01 | **+76.2%** |
| `BENCH_ALU_FP16_FMA` | GFLOPS | 4490.14 | 4472.42 | **4528.80** | -0.4% | 2632.70 | **+72.0%** |
| `BENCH_SGEMM_1024` | GFLOPS | 172.45 | 172.64 | **172.69** | +0.0% | 115.79 | **+49.1%** |
| `BENCH_BLUR_3K_6PASS` | ms (FPS) | 3.34 (299.5) | 3.34 (299.7) | **3.08 (324.76)** | 0.0% | 3.89 (257.34) | **+20.8% (+26.2%)** |
| `BENCH_PIXEL_REGRESSION` | pass | 14/15 | **15/15** | **15/15 (`max_delta=0`)** | — | N/A | — |

## Hygiene & Exclusions

- Strictly excludes `wave3.0f` Track 2 experimental VM/pager objects, proprietary OEM/Apple binaries, and any DRM/proprietary components.
- CrashReporter delta across full `wave3.0i` `boot_b` live validation: `0` mobile crashes, `0` system crashes, `0` panics/PAC/SError.
