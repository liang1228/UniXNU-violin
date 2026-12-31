# Iterative Engineering Verification Summary (`iter1`–`iter19` + `iter20` Bank 2 DRAM, 2026-12-31)

- **Target**: Xiaomi Pad 7S Pro (`violin` / `O81A` / XRING O1: `2× Cortex-A520 + 2× Cortex-A725L + 4× Cortex-A725H + 2× Cortex-X925`, ARM Immortalis-G925 MC16 `id=0xd8300015`, `16.00 GiB` LPDDR5X-9600, `3200×2136 @ 120 Hz` DPU, UFS 4.1), `iPadOS 27.0.1 (24A446)`
- **Stock OPP / Safety Redlines**: Strictly O81A stock-fused OPPs (`c0=1795`, `c1=1891`, `c2=3043`, `c3=3398 / 3590T`, `L3=1594`, `GPU=1200`, `DDR=9600`, zero overclock). OEM SoC thermal (`85/90/95 °C`), battery (`38.5/41.0 °C`), `border_prot_mem1/2`, and `CS35L42` `0x0C700000` speaker protection remain unbypassable.
- **Open-Source Hygiene**: Zero Apple/Xiaomi proprietary binaries, zero DRM/proprietary code, zero personal paths/serials/IPs. Every live `boot_b` build passes Dual Offline 10-core QEMU gates (`Quick 99/99` + `Full 237/237`) before flashing inactive `boot_b` only.

---

## 1. Subsystem Milestones & Offline/Live Verification

| Subsystem | Version / Track | Offline Verification | Live Hardware Verification (`boot_b`) |
| --- | --- | --- | --- |
| Dual-Bank UEFI & XNU DRAM | `uefi-violin` `13g-p2` + `11-xring-o1-bank2-dual-woma.patch` | `uefi-violin` `114/114` TDD (`240 B` stack); Bank 2 Dual-WOMA `40/40` TDD (`0 B` freestanding) + `16G`/`32G` QEMU smoke | `iter19`: **`12,171 MiB (11.9 GB)`** (`1,021,088` outside pages); `iter20` Bank 2 live proof: **`13,030 MiB (12.72 GiB)`** (`1,241,808` outside pages adopted, **`0` refused**, `0` TZASC/DMA faults, `kern.maxvnodes=98304`) |
| Native Metal V2 (`NativeMaliMetal`) | `iter19` modular Valhall v13 | `11/11` self-contained + `75/75` full Mesa Asserts-ON + ASan/UBSan + `libpandecode-arch-v13` TDD; `1,149/1,149` real shaders (`0` fail/`0` odd-SR/`0` slot0) | **GB7 GPU `14,574`** (`92.6%` of Android 17 `15,731`), `4× 15/15` `violin_pixel_regression` (`max_delta=0`), `0` MMU faults, `0` Chinese-UI Respring corruption/OOM |
| Display (`DPU V20e/V21`) | True `120 Hz` (`m3=3` triple-buffering) | `16/16` selftest, Dual QEMU `99/99` + `237/237` | App Library **`113.47 FPS`**, Settings **`114.23 FPS` (`0` hitches)**, Home Flick **`113.59 FPS` (`0` hitches)**, Home Drag **`112.50 FPS`**, `backboardd` idle RSS **`135.68 MiB`** |
| Power / Thermal (`PM V10`) | Unified `PM V10` (`C20-2` / `C19-1`) | `104/104` GCC ASan+UBSan & Clang UBSan-trap + freestanding (`176 B` stack, `0` FP/SIMD) | Stock O81A OPPs only, `cap_min=100%` during GB7 GPU (`0` `806 MHz` clamps), `-22%..-54%` MBOX traffic, `th_gt0=0`, `pm_err=0` |
| CPU Scheduler (`Sched V3`) | `ViolinSchedX925CoreV3.h` | `35/35` host TDD + `13,448/13,448` base X925 checks | `10/10` cores online, GB7 CPU **`2,092 SC / 6,537 MC`** (`iter19`; peak **`2,139 / 6,819`**) |
| Audio (`XringAudio` v1.7-s4 + HAL v1.7) | `CS47L92+TDM9` Mic + `CS35L42` Safety | `test_audio_v16` `215/215`, `test_audio_mic_v17` PASS, `test_audio_hw_v17` `51/51` | Built-in microphone **`mic=1`** verified live (`violin-mic-test` + lazy HAL `StartInput`), `0` `CS35L42` `0x0C700000` speaker faults |
| Video Codec (`XringVcodec` v2.7) | `80 MiB (5×16 MiB)` persistent DPB arena | `21/21` VCodec TDD + `test_d5500_arena_v27` PASS (`0 B` reserved on QEMU) | Continuous 1080p/1440p HW HEVC streaming playback verified (`162` HW D5500 frames, `0` `V2_ERR`, `0` `D5500 err=6`) |
| Mali KMD (`V28`) | 4-TU refactor (`0x400` scoped sync) | `16/16` selftest, `0` `dc ivac` | `mali flt=0`, `dpu uf=0`, `ufs rfail=0`, `0` crashes |

---

## 2. Live Hardware Benchmarks (Exact Same Xiaomi Pad 7S Pro, Stock OPPs — Zero Overclock)

### 2.1 Geekbench 7.1.0 GPU (iPadOS 27.0.1 Metal vs Stock Android 17 Vulkan)

| Benchmark / Subtest | Stock Android 17 (`slot a`, Vulkan) | **iPadOS 27.0.1 (`iter19`, Metal)** | Ratio vs Android 17 |
| --- | ---: | ---: | ---: |
| **Overall GPU Score** | **15,731** | **14,574** | **92.6%** |
| Background Blur | 16,066 | **20,044** | **124.8%** |
| Face Tracking | 17,003 | **16,748** | **98.5%** |
| Super Resolution | 32,390 | **17,461** | 53.9% |
| Horizon Detection | 21,932 | **18,515** | 84.4% |
| Photo Filter | 17,157 | **14,841** | 86.5% |
| Video Filter | 10,227 | **13,694** | **133.9%** |
| RAW | 17,740 | **15,343** | 86.5% |
| Feature Matching | 14,011 | **11,775** | 84.0% |
| Path Tracer | 9,963 | **10,994** *(peak `11,545`)* | **110.3%** *(peak `115.9%`)* |
| Particle Physics | 17,420 | **19,816** | **113.8%** |
| Fluid Simulation | 9,939 | **7,260** | 73.0% |

### 2.2 Geekbench 7.1.0 CPU (iPadOS 27.0.1 vs Stock Android 17)

| Metric | Stock Android 17 (`slot a`) | iPadOS 27.0.1 (`iter19`) | iPadOS 27.0.1 (Peak `iter15`) |
| --- | ---: | ---: | ---: |
| **Single-Core** | 2,348 | **2,092** (`89.1%`) | **2,139** (`91.1%`) |
| **Multi-Core** | 8,401 | **6,537** (`77.8%`) | **6,819** (`81.2%`) |

### 2.3 True 120 Hz UI Smoothness & Steady-State Footprint (`iter19` Live)

| Interaction Scenario | Measured FPS | Frame Pacing (`h1` / Hitches) |
| --- | ---: | --- |
| Settings Vertical Scroll (`2D`) | **114.23 FPS** | `h1=99.61%`, **`0` hitches** |
| Home Page Flick (`2C`) | **113.59 FPS** | `h1=98.10%`, **`0` hitches** |
| App Library Enter (`2F`) | **113.47 FPS** | `h1=99.03%` (peak rep `121.10 FPS`, `100% h1`) |
| Home Continuous Drag (`2A`) | **112.50 FPS** | `h1=99.10%` |
| Spotlight Open (`2B`) | **92.89 FPS** | `h1=77.29%` |
| App Swipe-Up to Home (`2E`) | **87.37 FPS** | `h1=74.68%` |
| Steady-State `+22s` Idle RSS | — | **`backboardd = 135.68 MiB`**, `SpringBoard = 117.31 MiB`, `0` crashes |
