# `perf-suite` — XRING O1 Performance & 15/15 Pixel Regression Suite

Cross-OS (`iPadOS 27.0.1` `arm64e` + `Android 17` `AArch64`) microbenchmark and deterministic pixel regression suite for Xiaomi Pad 7S Pro (`violin` / XRING O1 / Immortalis-G925 MC16).

## Components

- `violin_cpu_mem_bw.c` (`ViolinCpuBenchCore.h`): Sequential Read/Write/Copy/Triad memory bandwidth (1T & 10T), Hamiltonian pointer-chase L1/L2/L3/DRAM latency, SSBS store-bypass/histogram/zlib, and CommonCrypto AES-256 / SHA-256.
- `violin_gpu_microbench.mm` (`ViolinGpuBenchCore.h`): Metal scalar/vec4 bandwidth, FP32/FP16 FMA ALU, verified `SGEMM_1024`, 3200x2136 6-pass blur, and dispatch/submit latency.
- `violin_pixel_regression.m` (`ViolinPixelRegCore.h`): 15 deterministic offscreen Metal / CoreImage / IOSurface / CARenderer pixel tests with IEEE CRC-32, SHA-256, and `--dump-dir` / `--compare-golden` (`max_delta=0`).
- `android/`: Freestanding static AArch64 `android_cpu_mem_bw.c` (with ARMv8-CE AES/SHA-256 + NEON `ldp`/`add.2d`) and Bionic PIE Vulkan `android_gpu_microbench.c` + 8 SPIR-V compute shaders (`android/shaders/*.comp`).
- `run_violin_benchmark.py`: Parameterized host orchestrator & 2/3-way comparator (configured via `--ssh-target` / `VIOLIN_SSH_TARGET`, `--serial` / `VIOLIN_ANDROID_SERIAL`, `--bin-dir` / `VIOLIN_ANDROID_BIN_DIR`, `--adb` / `VIOLIN_ADB_BIN`).

## Host Verification

```sh
gcc -std=c11 -O2 -Wall -Wextra -Werror -fsanitize=address,undefined test_perf_suite_core.c -o /tmp/test_perf_suite_core && /tmp/test_perf_suite_core
python3 -B run_violin_benchmark.py --selftest
```
