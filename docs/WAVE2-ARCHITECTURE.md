# XRING O1 (`violin`) Wave 2 架构与已确认系统边界

> **Language**: 简体中文 | [English](en/WAVE2-ARCHITECTURE.md)

## 1. 五仓协作拓扑（UniXNU Format 2）

- [`liang1228/UniXNU-violin`](https://github.com/liang1228/UniXNU-violin)：板级 DTS、Format 2 `board.toml`/`feeds.toml`/`porting.toml`、Audio HAL、用户态调试工具与 `modules/usb-mirror` 子模块。
- [`liang1228/UniXNU-xring-o1-common`](https://github.com/liang1228/UniXNU-xring-o1-common)：XRING O1 共享内核驱动（`ArmCpu`、`XringUfs`、`XringMaliCsf`、`XringWifi`、`XringAudio`、`XringBt`、`XringSensors`、`XringUsbHost`、`XringVcodec`、`XringPower`、`XringPerf`、`XringDwc3`）与 4 项 XNU SoC 补丁。
- [`liang1228/NativeMaliMetal`](https://github.com/liang1228/NativeMaliMetal)：独立开源原生 Darwin `arm64e` Mali CSF v13 Metal V2 图形栈（`NativeMaliMetalV2.bundle`，零 Vulkan 运行时依赖）。
- [`liang1228/uefi-violin`](https://github.com/liang1228/uefi-violin)：11.75 GiB Bank 1 EDK II 固件、VNPDISK2 IEEE CRC-32、XHEE Hyplog 与离线充电保护。
- [`liang1228/UniXNU-usb-mirror`](https://github.com/liang1228/UniXNU-usb-mirror)：USB-C 画面镜像、串口日志流与远程反向控制模块。

## 2. 核心硬件与系统红线（已确认负结果）

1. **LPAE GPU 页表必须 `SH=3`（`PRJ-068`）**：未设置 Inner Shareable 会导致 Immortalis-G925 读到陈旧页表/命令流并触发 GPU MMU Fault。
2. **XNU `IOConnectMapMemory64` 必须 `0x401u` WriteCombine（`PRJ-069`）**：错误缓存属性会破坏 CSF 共享环形队列一致性。
3. **38.4 MHz → 24.0 MHz 虚拟 Mach Timebase（`04-xring-o1-timebase-24mhz.patch` + `03-xring-o1-thread-policy-rt-fix.patch`）**：XRING O1 硬件定时器为 `38.4 MHz`，而 24A446 用户态（`CoreAudio` 等）存在大量 `24 MHz` 假设与 1200 ticks 实时线程下限；缺少 `×5/8` 无除法缩放与最小量子提升会导致音频断音或实时线程 `KERN_INVALID_ARGUMENT`。
4. **4 低音扬声器硬件保护（`XringAudio` v1.6）**：必须保持 `active_play_mask=0x2B`、`AMP_HPF_PCM_EN=1`、`WD_MODE=0` 与 2-bundle 非 union HAL 覆盖，防止低音过驱或未使用的原厂 HAL 干扰。
5. **禁止启用 `com.apple.locationd`**：在 `24A446` 上 `locationd` 开机触发 2 次 `EXC_ARM_PAC_FAIL` 后进入 98% CPU 死循环并阻塞系统守护进程；IMU 自动旋转不依赖 `locationd`。
6. **安全刷写边界**：`EDK2-XRING` 已移除 `fastboot boot`；实机验证只允许刷写非活动槽 `boot_b`，严禁触碰 `boot_a`、`vendor_boot_a`、`xhee_a/b` 或 GPT 分区表。
