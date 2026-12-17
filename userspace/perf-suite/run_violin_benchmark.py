#!/usr/bin/env python3
"""Host Benchmark Orchestrator & 2/3-Way Comparator for unixnu-violin (iPadOS 27.0.1 + Android 17).

Drives live benchmark sessions over:
  - iPadOS 27.0.1 (`run`): Wi-Fi Dropbear SSH + USB CDC-ACM COM4 (`XRING_PM`/`XRING_PM2`,
    `diag.perf120`, `diag.wave30c`, `diag.wave30e`, `diag.planc`, `diag.top`, `knob.list`,
    optional `--mode bench-opp` toggling `perf120.bench_opp=1` with guaranteed restore to `0`,
    and `--mode fixed-opp` with guaranteed restore)
  - Android 17 (`android`): `adb -s <serial>` pushing AArch64 `android_cpu_mem_bw` +
    `android_gpu_microbench` to `/data/local/tmp/`, collecting `/sys/` CPUfreq/DDR/GPUfreq/
    thermal/battery telemetry, running `--runs 3` median, and always cleaning `/data/local/tmp/`
  - Comparator (`compare`): 2-way (`wave3.0g` vs `wave3.0h`) and 3-way
    (`wave3.0g` vs `wave3.0h` vs `Android 17`) Markdown + JSON reports flagging >2% regressions
    and pixel-regression correctness failures
  - Comprehensive offline `--selftest` using mocked SSH, chunked COM4, and ADB fixtures
    (ZERO real hardware access; works cleanly on both WSL Python and Windows Python)
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any, Protocol

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

DEFAULT_SSH_TARGET = os.environ.get("VIOLIN_SSH_TARGET", "root@<device-ip>")
DEFAULT_SSH_PORT = 2222
DEFAULT_COM_PORT = "COM4"
DEFAULT_ANDROID_SERIAL = os.environ.get("VIOLIN_ANDROID_SERIAL", "")
DEFAULT_ANDROID_BIN_DIR = os.environ.get("VIOLIN_ANDROID_BIN_DIR", "./out/perf-suite/android-bin")
DEFAULT_WIN_ADB = os.environ.get("VIOLIN_ADB_BIN", "adb.exe")
ANDROID_REMOTE_TMP = "/data/local/tmp"
DEFAULT_REGRESSION_THRESHOLD_PCT = 2.0
DEFAULT_FIXED_OPP_KNOBS = ("perf120.scroll_dvfs=0", "perf120.v94_smooth=0")
BENCH_OPP_KNOB = "perf120.bench_opp"

LOWER_IS_BETTER_UNITS = frozenset({
    "ns", "ms", "us", "s", "us/submit", "us/dispatch", "ns/op", "ms/frame",
})
HIGHER_IS_BETTER_UNITS = frozenset({
    "GB/s", "GiB/s", "MB/s", "GFLOPS", "TFLOPS", "Mops/s", "FPS", "score",
})

BENCH_LINE_RE = re.compile(
    r"^(BENCH_[A-Z0-9_]+)\s*:\s*([+-]?\d+(?:\.\d+)?)\s+([^\s(]+)(?:\s*\((.*)\))?\s*$"
)
PIXEL_SUMMARY_RE = re.compile(
    r"^BENCH_PIXEL_REGRESSION\s*:\s*(\d+)/(\d+)\s+(PASS|FAIL)"
)
PIXEL_TEST_RE = re.compile(
    r"^PIXEL_TEST\s+([^\s:]+)\s*:\s*(PASS|FAIL)\s+crc32=([0-9a-fA-F]+)\s+sha256=([0-9a-fA-F]+).*?max_delta=(\d+)"
)
# Matches BOTH live `[XRING_PM] mode=2 cpu=334/557/691/1891 l3=334 gpu=279 ddr=4200(4200/9600) ts=38/36C th=0(iopm=0,cap=100%)`
# and simplified `[XRING_PM] cpu=1891/2813/3149/3504 l3=1536 gpu=960 ddr=8533`.
XRING_PM_RE = re.compile(
    r"\[XRING_PM\].*?cpu=([0-9/]+)\s+l3=(\d+)\s+gpu=(\d+)\s+ddr=(\d+)(?:\((\d+)/(\d+)\))?"
)
XRING_PM_TS_RE = re.compile(r"\[XRING_PM\].*?ts=([0-9/]+)C")
XRING_PM_TH_RE = re.compile(r"\[XRING_PM\].*?th=(\d+)\(iopm=(\d+),cap=(\d+)%\)")
XRING_PM2_BAT_RE = re.compile(
    r"\[XRING_PM2\].*?bat=\(([+-]?\d+)mA,(\d+)mV,(\d+)cC\)"
)
XRING_FC1_HB_RE = re.compile(
    r"\[XRING_FC1_HB\].*?vb=(\d+)\s+ib=([+-]?\d+)\s+bat=(\d+)mV/([+-]?\d+)mA\s+soc=(\d+)%"
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_lower_better(metric: str, unit: str) -> bool:
    u = unit.strip()
    if u in LOWER_IS_BETTER_UNITS:
        return True
    if u in HIGHER_IS_BETTER_UNITS:
        return False
    m_up = metric.upper()
    if any(tok in m_up for tok in ("_LAT_", "DISPATCH", "SUBMIT", "LATENCY")):
        return True
    if m_up == "BENCH_BLUR_3K_6PASS":
        return True
    return False


# ---------------------------------------------------------------------------
# Parsers: BENCH_*, Pixel Regression, COM4 Telemetry, Android Sysfs, Thermal
# ---------------------------------------------------------------------------

def parse_bench_output(text: str) -> dict[str, dict[str, Any]]:
    """Parse `BENCH_<KEY>: <val> <unit> (<detail>)` lines into a structured dict."""
    out: dict[str, dict[str, Any]] = {}
    for raw in text.splitlines():
        ln = raw.strip()
        if not ln or ln.startswith("BENCH_PIXEL_REGRESSION"):
            continue
        m = BENCH_LINE_RE.match(ln)
        if not m:
            continue
        key = m.group(1)
        val = float(m.group(2))
        unit = m.group(3)
        detail = (m.group(4) or "").strip()
        out[key] = {
            "value": val,
            "unit": unit,
            "detail": detail,
            "lower_is_better": is_lower_better(key, unit),
        }
    return out


def parse_sysinfo_lines(text: str) -> dict[str, str]:
    info: dict[str, str] = {}
    for raw in text.splitlines():
        ln = raw.strip()
        for prefix in ("SYSINFO_", "METAL_DEVICE:", "VULKAN_DEVICE:", "PSO_WIDTHS:"):
            if ln.startswith(prefix):
                k, _, v = ln.partition(":")
                info[k.strip()] = v.strip()
                break
    return info


def parse_pixel_regression_output(text: str) -> dict[str, Any]:
    """Parse violin_pixel_regression output (text or JSON)."""
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            doc = json.loads(stripped)
            return {
                "passed": int(doc.get("passed", 0)),
                "total": int(doc.get("total", 0)),
                "all_pass": bool(doc.get("all_pass", False)),
                "tests": doc.get("tests", []),
                "device": doc.get("device", "unknown"),
            }
        except json.JSONDecodeError:
            pass

    tests: list[dict[str, Any]] = []
    passed = 0
    total = 0
    all_pass = False
    for raw in text.splitlines():
        ln = raw.strip()
        mt = PIXEL_TEST_RE.match(ln)
        if mt:
            tests.append({
                "name": mt.group(1),
                "pass": mt.group(2) == "PASS",
                "crc32": mt.group(3),
                "sha256_prefix": mt.group(4),
                "max_channel_delta": int(mt.group(5)),
            })
            continue
        ms = PIXEL_SUMMARY_RE.match(ln)
        if ms:
            passed = int(ms.group(1))
            total = int(ms.group(2))
            all_pass = (ms.group(3) == "PASS") and (passed == total) and (total > 0)

    if total == 0 and tests:
        total = len(tests)
        passed = sum(1 for t in tests if t["pass"])
        all_pass = (passed == total)

    return {
        "passed": passed,
        "total": total,
        "all_pass": all_pass,
        "tests": tests,
    }


def parse_knob_list(line: str) -> dict[str, int]:
    """Parse `[VIOLIN_USB_KCTL] knobs k1=v1 k2=v2 ...` reply into {knob: int_val}."""
    knobs: dict[str, int] = {}
    for m in re.finditer(r"([a-z0-9_]+\.[a-z0-9_]+)=(-?\d+)", line):
        knobs[m.group(1)] = int(m.group(2))
    return knobs


def parse_com_telemetry(stream_text: str, diag_replies: dict[str, str]) -> dict[str, Any]:
    """Parse XRING_PM / XRING_PM2 / XRING_FC1_HB and diag.* lines into structured telemetry."""
    telem: dict[str, Any] = {
        "pm_clocks": None,
        "battery": None,
        "diag": dict(diag_replies),
        "knobs": {},
    }
    combined = stream_text + "\n" + "\n".join(diag_replies.values())
    for ln in combined.splitlines():
        m_pm = XRING_PM_RE.search(ln)
        if m_pm:
            pm_rec: dict[str, Any] = {
                "cpu_mhz": m_pm.group(1),
                "l3_mhz": int(m_pm.group(2)),
                "gpu_mhz": int(m_pm.group(3)),
                "ddr_mbps": int(m_pm.group(4)),
            }
            if m_pm.group(5) is not None and m_pm.group(6) is not None:
                pm_rec["ddr_min_mbps"] = int(m_pm.group(5))
                pm_rec["ddr_max_mbps"] = int(m_pm.group(6))
            m_ts = XRING_PM_TS_RE.search(ln)
            if m_ts:
                pm_rec["soc_temps_c"] = [int(x) for x in m_ts.group(1).split("/") if x.isdigit()]
            m_th = XRING_PM_TH_RE.search(ln)
            if m_th:
                pm_rec["thermal_level"] = int(m_th.group(1))
                pm_rec["iopm_level"] = int(m_th.group(2))
                pm_rec["thermal_cap_pct"] = int(m_th.group(3))
            telem["pm_clocks"] = pm_rec
        m_pm2 = XRING_PM2_BAT_RE.search(ln)
        if m_pm2:
            prev = telem["battery"] or {}
            prev.update({
                "current_ma": int(m_pm2.group(1)),
                "voltage_mv": int(m_pm2.group(2)),
                "temp_c": round(int(m_pm2.group(3)) / 100.0, 2),
                "source": "XRING_PM2",
            })
            telem["battery"] = prev
        m_fc = XRING_FC1_HB_RE.search(ln)
        if m_fc:
            prev = telem["battery"] or {}
            prev.update({
                "vbus_mv": int(m_fc.group(1)),
                "ibus_ma": int(m_fc.group(2)),
                "voltage_mv": int(m_fc.group(3)),
                "current_ma": int(m_fc.group(4)),
                "soc_pct": int(m_fc.group(5)),
                "source": prev.get("source") if prev.get("temp_c") is not None else "XRING_FC1_HB",
            })
            telem["battery"] = prev

    if "knob.list" in diag_replies:
        telem["knobs"] = parse_knob_list(diag_replies["knob.list"])
    return telem


def parse_android_sysfs_telemetry(raw_text: str) -> dict[str, Any]:
    """Parse structured Android /sys/ + getprop telemetry block emitted by android_telemetry_cmd()."""
    telem: dict[str, Any] = {
        "uname": "",
        "android_release": "",
        "fingerprint": "",
        "soc_model": "",
        "hardware": "",
        "cpufreq": {},
        "ddr_devfreq": {},
        "gpu_devfreq": {},
        "thermal_zones_c": {},
        "battery": None,
    }
    batt: dict[str, Any] = {}
    for raw in raw_text.splitlines():
        ln = raw.strip()
        if not ln:
            continue
        if ln.startswith("UNAME="):
            telem["uname"] = ln[len("UNAME="):].strip()
        elif ln.startswith("ANDROID_RELEASE="):
            telem["android_release"] = ln[len("ANDROID_RELEASE="):].strip()
        elif ln.startswith("FINGERPRINT="):
            telem["fingerprint"] = ln[len("FINGERPRINT="):].strip()
        elif ln.startswith("SOC_MODEL="):
            telem["soc_model"] = ln[len("SOC_MODEL="):].strip()
        elif ln.startswith("HARDWARE="):
            telem["hardware"] = ln[len("HARDWARE="):].strip()
        elif ln.startswith("CPUFREQ "):
            m = re.match(r"CPUFREQ\s+(cpu\d+)\s+cur=(\S+)\s+max=(\S+)\s+gov=(\S+)", ln)
            if m:
                cur_khz = int(m.group(2)) if m.group(2).isdigit() else None
                max_khz = int(m.group(3)) if m.group(3).isdigit() else None
                telem["cpufreq"][m.group(1)] = {
                    "cur_mhz": round(cur_khz / 1000.0, 1) if cur_khz is not None else None,
                    "max_mhz": round(max_khz / 1000.0, 1) if max_khz is not None else None,
                    "governor": m.group(4),
                }
        elif ln.startswith("DDR "):
            m = re.match(r"DDR\s+(\S+)\s+cur=(\S+)\s+max=(\S+)\s+gov=(\S+)", ln)
            if m:
                cur_v = int(m.group(2)) if m.group(2).isdigit() else None
                max_v = int(m.group(3)) if m.group(3).isdigit() else None
                telem["ddr_devfreq"][m.group(1)] = {
                    "cur_raw": cur_v,
                    "max_raw": max_v,
                    "governor": m.group(4),
                }
        elif ln.startswith("GPU "):
            m = re.match(r"GPU\s+(\S+)\s+cur=(\S+)\s+max=(\S+)\s+gov=(\S+)", ln)
            if m:
                cur_hz = int(m.group(2)) if m.group(2).isdigit() else None
                max_hz = int(m.group(3)) if m.group(3).isdigit() else None
                telem["gpu_devfreq"][m.group(1)] = {
                    "cur_mhz": round(cur_hz / 1e6, 1) if (cur_hz is not None and cur_hz > 100000) else cur_hz,
                    "max_mhz": round(max_hz / 1e6, 1) if (max_hz is not None and max_hz > 100000) else max_hz,
                    "governor": m.group(4),
                }
        elif ln.startswith("BATT "):
            for k, v in re.findall(r"([a-z_]+)=([+-]?\d+)", ln):
                iv = int(v)
                if k == "temp":
                    batt["temp_c"] = round(iv / 10.0, 2)
                elif k == "voltage_uv":
                    batt["voltage_mv"] = int(round(iv / 1000.0))
                elif k == "current_ua":
                    batt["current_ma"] = int(round(iv / 1000.0))
                elif k == "capacity":
                    batt["soc_pct"] = iv
        elif ln.startswith("THERMAL "):
            m = re.match(r"THERMAL\s+([^=]+)=([+-]?\d+)", ln)
            if m:
                raw_t = int(m.group(2))
                telem["thermal_zones_c"][m.group(1).strip()] = (
                    round(raw_t / 1000.0, 2) if abs(raw_t) > 200 else float(raw_t)
                )
    if batt:
        batt["source"] = "android_sysfs_battery"
        telem["battery"] = batt
    return telem


def classify_thermal_state(
    temp_c: float | None,
    *,
    cold_max_c: float = 34.0,
    warm_max_c: float = 42.0,
) -> dict[str, Any]:
    if temp_c is None:
        return {
            "state": "unknown",
            "temp_c": None,
            "cold_max_c": cold_max_c,
            "warm_max_c": warm_max_c,
        }
    if temp_c <= cold_max_c:
        state = "cold"
    elif temp_c <= warm_max_c:
        state = "warm"
    else:
        state = "hot"
    return {
        "state": state,
        "temp_c": round(float(temp_c), 2),
        "cold_max_c": cold_max_c,
        "warm_max_c": warm_max_c,
    }


def check_thermal_precondition(
    thermal: dict[str, Any],
    require: str = "any",
    allow_hot: bool = False,
) -> tuple[bool, str]:
    state = thermal.get("state", "unknown")
    temp_c = thermal.get("temp_c")
    req = require.strip().lower()
    if req == "cold":
        if state == "cold":
            return True, f"PASS cold precondition ({temp_c} C)"
        return False, f"FAIL thermal precondition: required cold (<= {thermal['cold_max_c']} C), got {state} ({temp_c} C)"
    if req == "warm":
        if state in ("cold", "warm"):
            return True, f"PASS warm/cold precondition ({state}, {temp_c} C)"
        return False, f"FAIL thermal precondition: required <= warm (<= {thermal['warm_max_c']} C), got {state} ({temp_c} C)"
    if state == "hot" and not allow_hot:
        return False, f"WARN/BLOCK hot thermal state ({temp_c} C > {thermal['warm_max_c']} C); cool tablet or pass --allow-hot"
    return True, f"PASS thermal check ({state}, {temp_c} C)"


def aggregate_metric_runs(run_maps: list[dict[str, dict[str, Any]]]) -> dict[str, dict[str, Any]]:
    """Aggregate N runs per metric into exact median, min, max, mean, rsd_pct, and raw samples."""
    all_keys: list[str] = []
    seen: set[str] = set()
    for rm in run_maps:
        for k in rm:
            if k not in seen:
                seen.add(k)
                all_keys.append(k)

    agg: dict[str, dict[str, Any]] = {}
    for k in all_keys:
        vals: list[float] = []
        unit = ""
        lower_better = False
        details: list[str] = []
        for rm in run_maps:
            if k in rm:
                vals.append(float(rm[k]["value"]))
                unit = str(rm[k]["unit"])
                lower_better = bool(rm[k]["lower_is_better"])
                details.append(str(rm[k].get("detail", "")))
        if not vals:
            continue
        med = float(statistics.median(vals))
        mean_v = float(statistics.fmean(vals))
        stdev = float(statistics.stdev(vals)) if len(vals) >= 2 else 0.0
        rsd_pct = (stdev / abs(mean_v) * 100.0) if mean_v != 0.0 else 0.0
        agg[k] = {
            "median": round(med, 4),
            "min": round(min(vals), 4),
            "max": round(max(vals), 4),
            "mean": round(mean_v, 4),
            "rsd_pct": round(rsd_pct, 2),
            "runs": len(vals),
            "samples": [round(v, 4) for v in vals],
            "unit": unit,
            "lower_is_better": lower_better,
            "last_detail": details[-1] if details else "",
        }
    return agg


# ---------------------------------------------------------------------------
# Transports (Protocol-based for Clean Live + 100% Mocked Offline Selftest)
# ---------------------------------------------------------------------------

@dataclass
class ExecResult:
    returncode: int
    stdout: str
    stderr: str


class SshTransport(Protocol):
    def run(self, remote_cmd: str, timeout_sec: int = 180) -> ExecResult: ...


class ComTransport(Protocol):
    def sample_stream(self, duration_sec: float = 1.5) -> str: ...
    def query(self, cmd: str, expected_prefix: str = "", timeout_sec: float = 2.0) -> str: ...
    def close(self) -> None: ...


class AdbTransport(Protocol):
    def push(self, local_path: str, remote_path: str, timeout_sec: int = 60) -> ExecResult: ...
    def shell(self, cmd: str, timeout_sec: int = 300) -> ExecResult: ...


class SubprocessSshTransport:
    """Real Dropbear SSH transport (never instantiated during --selftest)."""

    def __init__(self, target: str, port: int = DEFAULT_SSH_PORT, key_path: str | None = None):
        self.target = target
        self.port = port
        self.key_path = key_path

    def run(self, remote_cmd: str, timeout_sec: int = 180) -> ExecResult:
        cmd = [
            "ssh",
            "-p", str(self.port),
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=8",
            "-o", "StrictHostKeyChecking=no",
        ]
        if self.key_path:
            cmd += ["-i", self.key_path, "-o", "IdentitiesOnly=yes"]
        cmd += [self.target, remote_cmd]
        p = subprocess.run(
            cmd, text=True, encoding="utf-8", errors="replace",
            capture_output=True, timeout=timeout_sec,
        )
        return ExecResult(returncode=p.returncode, stdout=p.stdout, stderr=p.stderr)


def resolve_adb_executable(explicit: str | None = None) -> str:
    if explicit:
        return explicit
    if sys.platform == "win32" and Path(DEFAULT_WIN_ADB).is_file():
        return DEFAULT_WIN_ADB
    found = shutil.which("adb")
    return found or (DEFAULT_WIN_ADB if sys.platform == "win32" else "adb")


class SubprocessAdbTransport:
    """Real Android ADB transport (never instantiated during --selftest)."""

    def __init__(self, serial: str = DEFAULT_ANDROID_SERIAL, adb_path: str | None = None):
        self.serial = serial
        self.adb = resolve_adb_executable(adb_path)

    def push(self, local_path: str, remote_path: str, timeout_sec: int = 60) -> ExecResult:
        cmd = [self.adb, "-s", self.serial, "push", str(local_path), remote_path]
        p = subprocess.run(
            cmd, text=True, encoding="utf-8", errors="replace",
            capture_output=True, timeout=timeout_sec,
        )
        return ExecResult(returncode=p.returncode, stdout=p.stdout, stderr=p.stderr)

    def shell(self, cmd: str, timeout_sec: int = 300) -> ExecResult:
        full_cmd = [self.adb, "-s", self.serial, "shell", cmd]
        p = subprocess.run(
            full_cmd, text=True, encoding="utf-8", errors="replace",
            capture_output=True, timeout=timeout_sec,
        )
        return ExecResult(returncode=p.returncode, stdout=p.stdout, stderr=p.stderr)


@contextmanager
def com_yield_lock(enabled: bool = True):
    """Hold %TEMP%\\violin-com-yield.lock around live COM4 sessions (matching flash_and_verify_wave2.py)."""
    if not enabled:
        yield
        return
    lock_path = Path(tempfile.gettempdir()) / "violin-com-yield.lock"
    lock_path.write_text(
        f"pid={os.getpid()} utc={utc_now_iso()} script=run_violin_benchmark.py\n",
        encoding="utf-8",
    )
    time.sleep(0.5)
    try:
        yield
    finally:
        try:
            if lock_path.exists():
                lock_path.unlink()
        except OSError:
            pass


class LiveComTransport:
    """Live USB CDC-ACM COM4 transport with newline-framed multi-chunk query reading.

    Fixes partial 512-byte USB Bulk packet truncation (e.g. `knob.list` spanning >1 packet)
    by ONLY accepting complete `\\n`-terminated lines (or idle-bounded drains when no prefix
    is requested), while preserving ambient `[XRING_PM]` / `[XRING_PM2]` / `[XRING_FC1_HB]`
    lines received during queries for `capture_com_snapshot()`.
    """

    def __init__(self, port: str, *, serial_obj: Any = None):
        self.port = port
        self._ser: Any = serial_obj
        self._ambient_lines: list[str] = []
        if serial_obj is not None or port.lower() == "none":
            return
        try:
            import serial  # type: ignore
            self._ser = serial.Serial(port, baudrate=115200, timeout=0.08)
        except Exception:
            root = Path(__file__).resolve().parents[2]
            host_dir = root / "source/UniXNU-usb-mirror/host"
            if str(host_dir) not in sys.path:
                sys.path.insert(0, str(host_dir))
            import violin_live_log  # type: ignore
            self._ser = violin_live_log.Win32Serial(port, read_timeout_ms=80)

    def _read_chunk(self) -> bytes:
        if self._ser is None:
            return b""
        data = self._ser.read(8192)
        return bytes(data) if isinstance(data, (bytes, bytearray)) else b""

    def _record_ambient(self, line: str) -> None:
        if not line:
            return
        self._ambient_lines.append(line)
        if len(self._ambient_lines) > 400:
            self._ambient_lines = self._ambient_lines[-400:]

    def pop_ambient(self) -> str:
        if not self._ambient_lines:
            return ""
        out = "\n".join(self._ambient_lines) + "\n"
        self._ambient_lines.clear()
        return out

    def sample_stream(self, duration_sec: float = 1.5) -> str:
        if self._ser is None:
            return ""
        buf = bytearray()
        deadline = time.monotonic() + max(0.02, duration_sec)
        while True:
            chunk = self._read_chunk()
            if chunk:
                buf.extend(chunk)
            elif time.monotonic() >= deadline:
                break
            else:
                time.sleep(0.015)
            if time.monotonic() >= deadline:
                break
        return buf.decode("utf-8", errors="replace")

    def query(
        self,
        cmd: str,
        expected_prefix: str = "",
        timeout_sec: float = 2.5,
        *,
        idle_sec: float = 0.15,
        drain_sec: float = 0.06,
    ) -> str:
        if self._ser is None:
            return ""
        # Drain any stale buffered bytes and preserve ambient heartbeats
        if drain_sec > 0.0:
            drained = self.sample_stream(drain_sec)
            for ln in drained.splitlines():
                s = ln.strip()
                if s:
                    self._record_ambient(s)

        payload = (cmd.strip() + "\n").encode("utf-8")
        self._ser.write(payload)

        acc = bytearray()
        complete_lines: list[str] = []
        deadline = time.monotonic() + timeout_sec
        last_rx = 0.0

        while time.monotonic() < deadline:
            chunk = self._read_chunk()
            if chunk:
                acc.extend(chunk)
                last_rx = time.monotonic()
                # Process ONLY newline-terminated lines so multi-chunk USB packets (e.g. >512 B knob.list)
                # are NEVER truncated mid-line!
                while b"\n" in acc:
                    nl_idx = acc.index(b"\n")
                    raw_line = bytes(acc[:nl_idx])
                    del acc[: nl_idx + 1]
                    s = raw_line.decode("utf-8", errors="replace").strip()
                    if not s:
                        continue
                    if expected_prefix:
                        if expected_prefix in s or "[VIOLIN_USB_KCTL] ERR" in s:
                            return s
                        self._record_ambient(s)
                    else:
                        complete_lines.append(s)
            else:
                if not expected_prefix and complete_lines and last_rx > 0.0:
                    if (time.monotonic() - last_rx) >= idle_sec:
                        return "\n".join(complete_lines)
                time.sleep(0.015)

        # Timeout fallback: check any remaining partial buffer (only after full timeout)
        tail = acc.decode("utf-8", errors="replace").strip()
        if tail:
            if expected_prefix and (expected_prefix in tail or "[VIOLIN_USB_KCTL] ERR" in tail):
                return tail
            complete_lines.append(tail)
        return "\n".join(complete_lines) if not expected_prefix else (complete_lines[-1] if complete_lines else "")

    def close(self) -> None:
        if self._ser is not None:
            try:
                self._ser.close()
            except Exception:
                pass
            self._ser = None


class NullComTransport:
    """No-op COM transport when --com-port none is passed."""

    def sample_stream(self, duration_sec: float = 1.5) -> str:
        _ = duration_sec
        return ""

    def query(self, cmd: str, expected_prefix: str = "", timeout_sec: float = 2.0) -> str:
        _ = (cmd, expected_prefix, timeout_sec)
        return ""

    def close(self) -> None:
        pass


# ---------------------------------------------------------------------------
# Core iPadOS Benchmark Runner
# ---------------------------------------------------------------------------

COM_DIAG_QUERIES = (
    ("knob.list", "[VIOLIN_USB_KCTL] knobs"),
    ("diag.perf120", "[VIOLIN_PERF120]"),
    ("diag.wave30c", "[VIOLIN_WAVE30C]"),
    ("diag.wave30e", "[VIOLIN_WAVE30E]"),
    ("diag.planc", "[VIOLIN_USB_KCTL] planc"),
    ("diag.top", "[VIOLIN_USB_KCTL] top"),
)


def _has_complete_pm_thermal(telem: dict[str, Any]) -> bool:
    has_pm = telem.get("pm_clocks") is not None
    has_temp = (telem.get("battery") or {}).get("temp_c") is not None
    return has_pm and has_temp


def capture_com_snapshot(
    com: ComTransport,
    stream_sec: float = 1.5,
    *,
    pm_wait_sec: float = 12.5,
    poll_step_sec: float = 0.5,
) -> dict[str, Any]:
    """Capture COM4 diag replies + reliably await `[XRING_PM]` & `[XRING_PM2]` thermal/clock lines."""
    stream_parts: list[str] = []
    if stream_sec > 0.0:
        stream_parts.append(com.sample_stream(stream_sec))
    else:
        # Still do a single zero-wait sample for mocks that return canned stream lines
        stream_parts.append(com.sample_stream(0.0))

    replies: dict[str, str] = {}
    for cmd, prefix in COM_DIAG_QUERIES:
        replies[cmd] = com.query(cmd, expected_prefix=prefix, timeout_sec=2.5)

    # Probe wave3.0h diag if PM v9.5 / bench_opp knobs are advertised
    parsed_knobs = parse_knob_list(replies.get("knob.list", ""))
    if "perf120.v95_ddr" in parsed_knobs or BENCH_OPP_KNOB in parsed_knobs:
        w3h = com.query("diag.wave30h", expected_prefix="[VIOLIN_WAVE30H]", timeout_sec=1.5)
        if w3h and "ERR" not in w3h:
            replies["diag.wave30h"] = w3h

    pop_amb = getattr(com, "pop_ambient", None)
    if callable(pop_amb):
        amb = pop_amb()
        if amb:
            stream_parts.append(amb)

    stream_txt = "\n".join(p for p in stream_parts if p)
    telem = parse_com_telemetry(stream_txt, replies)

    # If `[XRING_PM]` or `[XRING_PM2]` battery temp wasn't caught in the initial window
    # (periodic heartbeats emit every ~10s), wait up to `pm_wait_sec` and return as soon as both arrive.
    waited = 0.0
    if not _has_complete_pm_thermal(telem) and pm_wait_sec > 0.0 and not isinstance(com, NullComTransport):
        t0 = time.monotonic()
        deadline = t0 + pm_wait_sec
        step = max(0.05, min(poll_step_sec, pm_wait_sec))
        while time.monotonic() < deadline:
            rem = deadline - time.monotonic()
            chunk_txt = com.sample_stream(min(step, max(0.02, rem)))
            if chunk_txt:
                stream_parts.append(chunk_txt)
                stream_txt = "\n".join(p for p in stream_parts if p)
                telem = parse_com_telemetry(stream_txt, replies)
                if _has_complete_pm_thermal(telem):
                    break
            elif step <= 0.05:
                time.sleep(0.01)
        waited = round(time.monotonic() - t0, 2)

    telem["pm_complete"] = _has_complete_pm_thermal(telem)
    telem["pm_wait_elapsed_sec"] = waited
    telem["raw_stream_tail"] = stream_txt[-2000:]
    return telem


def parse_knob_overrides(items: list[str]) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    for item in items:
        s = item.strip()
        if not s:
            continue
        if "=" not in s:
            raise ValueError(f"Invalid knob override (expected key=int): {s!r}")
        k, v = s.split("=", 1)
        out.append((k.strip(), int(v.strip())))
    return out


def execute_benchmark_suite(
    *,
    ssh: SshTransport,
    com: ComTransport,
    out_dir: Path,
    label: str,
    runs: int = 3,
    modes: list[str] | None = None,
    fixed_opp_knobs: list[str] | None = None,
    require_thermal: str = "any",
    allow_hot: bool = False,
    quick: bool = False,
    golden_path: str | None = None,
    skip_pixel: bool = False,
    stream_sec: float = 1.5,
    pm_wait_sec: float = 12.5,
) -> dict[str, Any]:
    """Run full iPadOS benchmark suite across requested modes, aggregate medians, save JSON & MD."""
    if runs < 1:
        raise ValueError("runs must be >= 1")
    active_modes = modes or ["dynamic"]
    out_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = out_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    # 1. Pre-run COM4 telemetry & thermal precondition check
    telem_before = capture_com_snapshot(com, stream_sec=stream_sec, pm_wait_sec=pm_wait_sec)
    temp_before = (telem_before.get("battery") or {}).get("temp_c")
    thermal_before = classify_thermal_state(temp_before)
    th_ok, th_msg = check_thermal_precondition(thermal_before, require=require_thermal, allow_hot=allow_hot)
    if not th_ok:
        raise RuntimeError(th_msg)

    # 2. System info via SSH (vsh-compatible)
    uname_res = ssh.run("uname -a", timeout_sec=30)
    sys_uname = uname_res.stdout.strip() if uname_res.returncode == 0 else "unavailable"

    cpu_flags = " --quick" if quick else ""
    gpu_flags = " --quick" if quick else ""
    fixed_overrides = parse_knob_overrides(
        fixed_opp_knobs if fixed_opp_knobs is not None else list(DEFAULT_FIXED_OPP_KNOBS)
    )
    baseline_knobs = dict(telem_before.get("knobs", {}))

    modes_out: dict[str, Any] = {}
    sysinfo_merged: dict[str, str] = {}

    for mode in active_modes:
        applied_restore: list[tuple[str, int]] = []
        bench_opp_available = BENCH_OPP_KNOB in baseline_knobs
        bench_opp_applied = False

        if mode == "fixed-opp":
            for k, new_val in fixed_overrides:
                orig_val = baseline_knobs.get(k)
                com.query(f"knob.set {k}={new_val}", expected_prefix="[VIOLIN_USB_KCTL]", timeout_sec=2.0)
                if orig_val is not None:
                    applied_restore.append((k, orig_val))
        elif mode == "bench-opp":
            if bench_opp_available:
                com.query(f"knob.set {BENCH_OPP_KNOB}=1", expected_prefix="[VIOLIN_USB_KCTL]", timeout_sec=2.0)
                bench_opp_applied = True
                # Always restore perf120.bench_opp=0 in finally (never leave bench OPP latched!)
                applied_restore.append((BENCH_OPP_KNOB, 0))

        try:
            cpu_runs: list[dict[str, dict[str, Any]]] = []
            gpu_runs: list[dict[str, dict[str, Any]]] = []
            errors: list[str] = []

            for r in range(1, runs + 1):
                c_res = ssh.run(f"/usr/libexec/violin_cpu_mem_bw{cpu_flags}", timeout_sec=300)
                (raw_dir / f"{mode}-cpu-run{r}.txt").write_text(
                    c_res.stdout + ("\n--- STDERR ---\n" + c_res.stderr if c_res.stderr else ""),
                    encoding="utf-8",
                )
                if c_res.returncode != 0:
                    errors.append(f"{mode} cpu run {r} rc={c_res.returncode}: {c_res.stderr.strip()}")
                else:
                    cpu_runs.append(parse_bench_output(c_res.stdout))
                    sysinfo_merged.update(parse_sysinfo_lines(c_res.stdout))

                g_res = ssh.run(f"/usr/libexec/violin_gpu_microbench{gpu_flags}", timeout_sec=300)
                (raw_dir / f"{mode}-gpu-run{r}.txt").write_text(
                    g_res.stdout + ("\n--- STDERR ---\n" + g_res.stderr if g_res.stderr else ""),
                    encoding="utf-8",
                )
                if g_res.returncode != 0:
                    errors.append(f"{mode} gpu run {r} rc={g_res.returncode}: {g_res.stderr.strip()}")
                else:
                    gpu_runs.append(parse_bench_output(g_res.stdout))
                    sysinfo_merged.update(parse_sysinfo_lines(g_res.stdout))

            combined_runs: list[dict[str, dict[str, Any]]] = []
            max_len = max(len(cpu_runs), len(gpu_runs))
            for idx in range(max_len):
                merged: dict[str, dict[str, Any]] = {}
                if idx < len(cpu_runs):
                    merged.update(cpu_runs[idx])
                if idx < len(gpu_runs):
                    merged.update(gpu_runs[idx])
                combined_runs.append(merged)

            mode_telem = capture_com_snapshot(
                com, stream_sec=min(stream_sec, 0.5), pm_wait_sec=min(pm_wait_sec, 6.0)
            )
            mode_entry: dict[str, Any] = {
                "runs_requested": runs,
                "cpu_runs_ok": len(cpu_runs),
                "gpu_runs_ok": len(gpu_runs),
                "errors": errors,
                "metrics": aggregate_metric_runs(combined_runs),
                "com_telemetry": mode_telem,
            }
            if mode == "bench-opp":
                mode_entry["bench_opp_available"] = bench_opp_available
                mode_entry["bench_opp_applied"] = bench_opp_applied
            modes_out[mode] = mode_entry
        finally:
            if applied_restore:
                for k, orig_val in applied_restore:
                    com.query(f"knob.set {k}={orig_val}", expected_prefix="[VIOLIN_USB_KCTL]", timeout_sec=2.0)

    # 3. Pixel regression correctness gate
    pixel_result: dict[str, Any] | None = None
    if not skip_pixel:
        px_cmd = "/usr/libexec/violin_pixel_regression"
        if golden_path:
            px_cmd += f" --compare-golden {golden_path}"
        px_res = ssh.run(px_cmd, timeout_sec=180)
        (raw_dir / "pixel-regression.txt").write_text(
            px_res.stdout + ("\n--- STDERR ---\n" + px_res.stderr if px_res.stderr else ""),
            encoding="utf-8",
        )
        pixel_result = parse_pixel_regression_output(px_res.stdout)
        pixel_result["returncode"] = px_res.returncode
        if px_res.returncode != 0:
            pixel_result["all_pass"] = False

    # 4. Post-run COM4 thermal & PM snapshot (awaits fresh [XRING_PM]/[XRING_PM2] heartbeat)
    telem_after = capture_com_snapshot(com, stream_sec=stream_sec, pm_wait_sec=pm_wait_sec)
    temp_after = (telem_after.get("battery") or {}).get("temp_c")
    thermal_after = classify_thermal_state(temp_after)
    thermal_delta = (
        round(temp_after - temp_before, 2)
        if (temp_before is not None and temp_after is not None)
        else None
    )

    report = {
        "schema": "violin-perf-suite-v1",
        "platform": "ipados27",
        "label": label,
        "timestamp_utc": utc_now_iso(),
        "uname": sys_uname,
        "sysinfo": sysinfo_merged,
        "runs": runs,
        "quick": quick,
        "thermal": {
            "before": thermal_before,
            "after": thermal_after,
            "delta_c": thermal_delta,
            "precondition": th_msg,
        },
        "telemetry_before": telem_before,
        "telemetry_after": telem_after,
        "modes": modes_out,
        "pixel_regression": pixel_result,
    }

    (out_dir / "benchmark-result.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )
    (out_dir / "summary.md").write_text(render_run_summary_md(report), encoding="utf-8")
    return report


# ---------------------------------------------------------------------------
# Android 17 ADB Benchmark Runner
# ---------------------------------------------------------------------------

ANDROID_TELEMETRY_SHELL_CMD = (
    'echo "UNAME=$(uname -a)"; '
    'echo "ANDROID_RELEASE=$(getprop ro.build.version.release)"; '
    'echo "FINGERPRINT=$(getprop ro.build.fingerprint)"; '
    'echo "SOC_MODEL=$(getprop ro.soc.model)"; '
    'echo "HARDWARE=$(getprop ro.hardware)"; '
    'for c in /sys/devices/system/cpu/cpu[0-9]*; do '
    '  n=$(basename "$c"); '
    '  [ -r "$c/cpufreq/scaling_cur_freq" ] || continue; '
    '  echo "CPUFREQ $n cur=$(cat "$c/cpufreq/scaling_cur_freq" 2>/dev/null || echo na) '
    'max=$(cat "$c/cpufreq/scaling_max_freq" 2>/dev/null || echo na) '
    'gov=$(cat "$c/cpufreq/scaling_governor" 2>/dev/null || echo na)"; '
    'done; '
    'for d in /sys/class/devfreq/*; do '
    '  [ -d "$d" ] || continue; b=$(basename "$d"); '
    '  cf=$(cat "$d/cur_freq" 2>/dev/null || echo na); '
    '  mf=$(cat "$d/max_freq" 2>/dev/null || echo na); '
    '  gv=$(cat "$d/governor" 2>/dev/null || echo na); '
    '  case "$b" in '
    '    *ddr*|*DDR*|*dram*|*bus*) echo "DDR $b cur=$cf max=$mf gov=$gv" ;; '
    '    *gpu*|*GPU*|*mali*|*g925*) echo "GPU $b cur=$cf max=$mf gov=$gv" ;; '
    '  esac; '
    'done; '
    'for m in /sys/class/misc/mali0/device/devfreq/*; do '
    '  [ -d "$m" ] || continue; b=$(basename "$m"); '
    '  echo "GPU $b cur=$(cat "$m/cur_freq" 2>/dev/null || echo na) '
    'max=$(cat "$m/max_freq" 2>/dev/null || echo na) gov=$(cat "$m/governor" 2>/dev/null || echo na)"; '
    'done; '
    'bp=/sys/class/power_supply/battery; '
    'if [ -d "$bp" ]; then '
    '  echo "BATT temp=$(cat $bp/temp 2>/dev/null || echo 0) '
    'voltage_uv=$(cat $bp/voltage_now 2>/dev/null || echo 0) '
    'current_ua=$(cat $bp/current_now 2>/dev/null || echo 0) '
    'capacity=$(cat $bp/capacity 2>/dev/null || echo 0)"; '
    'fi; '
    'for tz in /sys/class/thermal/thermal_zone*; do '
    '  [ -r "$tz/type" ] && [ -r "$tz/temp" ] || continue; '
    '  echo "THERMAL $(cat "$tz/type" 2>/dev/null)=$(cat "$tz/temp" 2>/dev/null)"; '
    'done'
)


def _stage_wsl_binary_if_needed(bin_path: str, tmp_dir: Path) -> str:
    """On Windows host, copy WSL `/opt/...` binary to a local temp file so adb.exe can push it."""
    if sys.platform == "win32" and bin_path.startswith("/") and not Path(bin_path).is_file():
        staged = tmp_dir / Path(bin_path).name
        p = subprocess.run(
            ["wsl.exe", "-d", "Ubuntu", "--", "cat", bin_path],
            capture_output=True, timeout=30,
        )
        if p.returncode != 0 or not p.stdout:
            raise FileNotFoundError(f"Cannot fetch WSL binary {bin_path}: {p.stderr.decode('utf-8', 'replace')}")
        staged.write_bytes(p.stdout)
        return str(staged)
    return bin_path


def execute_android_benchmark_suite(
    *,
    adb: AdbTransport,
    out_dir: Path,
    label: str = "android17",
    bin_dir: str = DEFAULT_ANDROID_BIN_DIR,
    cpu_bin: str | None = None,
    gpu_bin: str | None = None,
    runs: int = 3,
    mode_name: str = "dynamic",
    require_thermal: str = "any",
    allow_hot: bool = False,
    quick: bool = False,
    skip_cpu: bool = False,
    skip_gpu: bool = False,
) -> dict[str, Any]:
    """Push Android AArch64 CPU+GPU binaries via ADB, capture /sys/ telemetry, run medians, and clean up."""
    if runs < 1:
        raise ValueError("runs must be >= 1")
    out_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = out_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    # 1. Pre-run Android /sys/ telemetry & thermal precondition check
    pre_res = adb.shell(ANDROID_TELEMETRY_SHELL_CMD, timeout_sec=30)
    (raw_dir / "android-telemetry-before.txt").write_text(pre_res.stdout, encoding="utf-8")
    telem_before = parse_android_sysfs_telemetry(pre_res.stdout)
    temp_before = (telem_before.get("battery") or {}).get("temp_c")
    thermal_before = classify_thermal_state(temp_before)
    th_ok, th_msg = check_thermal_precondition(thermal_before, require=require_thermal, allow_hot=allow_hot)
    if not th_ok:
        raise RuntimeError(th_msg)

    bin_base = bin_dir.rstrip("/\\")
    cpu_src = cpu_bin or f"{bin_base}/android_cpu_mem_bw"
    gpu_src = gpu_bin or f"{bin_base}/android_gpu_microbench"
    remote_cpu = f"{ANDROID_REMOTE_TMP}/android_cpu_mem_bw"
    remote_gpu = f"{ANDROID_REMOTE_TMP}/android_gpu_microbench"

    pushed_remotes: list[str] = []
    cpu_runs: list[dict[str, dict[str, Any]]] = []
    gpu_runs: list[dict[str, dict[str, Any]]] = []
    errors: list[str] = []
    sysinfo_merged: dict[str, str] = {}

    cpu_flags = " --quick" if quick else ""
    gpu_flags = " --quick" if quick else ""

    with tempfile.TemporaryDirectory(prefix="violin-adb-stage-") as stage_td:
        stage_p = Path(stage_td)
        try:
            if not skip_cpu:
                local_cpu = _stage_wsl_binary_if_needed(cpu_src, stage_p)
                pr = adb.push(local_cpu, remote_cpu, timeout_sec=60)
                if pr.returncode != 0:
                    raise RuntimeError(f"adb push {local_cpu} failed: {pr.stderr.strip()}")
                pushed_remotes.append(remote_cpu)
            if not skip_gpu:
                local_gpu = _stage_wsl_binary_if_needed(gpu_src, stage_p)
                pr = adb.push(local_gpu, remote_gpu, timeout_sec=60)
                if pr.returncode != 0:
                    raise RuntimeError(f"adb push {local_gpu} failed: {pr.stderr.strip()}")
                pushed_remotes.append(remote_gpu)

            if pushed_remotes:
                chmod_cmd = "chmod 755 " + " ".join(pushed_remotes)
                cr = adb.shell(chmod_cmd, timeout_sec=15)
                if cr.returncode != 0:
                    raise RuntimeError(f"chmod 755 failed: {cr.stderr.strip()}")

            for r in range(1, runs + 1):
                if not skip_cpu:
                    c_res = adb.shell(f"{remote_cpu}{cpu_flags}", timeout_sec=300)
                    (raw_dir / f"{mode_name}-cpu-run{r}.txt").write_text(
                        c_res.stdout + ("\n--- STDERR ---\n" + c_res.stderr if c_res.stderr else ""),
                        encoding="utf-8",
                    )
                    if c_res.returncode != 0:
                        errors.append(f"android cpu run {r} rc={c_res.returncode}: {c_res.stderr.strip()}")
                    else:
                        cpu_runs.append(parse_bench_output(c_res.stdout))
                        sysinfo_merged.update(parse_sysinfo_lines(c_res.stdout))

                if not skip_gpu:
                    g_res = adb.shell(f"{remote_gpu}{gpu_flags}", timeout_sec=300)
                    (raw_dir / f"{mode_name}-gpu-run{r}.txt").write_text(
                        g_res.stdout + ("\n--- STDERR ---\n" + g_res.stderr if g_res.stderr else ""),
                        encoding="utf-8",
                    )
                    if g_res.returncode != 0:
                        errors.append(f"android gpu run {r} rc={g_res.returncode}: {g_res.stderr.strip()}")
                    else:
                        gpu_runs.append(parse_bench_output(g_res.stdout))
                        sysinfo_merged.update(parse_sysinfo_lines(g_res.stdout))
        finally:
            # ALWAYS clean /data/local/tmp/ benchmark binaries!
            cleanup_targets = [remote_cpu, remote_gpu]
            adb.shell("rm -f " + " ".join(cleanup_targets), timeout_sec=15)

    combined_runs: list[dict[str, dict[str, Any]]] = []
    max_len = max(len(cpu_runs), len(gpu_runs), 0)
    for idx in range(max_len):
        merged: dict[str, dict[str, Any]] = {}
        if idx < len(cpu_runs):
            merged.update(cpu_runs[idx])
        if idx < len(gpu_runs):
            merged.update(gpu_runs[idx])
        combined_runs.append(merged)

    # 2. Post-run Android /sys/ telemetry & thermal delta
    post_res = adb.shell(ANDROID_TELEMETRY_SHELL_CMD, timeout_sec=30)
    (raw_dir / "android-telemetry-after.txt").write_text(post_res.stdout, encoding="utf-8")
    telem_after = parse_android_sysfs_telemetry(post_res.stdout)
    temp_after = (telem_after.get("battery") or {}).get("temp_c")
    thermal_after = classify_thermal_state(temp_after)
    thermal_delta = (
        round(temp_after - temp_before, 2)
        if (temp_before is not None and temp_after is not None)
        else None
    )

    report = {
        "schema": "violin-perf-suite-v1",
        "platform": "android17",
        "label": label,
        "timestamp_utc": utc_now_iso(),
        "uname": telem_before.get("uname") or "android-aarch64",
        "sysinfo": sysinfo_merged,
        "runs": runs,
        "quick": quick,
        "thermal": {
            "before": thermal_before,
            "after": thermal_after,
            "delta_c": thermal_delta,
            "precondition": th_msg,
        },
        "telemetry_before": telem_before,
        "telemetry_after": telem_after,
        "modes": {
            mode_name: {
                "runs_requested": runs,
                "cpu_runs_ok": len(cpu_runs),
                "gpu_runs_ok": len(gpu_runs),
                "errors": errors,
                "metrics": aggregate_metric_runs(combined_runs),
                "android_telemetry": telem_after,
            }
        },
        "pixel_regression": None,
    }

    (out_dir / "benchmark-result.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )
    (out_dir / "summary.md").write_text(render_run_summary_md(report), encoding="utf-8")
    return report


def render_run_summary_md(report: dict[str, Any]) -> str:
    plat = report.get("platform", "ipados27")
    lines = [
        f"# Violin Benchmark Summary — `{report['label']}` (`{plat}`)",
        "",
        f"- **Timestamp (UTC)**: `{report['timestamp_utc']}`",
        f"- **Runs / Mode**: `{report['runs']}` (median aggregated)",
        f"- **Thermal**: before=`{report['thermal']['before']['state']}` ({report['thermal']['before']['temp_c']} C), "
        f"after=`{report['thermal']['after']['state']}` ({report['thermal']['after']['temp_c']} C), "
        f"delta=`{report['thermal']['delta_c']} C` ({report['thermal']['precondition']})",
    ]
    px = report.get("pixel_regression")
    if px is not None:
        lines.append(
            f"- **Pixel Regression Gate**: `{'PASS' if px.get('all_pass') else 'FAIL'}` "
            f"(`{px.get('passed', 0)}/{px.get('total', 0)}`)"
        )
    else:
        lines.append("- **Pixel Regression Gate**: `N/A (not run)`")
    lines.append("")

    for mode, mdata in report.get("modes", {}).items():
        lines.append(f"## Mode: `{mode}`")
        lines.append("")
        lines.append("| Metric | Median | Min | Max | RSD% | Unit |")
        lines.append("| --- | ---: | ---: | ---: | ---: | --- |")
        for k, mv in mdata.get("metrics", {}).items():
            lines.append(
                f"| `{k}` | {mv['median']:.2f} | {mv['min']:.2f} | {mv['max']:.2f} | {mv['rsd_pct']:.2f}% | {mv['unit']} |"
            )
        lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 2-Way & 3-Way Comparator (Flags >2% Regressions & Pixel Gate Failures)
# ---------------------------------------------------------------------------

def _extract_mode_metrics(report: dict[str, Any], mode: str, *, fallback_first: bool = False) -> dict[str, Any]:
    modes = report.get("modes", {}) or {}
    if mode in modes:
        return (modes[mode] or {}).get("metrics", {}) or {}
    if fallback_first and modes:
        first_mode = next(iter(modes.values()))
        return (first_mode or {}).get("metrics", {}) or {}
    return {}


def compare_benchmark_reports(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    reference: dict[str, Any] | None = None,
    mode: str = "dynamic",
    ref_mode: str | None = None,
    threshold_pct: float = DEFAULT_REGRESSION_THRESHOLD_PCT,
) -> dict[str, Any]:
    """Compare 2 reports (before vs after) or 3 reports (before vs after vs reference e.g. Android 17)."""
    b_metrics = _extract_mode_metrics(before, mode)
    a_metrics = _extract_mode_metrics(after, mode)
    r_metrics = (
        _extract_mode_metrics(reference, ref_mode or mode, fallback_first=True)
        if reference is not None
        else {}
    )

    ordered_keys = list(b_metrics.keys())
    for k in a_metrics.keys():
        if k not in ordered_keys:
            ordered_keys.append(k)
    for k in r_metrics.keys():
        if k not in ordered_keys:
            ordered_keys.append(k)

    rows: list[dict[str, Any]] = []
    regressions: list[str] = []
    improvements: list[str] = []

    for k in ordered_keys:
        bm = b_metrics.get(k)
        am = a_metrics.get(k)
        rm = r_metrics.get(k) if reference is not None else None
        sample_m = am or bm or rm
        assert sample_m is not None
        unit = str(sample_m.get("unit", ""))
        lower_better = bool(sample_m.get("lower_is_better", is_lower_better(k, unit)))

        ref_val = float(rm["median"]) if rm is not None else None

        if bm is None or am is None:
            vs_ref_pct: float | None = None
            if am is not None and ref_val is not None and ref_val > 0.0 and float(am["median"]) > 0.0:
                av = float(am["median"])
                vs_ref_pct = round(((ref_val / av) if lower_better else (av / ref_val)) * 100.0, 2)
            row: dict[str, Any] = {
                "metric": k,
                "unit": unit,
                "before": round(float(bm["median"]), 4) if bm else None,
                "after": round(float(am["median"]), 4) if am else None,
                "raw_delta_pct": None,
                "perf_delta_pct": None,
                "status": "MISSING",
                "lower_is_better": lower_better,
            }
            if reference is not None:
                row["reference"] = round(ref_val, 4) if ref_val is not None else None
                row["vs_ref_pct"] = vs_ref_pct
            rows.append(row)
            continue

        b_val = float(bm["median"])
        a_val = float(am["median"])

        if b_val == 0.0:
            raw_pct = 0.0 if a_val == 0.0 else math.copysign(100.0, a_val)
            perf_pct = -raw_pct if lower_better else raw_pct
        else:
            raw_pct = ((a_val - b_val) / abs(b_val)) * 100.0
            perf_pct = (-raw_pct) if lower_better else raw_pct

        if perf_pct < -threshold_pct:
            status = f"REGRESSION (>{threshold_pct:.1f}%)"
            regressions.append(k)
        elif perf_pct > threshold_pct:
            status = "IMPROVED"
            improvements.append(k)
        else:
            status = "OK"

        row = {
            "metric": k,
            "unit": unit,
            "before": round(b_val, 4),
            "after": round(a_val, 4),
            "raw_delta_pct": round(raw_pct, 2),
            "perf_delta_pct": round(perf_pct, 2),
            "status": status,
            "lower_is_better": lower_better,
        }
        if reference is not None:
            row["reference"] = round(ref_val, 4) if ref_val is not None else None
            if ref_val is not None and ref_val > 0.0 and a_val > 0.0:
                parity = (ref_val / a_val) if lower_better else (a_val / ref_val)
                row["vs_ref_pct"] = round(parity * 100.0, 2)
            else:
                row["vs_ref_pct"] = None
        rows.append(row)

    px_before = before.get("pixel_regression")
    px_after = after.get("pixel_regression")
    pixel_gate_ok = True
    if px_after is not None and not px_after.get("all_pass", False):
        pixel_gate_ok = False

    overall_ok = (len(regressions) == 0) and pixel_gate_ok
    result: dict[str, Any] = {
        "schema": "violin-perf-compare-v2" if reference is not None else "violin-perf-compare-v1",
        "mode": mode,
        "threshold_pct": threshold_pct,
        "before_label": before.get("label", "before"),
        "after_label": after.get("label", "after"),
        "thermal_before": before.get("thermal", {}),
        "thermal_after": after.get("thermal", {}),
        "pixel_before": px_before,
        "pixel_after": px_after,
        "pixel_gate_ok": pixel_gate_ok,
        "regressions": regressions,
        "improvements": improvements,
        "overall_ok": overall_ok,
        "rows": rows,
    }
    if reference is not None:
        result["reference_label"] = reference.get("label", "Android 17")
        result["thermal_reference"] = reference.get("thermal", {})
    return result


def render_compare_markdown(diff: dict[str, Any]) -> str:
    b_lbl = diff["before_label"]
    a_lbl = diff["after_label"]
    r_lbl = diff.get("reference_label")
    thr = diff["threshold_pct"]

    if r_lbl is not None:
        title = f"# Violin 3-Way Performance Comparison: `{b_lbl}` vs `{a_lbl}` vs `{r_lbl}` (`{diff['mode']}`)"
    else:
        title = f"# Violin A/B Performance Comparison: `{b_lbl}` vs `{a_lbl}` (`{diff['mode']}`)"

    px_a = diff.get("pixel_after")
    if px_a is None:
        px_gate_str = "N/A (not run)"
    else:
        px_gate_str = "PASS" if diff["pixel_gate_ok"] else "FAIL"

    lines = [
        title,
        "",
        f"- **Regression Threshold**: `>{thr:.1f}%` performance drop (`{b_lbl}` -> `{a_lbl}`)",
        f"- **Regressions**: `{len(diff['regressions'])}` ({', '.join(diff['regressions']) if diff['regressions'] else 'none'})",
        f"- **Improvements**: `{len(diff['improvements'])}`",
        f"- **Pixel Regression Gate**: `{px_gate_str}`",
        f"- **Overall Verdict**: `{'PASS' if diff['overall_ok'] else 'FAIL'}`",
        "",
    ]

    if r_lbl is not None:
        lines.append(
            f"| Metric | Unit | {b_lbl} | {a_lbl} | Perf Delta ({b_lbl}->{a_lbl}) | {r_lbl} | {a_lbl} vs {r_lbl} | Status |"
        )
        lines.append("| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |")
        for r in diff["rows"]:
            b_s = f"{r['before']:.2f}" if r["before"] is not None else "—"
            a_s = f"{r['after']:.2f}" if r["after"] is not None else "—"
            perf_s = f"{r['perf_delta_pct']:+.2f}%" if r["perf_delta_pct"] is not None else "—"
            ref_s = f"{r.get('reference'):.2f}" if r.get("reference") is not None else "—"
            vs_s = f"{r.get('vs_ref_pct'):.1f}%" if r.get("vs_ref_pct") is not None else "—"
            lines.append(
                f"| `{r['metric']}` | {r['unit']} | {b_s} | {a_s} | {perf_s} | {ref_s} | {vs_s} | {r['status']} |"
            )
    else:
        lines.append(
            f"| Metric | Unit | {b_lbl} (Before) | {a_lbl} (After) | Raw Delta | Perf Delta | Status |"
        )
        lines.append("| --- | --- | ---: | ---: | ---: | ---: | --- |")
        for r in diff["rows"]:
            b_s = f"{r['before']:.2f}" if r["before"] is not None else "—"
            a_s = f"{r['after']:.2f}" if r["after"] is not None else "—"
            raw_s = f"{r['raw_delta_pct']:+.2f}%" if r["raw_delta_pct"] is not None else "—"
            perf_s = f"{r['perf_delta_pct']:+.2f}%" if r["perf_delta_pct"] is not None else "—"
            lines.append(
                f"| `{r['metric']}` | {r['unit']} | {b_s} | {a_s} | {raw_s} | {perf_s} | {r['status']} |"
            )
    lines.append("")

    px_a = diff.get("pixel_after")
    if px_a is not None:
        lines.append(
            f"**Pixel Correctness (`{a_lbl}`)**: `{px_a.get('passed', 0)}/{px_a.get('total', 0)}` "
            f"(`{'PASS' if px_a.get('all_pass') else 'FAIL'}`)"
        )
        lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Offline Mocked Self-Test (ZERO real hardware / SSH / COM4 / ADB access)
# ---------------------------------------------------------------------------

class _ChunkedFakeSerial:
    """Simulates a real USB CDC-ACM serial port delivering multi-chunk 512B USB packets."""

    def __init__(self, rx_chunks: list[bytes]):
        self._rx = list(rx_chunks)
        self.tx: list[bytes] = []
        self.closed = False

    def read(self, n: int = 4096) -> bytes:
        _ = n
        if not self._rx:
            return b""
        return self._rx.pop(0)

    def write(self, data: bytes) -> int:
        self.tx.append(data)
        return len(data)

    def close(self) -> None:
        self.closed = True


class _MockComTransport:
    def __init__(
        self,
        temp_cc_seq: list[int],
        initial_knobs: dict[str, int],
        *,
        delay_pm_polls: int = 0,
    ):
        self.temp_cc_seq = list(temp_cc_seq)
        self.temp_idx = 0
        self.knobs = dict(initial_knobs)
        self.commands_seen: list[str] = []
        self.delay_pm_polls = delay_pm_polls
        self._sample_calls = 0

    def _cur_temp_cc(self) -> int:
        v = self.temp_cc_seq[min(self.temp_idx, len(self.temp_cc_seq) - 1)]
        self.temp_idx += 1
        return v

    def sample_stream(self, duration_sec: float = 1.5) -> str:
        _ = duration_sec
        self._sample_calls += 1
        if self.delay_pm_polls > 0 and self._sample_calls <= self.delay_pm_polls:
            return "[XRING_WIFI] wifi-net: rx batches 12\r\n"
        t_cc = self._cur_temp_cc()
        return (
            "[XRING_PM] mode=2 cpu=1891/2813/3149/3504 l3=1536 gpu=960 ddr=8533(4200/9600) ts=42/38C th=0(iopm=0,cap=100%) smc=1 st=1 ticks=1000\n"
            f"[XRING_PM2] busy=(12,8,4,90) vdmd=(1,1) bat=(-420mA,4120mV,{t_cc}cC) wr=42\n"
            "[XRING_FC1_HB] vb=5000 ib=500 bat=4120mV/-420mA soc=86%\n"
        )

    def query(self, cmd: str, expected_prefix: str = "", timeout_sec: float = 2.0) -> str:
        _ = (expected_prefix, timeout_sec)
        self.commands_seen.append(cmd)
        if cmd == "knob.list":
            pairs = " ".join(f"{k}={v}" for k, v in sorted(self.knobs.items()))
            return f"[VIOLIN_USB_KCTL] knobs {pairs}"
        if cmd.startswith("knob.set "):
            kv = cmd[len("knob.set "):].strip()
            k, v = kv.split("=", 1)
            old = self.knobs.get(k, 0)
            self.knobs[k] = int(v)
            return f"[VIOLIN_USB_KCTL] set {k}={old}->{v}"
        if cmd == "diag.perf120":
            return "[VIOLIN_PERF120] ok=1 v26b=1 early=1 async=1 scroll=1"
        if cmd == "diag.wave30c":
            return "[VIOLIN_WAVE30C] ok=1 v26=1 k=(v26=1,pa=1) prio=(bb=10,app=5) ev=(idle=2,busy=0,maxus=12)"
        if cmd == "diag.wave30e":
            return "[VIOLIN_WAVE30E] ok=1 v26b=1 iso=0 csge=0 rst=0 rpg=0 last=(as=0,st=0x0,va=0x0)"
        if cmd == "diag.wave30h":
            return "[VIOLIN_WAVE30H] ok=1 v95_ddr=1 bench_opp=0"
        if cmd == "diag.planc":
            return '[VIOLIN_USB_KCTL] planc ufs=(sl=32) fc="[XRING_FC1_HB] stg=3 vb=4545 ib=1397 bat=4353mV/623mA soc=88%"'
        if cmd == "diag.top":
            return "[VIOLIN_USB_KCTL] top sum=14.2% top=(kernel_task:4.1%,SpringBoard:2.3%)"
        return "[VIOLIN_USB_KCTL] ok"

    def close(self) -> None:
        pass


class _MockSshTransport:
    def __init__(self, variant: str = "before", pixel_fail: bool = False, fail_cpu_call: int = -1):
        self.variant = variant
        self.pixel_fail = pixel_fail
        self.fail_cpu_call = fail_cpu_call
        self.call_idx = 0
        self.commands_seen: list[str] = []

    def run(self, remote_cmd: str, timeout_sec: int = 180) -> ExecResult:
        _ = timeout_sec
        self.commands_seen.append(remote_cmd)
        self.call_idx += 1
        jitter = ((self.call_idx % 3) - 1) * 0.25

        if remote_cmd == "uname -a":
            return ExecResult(0, "Darwin violin 26.0.1 Darwin Kernel Version 26.0.1 RELEASE_ARM64_BCM2837 arm64e\n", "")

        if remote_cmd.startswith("/usr/libexec/violin_cpu_mem_bw"):
            if self.fail_cpu_call > 0 and self.call_idx >= self.fail_cpu_call:
                raise RuntimeError("Simulated mid-run SSH failure")
            if self.variant == "before":
                bw64 = 52.0 + jitter
                lat_dram = 82.0 + jitter
                ssbs = 210.0 + jitter
                aes = 480.0 + jitter
                sha = 410.0 + jitter
            else:
                bw64 = 54.1 + jitter
                lat_dram = 81.5 + jitter
                ssbs = 295.0 + jitter
                aes = 2050.0 + jitter
                sha = 1720.0 + jitter
            l2_lat = (3.80 if self.variant == "before" else 4.05) + jitter * 0.01
            out = "\n".join([
                "SYSINFO_CPU: machine=iPad17,3 osversion=24A446 ncpu=10 phys=10 mem_mib=12288 pagesize=4096",
                "SYSINFO_CACHE: l1i=65536 l1d=65536 l2=16777216 cacheline=64",
                "SYSINFO_FEATURES: AES=1 PMULL=1 SHA1=1 SHA256=1 SHA512=1 SHA3=1 SSBS=1(el0=1) CRC32=1 LSE=1 FP16=1 DotProd=1",
                f"BENCH_MEM_READ_64K_1T: {92.0 + jitter:.2f} GB/s (best=94.00 min=90.00)",
                f"BENCH_MEM_WRITE_64K_1T: {88.0 + jitter:.2f} GB/s (best=89.00 min=87.00)",
                f"BENCH_MEM_COPY_64K_1T: {84.0 + jitter:.2f} GB/s (best=85.00 min=83.00)",
                f"BENCH_MEM_READ_64M_10T: {bw64:.2f} GB/s (best={bw64+1:.2f} min={bw64-1:.2f})",
                f"BENCH_LAT_L1_16K: {0.95:.2f} ns (nodes=256)",
                f"BENCH_LAT_L2_512K: {l2_lat:.2f} ns (nodes=8192)",
                f"BENCH_LAT_L3_4M: {12.40:.2f} ns (nodes=65536)",
                f"BENCH_LAT_DRAM_64M: {lat_dram:.2f} ns (nodes=1048576)",
                f"BENCH_SSBS_STORE_BYPASS: {ssbs:.2f} Mops/s (4.10 ns/op)",
                f"BENCH_SSBS_HISTOGRAM: {1450.0 + jitter:.2f} MB/s (buf=8MiB)",
                f"BENCH_CRYPTO_AES256_CTR: {aes:.2f} MB/s (buf=16MiB)",
                f"BENCH_CRYPTO_SHA256: {sha:.2f} MB/s (buf=32MiB)",
            ]) + "\n"
            return ExecResult(0, out, "")

        if remote_cmd.startswith("/usr/libexec/violin_gpu_microbench"):
            vec4 = (68.0 if self.variant == "before" else 64.5) + jitter
            blur_ms = (5.40 if self.variant == "before" else 4.90) + jitter * 0.05
            out = "\n".join([
                'METAL_DEVICE: name="ARM Immortalis-G925 MC16 (NativeMaliMetalV2)" maxBuf=256.00MiB tgMem=32KiB unified=1',
                f"BENCH_BW_SCALAR: {41.5 + jitter:.2f} GB/s (49.3 ms for 16 x 128MB)",
                f"BENCH_BW_VEC4: {vec4:.2f} GB/s (30.1 ms for 16 x 128MB)",
                f"BENCH_ALU_FP32_FMA: {2450.0 + jitter:.2f} GFLOPS (2.450 TFLOPS)",
                f"BENCH_ALU_FP16_FMA: {4820.0 + jitter:.2f} GFLOPS (4.820 TFLOPS)",
                f"BENCH_SGEMM_1024: {412.0 + jitter:.2f} GFLOPS (ok=1)",
                f"BENCH_BLUR_3K_6PASS: {blur_ms:.2f} ms (p50={blur_ms:.2f} ms fps={1000.0/blur_ms:.1f} res=3200x2136)",
                f"BENCH_BLUR_3K_6PASS_FPS: {1000.0 / blur_ms:.2f} FPS (res=3200x2136)",
                f"BENCH_DISPATCH_SUBMIT: {148.0 + jitter:.2f} us/submit (14.80 ms for 100 submits)",
            ]) + "\n"
            return ExecResult(0, out, "")

        if remote_cmd.startswith("/usr/libexec/violin_pixel_regression"):
            if self.pixel_fail:
                out = (
                    "PIXEL_TEST 01_solid_gradient_bgra8      : PASS crc32=11223344 sha256=abcdef0123456789 max_delta=0\n"
                    "PIXEL_TEST 08_depth_test                : FAIL crc32=deadbeef sha256=0011223344556677 max_delta=9\n"
                    "BENCH_PIXEL_REGRESSION: 14/15 FAIL (max_delta_threshold=2)\n"
                )
                return ExecResult(1, out, "")
            out = (
                "PIXEL_TEST 01_solid_gradient_bgra8      : PASS crc32=11223344 sha256=abcdef0123456789 max_delta=0\n"
                "PIXEL_TEST 15_pso_switch_prefetch       : PASS crc32=55667788 sha256=9988776655443322 max_delta=0\n"
                "BENCH_PIXEL_REGRESSION: 15/15 PASS (max_delta_threshold=2)\n"
            )
            return ExecResult(0, out, "")

        return ExecResult(127, "", f"unknown mock cmd: {remote_cmd}")


class _MockAdbTransport:
    def __init__(self, fail_on_run: bool = False):
        self.fail_on_run = fail_on_run
        self.pushed: list[tuple[str, str]] = []
        self.shells: list[str] = []
        self.cleaned = False
        self.call_idx = 0

    def push(self, local_path: str, remote_path: str, timeout_sec: int = 60) -> ExecResult:
        _ = timeout_sec
        self.pushed.append((local_path, remote_path))
        return ExecResult(0, f"1 file pushed: {remote_path}\n", "")

    def shell(self, cmd: str, timeout_sec: int = 300) -> ExecResult:
        _ = timeout_sec
        self.shells.append(cmd)
        self.call_idx += 1
        if cmd.startswith("rm -f "):
            self.cleaned = True
            return ExecResult(0, "", "")
        if cmd.startswith("chmod 755 "):
            return ExecResult(0, "", "")
        if "UNAME=" in cmd:
            t_deci = 315 if self.call_idx <= 2 else 335
            out = "\n".join([
                "UNAME=Linux localhost 6.18.0-android17 #1 SMP PREEMPT aarch64",
                "ANDROID_RELEASE=17",
                "FINGERPRINT=Xiaomi/violin/violin:17/AQ1A/eng:user/release-keys",
                "SOC_MODEL=XRING-O1",
                "HARDWARE=xring",
                "CPUFREQ cpu0 cur=1800000 max=1800000 gov=schedutil",
                "CPUFREQ cpu8 cur=3900000 max=3900000 gov=schedutil",
                "DDR xring_ddr cur=4800000000 max=4800000000 gov=simple_ondemand",
                "GPU mali0 cur=1200000000 max=1200000000 gov=coarse_demand",
                f"BATT temp={t_deci} voltage_uv=4320000 current_ua=-450000 capacity=85",
                "THERMAL cpu-big=41200",
                "THERMAL gpu=38500",
            ]) + "\n"
            return ExecResult(0, out, "")
        if cmd.startswith(f"{ANDROID_REMOTE_TMP}/android_cpu_mem_bw"):
            if self.fail_on_run:
                raise RuntimeError("Simulated ADB failure")
            jitter = ((self.call_idx % 3) - 1) * 0.2
            out = "\n".join([
                "SYSINFO_CPU: machine=aarch64 osversion=6.18.0-android17 ncpu=10 phys=10 mem_mib=15360 pagesize=4096",
                "SYSINFO_CACHE: l1i=65536 l1d=65536 l2=16777216 cacheline=64",
                "SYSINFO_FEATURES: AES=1 PMULL=1 SHA1=1 SHA256=1 SHA512=1 SHA3=1 SSBS=1(el0=1) CRC32=1 LSE=1 FP16=1 DotProd=1",
                f"BENCH_MEM_READ_64K_1T: {95.0 + jitter:.2f} GB/s (best=96.00 min=94.00)",
                f"BENCH_MEM_WRITE_64K_1T: {90.0 + jitter:.2f} GB/s (best=91.00 min=89.00)",
                f"BENCH_MEM_COPY_64K_1T: {86.0 + jitter:.2f} GB/s (best=87.00 min=85.00)",
                f"BENCH_MEM_READ_64M_10T: {60.0 + jitter:.2f} GB/s (best=61.00 min=59.00)",
                f"BENCH_LAT_L1_16K: {0.95:.2f} ns (nodes=256)",
                f"BENCH_LAT_L2_512K: {3.90:.2f} ns (nodes=8192)",
                f"BENCH_LAT_L3_4M: {12.00:.2f} ns (nodes=65536)",
                f"BENCH_LAT_DRAM_64M: {75.0 + jitter:.2f} ns (nodes=1048576)",
                f"BENCH_SSBS_STORE_BYPASS: {300.0 + jitter:.2f} Mops/s (3.33 ns/op)",
                f"BENCH_SSBS_HISTOGRAM: {1500.0 + jitter:.2f} MB/s (buf=8MiB)",
                f"BENCH_CRYPTO_AES256_CTR: {2200.0 + jitter:.2f} MB/s (buf=16MiB)",
                f"BENCH_CRYPTO_SHA256: {1800.0 + jitter:.2f} MB/s (buf=32MiB)",
            ]) + "\n"
            return ExecResult(0, out, "")
        if cmd.startswith(f"{ANDROID_REMOTE_TMP}/android_gpu_microbench"):
            jitter = ((self.call_idx % 3) - 1) * 0.2
            out = "\n".join([
                'VULKAN_DEVICE: name="Immortalis-G925 MC16" api=1.3.283 maxBuf=1024.00MiB tgMem=32KiB unified=1 fp16=1/1',
                f"BENCH_BW_SCALAR: {45.0 + jitter:.2f} GB/s (45.0 ms for 16 x 128MB dst0=2.0001)",
                f"BENCH_BW_VEC4: {68.0 + jitter:.2f} GB/s (30.1 ms for 16 x 128MB dst0=2.0001)",
                f"BENCH_ALU_FP32_FMA: {2500.0 + jitter:.2f} GFLOPS (2.500 TFLOPS)",
                f"BENCH_ALU_FP16_FMA: {5000.0 + jitter:.2f} GFLOPS (5.000 TFLOPS)",
                f"BENCH_SGEMM_1024: {420.0 + jitter:.2f} GFLOPS (C[0]=107.52 ref=107.52 ok=1)",
                f"BENCH_BLUR_3K_6PASS: {4.50:.2f} ms (p50=4.50 ms fps=222.2 res=3200x2136 storage=device_local)",
                f"BENCH_BLUR_3K_6PASS_FPS: {222.22:.2f} FPS (res=3200x2136)",
                f"BENCH_DISPATCH_SUBMIT: {120.0 + jitter:.2f} us/submit (12.00 ms for 100 submits)",
            ]) + "\n"
            return ExecResult(0, out, "")
        return ExecResult(127, "", f"unknown mock adb shell: {cmd}")


def run_selftest() -> int:
    checks = 0

    def check(cond: bool, msg: str) -> None:
        nonlocal checks
        checks += 1
        if not cond:
            raise AssertionError(f"SELFTEST FAIL: {msg}")

    # 1. Thermal classifier & precondition gating
    t_cold = classify_thermal_state(31.5)
    t_warm = classify_thermal_state(37.2)
    t_hot = classify_thermal_state(45.1)
    t_unk = classify_thermal_state(None)
    check(t_cold["state"] == "cold", "31.5C should be cold")
    check(t_warm["state"] == "warm", "37.2C should be warm")
    check(t_hot["state"] == "hot", "45.1C should be hot")
    check(t_unk["state"] == "unknown", "None should be unknown")
    check(check_thermal_precondition(t_cold, require="cold")[0], "cold meets cold req")
    check(not check_thermal_precondition(t_warm, require="cold")[0], "warm fails cold req")
    check(not check_thermal_precondition(t_hot, require="any", allow_hot=False)[0], "hot blocked unless --allow-hot")
    check(check_thermal_precondition(t_hot, require="any", allow_hot=True)[0], "hot allowed with --allow-hot")

    # 2. Directionality checks
    check(is_lower_better("BENCH_LAT_DRAM_64M", "ns"), "ns is lower-is-better")
    check(is_lower_better("BENCH_BLUR_3K_6PASS", "ms"), "ms is lower-is-better")
    check(is_lower_better("BENCH_DISPATCH_SUBMIT", "us/submit"), "us/submit is lower-is-better")
    check(not is_lower_better("BENCH_BW_VEC4", "GB/s"), "GB/s is higher-is-better")
    check(not is_lower_better("BENCH_ALU_FP32_FMA", "GFLOPS"), "GFLOPS is higher-is-better")

    # 3. Real LiveComTransport.query() multi-chunk framing test (512B USB Bulk split knob.list!)
    chunk1 = (
        b"[XRING_PM] mode=2 cpu=334/557/691/1891 l3=334 gpu=279 ddr=4200(4200/9600) ts=38/36C th=0(iopm=0,cap=100%) smc=1 st=1 ticks=9964\r\n"
        b"[VIOLIN_USB_KCTL] knobs touch.idle_ms=22 perf120.scroll_dvfs=1 perf120.sparse_"
    )
    chunk2 = b"idle=1 perf120.v94_smooth=1 perf120.v95_ddr=1 "
    chunk3 = b"perf120.bench_opp=0 usb.dual_cdc=0\r\n"
    fake_ser = _ChunkedFakeSerial([b"", chunk1, chunk2, chunk3])
    live_com = LiveComTransport("MOCK", serial_obj=fake_ser)
    full_knob_reply = live_com.query("knob.list", expected_prefix="[VIOLIN_USB_KCTL] knobs", timeout_sec=1.0, drain_sec=0.0)
    parsed_k = parse_knob_list(full_knob_reply)
    check("perf120.sparse_idle" in parsed_k and parsed_k["perf120.sparse_idle"] == 1, "multi-chunk knob.list reassembled across 512B boundary")
    check(parsed_k.get("perf120.bench_opp") == 0 and parsed_k.get("usb.dual_cdc") == 0, "multi-chunk knob.list kept tail knobs")
    amb = live_com.pop_ambient()
    check("[XRING_PM]" in amb, "ambient [XRING_PM] line preserved during LiveComTransport.query()")
    telem_live_fmt = parse_com_telemetry(amb, {"knob.list": full_knob_reply})
    check(telem_live_fmt["pm_clocks"] is not None, "real wave3.0g [XRING_PM] mode=2 line parsed")
    check(telem_live_fmt["pm_clocks"]["ddr_mbps"] == 4200, "ddr_mbps parsed from 4200(4200/9600)")
    check(telem_live_fmt["pm_clocks"]["ddr_max_mbps"] == 9600, "ddr_max_mbps parsed")
    check(telem_live_fmt["pm_clocks"]["soc_temps_c"] == [38, 36], "soc_temps_c parsed")
    check(telem_live_fmt["pm_clocks"]["thermal_cap_pct"] == 100, "thermal_cap_pct parsed")

    # 4. capture_com_snapshot() delayed heartbeat polling (never unknown!)
    delayed_com = _MockComTransport([3250, 3310], {"perf120.v95_ddr": 1, "perf120.bench_opp": 0}, delay_pm_polls=2)
    snap_delayed = capture_com_snapshot(delayed_com, stream_sec=0.0, pm_wait_sec=1.0, poll_step_sec=0.05)
    check(snap_delayed["pm_complete"] is True, "capture_com_snapshot awaited delayed PM/thermal heartbeat")
    check(snap_delayed["battery"]["temp_c"] == 32.5, "delayed XRING_PM2 battery temp captured")
    check(snap_delayed["pm_clocks"]["ddr_mbps"] == 8533, "delayed XRING_PM clocks captured")
    check("diag.wave30h" in snap_delayed["diag"], "diag.wave30h probed when v95_ddr/bench_opp present")

    # 5. End-to-end mocked iPadOS benchmark runs (dynamic + bench-opp + fixed-opp)
    with tempfile.TemporaryDirectory(prefix="violin-perf-selftest-") as td:
        td_p = Path(td)
        init_knobs = {
            "perf120.scroll_dvfs": 1,
            "perf120.v94_smooth": 1,
            "perf120.v26_smooth": 1,
            "perf120.v95_ddr": 1,
            "perf120.bench_opp": 0,
        }

        com_b = _MockComTransport([3120, 3210, 3250, 3300, 3380], init_knobs)
        ssh_b = _MockSshTransport(variant="before")
        rep_before = execute_benchmark_suite(
            ssh=ssh_b,
            com=com_b,
            out_dir=td_p / "before",
            label="wave3.0g",
            runs=3,
            modes=["dynamic", "bench-opp", "fixed-opp"],
            require_thermal="cold",
            stream_sec=0.0,
            pm_wait_sec=0.0,
        )

        # Verify bench-opp AND fixed-opp restored cleanly!
        check(com_b.knobs["perf120.bench_opp"] == 0, "bench-opp restored perf120.bench_opp=0")
        check(any("knob.set perf120.bench_opp=1" in c for c in com_b.commands_seen), "bench-opp enabled perf120.bench_opp=1")
        check(any("knob.set perf120.bench_opp=0" in c for c in com_b.commands_seen), "bench-opp explicitly restored 0")
        check(rep_before["modes"]["bench-opp"]["bench_opp_applied"] is True, "bench_opp_applied recorded")
        check(com_b.knobs["perf120.scroll_dvfs"] == 1, "fixed-opp restored perf120.scroll_dvfs=1")
        check(com_b.knobs["perf120.v94_smooth"] == 1, "fixed-opp restored perf120.v94_smooth=1")
        check(rep_before["thermal"]["before"]["state"] == "cold", "before thermal state cold")
        check(rep_before["thermal"]["after"]["state"] != "unknown", "after thermal state never unknown")
        check(rep_before["thermal"]["delta_c"] is not None, "thermal delta computed")
        check(rep_before["pixel_regression"]["all_pass"] is True, "before pixel regression pass")
        check(rep_before["modes"]["dynamic"]["cpu_runs_ok"] == 3, "3 cpu runs aggregated")
        check(rep_before["modes"]["dynamic"]["gpu_runs_ok"] == 3, "3 gpu runs aggregated")
        check((td_p / "before/benchmark-result.json").is_file(), "before JSON written")
        check((td_p / "before/summary.md").is_file(), "before summary.md written")
        check(rep_before["telemetry_before"]["pm_clocks"]["ddr_mbps"] == 8533, "XRING_PM clocks parsed")
        check("diag.wave30e" in rep_before["telemetry_before"]["diag"], "diag.wave30e captured")

        # 5b. Verify bench-opp STILL restores perf120.bench_opp=0 in finally on mid-run exception!
        com_err = _MockComTransport([3100, 3150], init_knobs)
        ssh_err = _MockSshTransport(variant="before", fail_cpu_call=2)
        err_caught = False
        try:
            execute_benchmark_suite(
                ssh=ssh_err, com=com_err, out_dir=td_p / "err_bench_opp",
                label="err-test", runs=1, modes=["bench-opp"], stream_sec=0.0, pm_wait_sec=0.0,
            )
        except RuntimeError:
            err_caught = True
        check(err_caught and com_err.knobs["perf120.bench_opp"] == 0, "bench-opp restored 0 in finally on exception")

        # 5c. Verify bench-opp gracefully skips knob.set when knob absent (older kernel)
        com_nobench = _MockComTransport([3100, 3150, 3200], {"perf120.scroll_dvfs": 1})
        rep_nobench = execute_benchmark_suite(
            ssh=ssh_b, com=com_nobench, out_dir=td_p / "nobench",
            label="wave3.0g-nobench", runs=1, modes=["bench-opp"], skip_pixel=True, stream_sec=0.0, pm_wait_sec=0.0,
        )
        check(rep_nobench["modes"]["bench-opp"]["bench_opp_available"] is False, "absent bench_opp detected")
        check(not any("bench_opp" in c for c in com_nobench.commands_seen), "no knob.set sent when bench_opp absent")

        com_a = _MockComTransport([3150, 3250, 3350, 3420], init_knobs)
        ssh_a = _MockSshTransport(variant="after")
        rep_after = execute_benchmark_suite(
            ssh=ssh_a,
            com=com_a,
            out_dir=td_p / "after",
            label="wave3.0h",
            runs=3,
            modes=["dynamic", "fixed-opp"],
            require_thermal="cold",
            stream_sec=0.0,
            pm_wait_sec=0.0,
        )

        # 6. Android 17 mocked ADB runner test (push, sysfs telemetry, 3 runs, cleanup)
        adb_ok = _MockAdbTransport()
        rep_android = execute_android_benchmark_suite(
            adb=adb_ok,
            out_dir=td_p / "android17",
            label="Android 17",
            bin_dir=str(td_p),
            runs=3,
            require_thermal="cold",
        )
        check(len(adb_ok.pushed) == 2, "android runner pushed both CPU and GPU binaries")
        check(adb_ok.cleaned is True, "android runner cleaned /data/local/tmp/ binaries")
        check(rep_android["platform"] == "android17", "android report platform set")
        check(rep_android["thermal"]["before"]["temp_c"] == 31.5, "android /sys/ battery temp parsed")
        check(rep_android["thermal"]["after"]["temp_c"] == 33.5, "android post-run battery temp parsed")
        check(rep_android["telemetry_before"]["cpufreq"]["cpu8"]["max_mhz"] == 3900.0, "android cpufreq parsed")
        check(rep_android["telemetry_before"]["gpu_devfreq"]["mali0"]["cur_mhz"] == 1200.0, "android gpufreq parsed")
        check(rep_android["modes"]["dynamic"]["cpu_runs_ok"] == 3, "android 3 cpu runs ok")
        check(rep_android["modes"]["dynamic"]["gpu_runs_ok"] == 3, "android 3 gpu runs ok")
        check("VULKAN_DEVICE" in rep_android["sysinfo"], "android VULKAN_DEVICE captured in sysinfo")

        # 6b. Android cleanup guaranteed in finally even on exception!
        adb_fail = _MockAdbTransport(fail_on_run=True)
        adb_err = False
        try:
            execute_android_benchmark_suite(
                adb=adb_fail, out_dir=td_p / "android_fail", label="android-fail", bin_dir=str(td_p), runs=1,
            )
        except RuntimeError:
            adb_err = True
        check(adb_err and adb_fail.cleaned is True, "android runner cleaned /data/local/tmp/ in finally on error")

        # 7. 2-way compare before vs after
        diff = compare_benchmark_reports(rep_before, rep_after, mode="dynamic", threshold_pct=2.0)
        check(not diff["overall_ok"], "compare must fail when >2% regressions exist")
        check("BENCH_BW_VEC4" in diff["regressions"], "BW_VEC4 -5.1% regression flagged")
        check("BENCH_LAT_L2_512K" in diff["regressions"], "LAT_L2_512K +6.5% latency regression flagged")
        check("BENCH_SSBS_STORE_BYPASS" in diff["improvements"], "SSBS +40% improvement detected")
        check("BENCH_CRYPTO_AES256_CTR" in diff["improvements"], "AES256 +320% improvement detected")
        check("BENCH_BLUR_3K_6PASS" in diff["improvements"], "BLUR_3K lower ms improvement detected")
        check(diff["pixel_gate_ok"] is True, "pixel gate pass reflected")
        md2 = render_compare_markdown(diff)
        check("| `BENCH_BW_VEC4` |" in md2 and "REGRESSION (>2.0%)" in md2, "2-way Markdown table flags >2% regression")

        # 8. 3-way compare (wave3.0g vs wave3.0h vs Android 17)
        diff3 = compare_benchmark_reports(rep_before, rep_after, reference=rep_android, mode="dynamic", threshold_pct=2.0)
        check(diff3["schema"] == "violin-perf-compare-v2", "3-way compare uses v2 schema")
        check(diff3["reference_label"] == "Android 17", "3-way compare tracks reference label")
        rows_by_k = {r["metric"]: r for r in diff3["rows"]}
        # Higher-is-better: 54.1 / 60.0 = 90.17%
        check(89.0 <= rows_by_k["BENCH_MEM_READ_64M_10T"]["vs_ref_pct"] <= 92.0, "3-way higher-is-better parity pct")
        # Lower-is-better: 75.0 / 81.5 = 92.02%
        check(90.0 <= rows_by_k["BENCH_LAT_DRAM_64M"]["vs_ref_pct"] <= 94.0, "3-way lower-is-better parity pct")
        md3 = render_compare_markdown(diff3)
        check("3-Way Performance Comparison" in md3 and "Android 17" in md3 and "wave3.0h vs Android 17" in md3, "3-way Markdown table rendered")

        # 9. Pixel regression failure gate blocks overall_ok
        ssh_pf = _MockSshTransport(variant="before", pixel_fail=True)
        com_pf = _MockComTransport([3200, 3250, 3300], init_knobs)
        rep_pf = execute_benchmark_suite(
            ssh=ssh_pf, com=com_pf, out_dir=td_p / "pxfail",
            label="wave3.0h-broken-gpu", runs=1, modes=["dynamic"], stream_sec=0.0, pm_wait_sec=0.0,
        )
        check(rep_pf["pixel_regression"]["all_pass"] is False, "pixel fail detected")
        diff_pf = compare_benchmark_reports(rep_before, rep_pf, mode="dynamic", threshold_pct=2.0)
        check(diff_pf["pixel_gate_ok"] is False and diff_pf["overall_ok"] is False, "pixel fail fails compare gate")

        # 9b. Pixel regression null (not run, e.g. bench-opp / --skip-pixel) renders N/A (not run)
        check(rep_nobench["pixel_regression"] is None, "skip_pixel leaves pixel_regression as None")
        check("- **Pixel Regression Gate**: `N/A (not run)`" in render_run_summary_md(rep_nobench), "summary.md renders N/A (not run) when pixel_regression is None")
        diff_nopx = compare_benchmark_reports(rep_before, rep_nobench, mode="bench-opp", threshold_pct=2.0)
        check(diff_nopx["pixel_gate_ok"] is True, "pixel_regression=None does not fail pixel_gate_ok")
        md_nopx = render_compare_markdown(diff_nopx)
        check("- **Pixel Regression Gate**: `N/A (not run)`" in md_nopx, "compare markdown renders N/A (not run) when pixel_regression is None")

        # 10. Hot thermal precondition rejection check
        com_hot = _MockComTransport([4520], init_knobs)
        th_rejected = False
        try:
            execute_benchmark_suite(
                ssh=ssh_b, com=com_hot, out_dir=td_p / "hot", label="hot",
                runs=1, modes=["dynamic"], require_thermal="cold", stream_sec=0.0, pm_wait_sec=0.0,
            )
        except RuntimeError as e:
            th_rejected = "thermal precondition" in str(e).lower()
        check(th_rejected, "hot tablet rejected under --require-thermal cold")

    print(f"PASS run_violin_benchmark.py --selftest ({checks}/{checks} checks)", flush=True)
    return 0


# ---------------------------------------------------------------------------
# CLI Entry Point
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Violin iPadOS 27.0.1 + Android 17 Benchmark Orchestrator & 2/3-Way Comparator"
    )
    parser.add_argument("--selftest", action="store_true", help="Run offline mocked selftest (zero hardware access)")
    sub = parser.add_subparsers(dest="subcmd")

    p_run = sub.add_parser("run", help="Run live iPadOS 27 benchmark suite over SSH + COM4")
    p_run.add_argument("--out-dir", required=True, help="Output directory for JSON, raw logs, and summary.md")
    p_run.add_argument("--label", default="violin-run", help="Run label (e.g. wave3.0g, wave3.0h)")
    p_run.add_argument("--runs", type=int, default=3, help="Number of runs per mode for median aggregation (default: 3)")
    p_run.add_argument("--modes", "--mode", dest="modes", default="dynamic",
                       help="Comma-separated modes: dynamic,bench-opp,fixed-opp")
    p_run.add_argument("--fixed-opp-knobs", default=",".join(DEFAULT_FIXED_OPP_KNOBS),
                       help="Comma-separated COM4 knob.set k=v overrides for fixed-opp mode")
    p_run.add_argument("--ssh-target", default=DEFAULT_SSH_TARGET, help="SSH user@host (or set VIOLIN_SSH_TARGET)")
    p_run.add_argument("--ssh-port", type=int, default=DEFAULT_SSH_PORT, help="SSH port (default: 2222)")
    p_run.add_argument("--ssh-key", default=None, help="Optional SSH identity file")
    p_run.add_argument("--com-port", default=DEFAULT_COM_PORT, help="COM port (default: COM4, or 'none')")
    p_run.add_argument("--pm-wait-sec", type=float, default=12.5,
                       help="Max seconds to await [XRING_PM]/[XRING_PM2] heartbeat per snapshot (default: 12.5)")
    p_run.add_argument("--require-thermal", choices=("any", "cold", "warm"), default="any")
    p_run.add_argument("--allow-hot", action="store_true", help="Allow running even when battery temp > 42C")
    p_run.add_argument("--quick", action="store_true", help="Pass --quick to CPU and GPU microbenchmarks")
    p_run.add_argument("--golden", default=None, help="Optional golden JSON path on tablet for pixel regression")
    p_run.add_argument("--skip-pixel", action="store_true", help="Skip violin_pixel_regression")

    p_and = sub.add_parser("android", help="Run live Android 17 AArch64 CPU+GPU benchmark suite via ADB")
    p_and.add_argument("--out-dir", required=True, help="Output directory for JSON, raw logs, and summary.md")
    p_and.add_argument("--label", default="Android 17", help="Run label (default: 'Android 17')")
    p_and.add_argument("--serial", default=DEFAULT_ANDROID_SERIAL, help=f"ADB device serial (default: {DEFAULT_ANDROID_SERIAL})")
    p_and.add_argument("--adb", default=None, help="Optional explicit path to adb executable")
    p_and.add_argument("--bin-dir", default=DEFAULT_ANDROID_BIN_DIR,
                       help=f"Directory containing android_cpu_mem_bw & android_gpu_microbench (default: {DEFAULT_ANDROID_BIN_DIR})")
    p_and.add_argument("--cpu-bin", default=None, help="Explicit path to android_cpu_mem_bw")
    p_and.add_argument("--gpu-bin", default=None, help="Explicit path to android_gpu_microbench")
    p_and.add_argument("--runs", type=int, default=3, help="Number of runs for median aggregation (default: 3)")
    p_and.add_argument("--mode", default="dynamic", help="Mode key stored in benchmark-result.json (default: dynamic)")
    p_and.add_argument("--require-thermal", choices=("any", "cold", "warm"), default="any")
    p_and.add_argument("--allow-hot", action="store_true", help="Allow running even when battery temp > 42C")
    p_and.add_argument("--quick", action="store_true", help="Pass --quick to Android CPU and GPU benchmarks")
    p_and.add_argument("--skip-cpu", action="store_true", help="Skip android_cpu_mem_bw")
    p_and.add_argument("--skip-gpu", action="store_true", help="Skip android_gpu_microbench")

    p_cmp = sub.add_parser("compare", help="Compare 2-way (before vs after) or 3-way (+ Android 17 reference) JSONs")
    p_cmp.add_argument("before_json", help="Baseline benchmark-result.json (e.g. wave3.0g)")
    p_cmp.add_argument("after_json", help="Candidate benchmark-result.json (e.g. wave3.0h)")
    p_cmp.add_argument("reference_json", nargs="?", default=None,
                       help="Optional 3rd reference benchmark-result.json (e.g. Android 17)")
    p_cmp.add_argument("--reference", "--android", dest="reference_opt", default=None,
                       help="Optional 3rd reference benchmark-result.json (alternative to positional 3rd arg)")
    p_cmp.add_argument("--mode", default="dynamic", help="Mode to compare (default: dynamic)")
    p_cmp.add_argument("--ref-mode", default=None, help="Optional mode key in reference JSON (defaults to --mode or first mode)")
    p_cmp.add_argument("--threshold", type=float, default=DEFAULT_REGRESSION_THRESHOLD_PCT,
                       help="Regression threshold percent (default: 2.0)")
    p_cmp.add_argument("--out-md", default=None, help="Optional path to save Markdown comparison table")
    p_cmp.add_argument("--out-json", default=None, help="Optional path to save structured comparison JSON")
    p_cmp.add_argument("--fail-on-regression", action="store_true",
                       help="Exit with code 1 if any regression >threshold or pixel gate fails")

    args = parser.parse_args(argv)
    if args.selftest:
        return run_selftest()

    if args.subcmd == "compare":
        before = json.loads(Path(args.before_json).read_text(encoding="utf-8"))
        after = json.loads(Path(args.after_json).read_text(encoding="utf-8"))
        ref_path = args.reference_opt or args.reference_json
        ref = json.loads(Path(ref_path).read_text(encoding="utf-8")) if ref_path else None
        diff = compare_benchmark_reports(
            before, after, reference=ref,
            mode=args.mode, ref_mode=args.ref_mode, threshold_pct=args.threshold,
        )
        md = render_compare_markdown(diff)
        print(md, end="")
        if args.out_md:
            Path(args.out_md).write_text(md, encoding="utf-8")
        if args.out_json:
            Path(args.out_json).write_text(json.dumps(diff, indent=2) + "\n", encoding="utf-8")
        if args.fail_on_regression and not diff["overall_ok"]:
            return 1
        return 0

    if args.subcmd == "run":
        modes = [m.strip() for m in args.modes.split(",") if m.strip()]
        fixed_knobs = [k.strip() for k in args.fixed_opp_knobs.split(",") if k.strip()]
        use_com = args.com_port.lower() != "none"
        ssh = SubprocessSshTransport(args.ssh_target, port=args.ssh_port, key_path=args.ssh_key)
        with com_yield_lock(enabled=use_com):
            com: ComTransport = LiveComTransport(args.com_port) if use_com else NullComTransport()
            try:
                rep = execute_benchmark_suite(
                    ssh=ssh,
                    com=com,
                    out_dir=Path(args.out_dir),
                    label=args.label,
                    runs=args.runs,
                    modes=modes,
                    fixed_opp_knobs=fixed_knobs,
                    require_thermal=args.require_thermal,
                    allow_hot=args.allow_hot,
                    quick=args.quick,
                    golden_path=args.golden,
                    skip_pixel=args.skip_pixel,
                    pm_wait_sec=args.pm_wait_sec,
                )
            finally:
                com.close()
        print(render_run_summary_md(rep), end="")
        return 0

    if args.subcmd == "android":
        adb = SubprocessAdbTransport(serial=args.serial, adb_path=args.adb)
        rep = execute_android_benchmark_suite(
            adb=adb,
            out_dir=Path(args.out_dir),
            label=args.label,
            bin_dir=args.bin_dir,
            cpu_bin=args.cpu_bin,
            gpu_bin=args.gpu_bin,
            runs=args.runs,
            mode_name=args.mode,
            require_thermal=args.require_thermal,
            allow_hot=args.allow_hot,
            quick=args.quick,
            skip_cpu=args.skip_cpu,
            skip_gpu=args.skip_gpu,
        )
        print(render_run_summary_md(rep), end="")
        return 0

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
