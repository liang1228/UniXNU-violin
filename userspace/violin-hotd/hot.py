#!/usr/bin/env python3
"""Zero-dependency Windows/POSIX high-speed USB Dual-CDC client for Violin (hotd).

Auto-discovers Violin Dual-CDC Port 1 (VID_1209&PID_564D&MI_02) via Win32 registry
without pyserial, using OVERLAPPED Win32 CreateFileW (matching violin_live_log.py)
and never touching MI_00 (COM4 console + USB screen mirror).

Subcommands:
  ping | bench | push | pull | run | os_log | ps | sysctl | stat | respring | revert | tunnel
Plus offline loopback test:
  hot.py --selftest [--hotd-bin <host_hotd_binary>]
"""
from __future__ import annotations

import argparse
import ctypes
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import selectors
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib

OP_PING = 1
OP_PUT_BEGIN = 2
OP_PUT_CHUNK = 3
OP_PUT_FINISH = 4
OP_GET_FILE = 5
OP_SYSCTL = 6
OP_RESPRING = 7
OP_REVERT = 8
OP_PS = 9
OP_RUN = 10
OP_BENCH_RX = 11
OP_BENCH_TX = 12
OP_STAT = 13
OP_TUN_OPEN = 14
OP_TUN_CLOSE = 15
OP_TUN_XFER = 16
OP_TUN_RESET = 17
OP_OS_LOG = 18

HOT_MAX_TUNNELS = 16
TUN_TX_FLAG_EOF = 1
TUN_XFER_REP_HDR_FMT = "<4I16I"
TUN_XFER_REP_HDR_SIZE = struct.calcsize(TUN_XFER_REP_HDR_FMT)  # 80 B

CHUNK_SIZE = 262144
PULL_CHUNK_SIZE = 32736
PULL_MIN_CHUNK_SIZE = 4096
PULL_MAX_CHUNK_SIZE = 262144
PULL_DEFAULT_RETRIES = 4
PULL_DEFAULT_TIMEOUT_S = 15.0
HOT_MAX_REPLY_LEN = 1048576

HOTD_MI02_PAT = re.compile(r"VID_1209&PID_564[CD]&MI_02", re.IGNORECASE)


def crc32_ieee(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def choose_safe_pull_chunk(size: int) -> int:
    n = max(PULL_MIN_CHUNK_SIZE, min(PULL_MAX_CHUNK_SIZE, int(size)))
    if (28 + n) % 512 == 0:
        n = max(PULL_MIN_CHUNK_SIZE, n - 4)
    return n


def find_hotd_com_port() -> str | None:
    """Zero-dependency lookup for active VID_1209&PID_564D&MI_02 USBSER port (never MI_00)."""
    if sys.platform != "win32":
        for cand in ("/dev/ttyACM1", "/dev/ttyUSB1"):
            if os.path.exists(cand):
                return cand
        return None
    try:
        import winreg
        active: dict[str, str] = {}
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\SERIALCOMM") as k:
            i = 0
            while True:
                try:
                    dev_name, port_name, _ = winreg.EnumValue(k, i)
                    active[str(port_name).upper()] = str(dev_name)
                    i += 1
                except OSError:
                    break
        if active:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Enum\USB") as usb:
                i = 0
                while True:
                    try:
                        dev_id = winreg.EnumKey(usb, i)
                        i += 1
                    except OSError:
                        break
                    if not HOTD_MI02_PAT.search(dev_id):
                        continue
                    try:
                        with winreg.OpenKey(usb, dev_id) as dk:
                            j = 0
                            while True:
                                try:
                                    inst = winreg.EnumKey(dk, j)
                                    j += 1
                                except OSError:
                                    break
                                try:
                                    with winreg.OpenKey(dk, inst + r"\Device Parameters") as dp:
                                        port, _ = winreg.QueryValueEx(dp, "PortName")
                                        p_up = str(port).upper()
                                        if p_up in active and "USBSER" in active[p_up].upper():
                                            return p_up
                                except OSError:
                                    pass
                    except OSError:
                        pass
    except Exception:
        pass
    ps_cmd = (
        "Get-CimInstance Win32_PnPEntity | "
        "Where-Object { $_.PNPDeviceID -match 'VID_1209&PID_564[CD]&MI_02' -and $_.Name -match 'COM\\d+' } | "
        "Select-Object -ExpandProperty Name"
    )
    try:
        raw = subprocess.check_output(
            ["pwsh", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
            stderr=subprocess.DEVNULL,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        m = re.search(r"\((COM\d+)\)", raw.decode("utf-8", errors="replace"))
        if m:
            return m.group(1)
    except Exception:
        pass
    return None


class Win32Serial:
    """Zero-dependency Win32 OVERLAPPED COM port wrapper (raises DTR=1, 512 KiB buffers)."""

    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    OPEN_EXISTING = 3
    FILE_FLAG_OVERLAPPED = 0x40000000
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    ERROR_IO_PENDING = 997
    ERROR_OPERATION_ABORTED = 995
    WAIT_OBJECT_0 = 0
    WAIT_TIMEOUT = 258
    SETDTR = 5
    SETRTS = 3
    CLEAN_BINARY_FBITS = 0x0001 | 0x0010 | 0x1000

    def __init__(self, port: str, baud: int = 115200, read_timeout_ms: int = 50, buf_bytes: int = 524288):
        from ctypes import wintypes

        class COMMTIMEOUTS(ctypes.Structure):
            _fields_ = [
                ("ReadIntervalTimeout", wintypes.DWORD),
                ("ReadTotalTimeoutMultiplier", wintypes.DWORD),
                ("ReadTotalTimeoutConstant", wintypes.DWORD),
                ("WriteTotalTimeoutMultiplier", wintypes.DWORD),
                ("WriteTotalTimeoutConstant", wintypes.DWORD),
            ]

        class DCB(ctypes.Structure):
            _fields_ = [
                ("DCBlength", wintypes.DWORD),
                ("BaudRate", wintypes.DWORD),
                ("fBits", wintypes.DWORD),
                ("wReserved", wintypes.WORD),
                ("XonLim", wintypes.WORD),
                ("XoffLim", wintypes.WORD),
                ("ByteSize", wintypes.BYTE),
                ("Parity", wintypes.BYTE),
                ("StopBits", wintypes.BYTE),
                ("XonChar", ctypes.c_char),
                ("XoffChar", ctypes.c_char),
                ("ErrorChar", ctypes.c_char),
                ("EofChar", ctypes.c_char),
                ("EvtChar", ctypes.c_char),
                ("wReserved1", wintypes.WORD),
            ]

        class OVERLAPPED(ctypes.Structure):
            _fields_ = [
                ("Internal", ctypes.c_size_t),
                ("InternalHigh", ctypes.c_size_t),
                ("Offset", wintypes.DWORD),
                ("OffsetHigh", wintypes.DWORD),
                ("hEvent", wintypes.HANDLE),
            ]

        self._OVERLAPPED = OVERLAPPED
        self._DWORD = wintypes.DWORD
        self.k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.k32.CreateFileW.restype = wintypes.HANDLE
        self.k32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        self.k32.CreateEventW.restype = wintypes.HANDLE
        self.k32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        self.k32.WaitForSingleObject.restype = wintypes.DWORD
        self.k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self.k32.GetOverlappedResult.restype = wintypes.BOOL
        self.k32.GetOverlappedResult.argtypes = [
            wintypes.HANDLE, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL,
        ]
        self.k32.ResetEvent.restype = wintypes.BOOL
        self.k32.ResetEvent.argtypes = [wintypes.HANDLE]
        self.k32.CancelIoEx.restype = wintypes.BOOL
        self.k32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p]

        self.read_timeout_ms = max(1, int(read_timeout_ms))
        self._closed = False
        self._lock = threading.Lock()
        h = self.k32.CreateFileW(
            f"\\\\.\\{port}",
            self.GENERIC_READ | self.GENERIC_WRITE,
            0, None, self.OPEN_EXISTING, self.FILE_FLAG_OVERLAPPED, None,
        )
        if h == self.INVALID_HANDLE_VALUE:
            raise OSError(f"Failed to open {port}: winerr={ctypes.get_last_error()}")
        self.h = h
        self._rx_evt = self.k32.CreateEventW(None, True, False, None)
        self._tx_evt = self.k32.CreateEventW(None, True, False, None)
        self.k32.SetupComm(self.h, buf_bytes, buf_bytes)
        dcb = DCB()
        dcb.DCBlength = ctypes.sizeof(dcb)
        self.k32.GetCommState(self.h, ctypes.byref(dcb))
        dcb.BaudRate = baud
        dcb.ByteSize = 8
        dcb.Parity = 0
        dcb.StopBits = 0
        dcb.fBits = self.CLEAN_BINARY_FBITS
        self.k32.SetCommState(self.h, ctypes.byref(dcb))
        to = COMMTIMEOUTS(0xFFFFFFFF, 0xFFFFFFFF, self.read_timeout_ms, 0, 5000)
        self.k32.SetCommTimeouts(self.h, ctypes.byref(to))
        self.k32.EscapeCommFunction(self.h, self.SETDTR)
        self.k32.EscapeCommFunction(self.h, self.SETRTS)
        self._read_buf_size = 65536
        self._read_buf = ctypes.create_string_buffer(self._read_buf_size)

    def read(self, n: int = 65536) -> bytes:
        if not self.h or self._closed:
            raise OSError("Serial port closed")
        if n > self._read_buf_size:
            self._read_buf = ctypes.create_string_buffer(n)
            self._read_buf_size = n
        got = self._DWORD(0)
        self.k32.ResetEvent(self._rx_evt)
        ov = self._OVERLAPPED()
        ov.hEvent = self._rx_evt
        ok = self.k32.ReadFile(self.h, self._read_buf, n, ctypes.byref(got), ctypes.byref(ov))
        if ok:
            return self._read_buf.raw[: got.value]
        err = ctypes.get_last_error()
        if err != self.ERROR_IO_PENDING:
            raise OSError(f"ReadFile failed: winerr={err}")
        wait = self.k32.WaitForSingleObject(self._rx_evt, self.read_timeout_ms + 50)
        if wait == self.WAIT_OBJECT_0:
            if not self.k32.GetOverlappedResult(self.h, ctypes.byref(ov), ctypes.byref(got), False):
                err2 = ctypes.get_last_error()
                if err2 == self.ERROR_OPERATION_ABORTED and self._closed:
                    return b""
                raise OSError(f"ReadFile overlapped failed: winerr={err2}")
            return self._read_buf.raw[: got.value]
        if wait == self.WAIT_TIMEOUT:
            self.k32.CancelIoEx(self.h, ctypes.byref(ov))
            if self.k32.GetOverlappedResult(self.h, ctypes.byref(ov), ctypes.byref(got), True):
                return self._read_buf.raw[: got.value]
            if ctypes.get_last_error() == self.ERROR_OPERATION_ABORTED:
                return b""
        raise OSError(f"WaitForSingleObject(rx) failed: wait={wait}")

    def write(self, data: bytes) -> int:
        if not self.h or self._closed:
            raise OSError("Serial port closed")
        view = memoryview(data)
        total = 0
        while total < len(view):
            chunk = bytes(view[total : total + 65536])
            sent = self._DWORD(0)
            self.k32.ResetEvent(self._tx_evt)
            ov = self._OVERLAPPED()
            ov.hEvent = self._tx_evt
            ok = self.k32.WriteFile(self.h, chunk, len(chunk), ctypes.byref(sent), ctypes.byref(ov))
            if not ok:
                err = ctypes.get_last_error()
                if err != self.ERROR_IO_PENDING:
                    raise OSError(f"WriteFile failed: winerr={err}")
                wait = self.k32.WaitForSingleObject(self._tx_evt, 15000)
                if wait != self.WAIT_OBJECT_0:
                    self.k32.CancelIoEx(self.h, ctypes.byref(ov))
                    raise OSError(f"WriteFile timeout wait={wait}")
                if not self.k32.GetOverlappedResult(self.h, ctypes.byref(ov), ctypes.byref(sent), False):
                    raise OSError(f"WriteFile overlapped failed: winerr={ctypes.get_last_error()}")
            total += sent.value
        return total

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if getattr(self, "h", None):
                try:
                    self.k32.CancelIoEx(self.h, None)
                except Exception:
                    pass
                self.k32.CloseHandle(self.h)
                self.h = None
            for attr in ("_rx_evt", "_tx_evt"):
                ev = getattr(self, attr, None)
                if ev:
                    self.k32.CloseHandle(ev)
                    setattr(self, attr, None)


class PosixSerial:
    """Zero-dependency POSIX tty / socket transport wrapper."""

    def __init__(self, path: str, read_timeout_ms: int = 50):
        import termios
        self.fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        self.timeout_s = max(0.001, read_timeout_ms / 1000.0)
        try:
            attrs = termios.tcgetattr(self.fd)
            attrs[0] = 0
            attrs[1] = 0
            attrs[2] = (attrs[2] & ~(termios.CSIZE | termios.PARENB | termios.CSTOPB)) | termios.CS8 | termios.CREAD | termios.CLOCAL
            attrs[3] = 0
            termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
        except Exception:
            pass

    def read(self, n: int = 65536) -> bytes:
        sel = selectors.DefaultSelector()
        try:
            sel.register(self.fd, selectors.EVENT_READ)
            if not sel.select(self.timeout_s):
                return b""
            return os.read(self.fd, n)
        finally:
            sel.close()

    def write(self, data: bytes) -> int:
        view = memoryview(data)
        off = 0
        while off < len(view):
            try:
                w = os.write(self.fd, view[off:])
                if w > 0:
                    off += w
            except BlockingIOError:
                time.sleep(0.001)
        return off

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


class SocketTransport:
    """Transport adapter over a Python socket (used by offline --selftest)."""

    def __init__(self, sock: socket.socket, timeout_s: float = 0.05):
        self.sock = sock
        self.sock.settimeout(timeout_s)

    def read(self, n: int = 65536) -> bytes:
        try:
            return self.sock.recv(n)
        except socket.timeout:
            return b""

    def write(self, data: bytes) -> int:
        self.sock.sendall(data)
        return len(data)

    def close(self) -> None:
        self.sock.close()


def open_serial_transport(port: str, timeout_ms: int = 50, buf_bytes: int = 524288):
    if sys.platform == "win32":
        return Win32Serial(port, read_timeout_ms=timeout_ms, buf_bytes=buf_bytes)
    return PosixSerial(port, read_timeout_ms=timeout_ms)


class HotClient:
    def __init__(self, port: str | None = None, transport=None):
        self.port = port or "custom"
        self.ser = transport if transport is not None else open_serial_transport(self.port)
        self.seq = 1
        self._buf = bytearray()

    def close(self) -> None:
        self.ser.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def _read_exact(self, n: int, timeout_s: float = 15.0) -> bytes:
        deadline = time.monotonic() + timeout_s
        while len(self._buf) < n:
            if time.monotonic() > deadline:
                raise TimeoutError(f"Timed out reading {n} B (got {len(self._buf)} B)")
            chunk = self.ser.read(max(65536, n - len(self._buf)))
            if chunk:
                self._buf.extend(chunk)
            else:
                time.sleep(0.001)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _read_magic(self, timeout_s: float = 15.0) -> None:
        deadline = time.monotonic() + timeout_s
        while True:
            idx = self._buf.find(b"HOTR")
            if idx >= 0:
                del self._buf[: idx + 4]
                return
            if len(self._buf) > 3:
                del self._buf[:-3]
            if time.monotonic() > deadline:
                raise TimeoutError("Timed out waiting for HOTR magic")
            chunk = self.ser.read(65536)
            if chunk:
                self._buf.extend(chunk)
            else:
                time.sleep(0.001)

    def drain_rx(self, max_wait_s: float = 0.15) -> int:
        discarded = len(self._buf)
        self._buf.clear()
        deadline = time.monotonic() + max_wait_s
        idle = 0
        while time.monotonic() < deadline and idle < 2:
            chunk = self.ser.read(65536)
            if chunk:
                discarded += len(chunk)
                idle = 0
            else:
                idle += 1
                time.sleep(0.002)
        return discarded

    def call(self, op: int, payload: bytes = b"", timeout_s: float = 15.0) -> tuple[int, bytes]:
        seq = self.seq
        self.seq += 1
        hdr = struct.pack("<4sIIII", b"HOT1", op, seq, len(payload), crc32_ieee(payload))
        frame = hdr + payload
        if len(frame) % 512 == 0:
            frame += b"\x00"
        self.ser.write(frame)

        deadline = time.monotonic() + timeout_s
        while True:
            rem = max(0.05, deadline - time.monotonic())
            self._read_magic(timeout_s=rem)
            rest = self._read_exact(16, timeout_s=max(0.05, deadline - time.monotonic()))
            status, rseq, rlen, rcrc = struct.unpack("<IIII", rest)
            if rlen > HOT_MAX_REPLY_LEN:
                raise IOError(f"Reply payload_len {rlen} exceeds cap {HOT_MAX_REPLY_LEN}")
            rpayload = self._read_exact(rlen, timeout_s=max(0.05, deadline - time.monotonic())) if rlen else b""
            if crc32_ieee(rpayload) != rcrc:
                raise IOError(f"Reply CRC mismatch for seq={rseq}")
            if rseq == seq:
                return status, rpayload

    def pull_bytes(self, remote: str, chunk_size: int = PULL_CHUNK_SIZE,
                   retries: int = PULL_DEFAULT_RETRIES, timeout_s: float = PULL_DEFAULT_TIMEOUT_S) -> tuple[bytes, dict]:
        remote_b = remote.encode("utf-8") + b"\x00"
        cur_chunk = choose_safe_pull_chunk(chunk_size)
        out = bytearray()
        off = 0
        expected_size: int | None = None
        chunks_ok = 0
        retries_used = 0
        t0 = time.monotonic()
        while True:
            req_len = cur_chunk
            if expected_size is not None:
                rem = expected_size - off
                if rem <= 0:
                    break
                req_len = min(req_len, rem)
            attempt = 0
            while True:
                req = struct.pack("<QI", off, req_len) + remote_b
                try:
                    st, data = self.call(OP_GET_FILE, req, timeout_s=timeout_s)
                    if st != 0:
                        raise RuntimeError(f"GET_FILE err {st}: {data.decode('utf-8', errors='replace')}")
                    if len(data) < 8:
                        raise IOError(f"GET_FILE short reply {len(data)}")
                    fsz = struct.unpack_from("<Q", data, 0)[0]
                    chunk = data[8:]
                    break
                except (TimeoutError, IOError):
                    if attempt >= retries:
                        raise
                    attempt += 1
                    retries_used += 1
                    self.drain_rx()
                    cur_chunk = choose_safe_pull_chunk(max(PULL_MIN_CHUNK_SIZE, req_len // 2))
                    req_len = cur_chunk
            if expected_size is None:
                expected_size = fsz
            if expected_size == 0:
                break
            if not chunk:
                raise IOError(f"GET_FILE premature EOF at {off}/{expected_size}")
            out.extend(chunk)
            off += len(chunk)
            chunks_ok += 1
            if off >= expected_size:
                break
        return bytes(out), {
            "bytes": len(out), "chunks": chunks_ok, "retries": retries_used,
            "elapsed_s": time.monotonic() - t0, "crc32": crc32_ieee(out),
        }


@dataclass
class _LocalTunnel:
    tun_id: int
    sock: socket.socket
    tx_free: int = 65536
    out_buf: bytearray = field(default_factory=bytearray)
    local_eof: bool = False
    remote_eof: bool = False
    peer: str = ""


class HotTunnelBridge:
    """16-way multiplexed local TCP <-> hotd USB-C TCP tunnel bridge."""

    def __init__(self, client: HotClient, listen_host: str, listen_port: int,
                 remote_host: str, remote_port: int, verbose: bool = True):
        self.client = client
        self.listen_host = listen_host
        self.remote_host = remote_host
        self.remote_port = remote_port
        self.verbose = verbose
        self.sel = selectors.DefaultSelector()
        self.tunnels: dict[int, _LocalTunnel] = {}
        self._stop = False
        self._last_io = 0.0
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((listen_host, listen_port))
        srv.listen(HOT_MAX_TUNNELS)
        srv.setblocking(False)
        self.srv = srv
        self.bound_port = srv.getsockname()[1]
        self.sel.register(srv, selectors.EVENT_READ, data=("listen", -1))

    def stop(self) -> None:
        self._stop = True

    def _update_interest(self, t: _LocalTunnel) -> None:
        ev = 0
        if not t.local_eof and t.tx_free > 0:
            ev |= selectors.EVENT_READ
        if t.out_buf:
            ev |= selectors.EVENT_WRITE
        try:
            self.sel.unregister(t.sock)
        except Exception:
            pass
        if ev:
            self.sel.register(t.sock, ev, data=("client", t.tun_id))

    def _drop_tunnel(self, tid: int, notify_remote: bool = True) -> None:
        t = self.tunnels.pop(tid, None)
        if t is None:
            return
        try:
            self.sel.unregister(t.sock)
        except Exception:
            pass
        try:
            t.sock.close()
        except OSError:
            pass
        if notify_remote:
            try:
                self.client.call(OP_TUN_CLOSE, struct.pack("<II", tid, 0), timeout_s=5.0)
            except Exception:
                pass

    def _accept_new(self) -> None:
        while True:
            try:
                csock, addr = self.srv.accept()
            except (BlockingIOError, OSError):
                break
            csock.setblocking(False)
            try:
                csock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            req = struct.pack("<HH", self.remote_port, 0) + self.remote_host.encode("ascii") + b"\x00"
            st, rep = self.client.call(OP_TUN_OPEN, req, timeout_s=10.0)
            if st != 0 or len(rep) < 8:
                csock.close()
                continue
            tid, tx_cap = struct.unpack_from("<II", rep, 0)
            t = _LocalTunnel(tun_id=tid, sock=csock, tx_free=tx_cap, peer=f"{addr[0]}:{addr[1]}")
            self.tunnels[tid] = t
            self._last_io = time.monotonic()
            self._update_interest(t)

    def step(self) -> None:
        has_active = bool(self.tunnels)
        sel_timeout = 0.002 if has_active else 0.02
        tx_records: list[tuple[int, int, bytes]] = []
        tx_budget = CHUNK_SIZE

        for key, mask in self.sel.select(timeout=sel_timeout):
            kind, tid = key.data
            if kind == "listen":
                self._accept_new()
                continue
            t = self.tunnels.get(tid)
            if t is None:
                continue
            if (mask & selectors.EVENT_WRITE) and t.out_buf:
                try:
                    sent = t.sock.send(t.out_buf)
                    if sent > 0:
                        del t.out_buf[:sent]
                        self._last_io = time.monotonic()
                except BlockingIOError:
                    pass
                except OSError:
                    self._drop_tunnel(tid, notify_remote=True)
                    continue
                if not t.out_buf and t.remote_eof:
                    self._drop_tunnel(tid, notify_remote=False)
                    continue
                self._update_interest(t)
            if (mask & selectors.EVENT_READ) and not t.local_eof and t.tx_free > 0 and tx_budget > 0:
                try:
                    chunk = t.sock.recv(min(t.tx_free, tx_budget, 65536))
                except BlockingIOError:
                    chunk = None
                except OSError:
                    self._drop_tunnel(tid, notify_remote=True)
                    continue
                if chunk is not None:
                    if not chunk:
                        t.local_eof = True
                        tx_records.append((tid, TUN_TX_FLAG_EOF, b""))
                    else:
                        t.tx_free -= len(chunk)
                        tx_budget -= len(chunk)
                        tx_records.append((tid, 0, chunk))
                    self._last_io = time.monotonic()
                    self._update_interest(t)

        if not self.tunnels and not tx_records:
            return
        wait_ms = 0 if tx_records else 5
        parts = [struct.pack("<III", wait_ms, CHUNK_SIZE, len(tx_records))]
        for tid, flags, data in tx_records:
            parts.append(struct.pack("<III", tid, flags, len(data)))
            if data:
                parts.append(data)
        st, rep = self.client.call(OP_TUN_XFER, b"".join(parts), timeout_s=15.0)
        if st != 0 or len(rep) < TUN_XFER_REP_HDR_SIZE:
            raise IOError(f"OP_TUN_XFER failed st={st} len={len(rep)}")
        unpacked = struct.unpack_from(TUN_XFER_REP_HDR_FMT, rep, 0)
        active_mask, eof_mask, rx_count, _ = unpacked[:4]
        tx_free_arr = unpacked[4:]
        pos = TUN_XFER_REP_HDR_SIZE
        for _ in range(rx_count):
            tid, rlen = struct.unpack_from("<II", rep, pos)
            pos += 8
            payload = rep[pos : pos + rlen]
            pos += rlen
            t = self.tunnels.get(tid)
            if t is None:
                continue
            if not t.out_buf:
                try:
                    sent = t.sock.send(payload)
                    if sent < rlen:
                        t.out_buf.extend(payload[sent:])
                except BlockingIOError:
                    t.out_buf.extend(payload)
                except OSError:
                    self._drop_tunnel(tid, notify_remote=True)
                    continue
            else:
                t.out_buf.extend(payload)
        for tid in list(self.tunnels.keys()):
            t = self.tunnels.get(tid)
            if t is None:
                continue
            t.tx_free = tx_free_arr[tid] if tid < HOT_MAX_TUNNELS else 0
            if (eof_mask & (1 << tid)) or not (active_mask & (1 << tid)):
                t.remote_eof = True
                if not t.out_buf:
                    self._drop_tunnel(tid, notify_remote=False)
                    continue
            self._update_interest(t)

    def serve_forever(self) -> None:
        st, msg = self.client.call(OP_TUN_RESET, timeout_s=5.0)
        if st != 0:
            raise RuntimeError(f"OP_TUN_RESET failed: {msg!r}")
        if self.verbose:
            print(f"[tunnel] listening {self.listen_host}:{self.bound_port} -> iOS {self.remote_host}:{self.remote_port}", flush=True)
        try:
            while not self._stop:
                self.step()
        finally:
            self.close()

    def close(self) -> None:
        for tid in list(self.tunnels.keys()):
            self._drop_tunnel(tid, notify_remote=False)
        for obj in (self.srv, self.sel):
            try:
                obj.close()
            except Exception:
                pass


def run_selftest(hotd_bin: str | None) -> int:
    assert crc32_ieee(b"123456789") == 0xCBF43926
    assert choose_safe_pull_chunk(32736) == 32736
    assert choose_safe_pull_chunk(32740) == 32736
    assert HOTD_MI02_PAT.search(r"USB\VID_1209&PID_564D&MI_02\7&1234") is not None
    assert HOTD_MI02_PAT.search(r"USB\VID_1209&PID_564D&MI_00\7&1234") is None

    if not hotd_bin:
        print("[PASS] hot.py unit selftest (no --hotd-bin provided; pure codec/regex checks green)")
        return 0

    s_host, s_dev = socket.socketpair()
    proc = subprocess.Popen([hotd_bin, "--stdio"], stdin=s_dev, stdout=s_dev)
    s_dev.close()
    try:
        with HotClient(port="socketpair", transport=SocketTransport(s_host)) as c:
            # 1. ping
            st, rep = c.call(OP_PING)
            assert st == 0 and b"violin-hotd" in rep, f"ping failed: {st} {rep!r}"

            # 2. push + stat + pull (70 KiB multi-chunk payload)
            with tempfile.TemporaryDirectory() as td:
                remote = os.path.join(td, "blob.bin")
                blob = bytes((i * 13 + 7) & 0xFF for i in range(70000))
                st, _ = c.call(OP_PUT_BEGIN, struct.pack("<IQ", 0o644, len(blob)) + remote.encode() + b"\x00")
                assert st == 0
                st, _ = c.call(OP_PUT_CHUNK, blob[:40000])
                assert st == 0
                st, _ = c.call(OP_PUT_CHUNK, blob[40000:])
                assert st == 0
                st, msg = c.call(OP_PUT_FINISH, struct.pack("<I", crc32_ieee(blob)))
                assert st == 0 and b"installed" in msg
                st, stat_msg = c.call(OP_STAT, remote.encode())
                assert st == 0 and b"size=70000" in stat_msg
                pulled, pstats = c.pull_bytes(remote)
                assert pulled == blob and pstats["chunks"] == 3, f"pull mismatch: {pstats}"

            # 3. run + ps + sysctl + os_log + bench
            st, rdata = c.call(OP_RUN, b"/bin/echo\x00violin_ok\x00")
            assert st == 0 and struct.unpack_from("<i", rdata, 0)[0] == 0 and b"violin_ok" in rdata[4:]
            st, pdata = c.call(OP_PS)
            assert st == 0 and b"violin-hotd" in pdata
            st, sdata = c.call(OP_SYSCTL, b"kern.ostype")
            assert st == 0 and b"kern.ostype" in sdata
            st, ldata = c.call(OP_OS_LOG, struct.pack("<II", 4096, 15) + b"usb\x00")
            assert st == 0 and b"[violin-os_log]" in ldata and b"last=15s" in ldata
            st, bdata = c.call(OP_BENCH_TX, struct.pack("<I", 65536))
            assert st == 0 and len(bdata) == 65536

            # 4. Real 16-way TCP tunnel end-to-end (3 concurrent echo streams!)
            echo_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            echo_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            echo_srv.bind(("127.0.0.1", 0))
            echo_port = echo_srv.getsockname()[1]
            echo_srv.listen(8)

            def echo_worker():
                echo_srv.settimeout(3.0)
                for _ in range(3):
                    conn, _ = echo_srv.accept()
                    data = conn.recv(4096)
                    conn.sendall(b"ECHO:" + data)
                    conn.close()

            et = threading.Thread(target=echo_worker, daemon=True)
            et.start()
            bridge = HotTunnelBridge(c, "127.0.0.1", 0, "127.0.0.1", echo_port, verbose=False)
            bt = threading.Thread(target=bridge.serve_forever, daemon=True)
            bt.start()
            try:
                time.sleep(0.05)
                for k in range(3):
                    cs = socket.create_connection(("127.0.0.1", bridge.bound_port), timeout=5.0)
                    msg = f"stream-{k}-payload".encode()
                    cs.sendall(msg)
                    got = cs.recv(4096)
                    cs.close()
                    assert got == b"ECHO:" + msg, f"tunnel echo mismatch: {got!r}"
            finally:
                bridge.stop()
                bt.join(timeout=3.0)
                et.join(timeout=3.0)
                echo_srv.close()
    finally:
        proc.terminate()
        proc.wait(timeout=5.0)
    print("[PASS] hot.py full loopback selftest (ping/push/pull/stat/run/ps/sysctl/os_log/bench/3x-TCP-tunnel)")
    return 0


def parse_target(spec: str) -> tuple[str, int]:
    s = spec.strip()
    if ":" in s:
        host, ps = s.rsplit(":", 1)
        host = "127.0.0.1" if host in ("", "localhost") else host
        port = int(ps)
    else:
        host, port = "127.0.0.1", int(s)
    socket.inet_aton(host)
    if not (1 <= port <= 65535):
        raise ValueError(f"Invalid port {port}")
    return host, port


def main() -> int:
    ap = argparse.ArgumentParser(description="Violin Dual-CDC high-speed hotd client (zero pip deps)")
    ap.add_argument("--port", help="Explicit COM port (default: auto-detect VID_1209&PID_564D&MI_02)")
    ap.add_argument("--selftest", action="store_true", help="Run offline protocol & loopback selftest")
    ap.add_argument("--hotd-bin", default="", help="Optional host hotd binary path for --selftest loopback")
    sub = ap.add_subparsers(dest="sub")

    sub.add_parser("ping")
    pb = sub.add_parser("bench")
    pb.add_argument("--mb", type=int, default=8)
    pp = sub.add_parser("push")
    pp.add_argument("local")
    pp.add_argument("remote")
    pp.add_argument("--mode", default="0755")
    pp.add_argument("--respring", action="store_true")
    pl = sub.add_parser("pull")
    pl.add_argument("remote")
    pl.add_argument("local")
    pl.add_argument("--chunk-size", type=int, default=PULL_CHUNK_SIZE)
    pl.add_argument("--retries", type=int, default=PULL_DEFAULT_RETRIES)
    pl.add_argument("--timeout", type=float, default=PULL_DEFAULT_TIMEOUT_S)
    px = sub.add_parser("run")
    px.add_argument("cmd", nargs=argparse.REMAINDER)
    po = sub.add_parser("os_log")
    po.add_argument("--last", type=int, default=30)
    po.add_argument("--max-bytes", type=int, default=65536)
    po.add_argument("--predicate", default="")
    sub.add_parser("ps")
    py = sub.add_parser("sysctl")
    py.add_argument("name")
    py.add_argument("value", nargs="?")
    ps = sub.add_parser("stat")
    ps.add_argument("remote")
    pr = sub.add_parser("respring")
    pr.add_argument("procs", nargs="*")
    pv = sub.add_parser("revert")
    pv.add_argument("remote")
    pv.add_argument("--respring", action="store_true")
    pt = sub.add_parser("tunnel")
    pt.add_argument("local_port", type=int)
    pt.add_argument("target")
    pt.add_argument("--bind", default="127.0.0.1")

    args = ap.parse_args()
    if args.selftest:
        return run_selftest(args.hotd_bin or None)
    if not args.sub:
        ap.error("subcommand required (or pass --selftest)")

    port = args.port or find_hotd_com_port()
    if not port:
        raise RuntimeError("No Violin Dual-CDC hotd port (VID_1209&PID_564D&MI_02) found")

    with HotClient(port) as c:
        if args.sub == "ping":
            t0 = time.monotonic()
            st, data = c.call(OP_PING)
            print(f"status={st} rtt={(time.monotonic()-t0)*1000:.2f}ms reply={data.decode('utf-8', errors='replace')}")
            return 0 if st == 0 else 1
        if args.sub == "bench":
            total = args.mb * 1024 * 1024
            chunk = bytes(i & 0xFF for i in range(CHUNK_SIZE))
            n_chunks = max(1, total // CHUNK_SIZE)
            t0 = time.monotonic()
            for _ in range(n_chunks):
                st, _ = c.call(OP_BENCH_RX, chunk)
                assert st == 0
            print(f"PC -> iOS: {args.mb} MiB in {time.monotonic()-t0:.3f}s")
            t0 = time.monotonic()
            req = struct.pack("<I", CHUNK_SIZE)
            for _ in range(n_chunks):
                st, data = c.call(OP_BENCH_TX, req)
                assert st == 0 and len(data) == CHUNK_SIZE
            print(f"iOS -> PC: {args.mb} MiB in {time.monotonic()-t0:.3f}s")
            return 0
        if args.sub == "push":
            data = Path(args.local).read_bytes()
            t0 = time.monotonic()
            st, msg = c.call(OP_PUT_BEGIN, struct.pack("<IQ", int(args.mode, 8), len(data)) + args.remote.encode() + b"\x00")
            if st != 0:
                print(msg.decode("utf-8", errors="replace")); return 1
            for off in range(0, len(data), CHUNK_SIZE):
                st, msg = c.call(OP_PUT_CHUNK, data[off : off + CHUNK_SIZE])
                if st != 0:
                    print(msg.decode("utf-8", errors="replace")); return 1
            st, msg = c.call(OP_PUT_FINISH, struct.pack("<I", crc32_ieee(data)))
            dt = max(1e-6, time.monotonic() - t0)
            print(f"status={st} {msg.decode('utf-8', errors='replace')} ({dt:.3f}s, {len(data)/(1024*1024)/dt:.2f} MiB/s)")
            if st == 0 and args.respring:
                c.call(OP_RESPRING)
            return 0 if st == 0 else 1
        if args.sub == "pull":
            data, stats = c.pull_bytes(args.remote, args.chunk_size, args.retries, args.timeout)
            Path(args.local).write_bytes(data)
            dt = max(1e-6, stats["elapsed_s"])
            print(f"pulled {len(data)} B -> {args.local} ({dt:.3f}s, {len(data)/(1024*1024)/dt:.2f} MiB/s, crc={stats['crc32']:08x})")
            return 0
        if args.sub == "run":
            import shlex
            cmd_argv = list(args.cmd)
            if len(cmd_argv) == 1 and any(ch in cmd_argv[0] for ch in (" ", "\t")):
                cmd_argv = shlex.split(cmd_argv[0])
            payload = b"\x00".join(a.encode() for a in cmd_argv) + b"\x00"
            st, data = c.call(OP_RUN, payload, timeout_s=25.0)
            if st != 0:
                print(data.decode("utf-8", errors="replace")); return 1
            rc = struct.unpack_from("<i", data, 0)[0]
            sys.stdout.write(data[4:].decode("utf-8", errors="replace"))
            print(f"\n[exit={rc}]")
            return 0 if rc == 0 else 1
        if args.sub == "os_log":
            req = struct.pack("<II", args.max_bytes, args.last) + (args.predicate.encode() + b"\x00" if args.predicate else b"")
            st, data = c.call(OP_OS_LOG, req, timeout_s=15.0)
            sys.stdout.write(data.decode("utf-8", errors="replace"))
            return 0 if st == 0 else 1
        if args.sub == "ps":
            st, data = c.call(OP_PS)
            sys.stdout.write(data.decode("utf-8", errors="replace"))
            return 0 if st == 0 else 1
        if args.sub == "sysctl":
            arg = args.name if args.value is None else f"{args.name}={args.value}"
            st, data = c.call(OP_SYSCTL, arg.encode())
            print(f"status={st}: {data.decode('utf-8', errors='replace')}")
            return 0 if st == 0 else 1
        if args.sub == "stat":
            st, data = c.call(OP_STAT, args.remote.encode())
            print(f"status={st}: {data.decode('utf-8', errors='replace')}")
            return 0 if st == 0 else 1
        if args.sub == "respring":
            st, data = c.call(OP_RESPRING, " ".join(args.procs).encode())
            print(f"status={st}: {data.decode('utf-8', errors='replace')}")
            return 0 if st == 0 else 1
        if args.sub == "revert":
            st, data = c.call(OP_REVERT, args.remote.encode())
            print(f"status={st}: {data.decode('utf-8', errors='replace')}")
            if st == 0 and args.respring:
                c.call(OP_RESPRING)
            return 0 if st == 0 else 1
        if args.sub == "tunnel":
            rhost, rport = parse_target(args.target)
            HotTunnelBridge(c, args.bind, args.local_port, rhost, rport, verbose=True).serve_forever()
            return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
