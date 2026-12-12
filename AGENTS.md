# Violin Device Agent Guide

This repository owns the Xiaomi Pad 7S Pro (`violin`, `O81A`, `XRING O1`) Format 2 board configuration, DTS, defconfigs, Audio HAL, open-source userspace utilities, porting record (`porting.toml`), and packaging metadata targeting `ipados-27.0.1-24A446` and `macos-27.3-26C5035r` (`arm64e`).

## Read First

- [Porting guide](https://unixnu.com/zh/porting/)
- [Migration & compliance guide](https://unixnu.com/zh/porting/migration)
- [Device repository spec](https://unixnu.com/zh/porting/device-repository)
- [Device tree guide](https://unixnu.com/zh/porting/device-tree)
- [Component catalog](https://unixnu.com/zh/reference/components) and `UniXNU/components.toml`
- [Porting records](https://unixnu.com/zh/porting/records)
- Sibling `../UniXNU-xring-o1-common/{README.md,AGENTS.md,soc.toml,dts/xring-o1.dtsi}` and `../NativeMaliMetal/README.md`

## Rules

- Never edit `scripts/package.sh`; keep it byte-identical to `UniXNU/templates/package.sh` and express all board configuration via `board.toml`.
- Keep `porting.toml` area statuses (`planned`, `implemented`, `host-verified`, `device-verified`, `not-applicable`) strictly supported by real evidence; never count QEMU smoke runs as hardware verification.
- Never commit OEM firmware binaries, Apple IPSW/binary artifacts, DRM/FairPlay tooling, personal paths, device serial numbers, or credentials.
- Update affected `porting.toml` `findings` or `evidence` whenever modifying tracked device files and verify with `python3 scripts/porting-record.py check --device ../UniXNU-violin`.
