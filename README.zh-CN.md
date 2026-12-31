<h1 align="center">UniXNU Violin</h1>

<p align="center">
  <b>在小米平板 7S Pro 上从 UEFI 原生裸机引导 iPadOS 27</b><br>
  Xiaomi Pad 7S Pro (O81A / violin) · 玄戒 XRING O1 · 10 核 arm64e · Immortalis-G925 MC16 · 12.7 GiB 双 Bank 内存 · 真 120 Hz · iPadOS 27.0.1 (24A446)
</p>

<p align="center">
  <a href="README.md">English</a> · <b>简体中文</b>
</p>

<p align="center">
  <a href="docs/README.md">架构文档</a> ·
  <a href="reports/ITER19-20-VERIFICATION-SUMMARY.md">2026-12-31 实机验收与跑分</a> ·
  <a href="reports/WAVE354-PERIPHERALS-SUMMARY.md">Wave 3.54 外设/相机</a> ·
  <a href="reports/WAVE3-VERIFICATION-SUMMARY.md">Wave 3 汇总</a> ·
  <a href="docs/WAVE2-ARCHITECTURE.md">系统架构</a> ·
  <a href="porting.toml">移植记录</a>
</p>

---

> [!WARNING]
> 本项目为实验性开源软件，按“现状”提供。刷入不当可能导致设备无法开机或数据丢失，操作前请务必完整备份并仅在备用设备上尝试。本项目为独立非营利社区研究，与 Apple、小米或 ARM 无任何关联，仓库内**不包含**任何 Apple 系统文件或小米/厂商闭源固件。

## 项目简介

UniXNU Violin 让 **小米平板 7S Pro（`violin` / `O81A` / 玄戒 XRING O1）直接裸机运行 iPadOS 27.0.1 (24A446)**，不依赖虚拟机或 Linux 宿主机，并与 `slot a` 原厂 Android 双系统安全共存。完整引导链如下：

```
原厂 EDK2-XRING → uefi-violin (11.97 GiB Bank 1 + 可选 1 GiB Bank 2) → DarwinBoot → XNU (EL1, EL2 保留 XHEE) + 原生驱动栈
```

内核基于 Apple 开源 `xnu-12377.121.6`（`arm64e`），采用 UniXNU Format 2 四层配置（`arch` → `xring-o1` SoC → `ipados-27.0.1-24A446` OS → `violin` 板级，并保留 `macos-27.3-26C5035r` `os_overrides`）。每次刷入非活动 `boot_b` 前均通过双 10 核 QEMU 离线门禁（Quick `99/99` + Full `237/237`）。

## 硬件支持状态

| 硬件 / 功能 | 状态 | 说明 |
| --- | :---: | --- |
| 玄戒 XRING O1 10 核 CPU | ✅ | `2× Cortex-A520 + 6× Cortex-A725 + 2× Cortex-X925` 全核 SMP、`Sched V3`（`sched_clutch` X925）、`24.0 MHz` 虚拟 Mach 时基、`64-bit CCIDX`/`SSBS`/`crypto`、统一 `PM V10` 原厂 OPP 比例温控 DVFS（`104/104` 单测） |
| 16 GiB LPDDR5X 双 Bank 内存 | ✅ | `uefi-violin` `13g-p2`（`11.97 GiB` Bank 1 + `+1,008 MiB` Bank 2）叠加 `11-xring-o1-bank2-dual-woma.patch`（`40/40` 单测）：真机已实证接管 **`12.72 GiB`（`13,030 MiB`，`1,241,808` 页外部内存 `0` 拒绝）**，`kern.maxvnodes=98304`，严守 `border_prot_mem1/2` 围栏 |
| Immortalis-G925 MC16 GPU | ✅ | 独立模块化原生 `arm64e` Metal V2（[NativeMaliMetal](https://github.com/liang1228/NativeMaliMetal)，CSF v13，零运行时 Vulkan/libLLVM 依赖）：`Apple7 + HW MMUL`、`Remat32 v3` + `DomStruct`、Valhall Post-RA 流水化、`ZHC-1/2/3` L2 一致性守恒、`4× 15/15` 像素零偏差（`max_delta=0`）、`0` MMU 故障 |
| 3200×2136 真 120 Hz LCD 屏幕 | ✅ | 真 `120 Hz` `DPU V20e/V21`（`ONL0_CFG_RDY_BIT`、`m3=3` 三缓冲硬件翻页，`rdma_err=0`），双 `KTZ8866A`（`I2C3`/`I2C11`）背光调节 |
| UFS 4.1 / APFS 双系统 | ✅ | 双系统方案 D1：只读 `VerifiedRoot` `SHNGROOT v2` + 范围围栏保护的可写 `SHNGDATA`（含 `violin-apfs-grow`），原厂 Android `slot a` 与 `GPT #1..#79` 100% 守恒 |
| 触控屏（`NVT-36536`） | ✅ | SPI9 + ARM FF-A `xsp1`，10 指多点触控与锁屏底边上滑解锁 |
| 原装焦点触控笔 | ✅ | `stylus@2.12`（`240 Hz` 压感/悬停 + `SC96231` 磁吸充电坞）+ `violin-pen-pair`（`v9.3` 蓝牙关闭零轮询休眠核心）配对弹窗与电量上报 |
| 原装 Pogo 磁吸键盘壳 | ✅ | `keyboard@3.5`（Nanosic `8030` `I2C10@0x4C`，`HLDO3 3.3V` / `MLDO5 1.8V`，冷启动自动激活原生 HID 打字） |
| 前后双摄像头（硬件 ISP） | ✅ | 原生玄戒 O1 硬件 ISP 管线（`FE→BE→PE→PE:250`，`camera@2.69` + `applecam@1.5` + `ISP.mediacapture` v12）：后置 `S5KJN1` `4080×3072 @ 11.94 fps`（`GRBG` + VCM 对焦）、前置 `OV32D40` `3264×2448 @ 15.01 fps`（`BGGR`），`1×` 完整广角横屏取景与正向横屏 HEIC（`EXIF=1, irot=0`） |
| 四扬声器与内置麦克风 | ✅ | `XringAudio` `v1.7-s4` + `ViolinAudioPlugIn` v1.7 CoreAudio HAL：**内置 `CS47L92 + TDM9` 硬件麦克风（`mic=1`，按需异步启动采集）** + 四 `CS35L42` `0x0C700000` 零容忍扬声器保护（`51/51` 单测、`0` 故障） |
| 4K 硬件视频编解码 | ✅ | `XringVcodec` `v2.7`（`VC9000E/D` + `AppleD5500` H.264 / HEVC 8/10-bit B-pyramid + AV1 + **启动预留 `80 MiB` 持久连续 DPB 池**，根治长时运行碎片化失败） |
| Wi-Fi 7（`MT6639`） | ✅ | PCIe Wi-Fi STA（Open / WPA2-PSK / WPA3-SAE）+ 可选公钥认证 Dropbear SSH |
| 蓝牙（`MT6639`） | ✅ | `bt@2.7g` UART Skywalk / H4BC（冷启动免干预 `READY(15)`、Wi-Fi 7 共存与 BLE 触控笔通信） |
| 传感器与实体按键 | ✅ | `XringSensors` v2.4 SensorHub PL320 IMU（360° 自动旋转、息屏 `0 Hz` 暂停）、霍尔合盖传感器、SPMI Ch1 实体键 |
| USB-C（`DWC3` 从/主机） | ✅ | 双路 CDC 串口诊断（`diag.*`/`knob.*`）、USB Host 外设与 [UniXNU-usb-mirror](https://github.com/liang1228/UniXNU-usb-mirror) 投屏反控 |
| 电池与快充保护 | ✅ | 双 `bq27z561` 电量计、`SC6601A` 快充 v2.2（`Rp=3A`/PD/MiPPS/JEITA）、低电保护与 `256 s` `DW_APB_WDT0` 喂狗 |
| Cryptex VFS 与 `shared_region` | ✅ | Bindfs 覆盖与共享区映射实机验证通过（`10/10` `violin-cryptex-probe`） |
| `macOS 27.3`（`26C5035r`） | 🔧 | 已接入 `board.toml` `os_overrides`，待实机启动联调 |
| 深度休眠（S3） | ⏳ | 默认关闭（`sleep-disabled = 1`），已支持息屏传感器休眠节能 |

✅ 实机验证通过 · 🔧 适配完善中 · ⏳ 尚未验证。

## 实机跑分与真 120 Hz 流畅度实测

以下所有数据均采集自**同一台小米平板 7S Pro（`O81A`）**，严格运行在原厂熔断 OPP 上限内（`A520 1.80 GHz` / `A725L 1.89 GHz` / `A725H 3.04 GHz` / `X925 3.40–3.59 GHz` / `GPU 1,200 MHz` / `DDR 9600 Mbps`，**零超频**，保留原厂 SoC 与电池温控红线）。完整子项明细见 [ITER19-20-VERIFICATION-SUMMARY.md](reports/ITER19-20-VERIFICATION-SUMMARY.md)。

### Geekbench 7.1.0 同机对照（iPadOS 27.0.1 vs 原厂 Android 17）

| 基准项 | 同机原厂 Android 17（`slot a`） | **iPadOS 27.0.1（`iter19`）** | 说明 |
| --- | ---: | ---: | --- |
| **GPU（Vulkan vs Metal）** | 15,731 | **14,574**（`92.6%`） | 11/11 全通；`Background Blur`（`20,044`）、`Video Filter`（`13,694`）、`Path Tracer`（`10,994–11,545`）、`Particle Physics`（`19,816`）反超 Android 17 |
| **CPU 单核（Single-Core）** | 2,348 | **2,092** *（峰值 `2,139`）* | 原厂 Android 17 的 `89.1%`–`91.1%` |
| **CPU 多核（Multi-Core）** | 8,401 | **6,537** *（峰值 `6,819`）* | 原厂 Android 17 的 `77.8%`–`81.2%` |

### 真 120 Hz 系统交互流畅度（`iter19` `3200×2136` 实机实测）

| 交互场景 | 实测帧率 | 帧节奏与稳态指标 |
| --- | ---: | --- |
| 设置页面垂直滚动 | **114.23 FPS** | `99.61%` 按时呈现，`0` 卡顿 |
| 桌面快速翻页 | **113.59 FPS** | `98.10%` 按时呈现，`0` 卡顿 |
| 进入 App 资源库 | **113.47 FPS** | `99.03%` 按时呈现（峰值 `121.10 FPS`） |
| 桌面连续拖拽 | **112.50 FPS** | `99.10%` 按时呈现 |
| Spotlight / App 上滑回桌面 | **92.89 / 87.37 FPS** | 静置 `backboardd` RSS 低至 **`135.68 MiB`** |

## 快速开始

1. 在同一工作目录下并列克隆上游框架与配套仓库：

```sh
git clone https://github.com/UniXNU/UniXNU.git
git clone https://github.com/liang1228/UniXNU-xring-o1-common.git
git clone https://github.com/liang1228/NativeMaliMetal.git
git clone https://github.com/liang1228/uefi-violin.git
git clone --recurse-submodules https://github.com/liang1228/UniXNU-violin.git
```

2. 从你自己的小米平板 7S Pro 提取所需厂商固件，并对照 [proprietary-files.txt](proprietary-files.txt) 校验 SHA-256（仓库不分发任何闭源二进制）。
3. 自行准备 `iPadOS 27.0.1 (24A446)` IPSW，并预先完整备份原厂 `boot_b`。
4. 在 `../UniXNU` 目录校验 Format 2 设备树、移植记录与板级配置：

```sh
dtc -I dts -O dtb -i ../UniXNU-xring-o1-common/dts -o /tmp/violin.dtb ../UniXNU-violin/dts/violin.dts
python3 scripts/porting-record.py check --device ../UniXNU-violin
./unixnu defconfig violin_defconfig -D ../UniXNU-violin
./unixnu status --json -D ../UniXNU-violin
./unixnu tree -D ../UniXNU-violin
```

5. 构建 `ANDROID!` v4 镜像并通过离线 10 核 QEMU 门禁（Quick `99/99` + Full `237/237`）后，**仅刷入非活动槽位 `boot_b`**：

```sh
fastboot flash boot_b violin-boot_b.img
fastboot set_active b
fastboot reboot
```

> [!IMPORTANT]
> EDK2-XRING 已移除 `fastboot boot`。**仅允许刷写 `boot_b`**——严禁写入 `boot_a`、`vendor_boot_a`、`xhee_a/b` 或 `misc`。如需回到原厂 Android，请在 UEFI 菜单选择 `ViolinAndroidReturn` 或通过 CDC 串口执行 `reboot.android`。

## 配套仓库

| 仓库 | 职责 |
| --- | --- |
| [`liang1228/UniXNU-violin`](https://github.com/liang1228/UniXNU-violin) | Format 2 板级配置、设备树、Audio HAL v1.7（扬声器+麦克风）、相机/触控笔用户态 HAL、诊断工具与文档 |
| [`liang1228/UniXNU-xring-o1-common`](https://github.com/liang1228/UniXNU-xring-o1-common) | 玄戒 O1 共享 SoC 驱动（`Audio v1.7-s4`、`VCodec v2.7`、`PM V10`、`DPU V20e/V21`、`Mali KMD V28`、`Camera v2.69`、`AppleCamera v1.5`、`Stylus v2.12`、`Keyboard v3.5`、`BT v2.7g`、`Sensors v2.4`、`Wifi`、`Ufs`、`Power`）及 XNU 补丁（`01`..`11`，含 Bank 2 双 WOMA 与 `Sched V3`） |
| [`liang1228/NativeMaliMetal`](https://github.com/liang1228/NativeMaliMetal) | 独立模块化原生 `arm64e` Mali CSF v13 Metal V2 编译器与运行时 |
| [`liang1228/uefi-violin`](https://github.com/liang1228/uefi-violin) | EDK II `ViolinPkg` 双 Bank（`11.97 GiB` Bank 1 + 可选 `1 GiB` Bank 2）UEFI 固件、`VNPDISK2` CRC-32 与离线充电保护 |
| [`liang1228/UniXNU-usb-mirror`](https://github.com/liang1228/UniXNU-usb-mirror) | USB-C 投屏与反控子模块（`modules/usb-mirror`） |

## 仓库目录

| 路径 | 内容 |
| --- | --- |
| [board.toml](board.toml), [feeds.toml](feeds.toml), [configs/](configs/) | UniXNU Format 2 板级清单、锁定 SoC/GPU 提交与默认配置 |
| [dts/](dts/) | 小米平板 7S Pro（`violin`）板级设备树（`11.97 GiB` Bank 1 与 Bank 2 说明） |
| [drivers/](drivers/) | 板级驱动（`ViolinTouch`、`ViolinHidInput`、`ViolinGopProbe`、`XringBacklight`、`ViolinStorage`、`ViolinRamOverlay`、`ViolinMaliMetal`） |
| [hal/ViolinAudioPlugIn/](hal/ViolinAudioPlugIn/) | CoreAudio 用户态 HAL v1.7（四 `CS35L42` 扬声器 + 内置 `CS47L92` 麦克风） |
| [userspace/violin-isp-mediacapture/](userspace/violin-isp-mediacapture/) | `ISP.mediacapture` v12 `arm64e` 相机 HAL（1× 横屏广角取景 + 正向横屏 HEIC + `XRC3` 环形消费） |
| [userspace/violin-pen-pair/](userspace/violin-pen-pair/) | 原装焦点触控笔蓝牙配对弹窗与电量 `launchd` 守护进程（`v9.2` + `v9.3` 蓝牙关闭休眠核心） |
| [userspace/](userspace/) | `violin-mic-test`、`violin-apfs-grow`、`violin-hotd`、`violin-bluetool`、`ssh-dropbear`、`violin-cryptex-probe`、`vt-d5500-probe`、`perf-suite`、`ipawatch` |
| [patches/](patches/) | 板级 XNU、Mesa 与 Metal 补丁 |
| [reports/](reports/), [docs/](docs/), [porting.toml](porting.toml) | 中英双语架构文档、实机验收与跑分汇总、CI 校验的移植记录 |

## 致谢

本项目基于 [UniXNU](https://github.com/UniXNU)、[Apple XNU](https://github.com/apple-oss-distributions/xnu)、[Mesa](https://gitlab.freedesktop.org/mesa/mesa)、[MiCode/Xiaomi_Kernel_OpenSource (`violin-v-oss`)](https://github.com/MiCode/Xiaomi_Kernel_OpenSource) 及 ARM Apple 移植社区的开源成果构建。

## 许可协议

采用 `BSD-2-Clause-Patent` 许可，详见 [LICENSE](LICENSE)。本仓库不包含任何 Apple、小米或厂商闭源二进制文件。
