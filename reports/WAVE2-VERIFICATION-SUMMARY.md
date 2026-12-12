# UniXNU `violin` Wave 2 Verification Summary (Sanitized)

Target hardware: **Xiaomi Pad 7S Pro** (`violin` / `O81A` / `XRING O1`, 10-core `arm64e`, ARM Immortalis-G925 MC16, 16 GiB LPDDR5X, 3200x2136 LCD).
Target OS: `iPadOS 27.0.1 (24A446)`, `xnu-12377.121.6` `RELEASE_ARM64_BCM2837` 32-kext `MH_FILESET`.

## Companion Repositories & Commits

- `liang1228/uefi-violin`: `3d3c271134112473363ab51a3f62996f451a2383`
- `liang1228/UniXNU-xring-o1-common`: `9fb8bdd7cfe299d5a22e6126dcf82cacd4525fe0`
- `liang1228/NativeMaliMetal`: `ad0d5848f782250ebacef237d307bdb4a46cbe42`
- `liang1228/UniXNU-usb-mirror`: mounted at `modules/usb-mirror`

## Subsystem Status & Evidence Separation

| Area | Status | Build | Host TDD | Live Hardware (`boot_b`) | Notes & Limits |
| --- | --- | --- | --- | --- | --- |
| `configuration` | `host-verified` | Pass | Pass (`porting-record.py`, `unixnu status`) | Historical baseline | Format 2 aligned; `macos-27.3-26C5035r` live boot still pending |
| `firmware` | `device-verified` | Pass (`CLANGPDB`) | Pass (114/114 charger + AArch64 stack 240 B) | Pass (11.75 GiB Bank 1, VNPDISK2 CRC-32, offline charger) | `EDK2-XRING` omits `fastboot boot`; inactive `boot_b` only |
| `cpu` | `device-verified` | Pass | Pass | Pass (10/10 cores incl. 2x Cortex-X925, GIC-700, 38.4->24.0 MHz timebase) | `03-xring-o1-thread-policy-rt-fix` + `04-xring-o1-timebase-24mhz` |
| `memory` | `device-verified` | Pass | Pass | Pass (11.75 GiB Bank 1 UEFI / 8 GiB XNU, `kern.maxvnodes=32768`, 0 TZ holes) | ARM SMMUv3 media isolation active for VCodec |
| `storage` | `device-verified` | Pass | Pass (`test_shng_root` 6/6, `test_shng_data` 5/5) | Pass (Dual-Boot D1: RO `SHNGROOT v2` + range-fenced RW `SHNGDATA`) | Android slot `a` + GPT `#1..#79` 100% conserved |
| `display` | `device-verified` | Pass | Pass (`ViolinDpuFlipCoreV5`, `ViolinFastFbCoreV4`, `test_backlight_fix`) | Pass (3200x2136 @ 120 Hz, DPU double-buffer, dual KTZ8866A backlight fix) | `PRJ-067` tracked under ongoing long-soak testing |
| `input` | `device-verified` | Pass | Pass (`test_xring_spi9_core`, `test_xring_sensors`, `test_nanosic_core`) | Pass (FF-A `xsp1` + SPI9 `NVT-36536` multi-touch + bottom-edge unlock + IMU + SPMI buttons + Hall) | Active stylus pen & Pogo keyboard refinement ongoing |
| `gpu` | `device-verified` | Pass | Pass (`NativeMaliMetal` 7/7 Mesa Asserts-ON + `libpandecode-arch-v13`, `test_mali_csf` 7/7) | Pass (Stage-9C 24/24, Stage-9D 26/26, 7,820 submits / 0 MMU faults, Wave 2.5 `v3.2`) | Native `NativeMaliMetalV2.bundle` (`.nmvalhall` v7/ABI 11), 0 Vulkan runtime dep |
| `network` | `device-verified` | Pass | Pass (PCIe + MT6639 core/STA/crypto + 4 Apple80211 tests + BT 14/14 + DWC3/USBHost) | Pass (MT6639 Wi-Fi STA + Dropbear pubkey SSH + USB Dual-CDC / `violin-hotd`) | 6 GHz / Wi-Fi 7 advanced modes & BT audio profile tuning ongoing |
| `cellular` | `not-applicable` | N/A | N/A | N/A | Wi-Fi-only tablet (`O81A`), no baseband modem hardware |
| `audio` | `device-verified` | Pass | Pass (`test_audio_hw_v16` 215/215 + AArch64 freestanding) | Pass (`XringAudio` v1.6 + `ViolinAudioPlugIn.driver` 2-bundle HAL + 24 MHz timebase) | Enforces 4-woofer `active_play_mask=0x2B`, `AMP_HPF_PCM_EN=1`, `WD_MODE=0` |
| `power` | `device-verified` | Pass | Pass (`test_xring_lowbat_core` 52/52, `test_xring_fastcharge_v22`, `test_perf120` 7,099 checks) | Pass (dual `bq27z561` + `SC6601A` + FastCharge v2.2 + DVFS v9.2 + LowBat guard) | Thermal steady-state tuning ongoing |
| `packaging` | `host-verified` | Pass | Pass (`plugin_schema.py`, `violin_launchd_patch.py`, `test_ipawatch_v2`) | Historical `wave2.9` QEMU 66/66 + 178/178 gates | Open-source tree strips proprietary binaries & FairPlay/AppStore hooks |
| `diagnostics` | `device-verified` | Pass | Pass (`test_xring_dwc3_cdc_core`, `test_xring_usb_hotd_core` 16/16) | Pass (`ramoops`, XHEE Hyplog, USB Dual-CDC `diag.*`/`knob.*`, `modules/usb-mirror`) | Dropbear SSH stays idle (0% CPU) until `authorized_keys` is installed |
